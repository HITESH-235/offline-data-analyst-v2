"""Request-local wire references for the opt-in documented-metric planner."""
from copy import deepcopy
import secrets
import re

from app.analysis.relationships import flatten
from app.analysis.repair_semantics import ConflictingOwnership


_HANDLE = re.compile(r'(?<!\w)@[tr][0-9]+(?:_[A-Za-z0-9_-]{16})?(?![\w-])')


class SourceHandles:
    def __init__(self, catalog, mode):
        self.mode = mode
        self.reference = secrets.token_urlsafe(12)
        self.tables = {f'@t{i}_{self.reference}': table for i, table in enumerate(sorted(catalog['tables']))}
        self.edges = {f'@r{i}_{self.reference}': deepcopy(edge) for i, edge in enumerate(catalog['relationships'])
                      if edge['from_table'] in self.tables.values()
                      and edge['to_table'] in self.tables.values()}

    def prompt_catalog(self, catalog):
        names = {table: handle for handle, table in self.tables.items()}
        result = {'catalog_ref': self.reference,
                  'tables': {handle: catalog['tables'][table] for handle, table in self.tables.items()}}
        if self.mode == 'tables':
            result['table_ids'] = self.tables
            result['relationships'] = list(self.edges.values())
        else:
            result['relationships'] = {
                handle: {**edge, 'from_table': names[edge['from_table']], 'to_table': names[edge['to_table']]}
                for handle, edge in self.edges.items()
            }
        return result

    @property
    def instruction(self):
        common = (' Copy complete table handles exactly, including their suffix, in source.tables and '
                  'population.grain_table, including output-specific sources. Refer to columns by their catalog '
                  'column names, qualifying with a table handle if needed. ')
        if self.mode == 'tables':
            return common + 'In join_keys use exact canonical table IDs from table_ids, and every ordered column pair.'
        return common + ('Replace join_keys with source.relationships:[{id,direction:"forward"|"reverse"}]. '
                         'Copy one complete relationship handle per whole constraint. Forward follows from_table to to_table; '
                         'reverse swaps endpoints, preserving pair order. Do not send join_keys.')

    @staticmethod
    def reject(message):
        raise ConflictingOwnership('$.analysis_plan.source', message)

    def table(self, handle):
        if not isinstance(handle, str) or handle not in self.tables:
            self.reject('Unknown or out-of-scope table handle.')
        return self.tables[handle]

    def expand_source(self, source):
        if not isinstance(source, dict) or not isinstance(source.get('tables'), list):
            self.reject('A handle source requires a table list.')
        source['tables'] = [self.table(handle) for handle in source['tables']]
        population = source.get('population')
        if isinstance(population, dict) and 'grain_table' in population:
            population['grain_table'] = self.table(population['grain_table'])
        if self.mode == 'tables':
            if 'relationships' in source:
                self.reject('Table-only handles require canonical join_keys.')
            joins = source.get('join_keys') or []
            if not isinstance(joins, list):
                self.reject('Canonical join keys must be a list.')
            for key in joins:
                if (not isinstance(key, dict) or key.get('from_table') not in source['tables']
                        or key.get('to_table') not in source['tables']):
                    self.reject('Join endpoints must be canonical IDs of selected tables.')
            return
        if 'join_keys' in source:
            self.reject('Relationship handles cannot be mixed with explicit join keys.')
        references = source.pop('relationships', [])
        if not isinstance(references, list):
            self.reject('Relationship handles must be listed with explicit directions.')
        keys = []
        for ref in references:
            if (not isinstance(ref, dict) or set(ref) != {'id', 'direction'}
                    or not isinstance(ref['id'], str) or ref['id'] not in self.edges
                    or ref['direction'] not in ('forward', 'reverse')):
                self.reject('Unknown relationship handle or invalid traversal direction.')
            edge = self.edges[ref['id']]
            if edge['from_table'] not in source['tables'] or edge['to_table'] not in source['tables']:
                self.reject('Relationship handle is outside the selected source.')
            # An ID cannot disambiguate duplicate SQLite declarations that the
            # canonical plan would be unable to distinguish.
            signature = self.signature(edge)
            if sum(self.signature(other) == signature for other in self.edges.values()) != 1:
                self.reject('Relationship handle cannot identify an unambiguous constraint.')
            for pair in flatten(edge):
                if ref['direction'] == 'reverse':
                    pair = dict(from_table=pair['to_table'], from_column=pair['to_column'],
                                to_table=pair['from_table'], to_column=pair['from_column'])
                keys.append(pair)
        if keys:
            source['join_keys'] = keys

    @staticmethod
    def signature(edge):
        return frozenset(frozenset(((key['from_table'], key['from_column']),
                                    (key['to_table'], key['to_column']))) for key in flatten(edge))

    def column(self, reference, source):
        if isinstance(reference, str):
            prefix, sep, column = reference.partition('.')
            if sep and prefix in self.tables:
                table = self.table(prefix)
                if table not in source['tables']:
                    self.reject('Column handle is outside its output source.')
                return f'{table}.{column}'
        return reference

    def expand(self, draft):
        result = deepcopy(draft)
        if not isinstance(result, dict):
            return result
        # The planner expands its own synchronous response using the map it
        # used to build the prompt. Each handle carries that map's namespace;
        # an optional echo must agree but does not select a map.
        if 'catalog_ref' in result and result.pop('catalog_ref') != self.reference:
            self.reject('Stale or invalid planner catalog reference.')
        plans = [result['analysis_plan']] if isinstance(result.get('analysis_plan'), dict) else []
        options = result.get('clarification_options')
        if isinstance(options, dict):
            plans.extend(options.values())
        for plan in plans:
            if not isinstance(plan, dict):
                self.reject('Malformed executable plan.')
            self.expand_source(plan.get('source'))
            outputs = plan.get('outputs', [])
            if not isinstance(outputs, list):
                self.reject('Plan outputs must be a list.')
            for output in outputs:
                if not isinstance(output, dict):
                    continue
                source = output.get('source', plan['source'])
                if 'source' in output:
                    self.expand_source(source)
                p = output.get('parameters')
                if output.get('kind') != 'aggregation' or not isinstance(p, dict):
                    continue
                for field in ('group_by', 'sort_by'):
                    if isinstance(p.get(field), list):
                        p[field] = [self.column(value, source) for value in p[field]]
                    elif field in p:
                        p[field] = self.column(p[field], source)
                for items in (p.get('measures'), p.get('filters')):
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        if isinstance(item, dict):
                            for field in ('column', 'value_column'):
                                if field in item:
                                    item[field] = self.column(item[field], source)
        if self.unresolved(result):
            self.reject('Unexpected planner handle outside a supported reference position.')
        return result

    def unresolved(self, value):
        if isinstance(value, dict):
            return any(self.unresolved(key) or self.unresolved(item) for key, item in value.items())
        if isinstance(value, list):
            return any(self.unresolved(item) for item in value)
        # Reserve these spellings on the experimental wire only.
        return isinstance(value, str) and (self.reference in value or _HANDLE.search(value) is not None)
