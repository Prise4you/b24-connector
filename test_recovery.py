import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import connector
import sync_health as health
from scripts import recover_sync as worker
from scripts import notify_sync_failure as alerts


class TargetTests(unittest.TestCase):
    def test_upload_503_requests_deferred_recovery(self):
        msg = "CLI error (1): Error: this write could not be confirmed (Google returned HTTP 503 while uploading 'sample.md'; retry later.)"
        self.assertTrue(health.temporary_error(RuntimeError(msg)))
        self.assertFalse(health.temporary_error(msg.replace("503", "403")))
        self.assertFalse(health.temporary_error(msg.replace("retry later.", "check first.")))

    def test_production_partial_continues_after_blank_binding(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            nb = str(uuid4())
            output = Path(tmp) / "job"
            token = Path(tmp) / ".notebooklm/profiles/default/master_token.json"
            token.parent.mkdir(parents=True)
            token.touch()
            cfg = dict(webhook_url="https://example.test/", output_dir=tmp,
                       state_file=str(Path(tmp) / "state.json"),
                       targets={"notebooklm": {"enabled": True}},
                       include=dict(tasks=False, group_chat=False, disk_files=False),
                       projects=[dict(group_id=1, notebook_name="pending", notebook_id=""),
                                 dict(group_id=2, notebook_name="valid", notebook_id=nb)])
            stack.enter_context(patch.dict(os.environ, NLM_AUTH_MODE="master", GITHUB_OUTPUT=str(output)))
            stack.enter_context(patch.object(Path, "home", return_value=Path(tmp)))
            stack.enter_context(patch.object(sys, "argv", ["connector.py", "--config-url", "https://example.test/config",
                "--status-url", "https://example.test/status", "--connector-token", "fake", "--skip-admin-check"]))
            for name in ("harden_config_file","audit_run_start","audit_run_end","validate_config"):
                stack.enter_context(patch.object(connector.security, name, return_value=[]))
            stack.enter_context(patch.object(connector, "fetch_remote_config", return_value=cfg))
            stack.enter_context(patch.object(connector, "B24Client"))
            stack.enter_context(patch.object(connector, "_get_group_name", return_value="valid"))
            stack.enter_context(patch.object(connector, "_redact_and_save", return_value=({"tasks.md":"x"},0)))
            stack.enter_context(patch("load_notebooklm.list_notebooks", return_value=[dict(id=nb)]))
            stack.enter_context(patch("load_notebooklm.session_status", return_value=dict(ok=True)))
            stack.enter_context(patch("load_notebooklm.project_notebooks_snapshot", return_value=[dict(id=nb,sources=1)]))
            post = stack.enter_context(patch.object(connector, "post_run_status", return_value=True))
            upload = stack.enter_context(patch("load_notebooklm.load_to_notebooklm",return_value=nb))
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exc:
                connector.main()
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(output.read_text().strip(),"incident=bindings")
            upload.assert_called_once()
            self.assertEqual(upload.call_args.args[1],nb)
            payload = post.call_args.args[2]
            self.assertEqual(payload["status"],"partial")
            self.assertEqual([x["group_id"] for x in payload["partial_errors"]],[1])

    def test_quarantine_both_duplicates_and_crm_but_keep_directly_readable(self):
        a,b,c = (str(uuid4()) for _ in range(3))
        rows = [dict(group_id=i, notebook_id=n) for i,n in enumerate(["",a,b,c],1)]
        probe = Mock(side_effect=lambda n: n == c)
        errors = health.validate_targets(rows, {"enabled": True,"notebook_id":a}, set(), probe)
        self.assertEqual(set(errors), {0,1,2,4})
        self.assertEqual(errors[1], errors[4])
        self.assertEqual([x.args[0] for x in probe.call_args_list], [b,c])

    def test_bad_group_and_duplicate_group_cannot_block_other_targets(self):
        ids = [str(uuid4()) for _ in range(4)]
        rows = [dict(group_id=g, notebook_id=n) for g, n in zip(["bad", 5, "5", 8], ids)]
        self.assertEqual(set(health.validate_targets(rows, {}, set(ids), Mock())), {0, 1, 2})


class WorkerTests(unittest.TestCase):
    def exercise(self, step="Session unavailable", newer=None, mint="success", **changes):
        run = dict(id=45, run_attempt=1, head_branch="main", event="schedule",
                   head_repository={"full_name":alerts.REPO}, path=alerts.WORKFLOW_PATH,
                   status="completed", conclusion="failure")
        run.update(changes)
        job = dict(name="sync", conclusion="failure", steps=[
            dict(name="Mint NotebookLM service session", conclusion=mint),
            dict(name="Run connector", conclusion="failure"),dict(name=step, conclusion="success")])
        history = {"workflow_runs": ([newer] if newer else []) + [run]}
        with patch.object(alerts, "github_get", side_effect=[run,history]), \
             patch.object(alerts,"fetch_attempt_jobs",return_value=[job]), \
             patch.object(worker.time,"sleep"), patch.object(worker,"dispatch") as dispatch:
            reason, sent = worker.repair(45,"fake")
            self.assertEqual(sent, dispatch.called)
            if sent:
                dispatch.assert_called_once_with(45,"fake")
            return reason,sent

    def test_recover_once_with_fresh_job(self):
        self.assertEqual(self.exercise(), ("session",True))
        self.assertEqual(self.exercise("Temporary network failure"), ("network",True))
        self.assertFalse(self.exercise(newer={"id":46,"status":"queued"})[1])
        self.assertFalse(self.exercise(newer={"id":46,"status":"completed","display_title":worker.PREFIX+"45"})[1])

    def test_no_recursion_or_blind_retry(self):
        self.assertFalse(self.exercise(mint="failure")[1])
        self.assertFalse(self.exercise(mint="skipped")[1])
        self.assertEqual(alerts.diagnose(dict(steps=[dict(name="Install dependencies",conclusion="failure")])), "bootstrap")
        self.assertNotIn("bootstrap", worker.TRANSIENT)
        for kwargs in [dict(step="Binding conflict"),dict(step="Scoped exchange"),
                       dict(step="Unknown"),dict(run_attempt=2),dict(head_branch="dev"),
                       dict(conclusion="cancelled"),dict(display_title=worker.PREFIX+"44"),
                       dict(head_repository={"full_name":"another/repo"})]:
            self.assertFalse(self.exercise(**kwargs)[1], kwargs)

    def test_locked_guard_rechecks_reruns_and_competing_attempts(self):
        source = dict(id=45, run_attempt=1, conclusion="failure", updated_at="10:00")
        current = dict(id=46, display_title=worker.PREFIX+"45", status="in_progress")
        rows = [current, source]
        with patch.object(alerts, "github_get", return_value={"workflow_runs": rows}):
            self.assertTrue(worker.still_current(45, "fake", 46))
            self.assertFalse(worker.still_current(45, "fake"))
            rows.append(dict(id=44, status="in_progress"))
            self.assertFalse(worker.still_current(45, "fake", 46))
            rows[-1] = dict(id=44, status="completed", run_attempt=2, run_started_at="10:01")
            with patch.object(alerts, "fetch_attempt_jobs",return_value=[dict(name="sync",steps=[dict(conclusion="success")])]):
                self.assertFalse(worker.still_current(45, "fake", 46))
            rows[-1] = dict(current,id=47)
            self.assertFalse(worker.still_current(45, "fake", 46))

    def test_scoped_success_cannot_close_production_incident(self):
        job = dict(name="sync",conclusion="success",steps=[
            dict(name="Scoped exchange",conclusion="success"),dict(name="Run connector",conclusion="success")])
        self.assertIsNone(alerts.actual_sync([job]))
        job["conclusion"] = "failure"
        self.assertIsNone(alerts.classify_sync([job]))
