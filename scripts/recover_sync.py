"""One bounded recovery per failed full sync. Never execute upstream logs or artifacts."""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from scripts import notify_sync_failure as alerts

PREFIX = "Auto-recovery for run "
TRANSIENT = {"session", "network"}


def eligible(run, job):
    return bool(job and run.get("head_branch") == "main"
                and (run.get("head_repository") or {}).get("full_name") == alerts.REPO
                and run.get("path") == alerts.WORKFLOW_PATH
                and run.get("event") in {"schedule", "repository_dispatch", "workflow_dispatch"}
                and run.get("status") == "completed" and run.get("conclusion") == "failure"
                and run.get("run_attempt") == 1 and job.get("conclusion") == "failure"
                and not (run.get("display_title") or "").startswith(PREFIX)
                and not any(s.get("name") in {"Scoped exchange", "Automatic retry"}
                            and s.get("conclusion") != "skipped" for s in job.get("steps", [])))


def dispatch(run_id, token):
    body = json.dumps({"ref": "main", "inputs": {"recovery_of": str(run_id)}}).encode()
    url = f"https://api.github.com/repos/{alerts.REPO}/actions/workflows/sync.yml/dispatches"
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Accept": "application/vnd.github+json", "User-Agent": "b24-sync-recovery"})
    with urllib.request.build_opener(alerts.NoRedirect).open(req, timeout=20) as response:
        if response.status not in (200, 201, 204):
            raise RuntimeError("Dispatch not confirmed")


def still_current(run_id, token, current_id=None):
    """Recheck under nlm-session too. A newer sync or an older rerun wins."""
    data = alerts.github_get("actions/workflows/sync.yml/runs?branch=main&per_page=100", token)
    runs = data["workflow_runs"]
    source = next((r for r in runs if r["id"] == run_id), None)
    if not source or source["run_attempt"] != 1 or source["conclusion"] != "failure":
        return False
    own = current_id is None
    for other in runs:
        if other["id"] == run_id:
            continue
        if other["id"] == current_id:
            own = other.get("display_title") == PREFIX + str(run_id)
            continue
        if (other.get("display_title") == PREFIX + str(run_id)
                or other.get("status") != "completed"):
            return False
        if (other["id"] > run_id or other["run_started_at"] >= source["updated_at"]):
            if alerts.actual_sync(alerts.fetch_attempt_jobs(other["id"], other["run_attempt"], token)):
                return False
    return own


def repair(run_id, token, *, dry_run=False, current_id=None):
    run = alerts.github_get(f"actions/runs/{run_id}", token)
    jobs = alerts.fetch_attempt_jobs(run_id, run["run_attempt"], token)
    job = alerts.actual_sync(jobs)
    if not job:
        return "not-sync", False
    reason = alerts.diagnose(job)
    if dry_run and reason == "unknown" and eligible(run, job):
        # Older revisions had no structured incident markers. Inspect only
        # a known signature for retrospective diagnosis, never for dispatch.
        logs = subprocess.run(
            ["gh", "run", "view", str(run_id), "-R", alerts.REPO, "--log-failed"],
            capture_output=True, timeout=45, check=True).stdout
        if b"RuntimeError: Service sync needs distinct existing notebook IDs" in logs:
            reason = "bindings"
    minted = any(s.get("name") == "Mint NotebookLM service session" and s.get("conclusion") == "success"
                 for s in job.get("steps", []))
    if dry_run or not minted or reason not in TRANSIENT or not eligible(run, job):
        return reason, False
    if current_id:
        return reason, still_current(run_id, token, current_id)
    # Serialize worker invocations in Actions. Recheck after backoff immediately
    # before dispatch. A manual rerun or any newer sync takes precedence.
    time.sleep(60)
    if not still_current(run_id, token):
        return reason, False
    dispatch(run_id, token)
    return reason, True


if __name__ == "__main__":
    env = os.environ
    env["GH_TOKEN"] = env["GITHUB_TOKEN"]
    if (env["GITHUB_REPOSITORY"] != alerts.REPO or env["GITHUB_REF"] != "refs/heads/main"
            or env["GITHUB_RUN_ATTEMPT"] != "1"):
        sys.exit("Untrusted or repeated worker invocation")
    source = alerts.positive_int(env["SOURCE_RUN"])
    if env.get("CHECK_RECOVERY") == "1":
        if (env.get("AUTH_MODE") != "master" or env.get("DISABLED") == "true"
                or not repair(source, env["GITHUB_TOKEN"],
                              current_id=alerts.positive_int(env["GITHUB_RUN_ID"]))[1]):
            sys.exit("Recovery already superseded or disabled")
        sys.exit(0)
    reason, sent = repair(source, env["GITHUB_TOKEN"],
                          dry_run=env["GITHUB_EVENT_NAME"] != "workflow_run")
    result = f"Source #{source}, diagnosis={reason}, dispatched={sent}"
    print(result)
    Path(env["GITHUB_STEP_SUMMARY"]).write_text(result + "\n", encoding="utf-8")
