"""Release boundary checks using real API routes and controlled planner output."""
from contextlib import closing
import json
import os
import sqlite3
from unittest.mock import patch

from sqlalchemy.orm import Session

from app.core.constants import CUSTOM_PYTHON_UNAVAILABLE
from app.llm.agent import Agent, _execute_tool
from app.models.chat import DBChatHistory
from app.sandbox.runner import SandboxRunner
from app.services.chart_artifacts import persist_captures
from app.services.planned_analysis import UnsupportedOperation
from test_dataset_context import DatasetContextRoutes


class CustomPythonReleaseTest(DatasetContextRoutes):
    def test_json_and_stream_refuse_custom_python_before_dispatch(self):
        draft = {
            'intent': 'COMPLEX',
            'request_requirements': {'outputs': [{
                'id': 'total', 'kind': 'aggregation', 'source_tables': [self.table],
                'parameters': {'measures': [{
                    'id': 'total', 'operation': 'sum', 'column': 'joules', 'label': 'Total',
                }]},
            }], 'chart_scope': {'preference': 'required'}},
        }
        self.model.side_effect = None
        self.model.return_value = json.dumps(draft)
        with patch('app.api.v1.chat.Agent.run') as agent, \
             patch('app.sandbox.runner.SandboxRunner.run_code') as runner, \
             patch('app.sandbox.runner.subprocess.Popen') as popen:
            for path in ('/chat/message', '/chat/message/stream'):
                for scope in ({'dataset_id': self.table}, {'database_id': self.heat['id']}):
                    with self.subTest(path=path, scope=scope):
                        calls = self.model.call_count
                        status, response = self.request('POST', path, {
                            'project_id': 'first', 'message': 'Run a custom Python analysis and chart it.',
                            **scope,
                        })
                        self.assertEqual(status, 200, response)
                        if path.endswith('/stream'):
                            self.assertEqual(response[-1]['stage'], 'unsupported', response)
                            response = response[-1]['result']
                        self.assertEqual(response['analysis_status'], 'unsupported', response)
                        self.assertEqual(response['content'], CUSTOM_PYTHON_UNAVAILABLE)
                        self.assertEqual(self.model.call_count - calls, 1)
                        for field in ('results', 'analysis_package', 'artifacts', 'code'):
                            self.assertNotIn(field, response)
            agent.assert_not_called()
            runner.assert_not_called()
            popen.assert_not_called()
        self.assertEqual(self.request('GET', '/projects/first/analyses'), (200, []))
        self.assertEqual(list((self.root / 'workspace').rglob('*.artifact.json')), [])
        with Session(self.engine) as db:
            refusals = db.query(DBChatHistory).filter_by(project_id='first', role='assistant').all()
            self.assertEqual(len(refusals), 4)
            for refusal in refusals:
                metadata = json.loads(refusal.metadata_json)
                self.assertEqual(metadata['analysis_status'], 'unsupported')
                for field in ('results', 'analysis_package', 'artifacts', 'code'):
                    self.assertNotIn(field, metadata)

    def test_internal_dispatch_and_runner_refuse_without_starting_a_job(self):
        with patch.dict(os.environ, {'CUSTOM_PYTHON_ENABLED': 'true'}), \
             patch('app.llm.table_selector.TableSelector.select_tables') as select_tables, \
             patch('app.sandbox.runner.validate_code_safety') as validate, \
             patch('app.sandbox.runner.tempfile.mkdtemp') as stage, \
             patch('app.sandbox.runner.subprocess.Popen') as popen:
            with self.assertRaises(UnsupportedOperation) as error:
                Agent.run('Run custom Python', 'COMPLEX', {}, self.table)
            self.assertEqual(str(error.exception), CUSTOM_PYTHON_UNAVAILABLE)
            self.assertEqual(
                _execute_tool('run_code', {'code': 'print(1)'}, self.table, None, {}),
                (CUSTOM_PYTHON_UNAVAILABLE, None),
            )
            result = SandboxRunner.run_code(self.table, 'print(1)', 'first')
            self.assertFalse(result['success'])
            self.assertTrue(result['unsupported'])
            self.assertEqual(result['error'], CUSTOM_PYTHON_UNAVAILABLE)
            for operation in (select_tables, validate, stage, popen, self.model):
                operation.assert_not_called()

    def test_direct_typed_endpoint_rejects_python_plan_fields(self):
        with patch('app.sandbox.runner.subprocess.Popen') as popen:
            status, response = self.request('POST', '/analysis/execute-plan', {
                'project_id': 'first', 'dataset_id': self.table,
                'plan': {'run_code': {'code': 'print(1)'}},
            })
            self.assertEqual(status, 400, response)
            self.assertIn('use a complete typed operation', response['detail'])
            popen.assert_not_called()
        self.assertEqual(self.request('GET', '/projects/first/analyses'), (200, []))
        self.assertEqual(list((self.root / 'workspace').rglob('*.artifact.json')), [])

    def test_deterministic_chart_and_historical_python_report_reopen(self):
        captures = self.root / 'historical-capture'
        captures.mkdir()
        figure = {'data': [{'type': 'bar', 'x': ['historic'], 'y': [12]}]}
        (captures / 'figure.json').write_text(json.dumps(figure))
        (captures / 'captures.json').write_text(json.dumps([{
            'kind': 'plotly', 'status': 'ready', 'figure': 'figure.json',
        }]))
        legacy_artifacts = persist_captures(captures, 'first')
        legacy_table = {'columns': ['value'], 'data': [{'value': 12}]}
        with Session(self.engine) as db:
            db.add(DBChatHistory(id='historical', project_id='first', role='assistant',
                                 content='Historical Python report', metadata_json=json.dumps({
                                     'results': legacy_table, 'artifacts': legacy_artifacts,
                                     'calculation': {'steps': [{'tool': 'run_code', 'status': 'succeeded'}]},
                                 })))
            db.commit()

        plan = self.plan()
        plan['outputs'][0]['parameters']['group_by'] = ['bay']
        plan['chart_scope'] = {'preference': 'required'}
        with patch('app.sandbox.runner.subprocess.Popen') as popen:
            status, response = self.chat({'intent': 'SIMPLE', 'analysis_plan': plan})
            self.assertEqual(status, 200, response)
            self.assertEqual(response['analysis_status'], 'complete', response)
            with closing(sqlite3.connect(self.heat_db)) as source:
                expected = source.execute('SELECT bay, SUM(joules) FROM readings GROUP BY bay ORDER BY bay').fetchall()
            self.assertEqual(sorted((row['bay'], row['Total']) for row in response['results']['data']), expected)
            status, reports = self.request('GET', '/projects/first/analyses')
            self.assertEqual(status, 200)
            by_id = {report['id']: report for report in reports}
            reopened = by_id[response['id']]
            self.assertEqual(reopened['result'], response['results'])
            self.assertEqual(reopened['analysisPackage']['charts'], response['analysis_package']['charts'])
            chart, = reopened['analysisPackage']['charts']
            table, = reopened['analysisPackage']['tables']
            self.assertEqual((chart['kind'], chart['table_id']), ('result', table['id']))
            self.assertEqual(sorted((row['bay'], row['Total']) for row in table['result']['data']), expected)
            self.assertEqual(by_id['historical']['result'], legacy_table)
            self.assertEqual(by_id['historical']['artifacts'], legacy_artifacts)
            self.assertEqual(self.request('GET', legacy_artifacts[0]['figure_url']), (200, figure))
            popen.assert_not_called()
