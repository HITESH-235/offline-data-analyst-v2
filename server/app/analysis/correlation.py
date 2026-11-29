"""Validated correlation matrices and explanations grounded in their coefficients."""
import re
import numpy as np
import pandas as pd


def validate_python_correlation(captures, source, request):
    """Accept a Python matrix only when it agrees with its resolved source data."""
    from app.sandbox.source import verified_frame

    frame = verified_frame(source)
    expected = compute_correlation(frame, request.get('method', 'pearson'), request.get('columns'))
    for captured in reversed(captures):
        if captured.get('columns') != expected['columns'] or captured.get('method') != expected['method']:
            continue
        actual = np.asarray(captured.get('matrix'), dtype=float)
        target = np.asarray(expected['matrix'], dtype=float)
        if (captured.get('source_observation_count') == len(frame) and actual.shape == target.shape
                and np.allclose(actual, target, atol=1e-12, rtol=1e-10, equal_nan=True)):
            from app.analysis.operations import stamp,validate
            return stamp('correlation',validate('correlation',request),correlation_result(expected))
    raise ValueError('Python did not return the requested correlation matrix for the full resolved source. '
                     'Compute df[requested_columns].corr(method="pearson" or "spearman"); '
                     'a printed table or PNG alone is not a structured correlation result.')


class CorrelationArithmeticError(ValueError):
    """A mathematically defined coefficient could not be calculated."""


def _pearson_pair(left, right):
    if len(left) < 2 or np.all(left == left[0]) or np.all(right == right[0]):
        return None

    def unit_centered(values):
        # Scale by a power of two before subtracting to avoid overflow.
        # Subtract an observed value first to keep variation around a large
        # offset. Scale the differences again before squaring or summing.
        _, exponent = np.frexp(np.max(np.abs(values)))
        scaled = np.ldexp(values, -int(exponent))
        differences = scaled - scaled[0]
        spread = np.max(np.abs(differences))
        if not spread:
            raise FloatingPointError('nonconstant observations lost their variation')
        differences /= spread
        centered = differences - differences.mean()
        return centered / np.linalg.norm(centered)

    try:
        with np.errstate(over='raise', invalid='raise', divide='raise', under='ignore'):
            coefficient = float(np.dot(unit_centered(left), unit_centered(right)))
        if not np.isfinite(coefficient) or abs(coefficient) > 1 + 1e-12:
            raise FloatingPointError('invalid coefficient')
    except (FloatingPointError, OverflowError) as error:
        raise CorrelationArithmeticError('Pearson correlation arithmetic failed. No matrix was calculated.') from error

    return min(1.0, max(-1.0, coefficient))


def _pearson_matrix(numeric):
    from app.services.request_control import checkpoint

    values = numeric.to_numpy(dtype=float)
    present = np.isfinite(values)
    width = values.shape[1]
    matrix = [[None] * width for _ in range(width)]
    for i in range(width):
        for j in range(i, width):
            checkpoint()
            paired = present[:, i] & present[:, j]
            coefficient = _pearson_pair(values[paired, i], values[paired, j])
            matrix[i][j] = matrix[j][i] = coefficient
    return matrix


def compute_correlation(df, method='pearson', columns=None):
    if method not in ('pearson', 'spearman'):
        raise ValueError('Correlation method must be pearson or spearman.')
    def supported_numeric(series):
        if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
            return True
        if not df.attrs.get('exact_file_values') or series.dtype.kind != 'O':
            return False
        values = series.dropna()
        return bool(len(values)) and values.map(
            lambda value: type(value) in (int, float) and
            (type(value) is int or np.isfinite(value))
        ).all()

    if columns is None:
        columns = [column for column in df.columns
                   if supported_numeric(df[column]) and
                   not re.search(r'(?:^id$|id$|_id$)', str(column), re.I)]
    if not isinstance(columns, list) or len(columns) < 2 or len(set(columns)) != len(columns):
        raise ValueError('Correlation requires at least two distinct numeric column names in columns.')
    for column in columns:
        if column not in df.columns or not supported_numeric(df[column]):
            raise ValueError(f'Unknown or nonnumeric correlation column {column!r}.')
    from app.analysis.checked_numeric import require_real_precision
    for column in columns:
        require_real_precision(df[column])
    numeric = df[columns].astype(float).replace([np.inf, -np.inf], np.nan)
    if len(numeric) < 2:
        raise ValueError('Correlation requires at least two source observations.')
    if method == 'pearson':
        matrix = _pearson_matrix(numeric)
    else:
        ranks = numeric.corr(method='spearman').astype(object)
        matrix = ranks.where(pd.notna(ranks), None).values.tolist()
    valid = numeric.notna().astype('int64')
    return {'columns': columns, 'matrix': matrix, 'method': method,
            'source_observation_count': len(df),
            'pair_observation_counts': (valid.T @ valid).values.tolist(),
            'missing_value_policy': 'Pairwise complete finite observations; undefined coefficients remain null.'}


def correlation_result(correlation):
    columns = correlation['columns']
    label = 'Measure'
    while label in columns:
        label = '_' + label
    return {'analysis_kind': 'correlation', 'correlation': correlation,
            'source_observation_count': correlation['source_observation_count'],
            'columns': [label, *columns],
            'data': [{label: name, **dict(zip(columns, values))}
                     for name, values in zip(columns, correlation['matrix'])],
            'row_count': len(columns),
            'data_types': {label: 'category', **{column: 'float' for column in columns}}}


def explanation(result):
    corr = result['correlation']
    columns = corr['columns']
    rows = ['| Measure | ' + ' | '.join(columns) + ' |', '|---|' + '---:|' * len(columns)]
    for name, values in zip(columns, corr['matrix']):
        rows.append('| ' + name + ' | ' + ' | '.join('undefined' if value is None else f'{value:.4f}' for value in values) + ' |')
    interpretation = ('Pearson correlation measures linear association. Near-zero coefficients indicate little linear association; '
                      'they do not establish statistical independence or rule out nonlinear relationships.'
                      if corr['method'] == 'pearson' else
                      'Spearman correlation measures monotonic rank association. Near-zero coefficients do not establish statistical independence or rule out nonmonotonic relationships.')
    return (f"{corr['method'].title()} correlation matrix for {', '.join(columns)}. "
            f"Source observations: {corr['source_observation_count']:,}; the result has {len(columns)} matrix rows.\n\n"
            + '\n'.join(rows) + '\n\n' + interpretation
            + '\n\nCoefficients use pairwise complete finite observations; undefined correlations remain blank in Table and Chart. '
              'Open result shows the same matrix in Table and as a heatmap in Chart.')
