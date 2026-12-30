"""Reconcile enabled projects only. No config writes, no queue acknowledgement."""
import json
import os
from pathlib import Path
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone, timedelta

from connector import fetch_remote_config, _period_ru
from sync_health import active_projects, group_id, target_id

URL = "https://anitconf.ru/ntlm/api/config.php"
PAYLOAD = Path("out/digest_payload.json")


def routes(cfg, month):
    rows = active_projects(cfg["projects"])
    enabled = [p for p in rows if (p.get("digest") or {}).get("enabled") is True]
    print("Projects", len(rows), "enabled", len(enabled), "queue", len(cfg.get("digest_pending_queue") or []), flush=True)
    counts = Counter(group_id(p) for p in rows)
    targets = Counter(target_id(p) for p in rows)
    result = []
    for p in enabled:
        gid, title = group_id(p), p.get("notebook_name")
        kind = p.get("project_type", "client")
        if not (gid and counts[gid] == 1 and target_id(p) and targets[target_id(p)] == 1
                and title and title.strip() == title and kind in ("client", "internal")
                and (p["digest"].get("question") or "").strip()):
            continue
        result.append(dict(gid=gid, title=title, kind=kind, period=_period_ru(month)))
    names = Counter((r["kind"], r["title"].casefold()) for r in result)
    safe = [r for r in result if names[r["kind"], r["title"].casefold()] == 1]
    return safe, len(enabled) - len(safe)


def missing(rows):
    proc = subprocess.run(["node", "scripts/affine_digest_push.mjs", "--inventory"],
                          input=json.dumps(rows), text=True, capture_output=True, check=True)
    ids = json.loads(proc.stdout.split("MISSING_IDS=")[-1])
    return [r for r in rows if r["gid"] in ids]


def deliver():
    result = subprocess.run(["node", "scripts/affine_digest_push.mjs", "--missing-only"],
                            stdout=subprocess.DEVNULL)
    if result.returncode:
        print("Delivery unconfirmed; checking remaining projects", flush=True)
    return result.returncode == 0


def main():
    token = os.environ["CONNECTOR_TOKEN"]
    month = (datetime.now(timezone.utc).replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    rows, blocked = routes(fetch_remote_config(URL, token), month)
    todo = missing(rows)
    print("Period", month, "complete", len(rows)-len(todo), "missing", len(todo), "blocked", blocked, flush=True)
    if "--apply" not in sys.argv:
        return
    env = {k:v for k,v in os.environ.items() if not k.startswith("AFFINE_")}
    for i, r in enumerate(todo, 1):
        print("Processing", i, "of", len(todo), flush=True)
        cmd = [sys.executable, "connector.py", "--config-url", URL, "--connector-token", token,
               "--digest", "--group", str(r["gid"])]
        if subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            print("Generation incomplete", flush=True)
            continue
        data = json.loads(PAYLOAD.read_text(encoding="utf8"))
        for key in ("digests", "overviews"):
            item, = data[key]
            if (item["group_id"],item["notebook_name"],item["project_type"]) != (r["gid"],r["title"],r["kind"]) or not item["markdown"].strip():
                raise ValueError("Route changed")
        if data["digests"][0]["month"] != month:
            raise ValueError("Period changed")
        deliver()
    left = missing(rows)
    print("Remaining", len(left), "blocked", blocked)
    if left or blocked:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
