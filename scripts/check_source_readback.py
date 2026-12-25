"""Read-only pilot. Emit fixed status codes only. No artifacts or persisted payloads."""
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit
from uuid import UUID

import httpx

GROUP = '624'


def require(condition):
    if not condition:
        raise ValueError()


def target(cfg, pilot):
    require(str(UUID(pilot)) == pilot)
    projects = cfg['projects']
    rows = [p for p in projects if str(p['group_id']) == GROUP]
    require(len(rows) == 1 and rows[0]['notebook_id'] == pilot)
    inc = cfg.get('include') or {}
    crm = inc.get('crm') or {}
    require((rows[0].get('sources') or {}).get('tasks', inc.get('tasks',True)) is True)
    for other in projects + ([crm] if crm.get('enabled') else []):
        if other is not rows[0] and other.get('notebook_id'):
            require(str(UUID(other['notebook_id'].strip())) != pilot)
    url = urlsplit(cfg['webhook_url'])
    require(url.scheme == 'https' and url.netloc == 'anit.bitrix24.ru' and
            not url.query and not url.fragment and re.fullmatch('/rest/[0-9]+/[a-zA-Z0-9_-]+/?',url.path))
    return cfg['webhook_url'].rstrip('/')+'/tasks.task.list.json'


def task_ids(fetch):
    seen = set()
    total = None
    start = 0
    for _ in range(500):
        data = fetch(start)
        require('error' not in data)
        rows = data['result']['tasks']
        require(isinstance(rows,list) and str(data['total']).isdigit())
        if total is None:
            total = int(data['total'])
        require(int(data['total']) == total)
        for row in rows:
            tid = str(row['id'])
            require(re.fullmatch('[1-9][0-9]*',tid) and tid not in seen and str(row['groupId']) == GROUP)
            seen.add(tid)
        if data.get('next') is None:
            require(len(seen) == total and total > 0)
            return seen
        require(rows and str(data['next']).isdigit() and int(data['next']) > start)
        start = int(data['next'])
    raise ValueError()


def cli(*args):
    env = {k:os.environ[k] for k in ('HOME','PATH') if k in os.environ}
    result = subprocess.run(['notebooklm','source',*args,'--json'],env=env,
                            capture_output=True,timeout=75,check=True)
    return json.loads(result.stdout)


class SourceCheckError(ValueError):
    pass


def read_source(pilot, call):
    stage = ['source_list']
    try:
        return _check_source(pilot, call, stage)
    except Exception:
        raise SourceCheckError(stage[0]) from None


def _check_source(pilot, call, stage):
    data = call('list','-n',pilot)
    rows = data['sources']
    require(data['notebook_id'] == pilot and isinstance(rows,list) and
            type(data['count']) is int and data['count'] == len(rows) and not data.get('truncated'))
    stage[0] = 'source_selection'
    matches = [r for r in rows if r['title'].strip().endswith(' — Задачи и обсуждения')]
    require(len(matches)==1)
    item = matches[0]
    sid = item['id']
    require(str(UUID(sid)) == sid and item['status']=='ready')
    stage[0] = 'source_detail'
    detail = call('get',sid,'-n',pilot)
    require(detail['found'] is True and detail['source']['id']==sid and
            detail['source']['title']==item['title'] and detail['source']['status']=='ready')
    stage[0] = 'source_fulltext'
    full = call('fulltext',sid,'-n',pilot)
    text = full['content']
    require(full['source_id']==sid and isinstance(text,str) and text.strip() and
            type(full['char_count']) is int and len(text)==full['char_count'])
    stage[0] = 'source_task_headers'
    count = re.findall(r'(?m)^_?Всего задач: (\d+)_?\s*$',text)
    ids = re.findall(r'(?m)^(?:## )?Задача #([1-9][0-9]*):',text)
    require(len(count)==1 and int(count[0])==len(ids)==len(set(ids)) and ids)
    return set(ids)


def main():
    stage = 'configuration'
    try:
        pilot = os.environ['PILOT_NOTEBOOK_ID']
        with httpx.Client(timeout=20,follow_redirects=False,trust_env=False) as client:
            response = client.get('https://anitconf.ru/ntlm/api/config.php?raw=1',
                                  headers={'X-Connector-Token':os.environ['CONNECTOR_TOKEN']})
            response.raise_for_status()
            url = target(response.json(),pilot)
            def fetch(start):
                page = client.post(url,json={'filter':{'GROUP_ID':GROUP},'select':['ID','GROUP_ID'],
                                             'order':{'ID':'asc'},'start':start})
                page.raise_for_status()
                return page.json()
            stage = 'b24_inventory'
            before = task_ids(fetch)
            stage = 'source_readback'
            actual = read_source(pilot,cli)
            stage = 'b24_recheck'
            after = task_ids(fetch)
            stage = 'inventory_changed'
            require(before==after)
            stage = 'task_ids_mismatch'
            require(actual==after)
        print('pilot_task_ids_match')
        return 0
    except SourceCheckError as exc:
        print('unconfirmed', str(exc) if str(exc) in {'source_list','source_selection','source_detail','source_fulltext','source_task_headers'} else stage)
        return 1
    except Exception:
        print('unconfirmed', stage)
        return 1


if __name__ == '__main__':
    sys.exit(main())
