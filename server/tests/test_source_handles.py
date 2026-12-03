import copy
import json
import unittest
from unittest.mock import patch

from app.analysis.relationships import flatten
from app.core.config import settings
from app.llm.source_handles import SourceHandles
from app.analysis.repair_semantics import ConflictingOwnership
from test_m4_generalization import M4GeneralizationTest as M4
from test_shared_join_correctness import METER, SITE, METER_PARAMS


class SourceHandleExpansion(unittest.TestCase):
    def setUp(self):
        self.edge = {'from_table': METER, 'to_table': SITE, 'column_pairs': [
            {'from_column': 'region', 'to_column': 'region'},
            {'from_column': 'site', 'to_column': 'code'},
        ]}
        self.catalog = {'tables': {METER: {}, SITE: {}}, 'relationships': [self.edge]}
        self.handles = SourceHandles(self.catalog, 'relationships')
        self.meter, self.site = self.handles.tables
        self.relationship, = self.handles.edges
        self.source = {'tables': [self.meter, self.site],
                       'relationships': [{'id': self.relationship, 'direction': 'reverse'}]}
        self.draft = {'catalog_ref': self.handles.reference, 'intent': 'SIMPLE', 'analysis_plan': {
            'source': {'tables': [self.meter]}, 'outputs': [
                {'id': 'total', 'source': self.source, 'kind': 'aggregation',
                 'parameters': copy.deepcopy(METER_PARAMS)}]}}

    def test_reverse_whole_composite_and_output_source(self):
        plan = self.handles.expand(self.draft)['analysis_plan']
        self.assertEqual(plan['source']['tables'], [METER])
        keys = plan['outputs'][0]['source']['join_keys']
        self.assertEqual(keys, [dict(from_table=SITE, to_table=METER, from_column=pair['to_column'],
                                    to_column=pair['from_column']) for pair in self.edge['column_pairs']])
        self.source['relationships'][0]['direction'] = 'forward'
        keys = self.handles.expand(self.draft)['analysis_plan']['outputs'][0]['source']['join_keys']
        self.assertEqual(keys, flatten(self.edge))

    def test_optional_echo_does_not_select_catalog_or_change_expansion(self):
        expected = self.handles.expand(self.draft)
        missing = copy.deepcopy(self.draft)
        del missing['catalog_ref']
        self.assertEqual(self.handles.expand(missing), expected)
        self.assertNotIn('catalog_ref', expected)
        for invalid in (None, '', 0, 'old-reference'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConflictingOwnership, 'Stale or invalid'):
                self.handles.expand({**missing, 'catalog_ref': invalid})

    def test_an_old_untagged_first_table_cannot_bind_to_a_new_first_table(self):
        archive = SourceHandles({'tables': {'db::archive': {}}, 'relationships': []}, 'relationships')
        current = SourceHandles({'tables': {'db::current': {}}, 'relationships': []}, 'relationships')
        old_first, = archive.tables
        new_first, = current.tables
        draft = {'intent': 'SIMPLE', 'analysis_plan': {'source': {'tables': [old_first]}}}
        self.assertEqual(archive.expand(draft)['analysis_plan']['source']['tables'], ['db::archive'])
        with self.assertRaisesRegex(ConflictingOwnership, 'table handle'):
            current.expand(draft)
        draft['analysis_plan']['source']['tables'] = [new_first]
        self.assertEqual(current.expand(draft)['analysis_plan']['source']['tables'], ['db::current'])

    def test_stale_relationship_cannot_bind_even_with_current_table_aliases(self):
        current = SourceHandles(self.catalog, 'relationships')
        draft = {'intent': 'SIMPLE', 'analysis_plan': {'source': {
            'tables': list(current.tables),
            'relationships': [{'id': self.relationship, 'direction': 'forward'}]}}}
        with self.assertRaisesRegex(ConflictingOwnership, 'Unknown relationship'):
            current.expand(draft)

    def test_stale_unknown_out_of_scope_and_ambiguous_reject(self):
        with self.assertRaisesRegex(ConflictingOwnership, 'Stale'):
            SourceHandles(self.catalog, 'relationships').expand(self.draft)
        for change, error in [({'tables': [f'@t8_{self.handles.reference}', self.site]}, 'out-of-scope'),
                              ({'tables': [self.site]}, 'outside'),
                              ({'relationships': [{'id': f'@r4_{self.handles.reference}', 'direction': 'reverse'}]}, 'Unknown'),
                              ({'relationships': [{'id': self.relationship, 'direction': 'sideways'}]}, 'invalid')]:
            draft = copy.deepcopy(self.draft)
            del draft['catalog_ref']
            draft['analysis_plan']['outputs'][0]['source'].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ConflictingOwnership, error):
                self.handles.expand(draft)
        self.catalog['relationships'].append(copy.deepcopy(self.edge))
        ambiguous = SourceHandles(self.catalog, 'relationships')
        self.draft['catalog_ref'] = ambiguous.reference
        meter, site = ambiguous.tables
        self.draft['analysis_plan']['source']['tables'] = [meter]
        self.source['tables'] = [meter, site]
        self.source['relationships'][0]['id'] = next(iter(ambiguous.edges))
        with self.assertRaisesRegex(ConflictingOwnership, 'unambiguous'):
            ambiguous.expand(self.draft)


def check_chat(mode, *, echo_reference, repair=False):
    class HandleChat(M4):
        def runTest(self):
            draft = self.draft(self.dispatch, self.dispatch_tables, 'amount_eur', 'sector', self.filters_dispatch())
            catalogs = []
            def response(*, prompt, **kwargs):
                catalog = json.loads(prompt.splitlines()[0].removeprefix('Catalog: '))
                catalogs.append(catalog)
                pending_draft = copy.deepcopy(draft)
                if echo_reference:
                    pending_draft['catalog_ref'] = catalog['catalog_ref']
                if repair and len(catalogs) == 1:
                    pending_draft['analysis_plan']['outputs'][0]['parameters']['measures'][0]['column'] = 'fee_eur'
                src = pending_draft['analysis_plan']['source']
                if mode == 'tables':
                    mapping = {name: alias for alias, name in catalog['table_ids'].items()}
                else:
                    mapping = {f"{self.dispatch['id']}::{name}": alias
                               for alias, name in zip(catalog['tables'], sorted(self.dispatch_tables))}
                    keys = src.pop('join_keys')
                    src['relationships'] = [
                        {'id': next(alias for alias, edge in catalog['relationships'].items()
                                    if edge['from_table'] == mapping[key['from_table']]
                                    and edge['to_table'] == mapping[key['to_table']]), 'direction': 'forward'}
                        for key in keys]
                src['tables'] = [mapping[table] for table in src['tables']]
                return json.dumps(pending_draft)
            with patch.object(settings, 'METRIC_SOURCE_REPRESENTATION', mode):
                self.model.side_effect = response
                status, pending = self.request('POST', '/chat/message', {
                    'project_id': 'first', 'database_id': self.dispatch['id'],
                    'message': 'Show yield by sector for 2025 with a chart.'})
                self.assertEqual(status, 200, pending)
                self.assertEqual(self.model.call_count, 2 if repair else 1)
                if repair:
                    first, second = catalogs
                    self.assertEqual(first, second)
                    self.assertFalse(pending['planner_diagnostics'][0]['accepted'])
                    self.assertTrue(pending['planner_diagnostics'][1]['accepted'])
                result = self.report_from(pending)
                self.assertEqual(result['analysis_status'], 'complete', result)
                self.assertEqual(result['analysis_plan']['source'], draft['analysis_plan']['source'])
                self.assertNotIn('@t', json.dumps(self.saved()))
                self.assertNotIn('catalog_ref', json.dumps(self.saved()))
                self.assertEqual(result['results']['units'], {'Cleared yield': 'EUR'})
                _, pending = self.send('Show the same breakdown for 2024.', self.dispatch, replies=[])
                self.model.assert_not_called()
                second = self.report_from(pending)
                self.assertEqual(second['results']['data'], [{'sector': 'North', 'Cleared yield': 900}])
                self.assertEqual(second['analysis_plan']['source'], result['analysis_plan']['source'])
                # Changing context after the handle plan has been prepared must
                # invalidate the canonical saved action as on the default route.
                self.model.side_effect = response
                _, stale = self.request('POST', '/chat/message', {
                    'project_id': 'first', 'database_id': self.dispatch['id'],
                    'message': 'Show yield by sector for 2025 with a chart.'})
                self.assertEqual(stale['analysis_status'], 'clarification', stale)
                replacement = self.dispatch_context()
                replacement['purpose'] = self.assertion('Revised synthetic ledger description')
                self.replace('first', self.dispatch, replacement)
                stopped = self.choose(stale, 'run_report')
                self.assertNotEqual(stopped.get('result', {}).get('analysis_status'), 'complete')
                self.assertEqual(len(self.saved()), 2)
                _, rejected = self.send('Show yield by sector for 2025 with a chart.', self.dispatch,
                    draft={'catalog_ref': 'old', 'intent': 'SIMPLE', 'analysis_plan': {
                        'source': {'tables': ['@t0']}, 'outputs': []}})
                self.model.assert_called_once()
                self.assertEqual(rejected['analysis_status'], 'incomplete')
                self.assertEqual(rejected['planner_diagnostics'][0]['output'], '[experimental draft withheld]')
                self.assertNotIn('@t0', json.dumps(rejected))
                self.assertEqual(len(self.saved()), 2)



    test = HandleChat()
    test.debug()


class SourceHandlePersistence(unittest.TestCase):
    def test_tables_with_matching_echo(self):
        check_chat('tables', echo_reference=True)

    def test_relationships_without_echo(self):
        check_chat('relationships', echo_reference=False)

    def test_bounded_repair_uses_the_same_namespaced_catalog(self):
        check_chat('relationships', echo_reference=False, repair=True)
