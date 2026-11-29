"""Validate numeric values before handing a Plotly figure to a browser."""
import json

from app.analysis.checked_numeric import check_display_values


def check_chart_column(series):
    # Plotly may coerce a column while building a trace. Check the original
    # values before that can hide two distinct source integers.
    check_display_values(series.dropna().tolist())


def checked_plotly_json(figure):
    # Check the actual serializer output for list and scalar values anywhere
    # in the chart, including coordinates, labels, and custom hover data.
    # Plotly's binary arrays use browser-native types (up to 32-bit integers
    # or binary64 floats). They cannot carry extra exact integer digits.
    payload = figure.to_json()
    check_display_values(json.loads(payload))
    return payload
