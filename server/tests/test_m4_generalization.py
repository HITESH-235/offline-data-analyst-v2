"""M4 frozen cross-schema checks via real upload, chat, clarification and save routes."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3
from unittest.mock import patch

from test_dataset_context import DatasetContextRoutes


FIXTURES = Path(__file__).parent / 'fixtures' / 'm4'


class M4GeneralizationTest(DatasetContextRoutes):
    def setUp(self):
        super().setUp()
        self.dispatch_path = self.make_db('dispatch.sql')
        self.production_path = self.make_db('production.sql')
        self.renamed_path = self.make_db('renamed_dispatch.sql')
        self.choices_path = self.make_db('choices.sql')
        self.explicit_path = self.make_db('explicit.sql')
        self.population_path = self.make_db('population.sql')
        # Same upload filename is deliberate: dataset IDs, not filenames, own context.
        self.dispatch = self.upload('first', self.dispatch_path)
        self.production = self.upload('first', self.production_path)
        self.renamed = self.upload('first', self.renamed_path)
        self.choices = self.upload('first', self.choices_path)
        self.explicit = self.upload('first', self.explicit_path)
        self.population = self.upload('first', self.population_path)
        self.assertEqual(len({row['id'] for row in (self.dispatch,self.production,self.renamed)}),3)
        self.assertEqual({self.dispatch['filename'],self.production['filename'],self.renamed['filename']},
                         {'observations.sqlite'})
        self.dispatch_tables = {name: f"{self.dispatch['id']}::{name}" for name in
                                ('receipts', 'settlements', 'territories', 'service_fees')}
        self.production_tables = {name: f"{self.production['id']}::{name}" for name in
                                  ('readings', 'production_runs', 'regions', 'inspection_notes')}
        self.renamed_tables = {name: f"{self.renamed['id']}::{name}" for name in
                               ('transfers', 'closeouts', 'district_map')}
        self.dispatch_revision = self.replace('first', self.dispatch, self.dispatch_context())
        self.production_revision = self.replace('first', self.production, self.production_context())
        self.renamed_revision = self.replace('first', self.renamed, self.renamed_context())
        self.choice_revision = self.replace('first', self.choices, self.choice_context())

    def make_db(self, name):
        path = self.root / name
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript((FIXTURES / name).read_text())
        return path

    def assertion(self, text, basis='documented'):
        return {'text': text, 'basis': basis}

    def column(self, meaning, unit=None):
        result = {'meaning': self.assertion(meaning)}
        if unit:
            result['unit'] = self.assertion(unit)
        return result

    def metric(self, table, column, label, definition, *, unit, aliases=('yield',), filters=()):
        return {'table': table, 'definition': self.assertion(definition), 'aliases': list(aliases),
                'measure': {'id': 'value', 'column': column, 'operation': 'sum', 'label': label},
                'required_filters': list(filters)}

    def relationship(self, child, parent, child_key, parent_key, meaning):
        return {'from_table': child, 'to_table': parent,
                'column_pairs': [{'from_column': child_key, 'to_column': parent_key}],
                'meaning': self.assertion(meaning)}

    def dispatch_context(self):
        a = self.assertion
        return {'version': 1, 'purpose': a('A synthetic settlement ledger; one row in receipts is one receipt observation.'),
            'tables': {
                'territories': {'grain': {'meaning': a('One row per territory'), 'keys': ['territory_id']},
                                'columns': {'sector': {'meaning': a('Operating sector')}}},
                'settlements': {'grain': {'meaning': a('One row per settlement'), 'keys': ['settlement_id']},
                                'columns': {'territory_id': {'meaning': a('Owning territory')},
                                            'settlement_year': {'meaning': a('Settlement calendar year')},
                                            'state': {'meaning': a('Settlement state')}}},
                'receipts': {'grain': {'meaning': a('One row per receipt observation'), 'keys': ['receipt_id']},
                             'columns': {'settlement_id': {'meaning': a('Settlement containing this receipt')},
                                         'amount_eur': self.column('Amount recorded on this receipt', 'EUR'),
                                         'fee_eur': self.column('Separate fee recorded on this receipt', 'EUR'),
                                         'record_year': {'meaning': a('Settlement year copied to this receipt observation')},
                                         'record_state': {'meaning': a('Settlement state copied to this receipt observation')}}},
                'service_fees': {'grain': {'meaning': a('One row per service fee'), 'keys': ['fee_id']},
                                 'columns': {'settlement_id': {'meaning': a('Settlement associated with the fee')},
                                             'amount_eur': self.column('Service fee amount', 'EUR')}},
            },
            'relationships': [self.relationship('receipts','settlements','settlement_id','settlement_id','Settlement for receipt'),
                              self.relationship('service_fees','settlements','settlement_id','settlement_id','Settlement for fee'),
                              self.relationship('settlements','territories','territory_id','territory_id','Territory responsible for settlement')],
            'metrics': {
                'cleared_yield': self.metric('receipts','amount_eur','Cleared yield',
                    'Sum of receipt amounts for cleared settlements', unit='EUR',
                    filters=[{'column':'record_state','operator':'==','value':'cleared','value_type':'string'}]),
                'weighted_yield': {'table':'receipts','aliases':['weighted yield'],
                    'definition':a('A weighted settlement rate across separate sources'),
                    'unsupported_operation':'A weighted rate across receipt and fee populations'},
            }}

    def production_context(self):
        a = self.assertion
        return {'version': 1, 'purpose': a('Synthetic production measurements; each readings row is one measured observation.'),
            'tables': {
                'regions': {'grain': {'meaning': a('One row per production region'), 'keys': ['region_code']},
                            'columns': {'region_name': {'meaning': a('Reporting region')}}},
                'production_runs': {'grain': {'meaning': a('One row per production run'), 'keys': ['run_code']},
                    'columns': {'region_code': {'meaning': a('Run region')}, 'run_year': {'meaning': a('Run year')},
                                'finalized': {'meaning': a('Finalization flag')}}},
                'readings': {'grain': {'meaning': a('One row per material reading'), 'keys': ['reading_key']},
                    'columns': {'run_code': {'meaning': a('Production run')},
                                'classification': {'meaning': a('Marketability class')},
                                'reading_year': {'meaning': a('Production year copied to the reading observation')},
                                'run_finalized': {'meaning': a('Whether the source run was finalized')},
                                'mass_kg': self.column('Net measured mass', 'kg')}},
                'inspection_notes': {'grain': {'meaning': a('One row per note'), 'keys': ['note_key']},
                    'columns': {'run_code': {'meaning': a('Production run')}, 'note': {'meaning': a('Inspection note')}}},
            },
            'relationships': [self.relationship('readings','production_runs','run_code','run_code','Run containing a reading'),
                              self.relationship('inspection_notes','production_runs','run_code','run_code','Run with inspection note'),
                              self.relationship('production_runs','regions','region_code','region_code','Region running production')],
            'metrics': {'usable_yield': self.metric('readings','mass_kg','Usable yield',
                'Sum of mass for finalized runs and commercial readings', unit='kg',
                filters=[{'column':'run_finalized','operator':'==','value':1,'value_type':'number'},
                         {'column':'classification','operator':'==','value':'commercial','value_type':'string'}])}}

    def renamed_context(self):
        a = self.assertion
        return {'version': 1, 'purpose': a('Synthetic closeout ledger using a renamed schema.'),
            'tables': {
                'district_map': {'grain': {'meaning': a('One row per mapped district'), 'keys': ['district_code']},
                                 'columns': {'area_name': {'meaning': a('District reporting area')}}},
                'closeouts': {'grain': {'meaning': a('One row per closeout'), 'keys': ['closeout_ref']},
                    'columns': {'district_code': {'meaning': a('Mapped district')}, 'period': {'meaning': a('Closeout year')},
                                'disposition': {'meaning': a('Closeout disposition')}}},
                'transfers': {'grain': {'meaning': a('One row per transfer'), 'keys': ['transfer_ref']},
                    'columns': {'closeout_ref': {'meaning': a('Closeout for the transfer')},
                                'amount_euro': self.column('Cleared transfer amount', 'EUR'),
                                'transfer_period': {'meaning': a('Closeout year copied to the transfer observation')},
                                'transfer_disposition': {'meaning': a('Closeout disposition copied to the transfer observation')}}},
            },
            'relationships': [self.relationship('transfers','closeouts','closeout_ref','closeout_ref','Closeout containing transfer'),
                              self.relationship('closeouts','district_map','district_code','district_code','Reporting district')],
            'metrics': {'cleared_transfer_yield': self.metric('transfers','amount_euro','Cleared transfer yield',
                'Sum of transfer amounts for cleared closeouts', unit='EUR',
                filters=[{'column':'transfer_disposition','operator':'==','value':'cleared','value_type':'string'}])}}

    def choice_context(self):
        a = self.assertion
        metrics = {}
        for ident, column, label in (('gross_amount','gross_value','Billed amount'),('net_amount','net_value','Net amount')):
            metrics[ident] = self.metric('invoices',column,label,f'Sum of {column} across invoice rows',
                                         unit='USD',aliases=('amount',))
        metrics['weighted_yield'] = {'table':'invoices','aliases':['weighted yield'],
            'definition':a('Weighted ratio from multiple aggregates'),
            'unsupported_operation':'A weighted ratio not represented by an approved typed operation'}
        return {'version':1,'purpose':a('Synthetic invoice-choice fixture'),
                'tables':{'invoices':{'grain':{'meaning':a('One row per invoice'), 'keys':['invoice_ref']},
                    'columns':{'gross_value':self.column('Billed value','USD'),
                               'net_value':self.column('Net value','USD'),
                               'freight_units':self.column('Freight quantity','packages')}}},
                'metrics':metrics}

    def draft(self, database, tables, measure_column, group, filters, *, label='Model label', chart='required',
              source_tables=None):
        defaults = {
            self.dispatch['id']: ('receipts','settlements','territories'),
            self.production['id']: ('readings','production_runs','regions'),
            self.renamed['id']: ('transfers','closeouts','district_map'),
        }
        src = source_tables or defaults[database['id']]
        edges = []
        edge_map = {
            'receipts': [('receipts','settlement_id','settlements','settlement_id'),
                         ('settlements','territory_id','territories','territory_id')],
            'service_fees': [('service_fees','settlement_id','settlements','settlement_id')],
            'readings': [('readings','run_code','production_runs','run_code'),
                         ('production_runs','region_code','regions','region_code')],
            'transfers': [('transfers','closeout_ref','closeouts','closeout_ref'),
                          ('closeouts','district_code','district_map','district_code')],
        }
        needed = []
        for start in tables:
            for edge in edge_map.get(start,[]):
                if edge[0] in src and edge[2] in src:
                    needed.append(edge)
        keys = [{'from_table':f'{database["id"]}::{a}','from_column':ac,
                 'to_table':f'{database["id"]}::{b}','to_column':bc} for a,ac,b,bc in needed]
        source={'tables':[f'{database["id"]}::{name}' for name in src]}
        if keys: source['join_keys']=keys
        parameters={'measures':[{'id':'yield_value','column':measure_column,'operation':'sum','label':label}],
                    'group_by':[group], 'filters':filters}
        return {'intent':'SIMPLE','analysis_plan':{'source':source,'outputs':[
            {'id':'yield_report','kind':'aggregation','parameters':parameters}],
            'chart_scope':{'preference':chart}}}

    def filters_dispatch(self, year=2025):
        return [{'column':'record_year','operator':'==','value':year,'value_type':'number'},
                {'column':'record_state','operator':'==','value':'cleared','value_type':'string'}]

    def filters_production(self, year=2025):
        return [{'column':'reading_year','operator':'==','value':year,'value_type':'number'},
                {'column':'run_finalized','operator':'==','value':1,'value_type':'number'},
                {'column':'classification','operator':'==','value':'commercial','value_type':'string'}]

    def filters_renamed(self, year=2025):
        return [{'column':'transfer_period','operator':'==','value':year,'value_type':'number'},
                {'column':'transfer_disposition','operator':'==','value':'cleared','value_type':'string'}]

    def send(self, question, database, draft=None, *, replies=None, **fields):
        self.model.reset_mock()
        responses = replies if replies is not None else [draft]
        self.model.side_effect = iter(json.dumps(reply) for reply in responses)
        try:
            result = self.request('POST','/chat/message',{'project_id':'first','database_id':database['id'],
                'message':question,**fields})
        finally:
            self.model.side_effect = AssertionError('Unexpected planner call')
        return result

    def send_table(self, question, table, draft):
        with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(draft)) as model:
            status,result=self.request('POST','/chat/message',{'project_id':'first','dataset_id':table,
                'message':question,'authorized_analysis':draft['analysis_plan']})
        self.assertEqual(model.call_count,1,result)
        return status,result

    def choose(self, pending, option):
        self.model.reset_mock()
        status, events = self.request('POST','/chat/clarification/stream',{'project_id':'first',
            'clarification_id':pending['id'],'option_id':option})
        self.assertEqual(status,200,events)
        self.model.assert_not_called()
        return events[-1]

    def report_from(self, response):
        self.assertEqual(response['analysis_status'],'clarification',response)
        return self.choose(response,'run_report')['result']

    def saved(self):
        return self.request('GET','/projects/first/analyses')[1]

    def independent(self, path, sql):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute(sql).fetchall()

    def test_sql_freeze_and_correct_cross_schema_reports_reopen_with_bound_units(self):
        self.assertEqual(self.independent(self.dispatch_path,"""
            SELECT r.receipt_id,t.sector,r.amount_eur FROM receipts r
            JOIN settlements s USING(settlement_id) JOIN territories t USING(territory_id)
            WHERE s.settlement_year=2025 AND s.state='cleared' ORDER BY r.receipt_id"""),
            [(101,'North',80),(102,'North',40),(105,'South',60),(106,'South',15)])
        self.assertEqual(self.independent(self.dispatch_path,"""
            SELECT t.sector,SUM(r.amount_eur) FROM receipts r JOIN settlements s USING(settlement_id)
            JOIN territories t USING(territory_id) WHERE s.settlement_year=2025 AND s.state='cleared'
            GROUP BY t.sector ORDER BY t.sector"""),[('North',120),('South',75)])
        self.assertEqual(self.independent(self.production_path,"""
            SELECT x.reading_key,g.region_name,x.mass_kg FROM readings x
            JOIN production_runs p USING(run_code) JOIN regions g USING(region_code)
            WHERE p.run_year=2025 AND p.finalized=1 AND x.classification='commercial'
            ORDER BY x.reading_key"""),[(201,'North',12.5),(202,'North',12.5),(205,'South',7.5),
                                        (206,'South',2.5),(207,'South',None)])
        self.assertEqual(self.independent(self.production_path,"""
            SELECT g.region_name,SUM(x.mass_kg) FROM readings x JOIN production_runs p USING(run_code)
            JOIN regions g USING(region_code) WHERE p.run_year=2025 AND p.finalized=1
            AND x.classification='commercial' GROUP BY g.region_name ORDER BY g.region_name"""),
            [('North',25.0),('South',10.0)])
        self.assertEqual(self.independent(self.renamed_path,"""
            SELECT d.area_name,SUM(x.amount_euro) FROM transfers x JOIN closeouts c USING(closeout_ref)
            JOIN district_map d USING(district_code) WHERE c.period=2025 AND c.disposition='cleared'
            GROUP BY d.area_name ORDER BY d.area_name"""),[('North',120),('South',75)])

        cases=[('Show yield by sector for 2025 with a chart.',self.dispatch,
                self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',self.filters_dispatch()),
                'Cleared yield','EUR',self.dispatch_revision, [('North',120),('South',75)]),
               ('Show yield by region for 2025 with a chart.',self.production,
                self.draft(self.production,self.production_tables,'mass_kg','region_name',self.filters_production()),
                'Usable yield','kg',self.production_revision,[('North',25.0),('South',10.0)]),
               ('Show yield by area for 2025.',self.renamed,
                self.draft(self.renamed,self.renamed_tables,'amount_euro','area_name',self.filters_renamed(),chart='automatic'),
                'Cleared transfer yield','EUR',self.renamed_revision,[('North',120),('South',75)])]
        for question,database,draft,label,unit,revision,expected in cases:
            with self.subTest(database=database['id']):
                status,pending=self.send(question,database,draft)
                self.assertEqual(status,200,pending)
                result=self.report_from(pending)
                self.assertEqual(result['analysis_status'],'complete',result)
                output=result['results']
                rows=sorted((row['region_name'] if 'region_name' in row else
                             row['sector'] if 'sector' in row else row['area_name'],row[label])
                            for row in output['data'])
                self.assertEqual(rows,expected)
                self.assertEqual(output['units'],{label:unit})
                self.assertEqual(output['documented_metric']['context_revision'],revision)
                self.assertEqual(output['documented_metric']['source_table'],draft['analysis_plan']['source']['tables'][0])
                self.assertEqual(result['analysis_plan']['outputs'][0]['parameters']['measures'][0]['label'],label)
                bound_filters=result['analysis_plan']['outputs'][0]['parameters']['filters']
                self.assertIn(2025,[item['value'] for item in bound_filters])
                self.assertEqual(len(result['analysis_package']['charts']),1)
                saved=next(row for row in self.saved() if row['id']==result['id'])
                self.assertEqual(saved['analysisPackage'],result['analysis_package'])
                self.assertEqual(saved['result'],output)
                chart=saved['analysisPackage']['charts'][0]
                self.assertEqual(chart['table_id'],'yield_report')
                group_column = 'sector' if database is self.dispatch else 'region_name' if database is self.production else 'area_name'
                self.assertEqual(chart['specification']['x'],group_column)
                self.assertEqual(chart['specification']['y'],label)
                # The dashboard reopens this saved table and feeds these exact rows
                # to ResultChart; chart specs never query raw source rows.
                chart_table=next(t for t in saved['analysisPackage']['tables'] if t['id']==chart['table_id'])
                self.assertEqual(chart_table['result']['data'],output['data'])

    def test_dispatch_integer_year_filter_uses_declared_type_and_preserves_numeric_safeguards(self):
        expected = self.independent(self.dispatch_path, """
            SELECT t.sector,SUM(r.amount_eur) FROM receipts r
            JOIN settlements s USING(settlement_id) JOIN territories t USING(territory_id)
            WHERE s.settlement_year=2025 AND s.state='cleared'
            GROUP BY t.sector ORDER BY t.sector
        """)
        self.assertEqual(expected, [('North', 120), ('South', 75)])
        year_filter = {'column':'settlement_year','operator':'==','value':2025,'value_type':'number'}
        filters = [year_filter,
                   {'column':'record_state','operator':'==','value':'cleared','value_type':'string'}]
        draft = self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',filters)

        # Replays the frozen question through normal chat with a controlled draft.
        status, pending = self.send('Show yield by sector for 2025 with a chart.', self.dispatch, draft)
        self.assertEqual(status, 200, pending)
        self.assertEqual(pending['analysis_status'], 'clarification', pending)
        call = self.model.call_args
        prompt = call.kwargs['prompt']
        self.assertIn('"data_types"', prompt)
        self.assertIn('"settlement_year":"INTEGER"', prompt)
        self.assertIn('value_type is date|number|string|boolean, not a SQL type', call.kwargs['system_prompt'])
        self.assertIn('INTEGER/REAL/NUMERIC maps to number', call.kwargs['system_prompt'])
        result = self.report_from(pending)
        self.assertEqual(result['analysis_status'], 'complete', result)
        self.assertEqual(result['results']['data'], [
            {'sector':'North','Cleared yield':120}, {'sector':'South','Cleared yield':75}])
        self.assertEqual(len(result['analysis_package']['charts']), 1)
        self.assertEqual(result['analysis_plan']['outputs'][0]['parameters']['filters'], filters)
        self.assertEqual(self.independent(self.dispatch_path, """
            SELECT r.receipt_id FROM receipts r JOIN settlements s USING(settlement_id)
            WHERE s.settlement_year=2025 AND s.state='cleared' ORDER BY r.receipt_id
        """), [(101,), (102,), (105,), (106,)])
        saved = next(row for row in self.saved() if row['id']==result['id'])
        self.assertEqual(saved['result']['data'], result['results']['data'])
        self.assertEqual(saved['analysisPackage']['charts'], result['analysis_package']['charts'])

        # A quoted year is not normalized to an integer. Validator A rejects it
        # before presenting the scope confirmation or saving a result.
        wrong = self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',[
            {'column':'settlement_year','operator':'==','value':'2025','value_type':'string'},
            filters[1]])
        with patch('app.services.planned_analysis.execute') as execute:
            status, rejected = self.send('Show yield by sector for 2025 with a chart.',
                                        self.dispatch, replies=[wrong, wrong])
            execute.assert_not_called()
        self.assertEqual(status, 200, rejected)
        self.assertEqual(rejected['analysis_status'], 'incomplete', rejected)
        self.assertFalse(rejected.get('results'))
        self.assertFalse(rejected.get('analysis_package', {}).get('charts'))
        self.assertEqual([row['id'] for row in self.saved()], [result['id']])

        invalid_type = self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',[
            {'column':'settlement_year','operator':'==','value':2025,'value_type':'integer'},
            filters[1]])
        with patch('app.services.planned_analysis.execute') as execute:
            status, invalid_alias = self.send('Show yield by sector for 2025 with a chart.',
                                              self.dispatch, replies=[invalid_type, invalid_type])
            execute.assert_not_called()
        self.assertEqual(status, 200, invalid_alias)
        self.assertEqual(invalid_alias['analysis_status'], 'incomplete', invalid_alias)
        self.assertFalse(invalid_alias.get('results'))
        self.assertFalse(invalid_alias.get('analysis_package', {}).get('charts'))
        self.assertEqual([row['id'] for row in self.saved()], [result['id']])

        # Raw planner JSON retains the token until M2's decoder rejects an
        # unrepresentable numeric literal; it never becomes a rounded proposal.
        unsafe = self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',[
            {'column':'settlement_year','operator':'==','value':9007199254740993,'value_type':'number'},
            filters[1]])
        raw = json.dumps(unsafe, separators=(',', ':')).replace(
            '"value":9007199254740993', '"value":9007199254740993.0000000001')
        self.model.reset_mock()
        self.model.return_value = raw
        self.model.side_effect = None
        status, unsafe_result = self.request('POST','/chat/message',{'project_id':'first',
            'database_id':self.dispatch['id'],'message':'Show yield by sector for 9007199254740993 with a chart.'})
        self.model.side_effect = AssertionError('Unexpected planner call')
        self.assertEqual(status, 200, unsafe_result)
        self.assertNotEqual(unsafe_result.get('analysis_status'), 'clarification', unsafe_result)
        self.assertNotEqual(unsafe_result.get('analysis_status'), 'complete', unsafe_result)
        self.assertFalse(unsafe_result.get('results'))
        self.assertFalse(unsafe_result.get('analysis_package', {}).get('charts'))
        self.assertEqual([row['id'] for row in self.saved()], [result['id']])

    def test_misleading_label_is_bound_and_wrong_measure_never_publishes(self):
        wrong=self.draft(self.dispatch,self.dispatch_tables,'fee_eur','sector',self.filters_dispatch(),label='Cleared yield')
        status,rejected=self.send('Show yield by sector for 2025.',self.dispatch,replies=[wrong,wrong])
        self.assertEqual(status,200,rejected)
        self.assertIn(rejected['analysis_status'],('incomplete','unsupported'))
        self.assertEqual(len(rejected.get('planner_diagnostics',[])),2)
        self.assertFalse(rejected.get('analysis_package',{}).get('tables'))
        self.assertFalse(rejected.get('analysis_package',{}).get('charts'))
        self.assertFalse(self.saved())

        misleading=self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',self.filters_dispatch(),label='Gross revenue')
        status,pending=self.send('Show yield by sector for 2025.',self.dispatch,misleading)
        self.assertEqual(status,200,pending)
        self.assertEqual(self.model.call_count,1)
        result=self.report_from(pending)
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertEqual(result['results']['data'],[{'sector':'North','Cleared yield':120},
                                                    {'sector':'South','Cleared yield':75}])
        chart=result['analysis_package']['charts'][0]
        self.assertIn('Cleared yield',str(chart))
        self.assertNotIn('Gross revenue',str(result['results']))
        saved=next(item for item in self.saved() if item['id']==result['id'])
        self.assertEqual(saved['result']['data'],result['results']['data'])
        self.assertNotIn('Gross revenue',str(saved['analysisPackage']))

    def test_extra_sibling_source_is_rejected_before_execution_or_publication(self):
        # Replay the captured local failure: service_fees is a declared sibling
        # source with its own amount_eur, so adding it makes the requested
        # receipt measure ambiguous. The bounded repair must not publish it.
        draft=self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',
                         self.filters_dispatch(),
                         source_tables=('receipts','settlements','service_fees','territories'))
        with patch('app.services.planned_analysis.execute') as execute:
            status,rejected=self.send('Show yield by sector for 2025 with a chart.',
                                      self.dispatch,replies=[draft,draft])
            execute.assert_not_called()
        self.assertEqual(status,200,rejected)
        self.assertEqual(rejected['analysis_status'],'incomplete',rejected)
        self.assertEqual([attempt['accepted'] for attempt in rejected['planner_diagnostics']],
                         [False,False])
        self.assertIn('unambiguous',rejected['planner_diagnostics'][0]['error'])
        self.assertFalse(rejected.get('results'))
        self.assertFalse(rejected['analysis_package'].get('tables'))
        self.assertFalse(rejected['analysis_package'].get('charts'))
        self.assertFalse(self.saved())

    def test_context_replacement_preserves_saved_evidence_and_stops_stale_choice(self):
        draft=self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',self.filters_dispatch(),chart='disabled')
        status,pending=self.send('Show yield by sector for 2025.',self.dispatch,draft)
        self.assertEqual(status,200,pending)
        result=self.report_from(pending)
        self.assertEqual(result['analysis_status'],'complete',result)
        old_revision=result['results']['documented_metric']['context_revision']
        replacement=self.dispatch_context()
        replacement['tables']['receipts']['columns']['amount_eur']['unit']=self.assertion('GBP')
        new_revision=self.replace('first',self.dispatch,replacement)
        reopened=next(item for item in self.saved() if item['id']==result['id'])
        self.assertEqual(reopened['datasetContext']['datasets'][self.dispatch['id']],old_revision)
        self.assertEqual(reopened['result']['documented_metric']['context_revision'],old_revision)
        self.assertNotEqual(old_revision,new_revision)
        self.assertEqual(self.production_revision,
                         next(row['context_version_id'] for row in self.request('GET','/datasets/project/first/databases')[1]
                              if row['id']==self.production['id']))

        pending_draft=self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',self.filters_dispatch(),chart='disabled')
        status,stale=self.send('Show yield by sector for 2025.',self.dispatch,pending_draft)
        self.assertEqual(status,200,stale)
        self.assertEqual(stale['analysis_status'],'clarification',stale)
        replacement['tables']['receipts']['columns']['amount_eur']['unit']=self.assertion('CAD')
        self.replace('first',self.dispatch,replacement)
        status,events=self.request('POST','/chat/clarification/stream',{'project_id':'first',
            'clarification_id':stale['id'],'option_id':'run_report'})
        self.assertEqual(status,200,events)
        self.assertEqual(events[-1]['status_code'],409,events[-1])
        self.assertIn('context changed',events[-1]['error'].lower())
        self.assertFalse(any(item['id']==stale['id'] for item in self.saved()))

    def test_sibling_child_fanout_is_rejected_before_any_publication(self):
        tables=self.dispatch_tables
        draft=self.draft(self.dispatch,tables,'amount_eur','sector',self.filters_dispatch(),
                         source_tables=('receipts','settlements','territories','service_fees'))
        # Independent SQL is intentionally shown to quantify the unsafe join.
        self.assertEqual(self.independent(self.dispatch_path,"""
            SELECT t.sector,SUM(r.amount_eur) FROM receipts r JOIN settlements s USING(settlement_id)
            JOIN territories t USING(territory_id) JOIN service_fees f USING(settlement_id)
            WHERE s.settlement_year=2025 AND s.state='cleared' GROUP BY t.sector ORDER BY t.sector"""),
            [('North',240),('South',150)])
        status,response=self.send('Show yield by sector for 2025.',self.dispatch,draft)
        self.assertEqual(status,200,response)
        self.assertNotEqual(response.get('analysis_status'),'complete',response)
        self.assertFalse(response.get('analysis_package',{}).get('tables'))
        self.assertFalse(response.get('analysis_package',{}).get('charts'))
        self.assertFalse(self.saved())

    def test_population_loss_is_reported_for_matched_only_and_never_silently_dropped(self):
        event=f"{self.population['id']}::events"
        area=f"{self.population['id']}::areas"
        self.assertEqual(self.independent(self.population_path,
            'SELECT event_id,area_id,amount FROM events ORDER BY event_id'),
            [(1,1,4),(2,None,5),(3,99,6)])
        self.assertEqual(self.independent(self.population_path,'PRAGMA foreign_key_check'),
            [('events',3,'areas',0)])
        def plan(mode):
            return {'intent':'SIMPLE','analysis_plan':{'source':{'tables':[event,area],
                'join_keys':[{'from_table':event,'from_column':'area_id','to_table':area,'to_column':'area_id'}],
                'population':{'grain_table':event,'mode':mode}},'outputs':[{'id':'area_sum','kind':'aggregation',
                'parameters':{'measures':[{'id':'amount','column':'amount','operation':'sum','label':'Total amount'}],
                              'group_by':['area_name']}}], 'chart_scope':{'preference':'disabled'}}}
        unspecified=plan('retain')
        unspecified['analysis_plan']['source'].pop('population')
        _,dropped=self.send_table('Sum amounts by area for events.',event,unspecified)
        self.assertNotEqual(dropped.get('analysis_status'),'complete',dropped)
        self.assertFalse(dropped.get('analysis_package',{}).get('tables'))
        self.assertFalse(dropped.get('analysis_package',{}).get('charts'))

        matched=plan('matched_only')
        _,response=self.send_table('Sum amounts by area for events with a matching area.',event,matched)
        self.assertEqual(response['analysis_status'],'complete',response)
        result=response['results']
        self.assertEqual(result['data'],[{'area_name':'North','Total amount':4}])
        proof=result['join_evidence']
        self.assertEqual(proof['sources'][event]['eligible'],3)
        self.assertEqual(proof['sources'][event]['joined'],1)
        self.assertEqual(proof['sources'][event]['unmatched'],2)
        self.assertEqual(proof['measures']['Total amount'][event]['count'],1)

        retain=plan('retain')
        _,response=self.send_table('Sum amounts by area and retain all source events, even without an area.',event,retain)
        self.assertEqual(response['analysis_status'],'unsupported',response)
        self.assertFalse(response.get('analysis_package',{}).get('tables'))
        self.assertFalse(response.get('analysis_package',{}).get('charts'))

    def test_database_switch_uses_selected_database_and_opt_in_followups_do_not_guess(self):
        first=self.draft(self.dispatch,self.dispatch_tables,'amount_eur','sector',self.filters_dispatch(),chart='disabled')
        status,pending=self.send('Show yield by sector for 2025.',self.dispatch,first)
        self.assertEqual(status,200,pending)
        result=self.report_from(pending)
        self.assertEqual(result['results']['units'],{'Cleared yield':'EUR'})
        # A database switch is independent, even with the prior successful report in project history.
        second=self.draft(self.production,self.production_tables,'mass_kg','region_name',self.filters_production(),chart='disabled')
        status,pending=self.send('Show yield by region for 2025.',self.production,second)
        self.assertEqual(status,200,pending)
        switched=self.report_from(pending)
        self.assertEqual(switched['results']['units'],{'Usable yield':'kg'})
        self.assertEqual(switched['results']['documented_metric']['database'],self.production['id'])
        self.assertTrue(all(name.startswith(self.production['id']+'::')
                            for name in switched['analysis_plan']['source']['tables']))

        # Neither a new database nor switching back to an older report may
        # implicitly target a report other than the last successful result.
        for database in (self.renamed, self.dispatch):
            _, stopped = self.send('Show the same breakdown for 2024.', database, replies=[])
            self.assertEqual(stopped['analysis_status'], 'clarification', stopped)
            self.model.assert_not_called()
        self.assertEqual(len(self.saved()), 2)

    def _year_baseline(self, year=2025):
        draft = self.draft(self.dispatch, self.dispatch_tables, 'amount_eur', 'sector',
                           self.filters_dispatch(year))
        status, pending = self.send(f'Show yield by sector for {year} with a chart.', self.dispatch, draft)
        self.assertEqual(status, 200, pending)
        return self.report_from(pending)

    def _check_year_followup(self, question):
        baseline = self._year_baseline()
        status, pending = self.send(question, self.dispatch, replies=[])
        self.assertEqual(status, 200, pending)
        self.model.assert_not_called()
        result = self.report_from(pending)
        self.assertEqual(result['analysis_status'], 'complete', result)
        expected = self.independent(self.dispatch_path, """
            SELECT r.receipt_id,t.sector,r.amount_eur FROM receipts r
            JOIN settlements s USING(settlement_id) JOIN territories t USING(territory_id)
            WHERE s.settlement_year=2024 AND s.state='cleared' ORDER BY r.receipt_id
        """)
        self.assertEqual(expected, [(104, 'North', 900)])
        self.assertEqual(baseline['results']['data'], [
            {'sector':'North','Cleared yield':120}, {'sector':'South','Cleared yield':75}])
        self.assertEqual(result['results']['data'], [{'sector':'North','Cleared yield':900}])
        prior = baseline['analysis_plan']
        prior['outputs'][0]['parameters']['filters'][0]['value'] = 2024
        self.assertEqual(result['analysis_plan'], prior)
        self.assertEqual(result['results']['units'], {'Cleared yield':'EUR'})
        self.assertEqual(len(result['analysis_package']['charts']), 1)
        saved = next(item for item in self.saved() if item['id'] == result['id'])
        self.assertEqual(saved['analysisPackage'], result['analysis_package'])
        self.assertEqual(saved['datasetContext']['datasets'][self.dispatch['id']], self.dispatch_revision)

    def test_explicit_database_year_followup(self):
        self._check_year_followup('Change that year to 2024.')

    def test_implied_database_year_followup(self):
        self._check_year_followup('Show the same breakdown for 2024.')

    def test_ambiguous_database_year_followup_stops(self):
        self._year_baseline()
        self._year_baseline(2024)
        _, stopped = self.send('Change that year to 2023.', self.dispatch, replies=[])
        self.assertEqual(stopped['analysis_status'], 'clarification', stopped)
        self.model.assert_not_called()
        self.assertEqual(len(self.saved()), 2)

    def test_stale_database_year_followup_stops(self):
        self._year_baseline()
        replacement = self.dispatch_context()
        replacement['tables']['receipts']['columns']['amount_eur']['unit'] = self.assertion('GBP')
        self.replace('first', self.dispatch, replacement)
        status, stopped = self.send('Show the same breakdown for 2024.', self.dispatch, replies=[])
        self.assertEqual(status, 409, stopped)
        self.model.assert_not_called()
        self.assertEqual(len(self.saved()), 1)

    def test_prepared_choice_unsupported_metric_and_explicit_column(self):
        source={'tables':[f"{self.choices['id']}::invoices"]}
        draft={'intent':'SIMPLE','analysis_plan':{'source':source,'outputs':[{'id':'amount','kind':'aggregation',
            'parameters':{'measures':[{'id':'value','column':'gross_value','operation':'sum','label':'Amount'}]}}],
            'chart_scope':{'preference':'disabled'}}}
        status,pending=self.send('Show amount.',self.choices,draft)
        self.assertEqual(status,200,pending)
        self.assertEqual(pending['analysis_status'],'clarification',pending)
        self.assertFalse(pending.get('analysis_package',{}).get('tables'))
        self.assertIn('Billed amount',pending['content'])
        self.assertIn('Net amount',pending['content'])
        completed=self.choose(pending,'net_amount')['result']
        self.assertEqual(completed['analysis_status'],'complete',completed)
        self.assertEqual(completed['results']['data'],[{'Net amount':55.0}])

        unsupported={'intent':'SIMPLE','unsupported_reason':'The documented weighted yield requires an unsupported weighted ratio.'}
        status,result=self.send('Show weighted yield by sector.',self.dispatch,unsupported)
        self.assertEqual(status,200,result)
        self.assertEqual(result['analysis_status'],'unsupported',result)
        self.assertFalse(result.get('analysis_package',{}).get('tables'))

        explicit_table=f"{self.explicit['id']}::observations"
        explicit={'intent':'SIMPLE','analysis_plan':{'source':{'tables':[explicit_table]},'outputs':[{'id':'freight','kind':'aggregation',
            'parameters':{'measures':[{'id':'freight_sum','column':'measure_ticks','operation':'sum','label':'Tick total'}]}}],
            'chart_scope':{'preference':'disabled'}}}
        with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(explicit)) as model:
            status,result=self.request('POST','/chat/message',{'project_id':'first','dataset_id':explicit_table,
                'message':'sum measure_ticks'})
        self.assertEqual(status,200,result)
        self.assertEqual(result.get('analysis_status'),'complete',result)
        self.assertEqual(result['results']['data'],[{'Tick total':5}])
        self.assertNotIn('Tick total',result['results'].get('units',{}))
        model.assert_called_once()
