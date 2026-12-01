"""Production import, profiling and chat controls with independent fixture expectations."""
from contextlib import closing
from datetime import datetime
import sqlite3

import pandas as pd
from openpyxl import Workbook, load_workbook
from sqlalchemy.orm import Session

from app.models.dataset import DBDataset
from app.services.dataset_manager import DatasetManager
from app.services.metadata_service import MetadataService
from test_dataset_context import DatasetContextRoutes


class IngestionAndFilterTypesTest(DatasetContextRoutes):
    def test_imported_context_survives_profiling_and_reaches_chat(self):
        revision = self.replace('first', self.heat, self.heat_context())
        status, catalog = self.request('GET', '/datasets/project/first')
        self.assertEqual(status, 200, catalog)
        self.assertEqual({table['id'] for table in catalog}, set(self.heat['tables']))
        self.assertEqual(self.request('GET', '/datasets/catalog'), (200, []))
        self.assertEqual(self.request('GET', f'/datasets/project/second/{self.table}/preview')[0], 404)

        with Session(self.engine) as db:
            path = db.get(DBDataset, self.heat['id']).filepath
        with closing(sqlite3.connect(self.heat_db)) as conn:
            expected = conn.execute('SELECT COUNT(*), SUM(joules) FROM readings').fetchone()
        first = MetadataService.generate_profile(path, self.table)
        regenerated = MetadataService.generate_profile(path, self.table)
        self.assertEqual(first['columns'], ['bay','joules','backup'])
        self.assertEqual(regenerated['columns'], first['columns'])
        self.assertEqual(regenerated['row_count'], expected[0])
        status, context = self.request('GET', self.context_path('first', self.heat))
        self.assertEqual(status, 200, context)
        self.assertEqual(context['version_id'], revision)
        self.assertEqual(context['document']['tables']['readings']['columns']['joules']['unit']['text'], 'J')

        status, result = self.chat({'intent':'SIMPLE', 'analysis_plan': self.plan()})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['analysis_status'], 'complete', result)
        prompt = self.model.call_args.kwargs['prompt']
        self.assertIn('Measured heat', prompt)
        self.assertIn(self.table, prompt)
        self.assertNotIn(self.flight['id'], prompt)
        self.assertEqual(result['results']['data'], [{'Total':expected[1]}])
        self.assertEqual(result['results']['units'], {'Total':'J'})
        reopened, = self.request('GET','/projects/first/analyses')[1]
        self.assertEqual(reopened['datasetContext']['datasets'][self.heat['id']], revision)
        status, metric = self.chat({'intent':'SIMPLE', 'analysis_plan': self.plan()},
                                   data={'database_id':self.heat['id'], 'dataset_id':None, 'message':'Show heat'})
        self.assertEqual(status, 200, metric)
        self.assertEqual(metric['analysis_status'], 'complete', metric)
        self.assertIn('Total measured heat', self.model.call_args.kwargs['prompt'])
        self.assertEqual(metric['results']['data'], [{'Heat':expected[1]}])
        self.assertEqual(metric['results']['documented_metric']['context_revision'], revision)

    def test_workbook_profile_matches_executor_first_sheet_and_cell_types(self):
        path = self.shared/'deck.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.title = 'Deck readings'
        sheet.append(['rec','measure','tag','mixed','recorded'])
        jan2, jan3 = datetime(2024,1,2), datetime(2024,1,3)
        sheet.append(['R1',4,'010',101,jan2])
        sheet.append(['R2',4,'010','010',jan2])
        sheet.append(['R3',None,None,None,None])
        sheet.append(['R4',10,'020',101,jan3])
        secondary = book.create_sheet('Decoy')
        secondary.append(['other'])
        secondary.append([999])
        book.active = 1
        book.save(path)
        book.close()
        book = load_workbook(path, read_only=True)
        try:
            first_row = next(book.worksheets[0].iter_rows(min_row=2, max_row=2))
            self.assertEqual([(cell.value,cell.data_type) for cell in first_row],
                             [('R1','s'),(4,'n'),('010','s'),(101,'n'),(jan2,'d')])
            self.assertEqual(book.worksheets[0]['D3'].data_type, 's')
            self.assertTrue(all(cell.value is None for cell in book.worksheets[0][4][1:]))
        finally:
            book.close()

        dataset = DatasetManager.get_dataset(None, 'deck.xlsx')
        frame = DatasetManager.load_dataset_dataframe(dataset)
        self.assertEqual(frame['rec'].tolist(), ['R1','R2','R3','R4'])
        self.assertEqual(frame['tag'].dropna().tolist(), ['010','010','020'])
        self.assertEqual(frame['recorded'].dropna().tolist(), [jan2,jan2,jan3])
        self.assertEqual(frame['mixed'].dropna().tolist(), [101,'010',101])
        self.assertTrue(frame.loc[2,['measure','tag','mixed','recorded']].isna().all())

        scan = MetadataService.scan_and_profile_catalog()
        self.assertEqual(scan['newly_profiled'], ['deck.xlsx'])
        status, profile = self.request('GET', '/datasets/deck.xlsx/profile')
        self.assertEqual(status, 200, profile)
        self.assertEqual(profile['columns'], list(frame.columns))
        self.assertEqual(profile['row_count'], 4)
        self.assertEqual(profile['missing_values'], {'rec':0,'measure':1,'tag':1,'mixed':1,'recorded':1})
        self.assertIn('INT', profile['data_types']['measure'])
        self.assertEqual(profile['numeric_summary']['measure']['mean'], 6)
        self.assertEqual(profile['data_types']['tag'], 'VARCHAR')
        self.assertEqual(profile['categorical_summary']['tag']['observed_values'], ['010','020'])
        self.assertEqual(profile['data_types']['mixed'], 'MIXED')
        self.assertNotIn('mixed', profile['numeric_summary'])
        self.assertNotIn('mixed', profile['categorical_summary'])
        self.assertTrue(profile['data_types']['recorded'].startswith('TIMESTAMP'))
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(frame['recorded']))
        self.assertEqual(MetadataService.get_catalog_index()['tables']['deck.xlsx']['data_types'],
                         profile['data_types'])

        def aggregate(column):
            return {'dataset_id':'deck.xlsx','plan':{'aggregation':{'measures':[
                {'id':'amount','column':column,'operation':'sum','label':'Total'}]}}}
        status, computed = self.request('POST','/analysis/execute-plan',aggregate('measure'))
        self.assertEqual(status, 200, computed)
        self.assertEqual(computed['data'], [{'Total':18}])
        for column in ('tag','mixed'):
            status, error = self.request('POST','/analysis/execute-plan',aggregate(column))
            self.assertEqual(status, 400, error)
            self.assertIn('Arithmetic requires numeric values', error['detail'])
        request = aggregate('measure')
        request['plan']['filters'] = [
            {'column':'recorded','operator':'==','value':'2024-01-02','value_type':'date'}]
        status, subset = self.request('POST','/analysis/execute-plan',request)
        self.assertEqual(status, 200, subset)
        self.assertEqual(subset['data'], [{'Total':8}])
        request['plan']['filters'][0]['value_type'] = 'string'
        status, error = self.request('POST','/analysis/execute-plan',request)
        self.assertEqual(status, 400, error)
        self.assertIn('not text',error['detail'])

    def test_explicit_text_filter_keeps_literal_spellings_after_reopening(self):
        path = self.root/'instrument.sqlite'
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE pulses(record_id TEXT PRIMARY KEY, observed TEXT, strength INTEGER);
                INSERT INTO pulses VALUES ('D1','2024-01-02',7),
                    ('D2','2024-01-02T00:00:00Z',11), ('D3','2024-01-02 00:00:00+00:00',13),
                    ('D4','2024-01-03',17), ('D5',NULL,19);
            """)
            literal, = conn.execute("SELECT record_id FROM pulses WHERE observed='2024-01-02'").fetchone()
            dates = [row[0] for row in conn.execute("SELECT record_id FROM pulses WHERE date(observed)='2024-01-02'")]
            membership = [row[0] for row in conn.execute(
                "SELECT record_id FROM pulses WHERE observed IN ('2024-01-02','2024-01-02 00:00:00+00:00')")]
        upload = self.upload('first', path)
        table, = upload['tables']

        def send(predicate):
            plan = {'source':{'tables':[table]}, 'outputs':[{'id':'selected','kind':'aggregation','parameters':{
                'group_by':['record_id'], 'measures':[{'id':'strength','operation':'sum','column':'strength','label':'Strength'}],
                'filters':[predicate]}}], 'chart_scope':{'preference':'disabled'}}
            status, result = self.chat({'intent':'SIMPLE','analysis_plan':plan},
                                       data={'dataset_id':table,'authorized_analysis':plan})
            self.assertEqual(status,200,result)
            return result

        query = {'column':'observed','operator':'==','value':'2024-01-02'}
        for predicate, expected in [
            ({**query,'value_type':'string'}, [literal]),
            ({**query,'value_type':'string','operator':'in','value':['2024-01-02','2024-01-02 00:00:00+00:00']}, membership),
            ({**query,'value_type':'date','date_part':'date'}, dates),
        ]:
            with self.subTest(predicate=predicate):
                result = send(predicate)
                self.assertEqual(result['analysis_status'],'complete',result)
                found = [row['record_id'] for row in result['results']['data']]
                self.assertEqual(found,expected)
                records = self.request('GET','/projects/first/analyses')[1]
                saved = next(report for report in records if report['id']==result['id'])
                output, = saved['analysisPackage']['tables']
                self.assertEqual(output['parameters']['filters'],[predicate])
                self.assertEqual([row['record_id'] for row in saved['result']['data']],expected)

        history = {record['id'] for record in self.request('GET','/projects/first/analyses')[1]}
        for predicate in (dict(query, value_type='string', operator='>'),
                          dict(query, value_type='string', value=10),
                          dict(query, value_type='date', value='2024-02-31')):
            with self.subTest(invalid=predicate):
                result = send(predicate)
                self.assertNotEqual(result['analysis_status'],'complete')
                self.assertFalse(result.get('results'))
                self.assertFalse(result['analysis_package']['charts'])
        self.assertEqual({record['id'] for record in self.request('GET','/projects/first/analyses')[1]},history)
