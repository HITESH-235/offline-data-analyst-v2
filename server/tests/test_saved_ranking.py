import asyncio
import json
import sqlite3
import threading
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analysis.operations import stamp
from app.api.v1.chat import process_chat_message, supervised_events
from app.api.v1.projects import list_project_messages, list_saved_analyses
from app.models.chat import ChatRequest, DBChatHistory
from app.models.project import DBProject
from app.services.request_control import RequestControl
from app.services.saved_ranking import expand
from app.storage.sqlite.session import Base
from test_catalog_neutrality import Offline


FLAT_SOURCE = 'plots.csv'
JOIN_SOURCE = 'library.sqlite::loans'
FLAT_ROWS = [(f'Plot {i}', 30 - i // 2) for i in range(1, 8)]
LOAN_ROWS = [(i, f'Wing {i:02}', 50 - i // 2) for i in range(1, 13)]
FLAT_ORACLE = 'SELECT plot, SUM(depth) FROM samples GROUP BY plot ORDER BY SUM(depth) DESC, plot ASC'
JOIN_ORACLE = ('SELECT wing,SUM(minutes) FROM loans JOIN libraries ON loans.home=libraries.ident '
               'GROUP BY wing ORDER BY SUM(minutes) DESC,wing ASC')


def make_rankings(root):
    pd.DataFrame(FLAT_ROWS, columns=['plot', 'depth']).to_csv(root / FLAT_SOURCE, index=False)
    with sqlite3.connect(root/'library.sqlite') as db:
        db.executescript("""
          CREATE TABLE libraries(ident INTEGER PRIMARY KEY, wing TEXT);
          CREATE TABLE loans(home INTEGER REFERENCES libraries(ident), minutes INTEGER);
          CREATE TABLE reservations(home INTEGER REFERENCES libraries(ident), amount INTEGER);
        """)
        db.executemany('INSERT INTO libraries VALUES (?,?)', [(i,w) for i,w,_ in LOAN_ROWS])
        db.executemany('INSERT INTO loans VALUES (?,?)', [(i,n) for i,_,n in LOAN_ROWS])
        db.executemany('INSERT INTO reservations VALUES (?,?)', [(1,9),(1,9),(2,6)])
    return {
        FLAT_SOURCE: ranking([FLAT_SOURCE], 'plot', 'depth', 'Depth', 'mm'),
        JOIN_SOURCE: ranking([JOIN_SOURCE, 'library.sqlite::libraries'], 'wing', 'minutes', 'Duration', 'min',
                             [{'from_table':JOIN_SOURCE,'from_column':'home','to_table':'library.sqlite::libraries','to_column':'ident'}]),
    }


def ranking(tables, group, column, label, unit, joins=()):
    return {'intent':'SIMPLE','analysis_plan':{'source':{'tables':tables, 'join_keys':list(joins)},
        'outputs':[{'id':'rank','kind':'aggregation','parameters':{'group_by':[group],'sort_by':'measure',
            'ascending':False,'limit':5,'measures':[{'id':'measure','column':column,'operation':'sum','label':label,'unit':unit}]}}],
        'chart_scope':{'preference':'required','top_n':5},'presentation':{'table_requested':True}},
    }


class SavedRankingTest(Offline):
    def setUp(self):
        super().setUp()
        self.drafts=make_rankings(self.root)
        self.profiles[FLAT_SOURCE]=self.catalog['tables'][FLAT_SOURCE]={'columns':['plot','depth']}
        for table, columns in [('loans',['home','minutes']),('libraries',['ident','wing']),('reservations',['home','amount'])]:
            name='library.sqlite::'+table
            self.profiles[name]=self.catalog['tables'][name]={'columns':columns}
        self.catalog['relationships']=self.drafts[JOIN_SOURCE]['analysis_plan']['source']['join_keys']
        self.engine=create_engine('sqlite:///'+str(self.root/'history.sqlite'))
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add_all([DBProject(id='p',name='Ranking'),DBProject(id='q',name='Other')])
            db.commit()

    def send(self, source):
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(self.drafts[source])) as model:
            result,failed=process_chat_message(ChatRequest(project_id='p',dataset_id=source,message='Rank the first five groups.',
                authorized_analysis=self.drafts[source]['analysis_plan']),db,lambda _:None)
        self.assertFalse(failed,result['content'])
        model.assert_called_once()
        return result

    def expand(self, ident, *, output='rank', project='p', seconds=5):
        async def run(control):
            return [event async for event in supervised_events((project,ident,output,10),control,process=expand)]
        with patch('app.api.v1.chat.SessionLocal',side_effect=lambda:Session(self.engine)), patch('app.api.v1.chat.QueryPlanner.plan_query') as model:
            control=RequestControl(seconds)
            events=asyncio.run(run(control))
            model.assert_not_called()
        self.assertEqual(control.data['model_call_count'],0)
        return events[-1]

    def test_two_schemas_rank_ties_independently_and_reopen_original_and_expanded(self):
        for source in [FLAT_SOURCE,JOIN_SOURCE]:
            with self.subTest(source=source):
                if source==FLAT_SOURCE:
                    with sqlite3.connect(':memory:') as db:
                        pd.read_csv(self.root/FLAT_SOURCE).to_sql('samples',db,index=False)
                        expected=db.execute(FLAT_ORACLE).fetchall()
                else:
                    with sqlite3.connect(self.root/'library.sqlite') as db:
                        expected=db.execute(JOIN_ORACLE).fetchall()
                original=self.send(source)
                before=original['analysis_package']
                self.assertEqual([tuple(row.values()) for row in original['results']['data']],expected[:5])
                self.assertTrue(original['results']['ranking_source_version'])
                event=self.expand(original['id'])
                self.assertEqual(event['stage'],'completed',event)
                expanded=event['result']
                self.assertEqual([tuple(row.values()) for row in expanded['result']['data']],expected[:10])
                pack=expanded['analysisPackage']
                self.assertEqual(pack['ranking_expansion']['available_groups'],len(expected))
                self.assertEqual(pack['tables'][0]['parameters'],{**before['tables'][0]['parameters'],'limit':10})
                self.assertEqual(pack['tables'][0]['source'],before['tables'][0]['source'])
                self.assertEqual(pack['chart_scope'],before['chart_scope'])
                if len(expected)<10:
                    self.assertIn('Only 7 exist',expanded['content'])
                with Session(self.engine) as db:
                    saved={item['id']: item for item in list_saved_analyses('p',db)}
                    self.assertEqual(saved[original['id']]['analysisPackage'],before)
                    self.assertEqual(saved[expanded['id']]['analysisPackage'],pack)
                    self.assertNotIn(expanded['id'],[m['id'] for m in list_project_messages('p',db=db)['messages']])

    def test_rejects_cross_project_unknown_output_metadata_and_join_table_changes(self):
        original=self.send(JOIN_SOURCE)['id']
        self.assertEqual(self.expand(original,project='q')['status_code'],404)
        self.assertEqual(self.expand(original,output='unknown')['status_code'],404)
        table=self.catalog['tables']['library.sqlite::libraries']
        table['documented_semantics']={'units':{'wing':'label'}}
        self.assertEqual(self.expand(original)['status_code'],409)
        table.pop('documented_semantics')
        with sqlite3.connect(self.root/'library.sqlite') as db:
            db.execute("UPDATE libraries SET wing='Changed' WHERE ident=12")
        self.assertEqual(self.expand(original)['status_code'],409)
        with Session(self.engine) as db:
            self.assertEqual(len(list_saved_analyses('p',db)),1)

    def test_deadline_prevents_late_expansion_from_saving(self):
        original=self.send(FLAT_SOURCE)['id']
        release, finished=threading.Event(), threading.Event()
        from app.services.saved_ranking import run

        def slow(*args,**kwargs):
            try:
                release.wait(2)
                return run(*args,**kwargs)
            finally:
                finished.set()

        with patch('app.services.saved_ranking.run',side_effect=slow):
            event=self.expand(original,seconds=0.12)
            self.assertEqual(event['stage'],'timed_out')
            release.set()
            self.assertTrue(finished.wait(2))
        with Session(self.engine) as db:
            self.assertEqual([r['id'] for r in list_saved_analyses('p',db)], [original])

    def test_old_and_wal_reports_cannot_be_expanded(self):
        first=self.send(FLAT_SOURCE)['id']
        with Session(self.engine) as db:
            msg=db.get(DBChatHistory,first)
            meta=json.loads(msg.metadata_json)
            table=meta['analysis_package']['tables'][0]
            result=table['result']
            result.pop('ranking_source_version')
            stamp('aggregation',table['parameters'],result)
            msg.metadata_json=json.dumps(meta)
            db.commit()
        event=self.expand(first)
        self.assertEqual(event['status_code'],409)
        self.assertIn('no verifiable source version',event['error'])
        with sqlite3.connect(self.root/'library.sqlite') as db:
            db.execute('PRAGMA journal_mode=WAL')
        result=self.send(JOIN_SOURCE)
        self.assertNotIn('ranking_source_version',result['results'])
        self.assertEqual(self.expand(result['id'])['status_code'],409)
