"""Opt-in M2C. The draft proposes a plan, never the identity of the user's metric."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import math
import re

from fastapi import HTTPException

from app.analysis.joined_aggregation import column_references
from app.analysis.operations import ContractError, predicate_identity, validate_plan
from app.analysis.relationships import select_relationships
from app.analysis.source_units import documented_unit
from app.services.dataset_context import current_snapshot
from app.services.planned_analysis import UnsupportedOperation
from app.services.request_control import checkpoint


class MetricMismatch(ContractError):
    """A type-correct draft conflicts with one independently bound metric."""


_AGGREGATE_LABELS = {
    'sum': 'Sum of',
    'mean': 'Mean of',
    'min': 'Minimum of',
    'max': 'Maximum of',
    'count': 'Count of',
    'count_distinct': 'Distinct count of',
}


def _text(value):
    return ' '.join(value.casefold().strip().split())


def _declared_value_kind(declared_type):
    """Return the value kind implied by a SQLite declaration, when known."""
    value = str(declared_type or '').upper()
    if any(token in value for token in ('INT', 'REAL', 'FLOA', 'DOUB', 'NUM', 'DEC')):
        return 'number'
    if any(token in value for token in ('CHAR', 'CLOB', 'TEXT', 'STRING')):
        return 'string'
    if any(token in value for token in ('DATE', 'TIME')):
        return 'date'
    return None


def _predicate_values_match_kind(value, operator, kind):
    if value is None:
        return operator in ('==', '!=')
    values = value if operator == 'in' and isinstance(value, list) else [value]
    if operator == 'in' and not isinstance(value, list):
        return False
    if any(item is None for item in values):
        return False
    if kind == 'number':
        return all(type(item) is int or type(item) is float and math.isfinite(item)
                   for item in values)
    if kind == 'string':
        return all(isinstance(item, str) for item in values)
    if kind == 'date':
        # Date literals are represented as ISO strings in the existing contract.
        return all(isinstance(item, str) for item in values)
    return True


# Binding vocabulary, not a free-form intent parser. The remaining scope is
# delegated to the planner, typed validation and the existing approval flow.
_PREFIX = r'(?:show(?: me)?|calculate|report|display|plot|give me|what is)'
_SCOPE = r'(?:(?: by | for | in | with | from | as ).+)?[?.!]?'


def _mentioned(question, term, *, qualifiers=True):
    tail = _SCOPE if qualifiers else r'[?.!]?'
    return re.fullmatch(rf'{_PREFIX} (?:the )?{re.escape(_text(term))}{tail}', _text(question)) is not None


class MetricReview:
    def __init__(self, database, table_scope, question, *, reply=None, confirmed=None, scope_plan=None):
        snapshot = current_snapshot()
        self.database, self.table_scope = database, table_scope
        self.question, self.reply = question, reply
        self.confirmed = confirmed
        self.scope_plan = scope_plan
        self.revision = snapshot.evidence()['datasets'].get(database)
        if database not in snapshot.evidence()['datasets']:
            raise HTTPException(404, 'Selected project database was not found.')
        catalog = snapshot.catalog()
        self.tables = {name: entry for name, entry in catalog['tables'].items()
                       if name.split('::', 1)[0] == database and snapshot.source(name) is not None}
        if table_scope is not None and table_scope not in self.tables:
            raise HTTPException(400, 'The explicit table scope must belong to the selected database.')
        self.catalog = {'tables': self.tables, 'relationships': [
            edge for edge in catalog['relationships'] if edge['from_table'] in self.tables and edge['to_table'] in self.tables]}
        doc = snapshot.document(database) or {}
        self.relationship_meanings = [
            edge for edge in doc.get('relationships', []) if edge['meaning']['basis'] != 'unconfirmed_inference']
        self.metrics = {ident: spec for ident, spec in doc.get('metrics', {}).items()
                        if spec['definition']['basis'] != 'unconfirmed_inference'}
        self.candidates = self._candidates(confirmed)
        self.column = self._explicit_column() if not self.candidates and confirmed is None else None

    def _terms(self, ident):
        return (ident, *self.metrics[ident].get('aliases', []))

    def _candidates(self, confirmed):
        if confirmed is not None:
            if confirmed not in self.metrics:
                raise HTTPException(409, 'The stored metric choice is unavailable. Start a fresh request.')
            return [confirmed]
        if self.reply is not None:
            return [ident for ident in self.metrics if _text(self.reply).strip('.!?') in
                    {_text(term) for term in self._terms(ident)}]
        return [ident for ident in self.metrics if any(_mentioned(self.question, term) for term in self._terms(ident))]

    def _explicit_column(self):
        # A literal operation and exact column name may be used without docs.
        match = re.fullmatch(r'(?:please )?(sum|mean|min|max|count distinct|count) ([^?!]+)[?!]?',
                             (self.reply if self.reply is not None else self.question).strip(), re.I)
        if not match:
            return None
        operation, reference = match.groups()
        reference = reference.strip()
        matches = [(table, column) for table, entry in self.tables.items()
                   if self.table_scope is None or table == self.table_scope
                   for column in entry['columns'] if reference in self._references(table, column)]
        if len(matches) == 1:
            table, column = matches[0]
            operation = operation.lower().replace(' ', '_')
            # A literal request can use a documented label only when the
            # definition describes exactly this unrestricted calculation.
            descriptions = [(ident, spec['measure']['label']) for ident, spec in self.metrics.items()
                            if self.database + '::' + spec['table'] == table
                            and spec.get('measure', {}).get('column') == column
                            and spec['measure']['operation'] == operation
                            and not spec.get('required_filters') and spec.get('required_grouping') is None]
            result = {'table': table, 'measure': {'column': column, 'operation': operation}}
            if len(descriptions) == 1:
                result['label_metric_id'], result['measure']['label'] = descriptions[0]
            return result

    def _references(self, table, column):
        return column_references(table, table.split('::', 1)[1], column)

    def _origin(self, source, reference):
        matches = [(table, column) for table in source['tables'] for column in self.tables[table]['columns']
                   if reference in self._references(table, column)]
        return matches[0] if len(matches) == 1 else None

    def _definition(self, ident=None):
        if ident is None and len(self.candidates) == 1:
            ident = self.candidates[0]
        if ident is None:
            return self.column
        spec = self.metrics[ident]
        if not spec.get('measure'):
            raise UnsupportedOperation(f'The documented metric {ident!r} requires an unsupported calculation: '
                                       + spec['unsupported_operation'])
        return {**spec, 'table': self.database + '::' + spec['table'], 'id': ident}

    def planning_context(self):
        catalog = {'tables': {name: {'columns': entry['columns'], 'data_types': entry.get('data_types', {}), **(
            {'documentation': entry['documented_semantics']} if entry.get('documented_semantics') else {})}
            for name, entry in self.tables.items()}, 'relationships': self.catalog['relationships']}
        if self.table_scope is not None:
            catalog['tables'] = {self.table_scope: catalog['tables'][self.table_scope]}
            catalog['relationships'] = []
        # A user-bound candidate can be shown without filling the context with
        # documentation for unrelated metrics. Opaque questions get all definitions.
        ids = self.candidates or self.metrics
        docs = {ident: {key:value for key,value in self.metrics[ident].items() if value or key=='required_grouping'}
                for ident in ids}
        documentation = {'metrics':docs, 'explicit_table_scope':self.table_scope}
        if self.relationship_meanings and self.table_scope is None:
            documentation['relationship_meanings'] = self.relationship_meanings
        if self.scope_plan:
            documentation['locked_scope_plan'] = self.scope_plan
        return catalog, documentation

    def prompt_question(self):
        return self.question if self.reply is None else (
            self.question + '\nUser clarification (keep the original scope): ' + self.reply)

    def technical(self, plan):
        """Validator A precheck using current typed schemas and M1 constraints."""
        sources = [plan['source'], *(out['source'] for out in plan['outputs'] if out.get('source'))]
        for source in sources:
            tables = source['tables']
            if (not set(tables) <= self.tables.keys() or source.get('database') not in (None, self.database)
                    or (self.table_scope is not None and tables != [self.table_scope])):
                raise ContractError('$.analysis_plan.source', 'Use exact table IDs within the selected database and explicit table scope.')
            if len(tables) > 1:
                try:
                    select_relationships(tables, source.get('join_keys', []), self.catalog['relationships'])
                except ValueError as error:
                    raise ContractError('$.analysis_plan.source.join_keys', str(error)) from None
            elif source.get('join_keys') or source.get('population'):
                raise ContractError('$.analysis_plan.source', 'A single source does not accept joins or join population.')
        for out in plan['outputs']:
            if out['kind'] != 'aggregation':
                raise UnsupportedOperation('This opt-in route supports typed single-column aggregations only.')
            source = out.get('source') or plan['source']
            p = out['parameters']
            refs = [*p.get('group_by', []), *(m['column'] for m in p['measures'])]
            refs += [pred[key] for pred in p.get('filters', []) for key in ('column', 'value_column') if pred.get(key)]
            if any(self._origin(source, name) is None for name in refs):
                raise ContractError('$.analysis_plan.outputs', 'Every input column needs an exact, unambiguous source binding.')
            for index, predicate in enumerate(p.get('filters', [])):
                path = f"$.analysis_plan.outputs[{out['id']}].parameters.filters[{index}]"
                origin = self._origin(source, predicate['column'])
                if origin is None:
                    continue  # The exact source binding error above is more useful.
                left_kind = _declared_value_kind(self.tables[origin[0]].get('data_types', {}).get(origin[1]))
                value_type = predicate.get('value_type')
                if 'value_column' in predicate:
                    other = self._origin(source, predicate['value_column'])
                    right_kind = (_declared_value_kind(self.tables[other[0]].get('data_types', {}).get(other[1]))
                                  if other else None)
                    if value_type == 'number' and any(kind not in (None, 'number')
                                                      for kind in (left_kind, right_kind)):
                        raise ContractError(path, 'Numeric column comparisons require numeric source columns.')
                    if value_type == 'date' and any(kind not in (None, 'date', 'string')
                                                    for kind in (left_kind, right_kind)):
                        raise ContractError(path, 'Date comparisons require date-compatible source columns.')
                    if value_type == 'string' or value_type == 'boolean':
                        raise ContractError(path, 'Column comparisons support numeric or date-compatible values only.')
                    if value_type is None and any(kind == 'string' for kind in (left_kind, right_kind)):
                        raise ContractError(path, 'Text columns in a comparison require an explicit date comparison or a supported numeric type.')
                    continue
                expected_type = {'number': 'number', 'string': 'string', 'date': 'date'}.get(left_kind)
                compatible_type = (value_type == expected_type
                                   or expected_type == 'string' and value_type == 'date')
                if value_type is not None and expected_type is not None and not compatible_type:
                    raise ContractError(path, f"Column {origin[1]!r} is declared {self.tables[origin[0]].get('data_types', {}).get(origin[1])}; use a compatible value_type.")
                literal_kind = value_type or expected_type
                if literal_kind in ('number', 'string', 'date') and not _predicate_values_match_kind(
                        predicate.get('value'), predicate['operator'], literal_kind):
                    raise ContractError(path, f"The filter literal type does not match value_type={literal_kind!r}; do not quote or coerce values.")

    def semantic(self, plan, definition):
        """Validator B compares independent authority with the proposed calculation."""
        table, measure = definition['table'], definition['measure']
        label = measure.get('label')
        if label is None:
            operation_label = _AGGREGATE_LABELS.get(measure['operation'])
            if operation_label and measure['column'].strip():
                label = f'{operation_label} {measure["column"]}'
        expected_unit = (None if measure['operation'] in ('count','count_distinct')
                         else documented_unit(self.tables, table, measure['column']))
        evidence = {}
        for out in plan['outputs']:
            source = out.get('source') or plan['source']
            p = out['parameters']
            if len(p['measures']) != 1 or p.get('derived_measures') or p.get('fill_missing'):
                raise MetricMismatch('$.analysis_plan.outputs', 'The documented slice needs exactly one aggregate measure per output.')
            proposed, = p['measures']
            if (self._origin(source, proposed['column']) != (table, measure['column'])
                    or proposed['operation'] != measure['operation'] or proposed.get('divide_by') is not None
                    or proposed.get('unit') not in (None, expected_unit)):
                raise MetricMismatch('$.analysis_plan.outputs', f'Expected {measure["operation"]} of {table}.{measure["column"]}'
                                     f' with documented unit {expected_unit!r} and no conversion.')
            if len(source['tables']) > 1 and source.get('population') not in (None, {'mode':'retain','grain_table':table}):
                raise MetricMismatch('$.analysis_plan.source.population', 'A documented metric must retain its contributing source rows.')
            actual = [self._predicate(source, pred) for pred in p.get('filters', [])]
            required = [self._predicate({'tables':[table]}, pred) for pred in definition.get('required_filters', [])]
            if any(item not in actual for item in required):
                raise MetricMismatch('$.analysis_plan.outputs', 'The plan omits a required documented population predicate.')
            grouping = definition.get('required_grouping')
            if grouping is not None and [self._origin(source, col) for col in p.get('group_by', [])] != [
                    (table, column) for column in grouping]:
                raise MetricMismatch('$.analysis_plan.outputs', 'The plan changes the documented grouping grain.')
            evidence[out['id']] = {'database':self.database, 'context_revision':self.revision,
                'authority':'documented_metric' if definition.get('id') else 'explicit_user_column',
                'binding':'confirmed_choice' if self.confirmed else 'typed_reply' if self.reply else 'question',
                'metric_id':definition.get('id'), 'definition':definition.get('definition'),
                'label':label, 'label_metric_id':definition.get('id') or definition.get('label_metric_id'),
                'source_table':table, 'column':measure['column'], 'operation':measure['operation'],
                'unit':expected_unit, 'required_filters':definition.get('required_filters', []),
                'required_grouping':grouping,
                'scope':_scope(source, p, lambda name:self._origin(source, name)),
                'chart_scope':plan.get('chart_scope',{}), 'presentation':plan.get('presentation',{})}
        return evidence

    @staticmethod
    def bind_labels(plan, evidence):
        """Bind each output's label from its independently approved measure."""
        from app.analysis.operations import validate

        bound = deepcopy(plan)
        for index, out in enumerate(bound['outputs']):
            label = evidence[out['id']]['label']
            path = f'$.analysis_plan.outputs[{index}].parameters'
            if not label or not label.strip():
                raise ContractError(path, 'Cannot establish a faithful label for this output.')
            out['parameters']['measures'][0]['label'] = label
            out['parameters'] = validate(out['kind'], out['parameters'], path)
        return bound

    def _predicate(self, source, predicate):
        p = predicate_identity(predicate)
        for key in ('column','value_column'):
            if p.get(key):
                p[key] = self._origin(source, p[key])
        return json.dumps(p, sort_keys=True, ensure_ascii=False, allow_nan=False)

    def check(self, plan, *, ident=None):
        checkpoint()
        definition = self._definition(ident)
        # These two checks only read detached plan/schema values. SQLite row
        # proofs still run in the existing executor, on its execution snapshot.
        with ThreadPoolExecutor(max_workers=1) as pool:
            technical = pool.submit(self.technical, plan)
            if definition is None:
                technical.result()
                return None
            try:
                evidence = self.semantic(plan, definition)
            finally:
                technical.result()
        checkpoint()
        return evidence

    def review(self, envelope, *, check_plan=True, allow_inherit=False):
        if envelope.get('intent') != 'SIMPLE':
            raise ContractError('$.intent', 'Use a typed analysis, clarification or explicit unsupported outcome.')
        if envelope.get('context_action') == 'inherit' and not allow_inherit:
            raise UnsupportedOperation('The opt-in route needs a standalone question or a stored metric clarification.')
        if check_plan and envelope.get('analysis_plan'):
            self.check(envelope['analysis_plan'])

    @staticmethod
    def _protected(plan):
        plan = deepcopy(plan)
        for output in plan['outputs']:
            measure, = output['parameters']['measures']
            for key in ('column','operation','unit'):
                measure.pop(key, None)
        return json.dumps(plan, sort_keys=True, allow_nan=False)

    def require_scope(self, before, after):
        try:
            equivalent = self._protected(before) == self._protected(after)
        except (KeyError, TypeError, ValueError):
            equivalent = False
        if not equivalent:
            raise ContractError('$.analysis_plan', 'The new plan changed fields outside the identified metric. Clarify instead.')

    def repair(self, before, after):
        """Only an independently identified measure component may change."""
        # Explanations have no authority. Everything else stays fixed, including IDs.
        before = {k:v for k,v in before.items() if k!='reasoning'}
        after = {k:v for k,v in after.items() if k!='reasoning'}
        raw_before = json.dumps(before, sort_keys=True, allow_nan=False)
        if raw_before == json.dumps(after, sort_keys=True, allow_nan=False):
            raise ContractError('$.analysis_plan', 'Semantic replan repeated the rejected normalized plan.')
        if ({k:v for k,v in before.items() if k!='analysis_plan'}
                != {k:v for k,v in after.items() if k!='analysis_plan'} or 'analysis_plan' not in after):
            raise ContractError('$.analysis_plan', 'Semantic replan changed fields outside the identified metric. Clarify instead.')
        self.require_scope(before['analysis_plan'], after['analysis_plan'])

    def state(self):
        return {'database':self.database, 'table_scope':self.table_scope, 'question':self.question,
                'reply':self.reply}

    def needs_scope_approval(self, evidence):
        # Literal metric binding conveys no independent authority for qualifiers.
        if any(item['scope']['group_by'] and item['required_grouping'] is None for item in evidence.values()):
            return True
        return any(self.metrics.get(item['metric_id']) and not any(
            _mentioned(self.question, term, qualifiers=False) for term in self._terms(item['metric_id']))
            for item in evidence.values())

    def clarify(self, plan, text=None):
        """Offer zero-call plans only when scope is already represented safely."""
        from app.services.publication_scope import disclosure, needs_confirmation

        options, labels, disclosed = {}, {}, []
        if plan and 2 <= len(self.candidates) <= 6:
            for ident in self.candidates:
                try:
                    definition = self._definition(ident)
                    candidate = deepcopy(plan)
                    for out in candidate['outputs']:
                        source = out.get('source') or candidate['source']
                        measure, = out['parameters']['measures']
                        table, column = definition['table'], definition['measure']['column']
                        if table not in source['tables'] or measure.get('divide_by') is not None:
                            raise ValueError('Changing the choice would change scoped sources or conversions.')
                        # Numeric operands only. Scope, output identities and presentation stay fixed.
                        measure.update(column=column if len(source['tables']) == 1 else f'{table}.{column}',
                                       operation=definition['measure']['operation'], label=definition['measure']['label'])
                        measure.pop('unit', None)
                    candidate = validate_plan({'intent':'SIMPLE','analysis_plan':candidate})['analysis_plan']
                    evidence = self.check(candidate, ident=ident)
                    candidate = self.bind_labels(candidate, evidence)
                    labels[ident] = f'{definition["measure"]["label"]}: {definition["definition"]["text"]}'
                    if needs_confirmation(candidate, self.table_scope) or self.needs_scope_approval(evidence):
                        disclosed.append(ident)
                        labels[ident] += ' (approve the scope shown below)'
                    options[ident] = candidate
                except (ValueError, KeyError):
                    continue
        if options and len(options) == len(self.candidates):
            content = 'Which documented metric should I use? ' + ' / '.join(labels.values())
            if disclosed:
                content += '\n\n' + '\n\n'.join(f'**{ident}**\n\n{disclosure(options[ident])}' for ident in disclosed)
            return content, {'kind':'documented_metric','question':self.question,'options':options,'labels':labels,
                    'disclosed_choices':disclosed,'prompts':1,'metric_request':self.state(),
                    'metric_choices':{ident:ident for ident in options}}
        known = self.candidates or list(self.metrics)
        content = text or 'Specify an exact documented metric or an explicit aggregation and column, such as “sum column_name”.'
        if known:
            content += '\n\nDocumented metric options: ' + ', '.join(known) + '.'
        return content, {'kind':'documented_free_text','question':self.question,'options':{},'prompts':1,
                         'metric_request':self.state(), 'scope_plan':plan}


def _scope(source, parameters, origin):
    def predicate(item):
        item = predicate_identity(item)
        for key in ('column','value_column'):
            if item.get(key):
                item[key] = list(origin(item[key]))
        return item

    sort = parameters.get('sort_by')
    if sort in parameters.get('group_by', []):
        sort = list(origin(sort))
    return {'tables':source['tables'], 'join_keys':source.get('join_keys', []),
            'population':source.get('population'), 'filters':[predicate(p) for p in parameters.get('filters', [])],
            'group_by':[list(origin(col)) for col in parameters.get('group_by', [])],
            'sort_by':sort, 'ascending':parameters.get('ascending',True), 'limit':parameters.get('limit')}


def verify_execution(source, parameters, origins, evidence, result=None):
    """Check the actual bound calculation and result against the approved definition."""
    measure, = parameters['measures']
    label = evidence['label']
    resolve = origins.get if origins is not None else lambda column: (source['tables'][0], column)
    if (resolve(measure['column']) != (evidence['source_table'], evidence['column'])
            or measure['operation'] != evidence['operation']
            or measure['label'] != label or label in parameters.get('group_by', [])
            or measure.get('unit') != evidence['unit']
            or _scope(source, parameters, resolve) != evidence['scope']
            or (result is not None and (label not in result['columns']
                or result.get('units', {}).get(label) != evidence['unit']))):
        raise ValueError('Bound metric values or scope differ from the approved definition.')
