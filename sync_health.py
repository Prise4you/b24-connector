"""Production safeguards for per-project NotebookLM synchronization."""
from collections import Counter
import os
import re
from uuid import UUID


def group_id(project):
    raw = str(project.get("group_id", ""))
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,15}", raw) else 0


def target_id(row):
    raw = row.get("notebook_id")
    try:
        return str(UUID(raw.strip())) if isinstance(raw, str) else ""
    except ValueError:
        return ""


def active_projects(projects):
    """Ignore blank shadows only when the sole binding is canonical."""
    populated = Counter(group_id(p) for p in projects
                        if p.get("notebook_id") not in (None, ""))
    usable = {group_id(p) for p in projects if group_id(p)
              and target_id(p) and target_id(p) == p.get("notebook_id")
              and populated[group_id(p)] == 1}
    return [p for p in projects if group_id(p) not in usable
            or p.get("notebook_id") not in (None, "")]


def validate_targets(projects, crm, visible, probe):
    """Quarantine both sides of any collision, even for a scoped run."""
    targets = list(projects)
    if crm.get("enabled"):
        targets.append(crm)
    counts = Counter(map(target_id, targets))
    groups = Counter(map(group_id, projects))
    blocked = {}
    for i, row in enumerate(targets):
        gid, nb = group_id(row), target_id(row)
        if i < len(projects) and (not gid or groups[gid] != 1):
            reason = "Проверьте номер группы и повторные подключения"
        elif not nb or nb != row.get("notebook_id"):
            reason = "Не задан корректный ID блокнота"
        elif counts[nb] > 1:
            reason = "Один блокнот назначен нескольким проектам"
        elif nb not in visible and not probe(nb):
            reason = "Не подтверждён доступ служебного аккаунта к блокноту"
        else:
            continue
        blocked[i] = reason
    return blocked


def report(reason):
    # Only fixed codes cross the boundary to the repair worker.
    path = os.environ.get("GITHUB_OUTPUT")
    if path and reason in {"bindings", "session", "network", "delivery", "partial"}:
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"incident={reason}\n")


def temporary_error(exc):
    return bool(re.search(
        r"timed out|timeout|connection (reset|aborted)|temporary failure|"
        r"Google returned HTTP 503 while uploading [^\r\n]+; retry later\.|"
        r"HTTP Error (?:429|50[0234])\b|remote end closed|temporarily unavailable",
        str(exc), re.I))
