"""Bind qualified input references at a single-table plan boundary."""
from functools import lru_cache


def normalize_plan_columns(envelope):
    """Mutate a private draft copy, including the plans behind each choice."""
    if not isinstance(envelope, dict):
        return

    @lru_cache(maxsize=1)
    def catalog():
        from app.services.metadata_service import MetadataService
        return MetadataService.get_catalog_index().get('tables', {})

    options = envelope.get('clarification_options')
    plans = [('$.analysis_plan', envelope.get('analysis_plan'))]
    if isinstance(options, dict):
        plans.extend(('$.clarification_options.' + str(key), option) for key, option in options.items())
    for path, plan in plans:
        if not isinstance(plan, dict) or not isinstance(plan.get('outputs'), list):
            continue
        for index, output in enumerate(plan['outputs']):
            if not isinstance(output, dict):
                continue
            source = output.get('source') or plan.get('source')
            if not isinstance(source, dict) or source.get('join_keys'):
                continue
            tables = source.get('tables')
            if not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], str):
                continue
            _normalize(output.get('kind'), output.get('parameters'), tables[0], catalog,
                       f'{path}.outputs[{index}].parameters')


def _normalize(kind, parameters, table, catalog, path):
    from app.analysis.operations import ContractError, STAGED_OPERATIONS
    if not isinstance(kind, str) or kind in STAGED_OPERATIONS or not isinstance(parameters, dict):
        return

    @lru_cache(maxsize=1)
    def aliases():
        from app.analysis.joined_aggregation import column_references
        result = {}
        for column in catalog().get(table, {}).get('columns', []):
            for reference in column_references(table, table.split('::', 1)[-1], column):
                result.setdefault(reference, set()).add(column)
        return result

    def bind(value):
        if not isinstance(value, str) or '.' not in value:
            return value
        matches = aliases().get(value, ())
        if len(matches) != 1:
            issue = 'ambiguous' if matches else 'unknown'
            raise ContractError(path, f'{issue} qualified column {value!r} for {table!r}')
        return next(iter(matches))

    def fields(node, names):
        if isinstance(node, dict):
            for name in names:
                if name in node:
                    node[name] = bind(node[name])

    def items(node, name):
        value = node.get(name)
        return value if isinstance(value, list) else []

    def formula(node, mapped=None):
        if isinstance(node, dict):
            if 'column' in node:
                if mapped is None:
                    fields(node, ('column',))
                elif isinstance(node['column'], str):
                    node['column'] = mapped.get(node['column'], node['column'])
            for child in items(node, 'args'):
                formula(child, mapped)

    for name in ('filters', 'eligibility_filters'):
        for predicate in items(parameters, name):
            fields(predicate, ('column', 'value_column'))

    if kind == 'aggregation':
        groups = {group: bind(group) for group in items(parameters, 'group_by') if isinstance(group, str)}
        if groups:
            parameters['group_by'] = [groups.get(group, group) if isinstance(group, str) else group
                                      for group in parameters['group_by']]
        for measure in items(parameters, 'measures'):
            fields(measure, ('column',))
        sort = parameters.get('sort_by')
        if isinstance(sort, str) and sort in groups:
            parameters['sort_by'] = groups[sort]
        fills = parameters.get('fill_missing')
        if isinstance(fills, dict):
            normalized = {groups.get(key, key): val for key, val in fills.items()}
            if len(normalized) != len(fills):
                raise ContractError(path+'.fill_missing', 'multiple entries name the same grouping column')
            parameters['fill_missing'] = normalized
        for item in items(parameters, 'derived_measures'):
            if isinstance(item, dict):
                formula(item.get('expression'), groups)
    elif kind in {'statistics', 'correlation'} and isinstance(parameters.get('columns'), list):
        parameters['columns'] = [bind(column) for column in parameters['columns']]
    elif kind == 'comparison_summary':
        fields(parameters, ('column', 'value_column'))
        if isinstance(parameters.get('group_by'), list):
            parameters['group_by'] = [bind(column) for column in parameters['group_by']]
    elif kind == 'calendar_aggregate':
        fields(parameters, ('date_column', 'category_column'))
        metric = parameters.get('metric')
        if isinstance(metric, dict):
            formula(metric.get('expression'))
    elif kind == 'monthly_revenue':
        fields(parameters, ('date_column', 'unit_price_column', 'quantity_column', 'discount_column'))
