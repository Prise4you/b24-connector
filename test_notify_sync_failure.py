import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import notify_sync_failure as alert


def sync_job(conclusion, connector=None, extra=None):
    steps = [{"name": "Set up job", "conclusion": "success"}]
    if connector is not None:
        steps.append({"name": "Run connector", "conclusion": connector})
    if extra is not None:
        steps.append({"name": "Drain digest queue", "conclusion": extra})
    return [{"name": "sync", "conclusion": conclusion, "steps": steps}]


class AlertTest(unittest.TestCase):
    def test_verified_historical_queue_failure_can_be_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            env = {"ALERT_EVENT": "workflow_dispatch", "GITHUB_REPOSITORY": alert.REPO,
                   "GITHUB_REF": "refs/heads/main", "ALERT_DIGEST_FAILURE_RUN_ID": "123",
                   "GITHUB_TOKEN": "fake", "GITHUB_OUTPUT": str(output)}
            run = {"head_repository": {"full_name": alert.REPO}, "head_branch": "main",
                   "path": alert.WORKFLOW_PATH, "status": "completed", "run_attempt": 1}
            result = type("Result", (), {"stdout": b"affine_digest_push.mjs SyntaxError: Unexpected token"})()
            with patch.dict("os.environ", env, clear=True), \
                 patch.object(alert, "github_get", return_value=run), \
                 patch("subprocess.run", return_value=result):
                alert.classify()
            self.assertIn("diagnosis=queue-correction", output.read_text(encoding="utf-8"))

    def recovery_history(self, prior="failure", overlap=False, attempt=1,
                         newer=False, historical=False):
        current = sync_job("success", "success")[0]
        current.update(started_at="2026-11-25T00:00:00Z", completed_at="2026-11-25T02:00:00Z")
        previous = sync_job(prior, prior)[0]
        previous.update(started_at="2026-11-24T00:00:00Z", completed_at=(
            "2026-11-25T01:00:00Z" if overlap else "2026-11-24T02:00:00Z"))
        if newer:
            previous.update(started_at="2026-11-26T00:00:00Z", completed_at="2026-11-26T02:00:00Z")
        runs = [{"id": i, "run_attempt": a, "run_started_at": j["started_at"],
                 "head_repository": {"full_name": alert.REPO}, "path": alert.WORKFLOW_PATH}
                for i, a, j in [(2, attempt, current), (1, 1, previous)]]
        def jobs(run_id, number, token):
            return [current if run_id == 2 and number == attempt else previous]
        with patch.object(alert, "github_get", return_value={"workflow_runs": runs}), \
             patch.object(alert, "fetch_attempt_jobs", side_effect=jobs):
            return alert.recovered(2, attempt, "fake", historical=historical)

    def test_recovery_only_on_failure_to_success(self):
        self.assertTrue(self.recovery_history())
        self.assertFalse(self.recovery_history(prior="success"))
        self.assertFalse(self.recovery_history(overlap=True))
        self.assertTrue(self.recovery_history(attempt=2))
        self.assertFalse(self.recovery_history(newer=True))

    def test_recovery_requires_real_success_and_history(self):
        with patch.object(alert, "fetch_attempt_jobs", return_value=sync_job("failure", "failure")):
            self.assertFalse(alert.recovered(2, 1, "fake"))
        with patch.object(alert, "fetch_attempt_jobs", return_value=[{"name": "ask"}]):
            self.assertFalse(alert.recovered(2, 1, "fake"))
        self.assertIn("✅", alert.message_text("восстановлен", 2, 1, False))
        self.assertIn("историческому", alert.message_text("восстановлен", 2, 1, True))

    def test_manual_replay_uses_validated_historical_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            env = {"ALERT_EVENT": "workflow_dispatch", "GITHUB_REPOSITORY": alert.REPO,
                   "GITHUB_REF": "refs/heads/main", "ALERT_REPLAY_RUN_ID": "123",
                   "GITHUB_TOKEN": "fake", "GITHUB_OUTPUT": str(output)}
            run = {"head_repository": {"full_name": alert.REPO}, "head_branch": "main",
                   "path": alert.WORKFLOW_PATH, "status": "completed",
                   "conclusion": "success", "run_attempt": 2}
            with patch.dict("os.environ", env, clear=True), \
                 patch.object(alert, "github_get", return_value=run), \
                 patch.object(alert, "recovered", return_value=True) as check:
                alert.classify()
                check.assert_called_once_with(123, 2, "fake", historical=True)
                run["head_branch"] = "untrusted"
                with self.assertRaises(ValueError):
                    alert.classify()
            self.assertIn("run_id=123\nattempt=2", output.read_text(encoding="utf-8"))

    def test_classifies_exchange_setup_and_late_failure(self):
        self.assertEqual(alert.classify_sync(sync_job("failure", "failure")), "обмен")
        self.assertEqual(alert.classify_sync(sync_job("cancelled", "cancelled")), "обмен")
        self.assertEqual(alert.classify_sync(sync_job("timed_out", "timed_out")), "обмен")
        self.assertEqual(alert.classify_sync(sync_job("failure")), "подготовка")
        self.assertEqual(alert.classify_sync(sync_job("failure", "success", "failure")),
                         "после обмена")

    def test_ignores_success_other_jobs_and_pending_cancellation(self):
        self.assertIsNone(alert.classify_sync(sync_job("success", "success")))
        self.assertIsNone(alert.classify_sync([{"name": "ask", "conclusion": "failure",
                                                "steps": [{"conclusion": "failure"}]}]))
        self.assertIsNone(alert.classify_sync([{"name": "sync", "conclusion": "cancelled",
                                                "steps": []}]))

    def test_only_trusted_main_can_alert(self):
        source = {
            "ALERT_EVENT": "workflow_run", "ALERT_SOURCE_REPO": alert.REPO,
            "ALERT_HEAD_REPO": alert.REPO, "ALERT_HEAD_BRANCH": "main",
            "ALERT_WORKFLOW_NAME": alert.WORKFLOW,
            "ALERT_WORKFLOW_PATH": alert.WORKFLOW_PATH,
        }
        self.assertTrue(alert.trusted_source(source))
        self.assertFalse(alert.trusted_source({**source, "ALERT_HEAD_BRANCH": "diagnose"}))
        self.assertFalse(alert.trusted_source({**source, "ALERT_HEAD_REPO": "other/repo"}))
        self.assertTrue(alert.trusted_source({
            "ALERT_EVENT": "workflow_dispatch", "GITHUB_REPOSITORY": alert.REPO,
            "GITHUB_REF": "refs/heads/main"}))
        self.assertFalse(alert.trusted_source({
            "ALERT_EVENT": "workflow_dispatch", "GITHUB_REPOSITORY": alert.REPO,
            "GITHUB_REF": "refs/heads/diagnose"}))

    def test_classify_uses_specific_attempt_and_writes_only_controlled_phase(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            env = {
                "ALERT_EVENT": "workflow_run", "ALERT_SOURCE_REPO": alert.REPO,
                "ALERT_HEAD_REPO": alert.REPO, "ALERT_HEAD_BRANCH": "main",
                "ALERT_WORKFLOW_NAME": alert.WORKFLOW,
                "ALERT_WORKFLOW_PATH": alert.WORKFLOW_PATH,
                "ALERT_RUN_CONCLUSION": "failure", "ALERT_RUN_ID": "123",
                "ALERT_RUN_ATTEMPT": "2", "GITHUB_TOKEN": "fake",
                "GITHUB_OUTPUT": str(output),
            }
            with patch.dict("os.environ", env, clear=True), \
                 patch.object(alert, "fetch_attempt_jobs",
                              return_value=sync_job("failure", "failure")) as fetch:
                alert.classify()
            fetch.assert_called_once_with(123, 2, "fake")
            self.assertEqual(output.read_text(encoding="utf-8"),
                             "send=true\nphase=обмен\n")

    def test_send_posts_only_to_fixed_portal_and_chat(self):
        webhook = "https://anit.bitrix24.ru/rest/1/exampletoken/"
        with patch.object(alert.urllib.request, "build_opener") as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value = (
                b'{"result":321}')
            message_id = alert.send_message(webhook, "Test alert")
            req = build.return_value.open.call_args.args[0]
        self.assertEqual(message_id, 321)
        self.assertEqual(req.full_url, webhook + "im.message.add.json")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"DIALOG_ID": "chat37500", "MESSAGE": "Test alert"})
        with self.assertRaises(ValueError):
            alert.send_message("https://evil.example/rest/1/token/", "Test alert")

    def test_message_identifies_attempt_without_business_data(self):
        msg = alert.message_text("обмен", 123, 2, False)
        self.assertIn("#123", msg)
        self.assertIn("попытка 2", msg)
        self.assertIn("Ошибка обмена", msg)


if __name__ == "__main__":
    unittest.main()
