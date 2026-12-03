"""Real backend routes over two independent SQLite uploads. No inference."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.router import api_router
from app.core.config import settings
from app.models.chat import DBChatHistory
from app.models.dataset import DBDataset
from app.models.dataset_context import DatasetContext
from app.models.project import DBProject
from app.services.dataset_context import current_snapshot, pin
from app.services.metadata_service import MetadataService
from app.storage.sqlite.session import Base, get_db


class DatasetContextRoutes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shared = self.root / 'shared'
        self.shared.mkdir()
        self.enterContext(patch.object(settings, 'WORKSPACE_DIR', str(self.root / 'workspace')))
        self.enterContext(patch.object(settings, 'DATASETS_DIR', str(self.shared)))
        self.enterContext(patch('urllib.request.urlopen', side_effect=AssertionError('Network blocked')))
        self.model = self.enterContext(patch('app.llm.client.OllamaClient.call_model',
                                            side_effect=AssertionError('Unexpected inference')))
        self.engine = create_engine(f'sqlite:///{self.root / "history.sqlite"}')
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add_all([DBProject(id=name, name=name) for name in ('first', 'second')])
            db.commit()

        def session():
            with Session(self.engine) as db:
                yield db

        self.app = FastAPI()
        self.app.include_router(api_router)
        self.app.dependency_overrides[get_db] = session
        self.enterContext(patch('app.api.v1.chat.SessionLocal', side_effect=lambda: Session(self.engine)))

        self.heat_db = self.root / 'thermal.sqlite'
        with closing(sqlite3.connect(self.heat_db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE bays(code TEXT PRIMARY KEY, wing TEXT);
                CREATE TABLE readings(bay TEXT REFERENCES bays(code), joules INTEGER, backup INTEGER);
                INSERT INTO bays VALUES ('a','East'), ('b','West');
                INSERT INTO readings VALUES ('a',70,120), ('a',30,140), ('b',40,80);
            """)
        self.flight_db = self.root / 'aviary.sqlite'
        with closing(sqlite3.connect(self.flight_db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE stations(site TEXT, cell INTEGER, PRIMARY KEY(site,cell));
                CREATE TABLE trips(port TEXT, lane INTEGER, metres INTEGER,
                                   FOREIGN KEY(port,lane) REFERENCES stations(site,cell));
                INSERT INTO stations VALUES ('Coast',1), ('Ridge',2);
                INSERT INTO trips VALUES ('Coast',1,350), ('Ridge',2,120);
            """)
        self.heat = self.upload('first', self.heat_db)
        self.flight = self.upload('second', self.flight_db)
        self.table = f'{self.heat["id"]}::readings'
        self.bays = f'{self.heat["id"]}::bays'

    def request(self, method, path, data=None, *, raw=None, content_type=b'application/json'):
        async def invoke():
            messages = []
            body = raw if raw is not None else json.dumps(data).encode() if data is not None else b''
            received = False

            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {'type': 'http.request', 'body': body}
                await asyncio.Future()

            async def send(message):
                messages.append(message)

            path_only, _, query = path.partition('?')
            await self.app({'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
                            'method': method, 'path': path_only, 'query_string': query.encode(), 'scheme': 'http',
                            'headers': [(b'content-type', content_type), (b'content-length', str(len(body)).encode())]},
                           receive, send)
            payload = b''.join(message.get('body', b'') for message in messages[1:])
            return messages[0]['status'], payload.decode()

        status, body = asyncio.run(invoke())
        if path.endswith('/stream'):
            return status, [json.loads(line) for line in body.splitlines()]
        return status, json.loads(body) if body else None

    def upload(self, project, database):
        body = (b'--dataset\r\nContent-Disposition: form-data; name="file"; filename="observations.sqlite"\r\n'
                b'Content-Type: application/octet-stream\r\n\r\n' + database.read_bytes() + b'\r\n--dataset--\r\n')
        status, result = self.request('POST', f'/datasets/project/{project}', raw=body,
                                      content_type=b'multipart/form-data; boundary=dataset')
        self.assertEqual(status, 201, result)
        return result

    @staticmethod
    def claim(text, basis='documented'):
        return {'text': text, 'basis': basis}

    def heat_context(self, unit='J', definition='Measured heat'):
        a = self.claim
        return {'version': 1, 'purpose': a('Heat measurements from a workshop'),
                'tables': {'bays': {'grain': {'meaning': a('One bay per code'), 'keys': ['code']}},
                           'readings': {'columns': {'joules': {'meaning': a(definition), 'unit': a(unit)},
                                                    'backup': {'meaning': a('Backup heat', 'user_confirmed'),
                                                               'unit': a('W', 'unconfirmed_inference')}}}},
                'relationships': [{'from_table': 'readings', 'to_table': 'bays',
                                   'column_pairs': [{'from_column': 'bay', 'to_column': 'code'}],
                                   'meaning': a('Bay where the measurement was taken')}],
                'metrics': {'heat': {'table': 'readings', 'definition': a('Total measured heat'),
                                     'measure': {'id': 'heat', 'operation': 'sum', 'column': 'joules', 'label': 'Heat'}}},
                'terminology': {'bay': a('Measurement location')},
                'limitations': [a('Only recorded observations are available')],
                'ambiguities': [a('The backup calibration remains unknown', 'unconfirmed_inference')]}

    def flight_context(self, unit='m'):
        return {'version': 1, 'purpose': self.claim('Tracking relocation distance'),
                'tables': {'trips': {'columns': {'metres': {'unit': self.claim(unit, 'user_confirmed')}}}},
                'relationships': [{'from_table': 'trips', 'to_table': 'stations',
                                   'column_pairs': [{'from_column': 'port', 'to_column': 'site'},
                                                    {'from_column': 'lane', 'to_column': 'cell'}],
                                   'meaning': self.claim('Departure station')} ]}

    def context_path(self, project, upload):
        return f'/datasets/project/{project}/{upload["id"]}/context'

    def replace(self, project, upload, context):
        status, payload = self.request('PUT', self.context_path(project, upload), context)
        self.assertEqual(status, 201, payload)
        return payload['version_id']

    def plan(self, column='joules', ranked=False):
        parameters = {'measures': [{'id': 'amount', 'operation': 'sum', 'column': column, 'label': 'Total'}]}
        source = {'tables': [self.table]}
        if ranked:
            parameters.update(group_by=['wing'], sort_by='amount', ascending=False, limit=1)
            source = {'tables': [self.table, self.bays], 'join_keys': [
                {'from_table': self.table, 'from_column': 'bay', 'to_table': self.bays, 'to_column': 'code'}]}
        return {'source': source, 'outputs': [{'id': 'amount', 'kind': 'aggregation', 'parameters': parameters}],
                'chart_scope': {'preference': 'disabled'}}

    def chat(self, draft, effect=None, data=None):
        self.model.side_effect = effect
        self.model.return_value = json.dumps(draft)
        try:
            return self.request('POST', '/chat/message', {'project_id': 'first', 'dataset_id': self.table,
                                'message': 'Calculate the requested report', **(data or {})})
        finally:
            self.model.side_effect = AssertionError('Unexpected inference')

class DatasetContextTest(DatasetContextRoutes):
    def test_dashboard_database_inventory_uses_upload_ids_and_active_context_versions(self):
        # Both multipart uploads use the same browser-visible filename, but the
        # backend-issued identities and schemas remain distinct.
        duplicate = self.upload('first', self.flight_db)
        self.assertEqual((self.heat['filename'], self.flight['filename'], duplicate['filename']),
                         ('observations.sqlite',) * 3)
        self.assertEqual(len({self.heat['id'], self.flight['id'], duplicate['id']}), 3)

        def inventory(project):
            return self.request('GET', f'/datasets/project/{project}/databases')

        status, rows = inventory('first')
        self.assertEqual(status, 200)
        self.assertEqual({row['id'] for row in rows}, {self.heat['id'], duplicate['id']})
        by_id = {row['id']: row for row in rows}
        self.assertEqual(by_id[self.heat['id']]['tables'], ['bays', 'readings'])
        self.assertEqual(by_id[duplicate['id']]['tables'], ['stations', 'trips'])
        self.assertIsNone(by_id[self.heat['id']]['context_version_id'])
        preview_status, preview = self.request('GET',
            f'/datasets/project/first/{self.heat["id"]}::readings/preview')
        self.assertEqual(preview_status, 200, preview)
        self.assertEqual(preview['columns'], ['bay', 'joules', 'backup'])

        heat_revision = self.replace('first', self.heat, self.heat_context())
        flight_revision = self.replace('first', duplicate, self.flight_context())
        _, rows = inventory('first')
        by_id = {row['id']: row for row in rows}
        self.assertEqual(by_id[self.heat['id']]['context_version_id'], heat_revision)
        self.assertEqual(by_id[duplicate['id']]['context_version_id'], flight_revision)
        second_status, second_rows = inventory('second')
        self.assertEqual(second_status, 200)
        self.assertEqual({row['id'] for row in second_rows}, {self.flight['id']})
        self.assertNotIn(self.heat['id'], {row['id'] for row in second_rows})
        self.assertNotIn(duplicate['id'], {row['id'] for row in second_rows})

        invalid = self.heat_context()
        invalid['tables']['readings']['columns']['not_a_column'] = {}
        status, error = self.request('PUT', self.context_path('first', self.heat), invalid)
        self.assertEqual(status, 400, error)
        _, rows_after = inventory('first')
        after = {row['id']: row for row in rows_after}
        self.assertEqual(after[self.heat['id']]['context_version_id'], heat_revision)
        self.assertEqual(after[duplicate['id']]['context_version_id'], flight_revision)

    def test_project_ingestion_version_history_and_atomic_validation(self):
        self.assertNotEqual(self.heat['id'], self.flight['id'])
        duplicate = self.upload('first', self.flight_db)
        self.assertNotEqual(duplicate['id'], self.heat['id'])
        one = self.replace('first', self.heat, self.heat_context())
        two = self.replace('second', self.flight, self.flight_context())
        self.assertEqual(self.heat['filename'], self.flight['filename'])
        a = self.replace('first', self.heat, self.heat_context('kJ'))
        b = self.replace('second', self.flight, self.flight_context('km'))
        self.assertEqual(len({one, two, a, b}), 4)
        self.assertEqual(self.request('GET', self.context_path('first', duplicate))[0], 404)
        self.assertEqual(self.request('GET', self.context_path('first', self.flight))[0], 404)
        self.assertEqual(self.request('PUT', self.context_path('first', self.flight), self.flight_context())[0], 404)
        self.assertEqual(self.request('GET', self.context_path('first', self.heat)+f'?version_id={two}')[0], 404)
        status, listing = self.request('GET', '/datasets/project/first')
        self.assertEqual(status, 200, listing)
        self.assertEqual({item['id'] for item in listing}, set(self.heat['tables']+duplicate['tables']))
        self.assertEqual(self.request('GET', '/datasets/catalog'), (200, []))
        self.assertEqual(self.request('GET', f'/datasets/project/second/{self.table}/preview')[0], 404)
        self.assertEqual(self.request('GET', self.context_path('second', self.flight)+f'?version_id={two}')[1]['document'],
                         DatasetContext.model_validate(self.flight_context()).model_dump(exclude_none=True))
        for invalid in ('missing_table','renamed_column','wrong_relationship','duplicate_relationship','conflicting_unit'):
            with self.subTest(invalid=invalid):
                context = self.heat_context()
                if invalid == 'missing_table':
                    context['tables']['removed'] = {}
                elif invalid == 'renamed_column':
                    context['tables']['readings']['columns']['old_name'] = {}
                elif invalid == 'wrong_relationship':
                    context['relationships'][0]['column_pairs'][0]['from_column'] = 'backup'
                elif invalid == 'duplicate_relationship':
                    context['relationships'] *= 2
                else:
                    context['metrics']['heat']['measure']['unit'] = 'USD'
                self.assertEqual(self.request('PUT', self.context_path('first', self.heat), context)[0], 400)
        partial = self.flight_context()
        partial['relationships'][0]['column_pairs'].pop()
        self.assertEqual(self.request('PUT', self.context_path('second', self.flight), partial)[0], 400)
        self.assertEqual(self.request('PUT', self.context_path('first', self.heat),
                                      raw=b'{"version":1,"tables":{},"tables":{}}')[0], 400)
        false_discovery = self.heat_context()
        false_discovery['purpose']['basis'] = 'discovered'
        self.assertEqual(self.request('PUT', self.context_path('first', self.heat), false_discovery)[0], 422)
        self.assertEqual(self.request('GET', self.context_path('first', self.heat))[1]['version_id'], a)
        self.assertEqual(self.request('GET', self.context_path('second', self.flight))[1]['version_id'], b)

    def test_documented_revision_pins_planning_and_execution_and_reopens(self):
        old = self.replace('first', self.heat, self.heat_context())
        self.replace('second', self.flight, self.flight_context())
        flat = self.shared / 'sample.csv'
        flat.write_text('x,y\na,7\n')
        self.assertEqual(MetadataService.scan_and_profile_catalog()['newly_profiled'], ['sample.csv'])
        flat.write_text('x,y\na,7\nb,11\n')
        self.assertEqual(MetadataService.scan_and_profile_catalog()['re_profiled'], ['sample.csv'])
        with Session(self.engine) as db:
            uploaded_path = db.get(DBDataset, self.heat['id']).filepath
        regenerated = MetadataService.generate_profile(uploaded_path, self.table)
        self.assertEqual(regenerated['row_count'], 3)
        self.assertNotIn('documented_semantics', regenerated)
        self.assertEqual(self.request('GET', self.context_path('first', self.heat))[1]['version_id'], old)
        with closing(sqlite3.connect(self.heat_db)) as conn:
            expected, = conn.execute('SELECT SUM(joules) FROM readings').fetchone()
        plan = self.plan()

        def replace_during_planning(**call):
            self.assertIn('Measured heat', call['prompt'])
            self.assertNotIn('Tracking relocation distance', call['prompt'])
            self.assertNotIn(self.flight['id'], call['prompt'])
            snapshot = current_snapshot()
            self.assertEqual(snapshot.document(self.heat['id'])['tables']['readings']['columns']['backup']['unit']['basis'],
                             'unconfirmed_inference')
            self.assertNotIn('backup', snapshot.table_metadata(self.table)['documented_semantics']['units'])
            # Separate request and DB session, with no snapshot inherited by its worker.
            with Session(self.engine) as db:
                from app.services.dataset_context import attach
                attach(db, db.get(DBDataset, self.heat['id']),
                       DatasetContext.model_validate(self.heat_context('kJ', 'Changed definition')))
            self.assertEqual(snapshot.evidence()['datasets'][self.heat['id']], old)
            return json.dumps({'intent': 'SIMPLE', 'analysis_plan': plan})

        status, report = self.chat(None, effect=replace_during_planning)
        self.assertEqual(status, 200, report)
        self.assertEqual(report['analysis_status'], 'complete', report)
        self.assertEqual(report['results']['data'], [{'Total': expected}])
        self.assertEqual(report['results']['units'], {'Total': 'J'})
        self.assertEqual(report['dataset_context']['datasets'][self.heat['id']], old)
        fresh = self.chat({'intent': 'SIMPLE', 'analysis_plan': plan})[1]
        self.assertEqual(fresh['results']['units'], {'Total': 'kJ'})
        records = self.request('GET', '/projects/first/analyses')[1]
        reopened = next(record for record in records if record['id'] == report['id'])
        self.assertEqual(reopened['datasetContext'], report['dataset_context'])
        self.assertEqual(reopened['result'], report['results'])
        old_document = self.request('GET', self.context_path('first', self.heat)+f'?version_id={old}')[1]
        self.assertEqual(old_document['document']['tables']['readings']['columns']['joules']['meaning']['text'],
                         'Measured heat')

    def test_partial_report_reopens_with_its_original_context_revision(self):
        path = self.root / 'wind.sqlite'
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE runs(tag TEXT PRIMARY KEY, distance INTEGER, sample_text TEXT) STRICT;
                INSERT INTO runs VALUES ('R7',17,'40'), ('R9',31,'50');
            """)
            expected, = conn.execute('SELECT SUM(distance) FROM runs').fetchone()
        self.assertEqual(expected, 48)
        upload = self.upload('first', path)
        table, = upload['tables']

        def replace_unit(unit):
            return self.replace('first', upload, {'version': 1, 'tables': {
                'runs': {'columns': {'distance': {'unit': self.claim(unit)}}}}})

        def total(output_id, column):
            return {'id': output_id, 'kind': 'aggregation', 'parameters': {'measures': [
                {'id': output_id, 'operation': 'sum', 'label': output_id, 'column': column}]}}

        original = replace_unit('km')
        plan = {'source': {'tables': [table]}, 'outputs': [
            total('Distance', 'distance'), total('Impossible', 'sample_text')],
            'chart_scope': {'preference': 'disabled'}}
        status, report = self.chat({'intent': 'SIMPLE', 'analysis_plan': plan}, data={'dataset_id': table})
        self.assertEqual(status, 200, report)
        self.assertEqual(report['analysis_status'], 'incomplete')
        self.assertEqual(report['results']['data'], [{'Distance': expected}])
        self.assertEqual(report['results']['units'], {'Distance': 'km'})
        self.assertEqual([table['id'] for table in report['analysis_package']['tables']], ['Distance'])
        self.assertEqual(report['analysis_package']['charts'], [])
        self.assertFalse(report.get('artifacts'))
        first, failed = report['calculation']['steps']
        self.assertEqual((first['status'], failed['status']), ('succeeded', 'failed'))
        self.assertIn('Arithmetic requires numeric values', failed['error'])

        replacement = replace_unit('cm')
        self.assertNotEqual(original, replacement)
        self.assertEqual(self.request('GET', self.context_path('first', upload))[1]['version_id'], replacement)
        # Simulate reopening a historical record whose pin was never persisted.
        with Session(self.engine) as db:
            stored = json.loads(db.get(DBChatHistory, report['id']).metadata_json)
            historical = {key: value for key, value in stored.items() if key != 'dataset_context'}
            db.add(DBChatHistory(id='old-partial', project_id='first', role='assistant',
                                 type='table', content=report['content'], metadata_json=json.dumps(historical)))
            db.commit()
        records = {entry['id']: entry for entry in self.request('GET', '/projects/first/analyses')[1]}
        reopened = records[report['id']]
        self.assertEqual(reopened['analysisStatus'], 'incomplete')
        self.assertEqual(reopened['result'], report['results'])
        self.assertEqual(reopened['analysisPackage'], report['analysis_package'])
        self.assertEqual(records['old-partial']['result'], report['results'])
        self.assertNotIn('datasetContext', records['old-partial'])
        self.assertIn('datasetContext', reopened)
        self.assertEqual(reopened['datasetContext']['datasets'][upload['id']], original)
        self.assertEqual(stored['dataset_context'], reopened['datasetContext'])
        self.assertEqual(report['dataset_context'], reopened['datasetContext'])

        plan['outputs'] = plan['outputs'][:1]
        status, fresh = self.chat({'intent': 'SIMPLE', 'analysis_plan': plan}, data={'dataset_id': table})
        self.assertEqual(status, 200, fresh)
        self.assertEqual(fresh['analysis_status'], 'complete')
        self.assertEqual(fresh['results']['data'], [{'Distance': expected}])
        self.assertEqual(fresh['results']['units'], {'Distance': 'cm'})
        self.assertEqual(fresh['dataset_context']['datasets'][upload['id']], replacement)

    def test_legacy_catalog_documentation_is_pinned_without_importing_it(self):
        (self.shared / 'volumes.csv').write_text('litres\n5\n7\n')
        MetadataService.scan_and_profile_catalog()
        path = Path(MetadataService._get_profile_path('volumes.csv'))

        def set_unit(unit):
            profile = json.loads(path.read_text())
            profile['documented_semantics'] = {'units': {'litres': unit}}
            path.write_text(json.dumps(profile))
            MetadataService.generate_catalog_index()

        set_unit('L')
        plan = self.plan('litres')
        plan['source'] = {'tables': ['volumes.csv']}
        draft = {'intent': 'SIMPLE', 'analysis_plan': plan}

        def replace_legacy_cache(**call):
            self.assertIn('"litres":"L"', call['prompt'])
            set_unit('mL')
            return json.dumps(draft)

        request = {'dataset_id': 'volumes.csv'}
        old = self.chat(draft, effect=replace_legacy_cache, data=request)[1]
        new = self.chat(draft, data=request)[1]
        self.assertEqual(old['results']['units'], {'Total': 'L'})
        self.assertEqual(new['results']['units'], {'Total': 'mL'})
        self.assertNotEqual(old['dataset_context']['legacy_documentation'],
                            new['dataset_context']['legacy_documentation'])
        with Session(self.engine) as db, pin(db, 'first'):
            refreshed = json.loads(path.read_text())
            refreshed['documented_semantics']['sensitive_columns'] = ['litres']
            path.write_text(json.dumps(refreshed))
            self.assertNotIn('categorical_summary', MetadataService.request_profile('volumes.csv'))

    def test_uploaded_composite_relationship_uses_typed_execution_and_bound_units(self):
        self.replace('first', self.heat, self.heat_context())
        version = self.replace('second', self.flight, self.flight_context())
        trips, stations = (f'{self.flight["id"]}::{table}' for table in ('trips', 'stations'))
        plan = {'source': {'tables': [trips, stations], 'join_keys': [
                    {'from_table': trips, 'from_column': left, 'to_table': stations, 'to_column': right}
                    for left, right in [('port', 'site'), ('lane', 'cell')]]},
                'outputs': [{'id': 'distance', 'kind': 'aggregation', 'parameters': {'group_by': ['site'],
                    'measures': [{'id': 'distance', 'operation': 'sum', 'column': 'metres', 'label': 'Distance'}]}}],
                'chart_scope': {'preference': 'disabled'}}
        with closing(sqlite3.connect(self.flight_db)) as conn:
            expected = conn.execute('SELECT site,SUM(metres) FROM trips JOIN stations ON port=site AND lane=cell '
                                    'GROUP BY site ORDER BY site').fetchall()
        status, result = self.chat({'intent': 'SIMPLE', 'analysis_plan': plan},
                                   data={'project_id': 'second', 'dataset_id': trips, 'authorized_analysis': plan})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['analysis_status'], 'complete', result)
        self.assertEqual(sorted(tuple(row.values()) for row in result['results']['data']), expected)
        self.assertEqual(result['results']['units'], {'Distance': 'm'})
        self.assertEqual(result['dataset_context']['datasets'], {self.flight['id']: version})
        self.assertEqual(self.request('GET', '/projects/second/analyses')[1][0]['result'], result['results'])
        direct_request = {'dataset_id': trips, 'plan': {'aggregation': {'measures': [
            {'id': 'distance', 'operation': 'sum', 'column': 'metres', 'label': 'Distance'}]}}}
        status, direct = self.request('POST', '/analysis/execute-plan', {'project_id': 'second', **direct_request})
        self.assertEqual(status, 200, direct)
        self.assertEqual(direct['units'], {'Distance': 'm'})
        self.assertEqual(direct['data'], [{'Distance': 470}])
        self.assertNotEqual(self.request('POST', '/analysis/execute-plan',
                                         {'project_id': 'first', **direct_request})[0], 200)

    def test_stale_choice_confirmation_rerun_and_followup(self):
        context = self.heat_context()
        self.replace('first', self.heat, context)
        choice = {'intent': 'SIMPLE', 'context_action': 'clarify',
                  'clarification_options': {'joules': self.plan(), 'backup': self.plan('backup')}}
        pending = self.chat(choice)[1]
        self.assertEqual(pending['analysis_status'], 'clarification', pending)
        self.assertEqual(self.request('GET', '/projects/first/pending-clarification')[1]['id'], pending['id'])
        self.replace('first', self.heat, self.heat_context('kJ'))
        status, events = self.request('POST', '/chat/clarification/stream',
                                      {'project_id': 'first', 'clarification_id': pending['id'], 'option_id': 'joules'})
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]['status_code'], 409, events)
        status, rejection = self.chat({'intent': 'SIMPLE', 'context_action': 'clarify',
                                       'clarification_reply': {'choice': 'joules'}})
        self.assertEqual(status, 409, rejection)
        self.assertEqual(self.request('GET', '/projects/first/analyses')[1], [])
        # A planner failure while re-asking cannot mint a newer approval.
        failed = self.chat(None, effect=ValueError('test planner failure'))[1]
        self.assertEqual(failed['clarification']['id'], failed['id'])
        _, events = self.request('POST', '/chat/clarification/stream',
                                 {'project_id': 'first', 'clarification_id': failed['id'], 'option_id': 'joules'})
        self.assertEqual(events[-1]['status_code'], 409, events)

        plan = self.plan(ranked=True)
        draft = {'intent': 'SIMPLE', 'analysis_plan': plan}
        proposed = self.chat(draft)[1]
        self.assertEqual(proposed['analysis_status'], 'clarification', proposed)
        option, = proposed['clarification']['options']
        self.assertEqual(option['id'], 'run_limited_report')
        selection = {'project_id': 'first', 'clarification_id': proposed['id']}
        status, events = self.request('POST', '/chat/clarification/stream',
                                      {**selection, 'option_id': 'run_report'})
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]['status_code'], 400, events)
        self.assertIn('not part of the pending clarification', events[-1]['error'])
        self.assertEqual(self.request('GET', '/projects/first/analyses')[1], [])

        self.replace('first', self.heat, context)
        status, events = self.request('POST', '/chat/clarification/stream',
                                      {**selection, 'option_id': option['id']})
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]['status_code'], 409, events)
        self.assertIn('Dataset context changed', events[-1]['error'])
        self.assertEqual(self.request('GET', '/projects/first/analyses')[1], [])

        ranking = self.chat(draft, data={'authorized_analysis': plan})[1]
        self.assertEqual(ranking['analysis_status'], 'complete', ranking)
        with closing(sqlite3.connect(self.heat_db)) as conn:
            expected = conn.execute('SELECT wing,SUM(joules) FROM readings JOIN bays ON bay=code '
                                    'GROUP BY wing ORDER BY SUM(joules) DESC LIMIT 1').fetchall()
        self.assertEqual([tuple(row.values()) for row in ranking['results']['data']], expected)
        self.replace('first', self.heat, self.heat_context('kJ'))
        status, rejected = self.request('POST', f'/projects/first/analyses/{ranking["id"]}/outputs/amount/expand',
                                        {'limit': 2})
        self.assertEqual(status, 409, rejected)
        self.assertIn('Dataset context changed', rejected['detail'])

        baseline = ranking['analysis_plan']
        baseline['outputs'][0]['parameters']['limit'] = 2
        status, rejected = self.chat({'intent': 'SIMPLE', 'analysis_plan': baseline, 'context_action': 'inherit',
                                      'reference_message_id': 'success_1',
                                      'changed_fields': ['outputs.amount.parameters.limit']})
        self.assertEqual(status, 409, rejected)
        self.assertEqual([entry['id'] for entry in self.request('GET','/projects/first/analyses')[1]], [ranking['id']])

    def test_uploaded_relationship_must_pass_sqlite_foreign_key_validity(self):
        path = self.root / 'collation.sqlite'
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE parent(key TEXT COLLATE NOCASE);
                CREATE UNIQUE INDEX parent_key ON parent(key COLLATE BINARY);
                CREATE TABLE child(ref TEXT REFERENCES parent(key));
            """)
            conn.execute('PRAGMA foreign_keys=ON')
            with self.assertRaisesRegex(sqlite3.OperationalError, 'foreign key mismatch'):
                conn.execute('EXPLAIN INSERT INTO child DEFAULT VALUES')
        upload = self.upload('first', path)
        document = {'version': 1, 'relationships': [{'from_table': 'child', 'to_table': 'parent',
                    'column_pairs': [{'from_column': 'ref', 'to_column': 'key'}], 'meaning': self.claim('Links rows')}]}
        status, failed = self.request('PUT', self.context_path('first', upload), document)
        self.assertEqual(status, 400, failed)
        self.assertIn('foreign key mismatch', failed['detail'])
