import contextlib
import io
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import check_source_readback as probe


class SourceProbeTests(unittest.TestCase):
    def setUp(self):
        self.nb,self.sid = str(uuid4()),str(uuid4())
        self.cfg = dict(projects=[dict(group_id=624,notebook_id=self.nb)],
                        webhook_url='https://anit.bitrix24.ru/rest/1/synthetic/')
        self.item = dict(id=self.sid,title='Test — Задачи и обсуждения',status='ready')
        self.content='_Всего задач: 2_\n## Задача #8: A\n## Задача #9: B'
        self.rows=[dict(id=i,groupId='624') for i in [8,9]]

    def test_scoped_binding(self):
        self.assertTrue(probe.target(self.cfg,self.nb).endswith('tasks.task.list.json'))
        for extra in [dict(group_id=624),dict(group_id=4,notebook_id=self.nb.upper())]:
            with self.assertRaises(ValueError):
                probe.target({**self.cfg,'projects':self.cfg['projects']+[extra]},self.nb)
        with self.assertRaises(ValueError):
            probe.target({**self.cfg,'webhook_url':'https://example.invalid/rest/1/test/'},self.nb)

    def test_page_and_source_checks(self):
        def fetch(start):
            return {'result':{'tasks':[self.rows[start]]},'total':2,'next':1 if not start else None}
        self.assertEqual(probe.task_ids(fetch),{'8','9'})
        for change in [{'next':0},{'total':3},{'result':{'tasks':[self.rows[0]]}},
                       {'result':{'tasks':[dict(id=10,groupId=3)]}}]:
            with self.assertRaises(ValueError):
                probe.task_ids(lambda start: {**fetch(start),**change} if start else fetch(start))

    def test_no_write_tools_and_no_truncated_source(self):
        for text,valid in [(self.content,True),(self.content.split('## Задача #9')[0],False),
                           (self.content.replace('#9','#8'),False),('other',False)]:
            responses={'list':dict(sources=[self.item],count=1,notebook_id=self.nb),
                       'get':dict(found=True,source=self.item),
                       'fulltext':dict(source_id=self.sid,content=text,char_count=len(text))}
            def call(tool,*args):
                self.assertEqual(args[-2:],('-n',self.nb))
                return responses[tool]
            if valid:
                self.assertEqual(probe.read_source(self.nb,call),{'8','9'})
            else:
                with self.assertRaises(ValueError):
                    probe.read_source(self.nb,call)

    def test_stable_recheck_and_redacted_failure(self):
        for second,actual,reason in [(self.rows,{'8','9'},'pilot_task_ids_match'),
                                     (self.rows[:1],{'8','9'},'inventory_changed'),
                                     (self.rows,{'8'},'task_ids_mismatch'),
                                     (self.rows,RuntimeError('sensitive'), 'source_readback')]:
            out=io.StringIO()
            with (patch.dict(os.environ,PILOT_NOTEBOOK_ID=self.nb,CONNECTOR_TOKEN='synthetic'),
                  patch.object(probe.httpx,'Client') as client,
                  patch.object(probe,'read_source',side_effect=[actual]),
                  contextlib.redirect_stdout(out)):
                c=client.return_value.__enter__.return_value
                c.get.return_value.json.return_value=self.cfg
                c.post.return_value.json.side_effect=[dict(result=dict(tasks=a),total=len(a))
                                                      for a in [self.rows,second]]
                self.assertEqual(probe.main(),int(reason!='pilot_task_ids_match'))
                self.assertEqual(out.getvalue().strip(),('' if reason=='pilot_task_ids_match' else 'unconfirmed ')+reason)
