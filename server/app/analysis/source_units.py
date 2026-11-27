"""Read documented units from exact catalog table and column identities."""


def documented_unit(catalog, table, column):
    semantics = catalog.get(table, {}).get('documented_semantics')
    units = semantics.get('units') if isinstance(semantics, dict) else None
    unit = units.get(column) if isinstance(units, dict) else None
    return (unit.strip() or None) if isinstance(unit, str) else None
