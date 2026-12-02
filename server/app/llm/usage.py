"""Provider-reported token counts and Ollama timings.

Details are subsets of input/output counts, not additional chargeable totals.
Unknown/malformed counters remain null, including responses without usage.
"""
from app.services.request_control import TOKEN_FIELDS, record_model_usage


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def report_usage(provider, response):
    response = _mapping(response)
    result = dict.fromkeys(TOKEN_FIELDS)
    ollama_timing = None
    if provider == 'openrouter':
        usage = _mapping(response.get('usage'))
        result.update(input_tokens=_count(usage.get('prompt_tokens')),
                      output_tokens=_count(usage.get('completion_tokens')),
                      total_tokens=_count(usage.get('total_tokens')),
                      cached_input_tokens=_count(_mapping(usage.get('prompt_tokens_details')).get('cached_tokens')),
                      reasoning_tokens=_count(_mapping(usage.get('completion_tokens_details')).get('reasoning_tokens')))
    elif provider == 'ollama':
        result.update(input_tokens=_count(response.get('prompt_eval_count')),
                      output_tokens=_count(response.get('eval_count')),
                      cached_input_tokens=_count(response.get('prompt_eval_cached_count')))
        if result['input_tokens'] is not None and result['output_tokens'] is not None:
            result['total_tokens'] = result['input_tokens'] + result['output_tokens']
        ollama_timing = {
            'total_duration_ns': _count(response.get('total_duration')),
            'load_duration_ns': _count(response.get('load_duration')),
            'prompt_eval_duration_ns': _count(response.get('prompt_eval_duration')),
            'eval_duration_ns': _count(response.get('eval_duration')),
            'prompt_eval_count': result['input_tokens'],
            'eval_count': result['output_tokens'],
        }
    result['source'] = 'provider' if any(v is not None for v in result.values()) else 'unavailable'
    record_model_usage(result, ollama_timing=ollama_timing)
    return result
