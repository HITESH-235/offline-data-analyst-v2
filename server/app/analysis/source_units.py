"""Read documented units from exact catalog table and column identities."""
from copy import deepcopy


def documented_unit(catalog, table, column):
    semantics = catalog.get(table, {}).get('documented_semantics')
    units = semantics.get('units') if isinstance(semantics, dict) else None
    unit = units.get(column) if isinstance(units, dict) else None
    return (unit.strip() or None) if isinstance(unit, str) else None


def _claims(kind, parameters, source, origins):
    from app.analysis.entity_comparison import expression_columns

    table = source['tables'][0]
    origin = origins.get if origins is not None else lambda column: (table,column)
    if kind == 'aggregation':
        for measure in parameters['measures']:
            yield measure, measure['label'], [origin(measure['column'])], measure['operation'] in {'count','count_distinct'}, True
    elif kind in {'calendar_aggregate','entity_comparison'}:
        metric = parameters['metric' if kind=='calendar_aggregate' else 'measurement']
        expression = metric.get('expression')
        leaf = bool(expression and 'column' in expression)
        if kind == 'entity_comparison':
            origin = lambda column: (parameters['observations_table'],column)
        inputs = [origin(column) for column in sorted(expression_columns(expression))] if expression else []
        yield metric, metric['name'], inputs, metric['aggregation']=='count', leaf
    elif kind == 'entity_rollup':
        for measure in parameters.get('parent_values',[]):
            yield measure, measure['label'], [(parameters['parent_table'],measure['column'])], False, True
        for measure in parameters['children']:
            yield measure, measure['label'], [(measure['table'],measure['column'])], False, True
    elif kind == 'statistics':
        counting = set(parameters.get('statistics',())) == {'count'}
        yield parameters, 'statistics', [origin(column) for column in parameters['columns']], counting, True


def _common_unit(catalog, sources, preserves):
    units = [documented_unit(catalog,*item) if item else None for item in sources]
    if preserves and units and all(unit == units[0] for unit in units):
        return units[0]


def needs_unit_confirmation(kind, parameters, source, catalog):
    """For proposals, recognize only catalog units with unambiguous spelling."""
    from app.analysis.joined_aggregation import column_references

    known = {}
    for table in source['tables']:
        for column in catalog.get(table,{}).get('columns',[]):
            for alias in set(column_references(table,table.split('::',1)[-1],column)):
                known.setdefault(alias,set()).add((table,column))
    origins = {alias:next(iter(bindings)) for alias,bindings in known.items() if len(bindings)==1}
    for fields, _, inputs, counting, preserves in _claims(kind,parameters,source,origins):
        if not counting and ('divide_by' in fields or (fields.get('unit') and
                not _common_unit(catalog,inputs,preserves))):
            return True
    return False


def bind_units(kind, parameters, source, catalog, *, origins=None, user_authority=None):
    """Return execution parameters and independently sourced unit/scale evidence."""
    bound = deepcopy(parameters)
    evidence = {}
    def resolve(column, table):
        return origins.get(column) if origins is not None else (table, column)

    def column_unit(column, table):
        origin = resolve(column, table)
        return documented_unit(catalog, *origin) if origin else None

    def check_comparisons(predicates, table):
        for predicate in predicates:
            if not predicate.get('value_column') or predicate.get('value_type') == 'date':
                continue
            left = column_unit(predicate['column'], table)
            right = column_unit(predicate['value_column'], table)
            if left and right and left != right:
                raise ValueError(f'Comparison operands have incompatible documented units: {left!r} and {right!r}.')

    table = source['tables'][0]
    check_comparisons([*bound.get('filters', []), *bound.get('eligibility_filters', [])], table)
    if kind == 'comparison_summary':
        check_comparisons([bound], table)
    elif kind == 'entity_comparison':
        check_comparisons([bound['comparison']], bound['population_table'])
    elif kind == 'entity_rollup':
        for child in bound['children']:
            check_comparisons(child.get('filters', []), child['table'])

    for fields, label, inputs, counting, preserves in _claims(kind,bound,source,origins):
        stated = (fields.get('unit') or '').strip()
        divisor = fields.get('divide_by')
        if counting:
            if stated or divisor is not None:
                raise ValueError('Counts do not accept measurement units or unit conversions.')
            continue
        unit = _common_unit(catalog,inputs,preserves)
        sources = [{'table':item[0], 'column':item[1], 'unit':documented_unit(catalog,*item)}
                   for item in inputs if item]
        if kind=='statistics' and len({item['unit'] for item in sources})>1:
            raise ValueError('Statistics with different documented units need separate outputs.')
        if kind in {'calendar_aggregate','entity_comparison'} and fields.get('expression'):
            expression_table = bound.get('observations_table', table)
            unit = _check_expression_units(fields['expression'], lambda column: column_unit(column, expression_table))
            expression = fields['expression']
            if ('op' in expression and unit is None and stated and user_authority=='confirmed_choice'):
                raise ValueError(
                    f'Requested unit {stated!r} cannot be established from the documented formula operands. '
                    'Scope confirmation does not establish a formula output unit or conversion.'
                )
        if divisor is not None:
            if not user_authority or len(sources)!=1:
                raise ValueError('Conversion needs a user-authorized divisor and an exact source column.')
            if stated and stated == unit and divisor != 1:
                raise ValueError('A conversion cannot rescale a documented unit and keep its unit label.')
            evidence[label] = {'basis':'explicit_user', 'authority':user_authority, 'sources':sources,
                               'unit':stated or None, 'conversion':{'operation':'divide', 'divisor':divisor}}
        elif unit:
            if stated and stated != unit:
                raise ValueError(f'Requested unit {stated!r} conflicts with the documented unit {unit!r}.')
            fields['unit'] = unit
            evidence[label] = {'basis':'documentation','unit':unit,'sources':sources}
        elif stated:
            if not user_authority or len(sources)!=len(inputs):
                raise ValueError(f'Unit {stated!r} needs documentation or explicit user authorization.')
            if preserves and any(item['unit'] and item['unit']!=stated for item in sources):
                raise ValueError(f'Requested unit {stated!r} conflicts with documented input units.')
            evidence[label] = {'basis':'explicit_user','authority':user_authority,'unit':stated,'sources':sources}
    if kind == 'aggregation':
        _bind_derived(bound,evidence)
    if kind == 'entity_rollup' and bound.get('derived'):
        derived = bound['derived']
        evidence[derived['label']] = _derived_evidence(
            derived['operation'], [evidence.get(derived['left']), evidence.get(derived['right'])])
    return bound, evidence


def _check_expression_units(node, column_unit):
    if 'column' in node:
        return column_unit(node['column'])
    if 'value' in node:
        return 'dimensionless'
    units = [_check_expression_units(child,column_unit) for child in node['args']]
    known = {unit for unit in units if unit is not None}
    if node['op'] in {'add','subtract'}:
        if len(known)>1:
            raise ValueError('An additive calculation has incompatible documented operand units.')
        return units[0] if all(unit==units[0] for unit in units) else None
    if node['op']=='multiply':
        dimensional = [unit for unit in units if unit not in (None,'dimensionless')]
        if len(dimensional)>1:
            # Composite dimensions are not currently representable as a verified
            # result unit. Do not treat that as missing documentation that a
            # scope-confirmation click could fill in.
            raise ValueError('Formula produces a composite unit from multiple documented dimensional operands; '
                             'this result unit cannot be verified by the current contract.')
    dimensional = [unit for unit in units if unit!='dimensionless']
    return dimensional[0] if len(dimensional)==1 else 'dimensionless' if not dimensional else None


def _derived_evidence(operation, operands):
    if any(operand is None for operand in operands):
        raise ValueError('Derived operands require established units.')
    units = {operand['unit'] for operand in operands}
    if None in units:
        raise ValueError('Derived operands require established units.')
    if len(units)!=1:
        raise ValueError('Derived operands have incompatible units.')
    return {'basis':'derived','unit':next(iter(units)),'operation':operation,'operands':operands}


def _bind_derived(parameters, evidence):
    inputs = {m['id']:evidence.get(m['label']) for m in parameters['measures']}

    def expression(node):
        if 'column' in node:
            return inputs.get(node['column'])
        if 'value' in node:
            return {'basis':'constant','unit':'dimensionless'}
        operands = [expression(arg) for arg in node['args']]
        if node['op']=='multiply':
            if any(operand is None for operand in operands):
                raise ValueError('Derived operands require established units.')
            dimensional = [operand for operand in operands if operand['unit']!='dimensionless']
            if len(dimensional)>1 or any(operand['unit'] is None for operand in operands):
                raise ValueError('Derived multiplication requires a single established input unit.')
            return {'basis':'derived','unit':dimensional[0]['unit'] if dimensional else 'dimensionless',
                    'operation':'multiply','operands':operands}
        return _derived_evidence(node['op'],operands)

    for derived in parameters.get('derived_measures',[]):
        label = derived['name']
        proof = expression(derived['expression'])
        if not proof or (derived.get('unit') and derived['unit']!=proof['unit']):
            raise ValueError('Derived unit conflicts with its verified operands or is unknown.')
        derived['unit'] = proof['unit']
        inputs[label] = evidence[label] = proof
