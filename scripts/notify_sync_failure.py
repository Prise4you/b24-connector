"""Send a Bitrix24 chat alert for a failed production sync attempt.

The GitHub workflow classifies the upstream run before exposing the Bitrix
webhook to the send step. Neither logs nor the message contain source data.
"""

import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit


REPO = "Prise4you/b24-connector"
WORKFLOW = "B24 → NotebookLM Sync"
WORKFLOW_PATH = ".github/workflows/sync.yml"
CHAT_ID = "chat37500"
FAILED = {"failure", "timed_out", "cancelled"}
PHASES = {"обмен", "подготовка", "после обмена", "тест", "восстановлен"}


def diagnose(job):
    steps = job.get("steps", [])
    passed = {s["name"] for s in steps if s.get("conclusion") == "success"}
    failed = {s["name"] for s in steps if s.get("conclusion") == "failure"}
    if "Binding conflict" in passed:
        return "bindings"
    if "Status delivery failed" in passed:
        return "delivery"
    if "Incomplete project exchange" in passed:
        return "partial"
    if "Mint NotebookLM service session" in failed:
        return "identity"
    if "Session unavailable" in passed:
        return "session"
    if "Temporary network failure" in passed:
        return "network"
    if "Install dependencies" in failed:
        return "bootstrap"
    if "Run connector" in passed:
        return "queue"
    return "unknown"


def classify_sync(jobs: list[dict]) -> str | None:
    sync = next((job for job in jobs if job.get("name") == "sync"), None)
    if not sync or sync.get("conclusion") not in FAILED or not actual_sync([sync]):
        return None
    steps = sync.get("steps") or []
    # Pending runs displaced by GitHub concurrency can have a cancelled job
    # with no runner or steps. Nothing actually failed in the connector.
    if not steps or not any(s.get("conclusion") not in (None, "skipped") for s in steps):
        return None
    connector = next((s for s in steps if s.get("name") == "Run connector"), None)
    if connector and connector.get("conclusion") in FAILED:
        return "обмен"
    if connector and connector.get("conclusion") == "success":
        return "после обмена"
    return "подготовка"


def trusted_source(env: dict[str, str]) -> bool:
    if env.get("ALERT_EVENT") == "workflow_dispatch":
        return env.get("GITHUB_REPOSITORY") == REPO and env.get("GITHUB_REF") == "refs/heads/main"
    return (
        env.get("ALERT_EVENT") == "workflow_run"
        and env.get("ALERT_SOURCE_REPO") == REPO
        and env.get("ALERT_HEAD_REPO") == REPO
        and env.get("ALERT_HEAD_BRANCH") == "main"
        and env.get("ALERT_WORKFLOW_NAME") == WORKFLOW
        and env.get("ALERT_WORKFLOW_PATH") == WORKFLOW_PATH
    )


def positive_int(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError("invalid run identifier")
    return int(value)


def fetch_attempt_jobs(run_id: int, attempt: int, token: str) -> list[dict]:
    url = (f"https://api.github.com/repos/{REPO}/actions/runs/{run_id}"
           f"/attempts/{attempt}/jobs?per_page=100")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "b24-notebooklm-alert",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("GitHub jobs response is invalid")
    return jobs


def github_get(path: str, token: str) -> dict:
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/{path}", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "User-Agent": "b24-notebooklm-alert"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def actual_sync(jobs: list[dict]) -> dict | None:
    job = next((j for j in jobs if j.get("name") == "sync"), None)
    if job and any((s.get("name") == "Scoped exchange" and s.get("conclusion") == "success")
                   or (s.get("name") == "Automatic retry" and s.get("conclusion") == "failure")
                   or (s.get("name") == "Check digest queue" and s.get("conclusion") == "skipped"
                       and job.get("conclusion") == "success")
                   for s in job.get("steps", [])):
        return None
    if job and any(s.get("conclusion") not in (None, "skipped")
                   for s in job.get("steps", [])):
        return job
    return None


def recovered(run_id: int, attempt: int, token: str, *, historical: bool = False) -> bool:
    current = actual_sync(fetch_attempt_jobs(run_id, attempt, token))
    if (not current or current.get("conclusion") != "success"
            or not any(s.get("name") == "Run connector" and s.get("conclusion") == "success"
                       for s in current.get("steps", []))):
        return False
    start, end = current.get("started_at"), current.get("completed_at")
    if not start or not end:
        return False
    data = github_get("actions/workflows/sync.yml/runs?branch=main&per_page=100", token)
    runs = data["workflow_runs"]
    if not any(r["id"] == run_id for r in runs):
        return False
    previous = None
    attempts = [(r["id"], n) for r in runs if r.get("head_repository", {}).get("full_name") == REPO
                and r.get("path") == WORKFLOW_PATH
                for n in range(1, min(r["run_attempt"], 10) + 1)
                if (r["id"], n) != (run_id, attempt)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched = dict(zip(attempts, pool.map(
            lambda key: fetch_attempt_jobs(key[0], key[1], token), attempts)))
    for run in sorted(runs, key=lambda r: r["run_started_at"], reverse=True):
        if (run.get("head_repository", {}).get("full_name") != REPO
                or run.get("path") != WORKFLOW_PATH):
            continue
        if run["run_attempt"] > 10:
            return False
        for number in range(run["run_attempt"], 0, -1):
            if run["id"] == run_id and number == attempt:
                continue
            job = actual_sync(fetched[(run["id"], number)])
            if not job:
                continue
            other_start, other_end = job.get("started_at"), job.get("completed_at")
            if not other_start:
                return False
            if other_start >= end:
                if historical:
                    continue
                return False  # delayed alert must not supersede a newer sync
            if not other_end or other_end > start:
                return False  # overlapping or incomplete: cannot claim recovery
            if previous is None or other_start > previous["started_at"]:
                previous = job
    return previous is not None and classify_sync([previous]) is not None


def write_output(send: bool, phase: str = "") -> None:
    path = Path(os.environ["GITHUB_OUTPUT"])
    with path.open("a", encoding="utf-8") as out:
        out.write(f"send={'true' if send else 'false'}\n")
        if send:
            out.write(f"phase={phase}\n")


def classify() -> None:
    env = os.environ
    if not trusted_source(env):
        write_output(False)
        return
    if env["ALERT_EVENT"] == "workflow_dispatch":
        digest_failure = env.get("ALERT_DIGEST_FAILURE_RUN_ID", "")
        if digest_failure:
            run_id = positive_int(digest_failure)
            run = github_get(f"actions/runs/{run_id}", env["GITHUB_TOKEN"])
            if (run.get("head_repository", {}).get("full_name") != REPO
                    or run.get("head_branch") != "main" or run.get("path") != WORKFLOW_PATH
                    or run.get("status") != "completed"):
                raise ValueError("run must be a completed production sync")
            import subprocess
            logs = subprocess.run(["gh", "run", "view", str(run_id), "-R", REPO, "--log"],
                                  capture_output=True, timeout=60, check=True,
                                  env={**env, "GH_TOKEN": env["GITHUB_TOKEN"]}).stdout
            if b"affine_digest_push.mjs" not in logs or b"SyntaxError: Unexpected token" not in logs:
                raise ValueError("verified digest failure signature not found")
            write_output(True, "после обмена")
            with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
                out.write(f"run_id={run_id}\nattempt={run['run_attempt']}\ndiagnosis=queue-correction\n")
            return
        replay = env.get("ALERT_REPLAY_RUN_ID", "")
        if replay:
            run_id = positive_int(replay)
            run = github_get(f"actions/runs/{run_id}", env["GITHUB_TOKEN"])
            if (run.get("head_repository", {}).get("full_name") != REPO
                    or run.get("head_branch") != "main" or run.get("path") != WORKFLOW_PATH
                    or run.get("status") != "completed" or run.get("conclusion") != "success"):
                raise ValueError("replay must be a completed successful production sync")
            write_output(recovered(run_id, run["run_attempt"], env["GITHUB_TOKEN"], historical=True), "восстановлен")
            with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
                out.write(f"run_id={run_id}\nattempt={run['run_attempt']}\n")
        else:
            write_output(True, "тест")
        return
    if env.get("ALERT_RUN_CONCLUSION") not in FAILED | {"success"}:
        write_output(False)
        return
    run_id = positive_int(env.get("ALERT_RUN_ID", ""))
    attempt = positive_int(env.get("ALERT_RUN_ATTEMPT", ""))
    if env["ALERT_RUN_CONCLUSION"] == "success":
        phase = "восстановлен" if recovered(run_id, attempt, env["GITHUB_TOKEN"]) else None
    else:
        jobs = fetch_attempt_jobs(run_id, attempt, env["GITHUB_TOKEN"])
        phase = classify_sync(jobs)
        job = actual_sync(jobs)
        if phase and job:
            reason = diagnose(job)
            if any(s.get("name") == "Automatic retry" and s.get("conclusion") == "success"
                   for s in job["steps"]):
                reason += "-retry"
            if reason != "unknown":
                with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
                    out.write(f"diagnosis={reason}\n")
    write_output(phase is not None, phase or "")


def message_text(phase: str, run_id: int, attempt: int, test: bool) -> str:
    if phase not in PHASES:
        raise ValueError("invalid alert phase")
    now = datetime.now(timezone(timedelta(hours=10))).strftime("%d.%m.%Y %H:%M")
    if test and phase == "восстановлен":
        heading = "🧪 Тест восстановления по историческому прогону Б24 → NotebookLM"
    elif test:
        heading = "🧪 Тест уведомлений Б24 → NotebookLM"
    elif phase == "восстановлен":
        heading = "✅ Обмен Б24 → NotebookLM восстановлен после ошибки"
    elif phase == "обмен":
        heading = "❌ Ошибка обмена Б24 → NotebookLM"
    elif phase == "подготовка":
        heading = "❌ Обмен Б24 → NotebookLM не стартовал"
    else:
        heading = "❌ Ошибка после обмена Б24 → NotebookLM (очередь дайджестов)"
    link = f"https://github.com/{REPO}/actions/runs/{run_id}/attempts/{attempt}"
    return (f"{heading}\nВремя: {now} (Владивосток)\n"
            f"Прогон: [URL={link}]#{run_id}[/URL], попытка {attempt}. "
            "Подробности — по ссылке в GitHub.")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_message(webhook: str, text: str) -> int:
    parts = urlsplit(webhook)
    if (parts.scheme != "https" or parts.hostname != "anit.bitrix24.ru"
            or parts.port is not None or parts.username or parts.password
            or parts.query or parts.fragment
            or not re.fullmatch(r"/rest/[0-9]+/[A-Za-z0-9_-]+/?", parts.path)):
        raise ValueError("invalid Bitrix24 alert webhook")
    url = webhook.rstrip("/") + "/im.message.add.json"
    body = json.dumps({"DIALOG_ID": CHAT_ID, "MESSAGE": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(NoRedirect)
    with opener.open(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    result = data.get("result")
    if not (isinstance(result, int) and not isinstance(result, bool) and result > 0):
        raise ValueError("Bitrix24 did not confirm a message ID")
    return result


def send() -> None:
    env = os.environ
    if not trusted_source(env):
        return
    run_id = positive_int(env["ALERT_RUN_ID"])
    attempt = positive_int(env["ALERT_RUN_ATTEMPT"])
    phase = env["ALERT_PHASE"]
    test = env["ALERT_EVENT"] == "workflow_dispatch" and not env.get("ALERT_DIAGNOSIS")
    text = message_text(phase, run_id, attempt, test)
    reason = env.get("ALERT_DIAGNOSIS", "")
    if reason and phase != "восстановлен":
        detail = {
            "bindings": "Проверьте привязки и доступ к блокнотам в журнале проектов. Проблемные группы пропущены.",
            "network": "Временная ошибка сети или сервиса.",
            "session": "Не удалось подтвердить сессию NotebookLM.",
            "identity": "Проверьте вход служебного аккаунта и его настройки в GitHub.",
            "bootstrap": "Не удалось установить зависимости.",
            "delivery": "Панель не подтвердила запись результата.",
            "partial": "Обновление части источников не подтверждено. Проверьте ошибки проектов в панели.",
            "queue": "Проверьте очередь дайджестов и доступность AFFiNE.",
            "queue-correction": "Уточнение к сообщению о восстановлении: источники NotebookLM обновлены, но доставка двух дайджестов в AFFiNE завершилась ошибкой. Заявки остаются в очереди.",
        }.get(reason.removesuffix("-retry"))
        if detail:
            text += "\n" + detail
        if reason.endswith("-retry"):
            text += "\nАвтоматический повтор не помог. Нужна проверка."
    message_id = send_message(env["B24_NLM_ALERT_WEBHOOK"], text)
    print(f"Bitrix24 alert delivered: message_id={message_id}")


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or sys.argv[1] not in {"classify", "send"}:
            raise ValueError("expected classify or send")
        {"classify": classify, "send": send}[sys.argv[1]]()
    except Exception as exc:
        # Exception text can contain an HTTP URL (and thus a webhook token).
        print(f"Alert step failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
