"""Read only. Report aggregate checks without logging config or identifiers."""
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID
import os
import urllib.request


def audit(cfg):
    projects = cfg["projects"]
    queue = cfg["digest_pending_queue"]
    if not isinstance(projects, list) or not isinstance(queue, list):
        raise ValueError()
    def rows(group):
        return [p for p in projects if str(p["group_id"]) == str(group)]
    matches = rows(os.environ["CHECK_GROUP"])
    ids = [p.get("notebook_id") for p in matches if p.get("notebook_id")]
    target = os.environ["CHECK_DIGEST"]
    candidates = rows(target)
    return dict(group_rows=len(matches), populated=len(ids), distinct=len(set(ids)),
                queue_size=len(queue), queued=sum(str(g)==target for g in queue),
                candidate_unique=len(candidates)==1,
                candidate_enabled=len(candidates)==1 and
                (candidates[0].get("digest") or {}).get("enabled") is True)


def route(cfg, report):
    if (report['queued'] != 1 or not report['candidate_unique']
            or not report['candidate_enabled']):
        return None
    rows = cfg['projects']
    item = next(p for p in rows if str(p['group_id']) == os.environ['CHECK_DIGEST'])
    title = item.get('notebook_name')
    kind = item.get('project_type', 'client')
    if (not isinstance(title, str) or not title.strip() or title != title.strip()
            or kind not in ('client', 'internal') or not (item['digest'].get('question') or '').strip()):
        return None
    try:
        target = str(UUID(item['notebook_id']))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    crm = (cfg.get('include') or {}).get('crm') or {}
    for other in rows + ([crm] if crm.get('enabled') else []):
        if other is item:
            continue
        if str(other.get('notebook_id', '')).strip().lower() == target:
            return None
        if (other.get('notebook_name') or '').strip().casefold() == title.casefold():
            return None
    previous = datetime.now(timezone.utc).replace(day=1) - timedelta(days=1)
    months = 'Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь'.split()
    return dict(title=title, kind=kind, period=f'{months[previous.month-1]} {previous.year}')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


if __name__ == "__main__":
    try:
        req = urllib.request.Request(os.environ["CONFIG_ENDPOINT"],
            headers={"X-Connector-Token": os.environ["CONNECTOR_TOKEN"]})
        with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as response:
            config = json.load(response)
        report = audit(config)
        candidate = route(config, report)
        print(json.dumps(dict(report, route_available=candidate is not None)))
        if candidate:
            path = os.path.join(os.environ['RUNNER_TEMP'], 'digest-route.json')
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as dest:
                json.dump(candidate, dest)
        else:
            raise SystemExit('Queue candidate needs review')
    except Exception:
        raise SystemExit("Configuration check unavailable") from None
