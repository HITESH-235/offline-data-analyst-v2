"""Normal chat, live SQLite constraints, and independent source-identity oracles."""
import copy
import hashlib
import json
import sqlite3
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analysis.operations import execute, matches
from app.analysis.correlation import validate_python_correlation
from app.api.v1.chat import process_chat_message
from app.api.v1.projects import list_saved_analyses
from app.models.chat import ChatRequest
from app.models.project import DBProject
from app.sandbox.runner import SandboxRunner
from app.sandbox.structured_outputs import verify_exports
from app.services.analysis_package import OutputAccumulator
from app.services.dataset_manager import DatasetManager
from app.services.metadata_service import MetadataService
from app.storage.sqlite.session import Base
from test_catalog_neutrality import Offline

METERS = """
CREATE TABLE sites(region TEXT, code INTEGER, district TEXT, threshold INTEGER, PRIMARY KEY(region,code));
CREATE TABLE meters(id INTEGER PRIMARY KEY, region TEXT, site INTEGER, fallback_region TEXT,
 fallback_site INTEGER, recorded TEXT, amount INTEGER, quality TEXT,
 FOREIGN KEY(region,site) REFERENCES sites(region,code),
 FOREIGN KEY(fallback_region,fallback_site) REFERENCES sites(region,code));
CREATE TABLE detached(id INTEGER PRIMARY KEY);
INSERT INTO sites VALUES ('NW',1,'North',8),('NW',2,'North annex',20),('SE',1,'South',8);
INSERT INTO meters VALUES
 (1,'NW',1,'SE',1,'2025-01-02',10,'ok'), (2,'NW',1,'SE',1,'2025-01-03',10,'ok'),
 (3,NULL,1,'SE',1,'2025-01-04',90,'ok'), (4,'NW',99,'SE',1,'2025-01-05',80,'ok'),
 (5,'SE',1,'NW',1,'2025-02-01',25,'ok'), (6,'NW',1,'NW',1,'2025-02-01',NULL,'ok'),
 (7,'SE',99,'SE',1,'2025-03-01',70,'ignored'), (8,'NW',99,'SE',1,'2024-01-02',50,'ok');
"""
CIRCULATION = """
CREATE TABLE sectors(code INTEGER PRIMARY KEY, area TEXT);
CREATE TABLE collections(code INTEGER PRIMARY KEY, sector INTEGER REFERENCES sectors(code));
CREATE TABLE deposits(id INTEGER PRIMARY KEY, ref INTEGER REFERENCES collections(code), hours INTEGER);
CREATE TABLE tags(id INTEGER PRIMARY KEY, ref INTEGER REFERENCES collections(code));
INSERT INTO sectors VALUES (5,'Left'),(6,'Right');
INSERT INTO collections VALUES (10,5),(11,6),(12,6);
INSERT INTO deposits VALUES (21,10,7),(22,10,7),(23,11,4);
INSERT INTO tags VALUES (31,10),(32,10),(33,11);
"""

def edge(db, child, fk, parent, key):
    return dict(from_table=f'{db}::{child}',from_column=fk,to_table=f'{db}::{parent}',to_column=key)


METER = 'energy.sqlite::meters'
SITE = 'energy.sqlite::sites'
METER_KEYS = [edge('energy.sqlite','meters',child,'sites',parent)
              for child,parent in [('region','region'),('site','code')]]
BACKUP_KEYS = [edge('energy.sqlite','meters',child,'sites',parent)
               for child,parent in [('fallback_region','region'),('fallback_site','code')]]
DEPOSIT = 'circulation.sqlite::deposits'
COLLECTION = 'circulation.sqlite::collections'
SECTOR = 'circulation.sqlite::sectors'
DEPOSIT_KEYS = [edge('circulation.sqlite','deposits','ref','collections','code'),
                edge('circulation.sqlite','collections','sector','sectors','code')]
METER_WHERE = "m.quality='ok' AND m.recorded >= '2025-01-01'"
METER_JOIN = 'FROM meters m JOIN sites s ON s.region=m.region AND s.code=m.site'
METER_PARAMS = {'group_by':['district'],'filters':[{'column':'quality','operator':'==','value':'ok'},
                                                 {'column':'recorded','operator':'>=','value':'2025-01-01'}],
                'measures':[{'id':'total','column':'amount','operation':'sum','label':'Amount'}]}

def digest(ids):
    # INTEGER PRIMARY KEY identities are SQLite rowids; quote(rowid) is decimal text.
    rows=sorted(str(ident) for ident in ids)
    return hashlib.sha256(''.join(json.dumps([row],separators=(',',':'))+'\n' for row in rows).encode()).hexdigest()


class SharedJoinCorrectness(Offline):
    def setUp(self):
        super().setUp()
        for db, sql in [('energy.sqlite',METERS),('circulation.sqlite',CIRCULATION)]:
            with sqlite3.connect(self.root/db) as connection:
                connection.executescript(sql)
        for name in ('energy.sqlite','circulation.sqlite'):
            with sqlite3.connect(self.root/name) as db:
                for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                    full=f'{name}::{table}'
                    profile={'dataset_id':full,'columns':[row[1] for row in db.execute('SELECT * FROM pragma_table_info(?)',(table,))]}
                    self.profiles[full]=self.catalog['tables'][full]=profile
        self.catalog['relationships']=MetadataService.generate_catalog_index()['relationships']
        self.engine=create_engine('sqlite:///'+str(self.root/'chat.sqlite'))
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(DBProject(id='audit',name='M1'))
            db.commit()

    def send(self, tables, keys, parameters, *, mode=None, grain=None, kind='aggregation', override=False, chart='required', calls=1):
        source={'tables':tables,'join_keys':keys}
        if mode:source['population']={'mode':mode,'grain_table':grain or tables[0]}
        output={'id':'join','kind':kind,'parameters':parameters}
        if override:output['source']=source
        draft={'intent':'SIMPLE','analysis_plan':{'source':{'tables':[tables[0]]} if override else source,
            'outputs':[output],'chart_scope':{'preference':chart}}}
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(draft)) as planner:
            result, _=process_chat_message(ChatRequest(project_id='audit',dataset_id=tables[0],
                message='Run the requested calculation.',authorized_analysis=draft['analysis_plan']),db,lambda _:None)
        self.assertEqual(planner.call_count,calls)
        return result

    def assert_rejected(self, result, message):
        self.assertIn(result['analysis_status'], {'unsupported','incomplete','failed'})
        self.assertIn(message,result['content'])
        self.assertFalse(result.get('analysis_package',{}).get('charts'))
        self.assertFalse(result.get('analysis_package',{}).get('tables'))

    def test_discovery_preserves_composite_pairs_and_rejects_partial_mixed_and_disconnected(self):
        relations=[r for r in self.catalog['relationships'] if r['from_table']==METER]
        self.assertEqual(len(relations),2)
        self.assertIn({'from_table':METER,'to_table':SITE,'column_pairs':[
            {'from_column':'region','to_column':'region'}, {'from_column':'site','to_column':'code'}]}, relations)
        for keys in [METER_KEYS[:1],[METER_KEYS[0],BACKUP_KEYS[1]],METER_KEYS+BACKUP_KEYS]:
            with self.subTest(keys=keys):
                self.assert_rejected(self.send([METER,SITE],keys,METER_PARAMS),'one complete, unambiguous')
        self.assert_rejected(self.send([METER,SITE,'energy.sqlite::detached'],METER_KEYS,METER_PARAMS),'connected path')
        with Session(self.engine) as db:
            self.assertEqual(list_saved_analyses('audit',db), [])

    def test_multiple_complete_constraints_are_selected_individually_and_never_inferred(self):
        backup=self.send([METER,SITE],BACKUP_KEYS,METER_PARAMS)
        self.assertEqual(backup['analysis_status'],'complete',backup['content'])
        with sqlite3.connect(self.root/'energy.sqlite') as db:
            expected=db.execute('SELECT s.district,SUM(m.amount) FROM meters m JOIN sites s '
                                'ON s.region=m.fallback_region AND s.code=m.fallback_site '
                                f'WHERE {METER_WHERE} GROUP BY s.district ORDER BY s.district').fetchall()
        self.assertEqual([tuple(row.values()) for row in backup['results']['data']],expected)
        self.assert_rejected(self.send([METER,SITE],[],METER_PARAMS),'connected path')
        with sqlite3.connect(self.root/'energy.sqlite') as db:
            db.executescript('''
                CREATE TABLE twins(a TEXT,b INT,value INT,
                  FOREIGN KEY(a,b) REFERENCES sites(region,code),FOREIGN KEY(a,b) REFERENCES sites(region,code));
            ''')
        twins='energy.sqlite::twins'
        self.profiles[twins]=self.catalog['tables'][twins]={'columns':['a','b','value']}
        keys=[edge('energy.sqlite','twins',a,'sites',b) for a,b in [('a','region'),('b','code')]]
        params={'measures':[{'id':'total','column':'value','operation':'sum','label':'Total'}]}
        self.assert_rejected(self.send([twins,SITE],keys,params,chart='disabled'),'unambiguous')

    def test_matched_only_reports_exact_eligible_excluded_and_contributing_rows(self):
        for mode in [None,'retain']:
            self.assert_rejected(self.send([METER,SITE],METER_KEYS,METER_PARAMS,mode=mode),'drop 2 eligible')
        result=self.send([METER,SITE],METER_KEYS[::-1],METER_PARAMS,mode='matched_only',override=True)
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        with sqlite3.connect(self.root/'energy.sqlite') as db:
            sql_ids=lambda sql:[row[0] for row in db.execute(sql)]
            eligible=sql_ids(f'SELECT m.id FROM meters m WHERE {METER_WHERE}')
            joined=sql_ids(f'SELECT m.id {METER_JOIN} WHERE {METER_WHERE}')
            missing=sql_ids(f'SELECT m.id FROM meters m WHERE {METER_WHERE} AND NOT EXISTS '
                            '(SELECT 1 FROM sites s WHERE s.region=m.region AND s.code=m.site)')
            contributing=sql_ids(f'SELECT m.id {METER_JOIN} WHERE {METER_WHERE} AND m.amount IS NOT NULL')
            oracle=db.execute(f'SELECT s.district,SUM(m.amount) {METER_JOIN} WHERE {METER_WHERE}'
                              ' GROUP BY s.district ORDER BY s.district').fetchall()
        self.assertEqual((eligible,joined,missing,contributing),([1,2,3,4,5,6],[1,2,5,6],[3,4],[1,2,5]))
        native=result['results']
        self.assertEqual([tuple(row.values()) for row in native['data']],oracle)
        report=native['join_evidence']
        source=report['sources'][METER]
        self.assertEqual((source['eligible'],source['joined'],source['unmatched']),(6,4,2))
        self.assertEqual(source['eligible_sha256'],digest(eligible))
        self.assertEqual(source['joined_sha256'],digest(joined))
        self.assertEqual(source['unmatched_sha256'],digest(missing))
        self.assertEqual(report['measures']['Amount'][METER],{'count':3,'sha256':digest(contributing)})
        self.assertEqual(report['relationships'][0]['column_pairs'], [
            {'from_column':'region','to_column':'region'}, {'from_column':'site','to_column':'code'}])
        pack=result['analysis_package']
        self.assertEqual(pack['tables'][0]['source']['population'],{'mode':'matched_only','grain_table':METER})
        self.assertIn('Matched-only join excluded **2**',result['content'])
        self.assertEqual(pack['charts'][0]['table_id'],'join')
        tampered=copy.deepcopy(native)
        tampered['join_evidence']['sources'][METER]['unmatched']=0
        self.assertFalse(matches('aggregation',pack['tables'][0]['parameters'],tampered))
        with Session(self.engine) as db:
            saved,=list_saved_analyses('audit',db)
        self.assertEqual(saved['analysisPackage'],pack)

    def test_multihop_join_matches_sql_and_rejects_fanout(self):
        params={'group_by':['area'],'measures':[{'id':'sum','column':'hours','operation':'sum','label':'Hours'}]}
        normal=self.send([DEPOSIT,COLLECTION,SECTOR],DEPOSIT_KEYS,params)
        self.assertEqual(normal['analysis_status'],'complete',normal['content'])
        with sqlite3.connect(self.root/'circulation.sqlite') as db:
            expected=db.execute('SELECT area,SUM(hours) FROM deposits JOIN collections ON collections.code=deposits.ref '
                                'JOIN sectors ON sectors.code=collections.sector GROUP BY area ORDER BY area').fetchall()
            inflated=db.execute('SELECT SUM(hours) FROM deposits JOIN tags USING (ref)').fetchone()[0]
        self.assertEqual(expected,[('Left',14),('Right',4)])
        self.assertEqual(inflated,32)
        native=normal['results']
        self.assertEqual([tuple(row.values()) for row in native['data']],expected)
        self.assertEqual(native['join_evidence']['measures']['Hours'][DEPOSIT],{'count':3,'sha256':digest([21,22,23])})
        extra=edge('circulation.sqlite','tags','ref','collections','code')
        self.assert_rejected(self.send([DEPOSIT,COLLECTION,SECTOR,'circulation.sqlite::tags'],
                                       DEPOSIT_KEYS+[extra],params),'repeats contributing rows')
        with Session(self.engine) as db:
            saved,=list_saved_analyses('audit',db)
        self.assertEqual(saved['analysisPackage'],normal['analysis_package'])

    def test_joined_calendar_row_count_and_comparison_use_declared_grain(self):
        params=dict(date_column='recorded',years=[2025],grain='month',metric={'name':'Readings','aggregation':'count'},
                    filters=[{'column':'quality','operator':'==','value':'ok'}])
        self.assert_rejected(self.send([METER,SITE],METER_KEYS,params,kind='calendar_aggregate'),'drop')
        result=self.send([METER,SITE],METER_KEYS,params,mode='matched_only',kind='calendar_aggregate')
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        self.assertEqual([row['Readings'] for row in result['results']['data'][:3]],[2,2,0])
        self.assertEqual(result['results']['join_evidence']['measures']['Readings'][METER],
                         {'count':4,'sha256':digest([1,2,5,6])})
        summed = {**params, 'metric': {'name':'Amount','aggregation':'sum','expression':{'column':'amount'}}}
        self.assert_rejected(self.send([METER,SITE],METER_KEYS,summed,mode='matched_only',kind='calendar_aggregate'),
                             'missing or non-finite')
        summed['filters'] = [*params['filters'],{'column':'amount','operator':'>=','value':0}]
        result=self.send([METER,SITE],METER_KEYS,summed,mode='matched_only',kind='calendar_aggregate')
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        self.assertEqual([row['Amount'] for row in result['results']['data'][:3]],[20,25,0])
        self.assertEqual(result['results']['join_evidence']['measures']['Amount'][METER],
                         {'count':3,'sha256':digest([1,2,5])})
        params['category_column']='district'
        self.assert_rejected(self.send([METER,SITE],METER_KEYS,params,mode='matched_only',kind='calendar_aggregate',calls=2),
                             'one source table')
        comparison={'column':'amount','value_column':'threshold','operator':'>',
                    'eligibility_filters':METER_PARAMS['filters']}
        result=self.send([METER,SITE],METER_KEYS,comparison,mode='matched_only',kind='comparison_summary',chart='disabled')
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        self.assertEqual(result['results']['join_evidence']['measures']['comparable'][METER],
                         {'count':3,'sha256':digest([1,2,5])})

    def test_staged_entity_comparison_reads_one_snapshot_and_retains_unobserved_parent(self):
        dbname='staged.sqlite'
        with sqlite3.connect(self.root/dbname) as db:
            db.executescript("""
                CREATE TABLE units(key INTEGER PRIMARY KEY,actual INTEGER,threshold INTEGER);
                CREATE TABLE samples(id INTEGER PRIMARY KEY,unit INTEGER REFERENCES units(key),score INTEGER);
                INSERT INTO units VALUES(1,10,5),(2,2,5),(3,10,5);
                INSERT INTO samples VALUES(1,1,7),(2,1,7),(3,2,4);
            """)
            expected=db.execute("""
                WITH scores AS (SELECT unit,AVG(score) AS score FROM samples GROUP BY unit)
                SELECT actual>threshold,COUNT(*),COUNT(score),AVG(score)
                FROM units LEFT JOIN scores ON unit=key
                GROUP BY actual>threshold ORDER BY actual>threshold DESC
            """).fetchall()
        parent,child=(f'{dbname}::{table}' for table in ('units','samples'))
        for name, columns in [(parent,['key','actual','threshold']),(child,['id','unit','score'])]:
            self.profiles[name]=self.catalog['tables'][name]={'columns':columns}
        keys=[edge(dbname,'samples','unit','units','key')]
        self.catalog['relationships']+=keys
        params={'population_table':parent,'observations_table':child,'entity_key':'key','observation_key':'unit',
                'measurement':{'name':'Score','aggregation':'mean','expression':{'column':'score'}},
                'comparison':{'column':'actual','value_column':'threshold','operator':'>','value_type':'number'}}
        result=self.send([parent,child],keys,params,kind='entity_comparison',chart='disabled')
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        audit=result['results']['entity_audit']
        self.assertEqual(audit['population_count'],3)
        self.assertEqual(audit['missing_record_count'],1)
        actual=[(int(g['classification']=='Matched'),g['comparable_count'],g['contributing_count'],g['mean'])
                for g in audit['groups']]
        self.assertEqual(actual,expected)

    def test_mixed_storage_groups_stop_and_typed_filters_use_exact_source_values(self):
        name = 'storage.sqlite'
        parent, child = (f'{name}::{table}' for table in ('locations', 'readings'))
        large = 9_223_372_036_854_775_807
        with sqlite3.connect(self.root / name) as sql:
            sql.executescript(f"""
                CREATE TABLE locations(code INTEGER PRIMARY KEY);
                CREATE TABLE readings(id INTEGER PRIMARY KEY, ref INTEGER REFERENCES locations(code),
                  category, exact_id INTEGER, amount INTEGER);
                INSERT INTO locations VALUES(1);
                INSERT INTO readings VALUES
                  (1,1,1,{large},7),(2,1,'1',NULL,13),(3,99,'1',NULL,17),(4,99,NULL,NULL,23);
            """)
            groups = sql.execute("""
                SELECT typeof(category), category, SUM(amount) FROM readings JOIN locations ON ref=code
                GROUP BY typeof(category), category ORDER BY typeof(category)
            """).fetchall()
            eligible = {kind: [row[0] for row in sql.execute(
                'SELECT id FROM readings WHERE typeof(category)=? AND category=?', (kind, value))]
                for kind, value in [('integer', 1), ('text', '1')]}
        self.assertEqual(groups, [('integer', 1, 7), ('text', '1', 13)])
        self.assertEqual(eligible, {'integer': [1], 'text': [2, 3]})
        keys = [edge(name, 'readings', 'ref', 'locations', 'code')]
        self.register_sources(keys, {parent: ['code'], child: ['id', 'ref', 'category', 'exact_id', 'amount']})
        params = {'measures': [{'id':'total', 'column':'amount', 'operation':'sum', 'label':'Total'}]}
        grouped = self.send([child, parent], keys, {**params, 'group_by':['category']}, mode='matched_only')
        self.assert_rejected(grouped, 'mixed SQLite storage types')
        with Session(self.engine) as db:
            self.assertEqual(list_saved_analyses('audit', db), [])

        snapshot = DatasetManager.load_joined_snapshot([child, parent], keys)
        for raw in (snapshot.frame, snapshot.source_frames[child]):
            values = raw.set_index('id')
            self.assertIs(type(values.loc[1, 'category']), int)
            self.assertIs(type(values.loc[2, 'category']), str)
            self.assertEqual(int(values.loc[1, 'exact_id']), large)
            self.assertTrue(values['exact_id'].isna().loc[2])
        self.assertIsNone(snapshot.source_frames[child].set_index('id').loc[4, 'category'])

        for (storage, value, total), kind in zip(groups, ('number', 'string')):
            filtered = {**params, 'filters':[{'column':'category', 'operator':'==',
                                             'value':value, 'value_type':kind}]}
            if kind == 'string':
                self.assert_rejected(self.send([child,parent], keys, filtered, chart='disabled'), 'drop 1 eligible')
            result = self.send([child,parent], keys, filtered,
                               mode='matched_only' if kind == 'string' else 'retain', chart='disabled')
            self.assertEqual(result['analysis_status'], 'complete', result['content'])
            self.assertEqual(result['results']['data'], [{'Total':total}])
            proof = result['results']['join_evidence']['sources'][child]
            self.assertEqual(proof['eligible_sha256'], digest(eligible[storage]))
            self.assertEqual(proof['unmatched_sha256'], digest([3] if kind == 'string' else []))
            package = result['analysis_package']
            with Session(self.engine) as db:
                saved = list_saved_analyses('audit', db)
            self.assertIn(package, [record['analysisPackage'] for record in saved])
            stored = next(record['analysisPackage'] for record in saved if record['analysisPackage'] == package)
            literal = stored['tables'][0]['parameters']['filters'][0]['value']
            self.assertIs(type(literal), type(value))

        # Removing the only matched text value must not change filter semantics
        # when the eligible text source row is still present.
        with sqlite3.connect(self.root / name) as sql:
            sql.execute('DELETE FROM readings WHERE id=2')
        self.assert_rejected(self.send([child, parent], keys, filtered, chart='disabled'), 'drop 1 eligible')
        empty = self.send([child,parent], keys, filtered, mode='matched_only', chart='disabled')
        self.assertEqual(empty['analysis_status'], 'complete', empty['content'])
        self.assertEqual(empty['results']['data'], [{'Total':None}])
        self.assertEqual(empty['results']['join_evidence']['sources'][child]['unmatched_sha256'], digest([3]))

    def test_joined_numeric_predicates_match_exact_sqlite_contributing_rows(self):
        name = 'precise.sqlite'
        parent, child = (f'{name}::{table}' for table in ('bins', 'readings'))
        keys = [edge(name, 'readings', 'ref', 'bins', 'code')]
        self.register_sources(keys, {parent:['code'],
                                     child:['id','ref','integer_value','real_value','amount']})
        boundary = 2**53
        with sqlite3.connect(self.root / name) as sql:
            sql.executescript("""
                CREATE TABLE bins(code INTEGER PRIMARY KEY);
                CREATE TABLE readings(id INTEGER PRIMARY KEY, ref INTEGER REFERENCES bins(code),
                    integer_value INTEGER, real_value REAL, amount INTEGER);
                INSERT INTO bins VALUES(1);
                INSERT INTO readings VALUES
                    (1,1,9007199254740992,9007199254740992.0,7),
                    (2,1,9007199254740993,9007199254740992.0,13),
                    (3,99,9007199254740993,9007199254740992.0,17),
                    (4,1,NULL,9007199254740992.0,19),
                    (5,1,-9007199254740993,-9007199254740992.0,23),
                    (6,1,9223372036854775807,9223372036854775808.0,29),
                    (7,1,42,NULL,31);
            """)
            cases = [
                ('integer_value','==',{'value':float(boundary)},'integer_value=?',(float(boundary),)),
                ('integer_value','!=',{'value':float(boundary)},'integer_value!=?',(float(boundary),)),
                # Send the exact decimal integer token. JSON's shortest
                # spelling of float(2**63) represents a different integer.
                ('integer_value','==',{'value':2**63},'integer_value=?',(float(2**63),)),
                ('real_value','==',{'value':boundary+1},'real_value=?',(boundary+1,)),
                ('integer_value','in',{'value':[boundary+1]},'integer_value IN (?)',(boundary+1,)),
                ('integer_value','in',{'value':[float(boundary),-boundary-1]},
                 'integer_value IN (?,?)',(float(boundary),-boundary-1)),
                ('real_value','in',{'value':[boundary+1,float(-boundary)]},
                 'real_value IN (?,?)',(boundary+1,float(-boundary))),
                ('integer_value','>',{'value':41.5},'integer_value>?',(41.5,)),
                ('integer_value','==',{'value_column':'real_value'},'integer_value=real_value',()),
                ('integer_value','>',{'value_column':'real_value'},'integer_value>real_value',()),
                ('real_value','>',{'value_column':'integer_value'},'real_value>integer_value',()),
            ]
            measure = {'id':'sum','column':'amount','operation':'sum','label':'Amount'}
            for column, operator, operand, expression, values in cases:
                with self.subTest(column=column, operator=operator, operand=operand):
                    eligible = [row[0] for row in sql.execute(f'SELECT id FROM readings WHERE {expression}', values)]
                    rows = sql.execute(f'SELECT id,amount FROM readings JOIN bins ON ref=code WHERE {expression}',
                                       values).fetchall()
                    contributors = [ident for ident, _ in rows]
                    excluded = set(eligible) - set(contributors)
                    predicate = dict(column=column, operator=operator, value_type='number', **operand)
                    params = {'measures':[measure], 'filters':[predicate]}
                    if excluded:
                        self.assert_rejected(self.send([child,parent], keys, params, chart='disabled'), 'drop 1 eligible')
                    result = self.send([child,parent], keys, params, chart='disabled',
                                       mode='matched_only' if excluded else 'retain')
                    self.assertEqual(result['analysis_status'], 'complete', result['content'])
                    native = result['results']
                    self.assertEqual(native['data'], [{'Amount':sum(amount for _, amount in rows) if rows else None}])
                    proof = native['join_evidence']
                    self.assertEqual(proof['sources'][child]['eligible_sha256'], digest(eligible))
                    self.assertEqual(proof['sources'][child]['unmatched_sha256'], digest(excluded))
                    self.assertEqual(proof['measures']['Amount'][child],
                                     {'count':len(contributors), 'sha256':digest(contributors)})

            comparison = {'column':'integer_value','operator':'>','value_column':'real_value','value_type':'number'}
            expected = [row[0] for row in sql.execute('SELECT id FROM readings JOIN bins ON ref=code '
                                                     'WHERE integer_value>real_value')]
        result = self.send([child,parent], keys, comparison, mode='matched_only',
                           kind='comparison_summary', chart='disabled')
        self.assertEqual(result['analysis_status'], 'complete', result['content'])
        self.assertEqual(expected, [2])
        self.assertEqual(result['results']['join_evidence']['measures']['matched'][child],
                         {'count':1, 'sha256':digest(expected)})

    def register_sources(self, keys, columns):
        self.catalog['relationships'] += keys
        for table, names in columns.items():
            self.profiles[table] = self.catalog['tables'][table] = {'columns':names}

    def staged_collation_fixture(self, valid):
        name = 'collation_valid.sqlite' if valid else 'collation_invalid.sqlite'
        parent, child = (f'{name}::{table}' for table in ('basins', 'observations'))
        with sqlite3.connect(self.root / name) as sql:
            sql.executescript(f"""
                CREATE TABLE basins(code TEXT COLLATE NOCASE, actual INTEGER, threshold INTEGER);
                CREATE UNIQUE INDEX basin_code ON basins(code COLLATE {'NOCASE' if valid else 'BINARY'});
                CREATE TABLE observations(id INTEGER PRIMARY KEY, basin TEXT REFERENCES basins(code), amount INTEGER);
                INSERT INTO basins VALUES('A',10,5),('B',3,5),('C',10,5);
                INSERT INTO observations VALUES(1,'A',7),(2,'A',7),(3,'C',NULL);
            """)
            sql.execute('PRAGMA foreign_keys=ON')
            if valid:
                self.assertEqual(sql.execute('PRAGMA foreign_key_check').fetchall(), [])
            else:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'foreign key mismatch'):
                    sql.execute('PRAGMA foreign_key_check').fetchall()
        keys = [edge(name, 'observations', 'basin', 'basins', 'code')]
        self.register_sources(keys, {parent:['code','actual','threshold'], child:['id','basin','amount']})
        return name, parent, child, keys

    def test_staged_rollup_checks_sqlite_parent_collation_and_preserves_unmatched_parents(self):
        for valid in (False, True):
            name, parent, child, keys = self.staged_collation_fixture(valid)
            params = {'parent_table':parent, 'entity_key':'code',
                      'children':[{'table':child, 'foreign_key':'basin', 'column':'amount',
                                   'label':'Amount', 'no_match':'zero', 'missing_amounts':'propagate'}]}
            result = self.send([parent,child], keys, params, kind='entity_rollup')
            if not valid:
                self.assert_rejected(result, 'foreign key mismatch')
                with Session(self.engine) as db:
                    self.assertEqual(list_saved_analyses('audit', db), [])
                continue
            with sqlite3.connect(self.root / name) as sql:
                expected = sql.execute("""
                    SELECT code, CASE WHEN records IS NULL THEN 0 WHEN records=usable THEN total END
                    FROM basins LEFT JOIN (
                        SELECT basin, COUNT(*) records, COUNT(amount) usable, SUM(amount) total
                        FROM observations GROUP BY basin
                    ) ON code=basin ORDER BY code
                """).fetchall()
            self.assertEqual(result['analysis_status'], 'complete', result['content'])
            self.assertEqual(expected, [('A',14), ('B',0), ('C',None)])
            self.assertEqual([tuple(row.values()) for row in result['results']['data']], expected)

    def test_staged_comparison_checks_sqlite_parent_collation_and_preserves_exclusions(self):
        for valid in (False, True):
            name, parent, child, keys = self.staged_collation_fixture(valid)
            params = {'population_table':parent, 'entity_key':'code', 'observations_table':child,
                      'observation_key':'basin',
                      'measurement':{'name':'Mean', 'aggregation':'mean', 'expression':{'column':'amount'}},
                      'comparison':{'column':'actual', 'value_column':'threshold', 'operator':'>',
                                    'value_type':'number'}}
            result = self.send([parent,child], keys, params, kind='entity_comparison')
            if not valid:
                self.assert_rejected(result, 'foreign key mismatch')
                with Session(self.engine) as db:
                    self.assertEqual(list_saved_analyses('audit', db), [])
                continue
            with sqlite3.connect(self.root / name) as sql:
                expected = sql.execute("""
                    SELECT actual>threshold, COUNT(*), COUNT(mean), SUM(records IS NULL),
                           SUM(records IS NOT NULL AND mean IS NULL), AVG(mean)
                    FROM basins LEFT JOIN (
                        SELECT basin, COUNT(*) records, AVG(amount) mean FROM observations GROUP BY basin
                    ) ON code=basin GROUP BY actual>threshold ORDER BY actual>threshold DESC
                """).fetchall()
            self.assertEqual(result['analysis_status'], 'complete', result['content'])
            self.assertEqual(expected, [(1,2,1,0,1,7.0), (0,1,0,1,0,None)])
            audit = result['results']['entity_audit']
            actual = [(int(group['classification']=='Matched'), group['comparable_count'],
                       group['contributing_count'], group['missing_record_count'],
                       group['unusable_measurement_count'], group['mean']) for group in audit['groups']]
            self.assertEqual(actual, expected)

    def test_join_snapshot_stays_consistent_during_a_wal_write(self):
        with sqlite3.connect(self.root/'circulation.sqlite') as db:db.execute('PRAGMA journal_mode=WAL')
        from app.analysis.joined_aggregation import read_join_frame
        changed=False
        def mutate_after_first_read(*args,**kwargs):
            nonlocal changed
            result=read_join_frame(*args,**kwargs)
            if not changed:
                changed=True
                with sqlite3.connect(self.root/'circulation.sqlite') as writer:
                    writer.execute('UPDATE deposits SET hours=999 WHERE id=21')
            return result
        with patch('app.analysis.joined_aggregation.read_join_frame',side_effect=mutate_after_first_read):
            snapshot=DatasetManager.load_joined_snapshot([DEPOSIT,COLLECTION,SECTOR],DEPOSIT_KEYS)
        params={'measures':[{'id':'sum','column':'hours','operation':'sum','label':'Hours'}]}
        self.assertEqual(execute('aggregation',params,snapshot)['data'],[{'Hours':18}])
        with sqlite3.connect(self.root/'circulation.sqlite') as db:
            self.assertEqual(db.execute('SELECT SUM(hours) FROM deposits').fetchone()[0],1010)

    @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
    def test_custom_and_publication_bypasses_reject_even_accurate_joined_values(self):
        snapshot=DatasetManager.load_joined_snapshot([DEPOSIT,COLLECTION,SECTOR],DEPOSIT_KEYS)
        detached=snapshot.frame.copy()
        detached.attrs.clear()
        with patch('app.sandbox.runner.subprocess.Popen') as process:
            result=SandboxRunner.run_code(DEPOSIT,'print(df.shape)',dataframe=detached)
        process.assert_not_called()
        self.assertFalse(result['success'])
        self.assertIn('unbound frames',result['error'])
        with self.assertRaisesRegex(ValueError,'verified single-source'):
            verify_exports([],detached)
        with self.assertRaisesRegex(ValueError,'verified single-source'):
            validate_python_correlation([],detached,{})
        from app.sandbox.source import SingleSourceInput
        bound=SingleSourceInput(DEPOSIT)
        parameters={'date_column':'day','years':[2025],'grain':'month','metric':{'name':'N','aggregation':'count'},
                    'source':{'tables':[DEPOSIT,COLLECTION],'join_keys':DEPOSIT_KEYS[:1]}}
        with self.assertRaisesRegex(ValueError,'contradicts the verified'):
            verify_exports([{'id':'forged','result':{},'plan':{'tool':'calendar_aggregate','parameters':parameters}}],bound)
        with self.assertRaisesRegex(ValueError,'verified join snapshot'):
            execute('calendar_aggregate',parameters,bound.frame)
        from app.analysis_engine import AnalysisEngine
        with self.assertRaisesRegex(ValueError,'selected concrete source'):
            AnalysisEngine.execute_plan(None,DEPOSIT,{'calendar_aggregate':parameters})
        with self.assertRaisesRegex(ValueError,'Custom joined outputs'):
            OutputAccumulator().record('run_code',{}, {'verified_tables':[]},
                                       {'tables':[DEPOSIT,COLLECTION],'join_keys':DEPOSIT_KEYS[:1]},0)
        unproven=execute('aggregation',{'measures':[{'id':'sum','column':'hours','operation':'sum','label':'Hours'}]},detached)
        with self.assertRaisesRegex(ValueError,'population evidence'):
            OutputAccumulator().record('aggregation',{},unproven,
                                       {'tables':[DEPOSIT,COLLECTION],'join_keys':DEPOSIT_KEYS[:1]},0)

    def test_live_join_uses_parent_affinity_instead_of_matching_an_orphan(self):
        dbname='affinity.sqlite'
        with sqlite3.connect(self.root/dbname) as db:
            db.executescript("""
                CREATE TABLE parent(code TEXT PRIMARY KEY);
                CREATE TABLE child(id INTEGER PRIMARY KEY, ref INTEGER REFERENCES parent(code), amount INTEGER);
                INSERT INTO parent VALUES('01');
                INSERT INTO child VALUES(1,1,10);
            """)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall()[0][1],1)
            self.assertEqual(db.execute('SELECT SUM(amount) FROM child JOIN parent ON code=ref').fetchone()[0],10)
        child,parent=(f'{dbname}::{table}' for table in ('child','parent'))
        for name, columns in [(child,['id','ref','amount']),(parent,['code'])]:
            self.profiles[name]=self.catalog['tables'][name]={'columns':columns}
        keys=[edge(dbname,'child','ref','parent','code')]
        params={'measures':[{'id':'m','column':'amount','operation':'sum','label':'Amount'}]}
        self.assert_rejected(self.send([child,parent],keys,params,chart='disabled'),'drop 1 eligible')
        result=self.send([child,parent],keys,params,mode='matched_only',chart='disabled')
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        self.assertEqual(result['results']['data'],[{'Amount':None}])
        self.assertEqual(result['results']['join_evidence']['sources'][child]['unmatched_sha256'],digest([1]))

    def test_olist_importer_guard_remains_additional_to_generic_proof(self):
        from app.services.olist_import import APPLICATION_ID
        dbname='guarded.sqlite'
        with sqlite3.connect(self.root/dbname) as db:
            db.executescript(f'''
                PRAGMA application_id={APPLICATION_ID};
                CREATE TABLE orders(id INTEGER PRIMARY KEY);
                CREATE TABLE order_items(id INTEGER PRIMARY KEY,order_id INTEGER REFERENCES orders(id),amount INTEGER);
                CREATE TABLE order_payments(id INTEGER PRIMARY KEY,order_id INTEGER REFERENCES orders(id),amount INTEGER);
                INSERT INTO orders VALUES(1);
                INSERT INTO order_items VALUES(1,1,4);
                INSERT INTO order_payments VALUES(1,1,5);
            ''')
        tables=[f'{dbname}::{table}' for table in ('order_items','orders','order_payments')]
        keys=[edge(dbname,child,'order_id','orders','id') for child in ('order_items','order_payments')]
        with self.assertRaisesRegex(ValueError,'Olist join would mix'):
            DatasetManager.load_joined_snapshot(tables,keys)
        with sqlite3.connect(self.root/dbname) as db:db.execute('PRAGMA application_id=0')
        snapshot=DatasetManager.load_joined_snapshot(tables,keys)
        params=snapshot.bind('aggregation',{'measures':[{'id':'n','column':'order_payments.amount','operation':'sum','label':'Amount'}]})
        self.assertEqual(execute('aggregation',params,snapshot)['data'],[{'Amount':5}])
