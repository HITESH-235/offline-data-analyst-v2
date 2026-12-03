import json
import logging
from typing import Dict, Any
from app.core import constants
from app.llm.client import OllamaClient

logger = logging.getLogger(__name__)

# The typed schema is static. Build it outside individual request budgets.
from app.analysis.operations import planner_instructions
PLANNER_CONTRACT = planner_instructions()
STANDALONE_PLANNER_CONTRACT = planner_instructions(can_inherit=False)
METRIC_CONTRACT = (
    'Return JSON. Select exact catalog table IDs from this database. Use documented metric definitions, '
    'preserving the requested filters, dates, grouping and display. Use one measure in each output. '
    'For a documented metric, include its documented measure table and only tables required by its formula or requested fields; '
    'do not add sibling tables merely because they are related or have similarly named columns. '
    'value_type is date|number|string|boolean, not a SQL type: SQLite INTEGER/REAL/NUMERIC maps to number, TEXT/CHAR to string. '
    'Match literal JSON types; numeric values are numbers, never quoted strings. '
    'Shape: {intent:"SIMPLE",analysis_plan:{source:{tables:[ID],join_keys?:[{from_table,from_column,to_table,to_column}]},'
    'outputs:[{id,kind:"aggregation",parameters:{measures:[{id,column,operation,label}],'
    'group_by?:[column],filters?:[{column,operator,value,value_type?}],sort_by?,ascending?,limit?}}],'
    'chart_scope?:{preference:"required"|"automatic"|"disabled",top_n?:5|10|20},'
    'presentation?:{table_requested?,table_in_chat?}}}. Operations: sum,mean,min,max,count,count_distinct. '
    'Keep chart_scope and presentation inside analysis_plan. Omit unrequested and unused fields, never pad with null. '
    'Set chart preference to required when a chart is explicitly requested, disabled when explicitly declined, and automatic only when silent. '
    'A required chart must be present for a complete answer; table display choices do not change chart preference. '
    'Specify ascending as a boolean only for sorting. Omit unit. Use all pairs of declared join keys. '
    'For several documented meanings preserve the requested scope in a candidate plan for the server to prepare choices. '
    'If the scope or meaning is unavailable use {intent:"SIMPLE",context_action:"clarify",clarification:"..."}; '
    'for an unsupported calculation use {intent:"SIMPLE",unsupported_reason:"..."}. No code or follow-up references.'
)

class QueryPlanner:
    @staticmethod
    def plan_query(user_query: str, profile: Dict[str, Any], analysis_context=None, diagnostics=None,
                   *, metric_review=None) -> Dict[str, Any]:
        """
        Classifies user query intent using schema info.
        Returns plan dictionary containing intent, reasoning, and operation parameters.
        """
        from app.services.metadata_service import MetadataService
        from app.services.output_identity import planner_history

        def compact(value):
            return json.dumps(value, separators=(',', ':'), ensure_ascii=False)

        selected = profile.get('dataset_id')
        schema_desc = compact({column: profile.get('data_types', {}).get(column, 'unknown')
                               for column in profile.get('columns', [])})
        history = planner_history(analysis_context or {'recent_successes': []})
        from app.services.measure_clarification import pending_choice
        pending = pending_choice(history)
        if pending and pending.get('kind')=='analysis_scope':
            history['unresolved_request'] = {'question':pending['question'],'scope_confirmation_pending':True}
            pending = None
        if pending:
            # The backend keeps the full plans. The model only resolves the choice.
            history['unresolved_request'] = {
                'question': pending['question'],
                'measure_choices': list(pending['options']),
                'clarification_prompts': pending['prompts'],
            }
        can_inherit = any((entry.get('analysis') or {}).get('plan')
                          for entry in history.get('recent_successes', []))
        history_text = compact(history)

        catalog = MetadataService.request_catalog()
        from app.services.category_context import observed_category_context
        observed = observed_category_context(profile, catalog)
        catalog_text = compact({
            'tables': {name: {'columns': info.get('columns', []),
                              'documented_semantics': info.get('documented_semantics', {})}
                       for name, info in catalog.get('tables', {}).items()},
            'relationships': catalog.get('relationships', []),
        })
        default_source = compact({'tables': [selected]}) if selected else 'none'
        prompt = (
            f'Catalog: {catalog_text}\n'
            f'History (unresolved intent is unverified): {history_text}\n'
            f'Default source: {default_source}\n'
            f'Default source column types: {schema_desc}\n'
            f'{observed}'
            f'Question: {user_query}'
        )
        handles = None
        handle_catalogs = None
        if metric_review is not None:
            from app.core.config import settings
            from app.llm.source_handles import SourceHandles
            catalog, documentation = metric_review.planning_context()
            if settings.METRIC_SOURCE_REPRESENTATION != 'canonical':
                handles = SourceHandles(catalog, settings.METRIC_SOURCE_REPRESENTATION)
                canonical_catalog_text = compact(catalog)
                catalog = handles.prompt_catalog(catalog)
                handle_catalogs = (canonical_catalog_text, compact(catalog))
            catalog_text = compact(catalog)
            observed = ''
            schema_desc = history_text = ''
            prompt = (f'Catalog: {catalog_text}\nDocumented context: {compact(documentation)}'
                      f'\nQuestion: {user_query}')

        logger.info(f"Classifying query intent: '{user_query}'")
        
        from app.analysis.operations import validate_plan, sanitize, ContractError
        from app.services.planned_analysis import UnsupportedOperation
        diagnostics=diagnostics if diagnostics is not None else []
        system = PLANNER_CONTRACT if can_inherit else STANDALONE_PLANNER_CONTRACT
        if metric_review is not None:
            system = METRIC_CONTRACT
            if handles:
                system = system.replace('Select exact catalog table IDs', 'Select catalog table handles')
                if handles.mode == 'relationships':
                    system = system.replace('join_keys?:[{from_table,from_column,to_table,to_column}]',
                                            'relationships?:[{id,direction}]')
                    system = system.replace('Use all pairs of declared join keys. ', '')
                system += handles.instruction
        elif catalog.get('relationships'):
            system += (
                '\nFor parent values with separate child sums retaining every eligible parent, use entity_rollup, '
                'not ordinary aggregation. Params={parent_table,entity_key,parent_values?:[{column,label,unit?}],'
                'filters?:[P],children:[{table,foreign_key,column,label,unit?,filters?:[P],no_match:zero|null,'
                'missing_amounts:ignore|propagate}],derived?:{label,operation:add|subtract,left,right},chart_measure?:label}. '
                'Derived operands are exact parent-value or child-sum labels with the same established unit. '
                'Use bare column names scoped to '
                'each table, explicit catalog table IDs and direct declared FKs. Sum one column per child before '
                'left joining. Use zero only for no matching rows when requested. For ordinary sums, ignore skips null amounts and '
                'all-null groups stay null; propagate yields null if any matching amount is missing. Supports per-entity bar charts.'
            )
        if metric_review is None and any(info.get('documented_semantics') for info in catalog.get('tables', {}).values()):
            system += (
                '\nIf a requested business measure has multiple plausible documented fields, do not pick one. '
                'Return SIMPLE with context_action=clarify and clarification_options mapping each exact measure '
                'column to its complete Plan. Keep the requested period, grouping, units and display in every '
                'option; use the documented source and dates for each measure. No analysis_plan yet.'
            )
        if pending and metric_review is None:
            system += (
                '\nFor a reply to measure_choices return SIMPLE, context_action=clarify, '
                'clarification_reply:{choice:exact_column} for a clear selection, '
                '{invalid_field:requested_column} for a nonexistent field, or {} if still unclear. '
                'Do not regenerate options for a reply. For a new independent request use standalone, '
                'including if its own measures need clarification_options.'
            )
        base_prompt_length = len(prompt)
        original=None;original_error_path=None
        semantic_original = None
        for attempt in range(2):
            # Transport/auth errors are not schema failures and must never cause another call.
            decoded=None
            from app.services.request_control import report_progress, model_metadata, current_request
            if attempt and metric_review is not None:
                control = current_request.get()
                if control:
                    remaining = control.remaining()
                    control.data['metric_repair_remaining_ms'] = round(remaining * 1000)
                    if remaining < 10:
                        raise ContractError('$.analysis_plan', 'Insufficient request time for the remaining planning attempt.')
            report_progress("repairing_plan" if attempt else "planning")
            with model_metadata(purpose='schema_repair' if attempt else 'planning',
                                prompt_sections_characters={'system_contract':len(system),
                                    'dataset_schema':len(schema_desc), 'history':len(history_text),
                                    'catalog':len(catalog_text), 'question':len(user_query),
                                    'observed_categories':len(observed),
                                    'repair_addition':len(prompt)-base_prompt_length,
                                    'user_prompt_total':len(prompt)}):
                raw_response=OllamaClient.call_model(prompt=prompt,system_prompt=system,json_format=True,
                    **({'optional_context': observed} if observed else {}),
                    **({'handle_catalogs': handle_catalogs} if handles else {}))
            try:
                try:
                    from app.analysis.json_numbers import loads as load_plan_json
                    decoded=load_plan_json(raw_response)
                    if handles:
                        decoded=handles.expand(decoded)
                except (json.JSONDecodeError,TypeError) as error:raise ContractError('$','invalid JSON: '+str(error)) from None
                if metric_review is not None:
                    from app.analysis.repair_semantics import normalize_metric_draft
                    decoded = normalize_metric_draft(decoded)
                plan=validate_plan(decoded,history=analysis_context or {})
                if semantic_original is not None:
                    metric_review.repair(semantic_original, plan)
                elif attempt and original is not None:
                    from app.analysis.operations import guard_repair
                    guard_repair(original,decoded,original_error_path,history=analysis_context or {})
                if plan.get('analysis_plan') and plan.get('context_action')=='inherit':
                    from app.services.specification_context import validate_followup
                    validate_followup(plan['analysis_plan'],analysis_context or {},plan.get('reference_message_id'),plan.get('changed_fields',[]))
                # Let the chat boundary return the release refusal without a
                # metric repair for a classified custom-Python request.
                if metric_review is not None and (plan['intent'] != 'COMPLEX' or constants.CUSTOM_PYTHON_ENABLED):
                    metric_review.review(plan)
            except (ValueError,TypeError) as error:
                if metric_review is not None and isinstance(error, UnsupportedOperation):
                    raise
                from app.analysis.json_numbers import UnrepresentableJSONNumber
                if isinstance(error,UnrepresentableJSONNumber):
                    diagnostic={'attempt':attempt+1,'accepted':False,'error':sanitize(str(error)),
                                'output':'[rejected before numeric coercion]'}
                    diagnostics.append(diagnostic)
                    logger.info('Planner diagnostic: %s',json.dumps(diagnostic))
                    raise ContractError('$.analysis_plan',str(error)) from None
                from app.services.output_identity import OutputIdentityError
                diagnostic={'attempt':attempt+1,'accepted':False,'error':sanitize(str(error)),
                            'output':('[experimental draft withheld]' if handles else
                                      sanitize(decoded if decoded is not None else raw_response))}
                diagnostics.append(diagnostic)
                logger.info('Planner diagnostic: %s',json.dumps(diagnostic))
                if isinstance(error,OutputIdentityError):raise
                if metric_review is not None:
                    from app.analysis.repair_semantics import ConflictingOwnership
                    if isinstance(error, ConflictingOwnership):
                        raise
                if not attempt:original=decoded;original_error_path=getattr(error,"path",None)
                if attempt:
                    if metric_review is None:
                        raise ValueError('Planner schema repair exhausted after one attempt. '+str(error)) from None
                    raise ContractError(original_error_path or '$',
                                        'Planner validation exhausted after one attempt. '+str(error)) from None
                if metric_review is not None:
                    from app.services.documented_metrics import MetricMismatch
                    if isinstance(error, MetricMismatch):
                        semantic_original = plan
                rejected = semantic_original if semantic_original is not None else decoded
                if handles:
                    prompt += '\nKeep using the same handle representation. The rejected plan below may use expanded IDs.'
                prompt += ('\nSingle repair: '+str(error)+
                           '\nRejected: '+json.dumps(sanitize(rejected if rejected is not None else raw_response),separators=(',',':'))+
                           ('\nCorrect only the identified measure and dependent unit. Preserve all other fields.'
                            if semantic_original is not None else '\nCorrect representation only; preserve all requested semantics.'))
                continue
            diagnostic={'attempt':attempt+1,'accepted':True,'output':sanitize(plan)}
            diagnostics.append(diagnostic);logger.info('Planner diagnostic: %s',json.dumps(diagnostic))
            return plan

class CodeGenerator:
    @staticmethod
    def generate_code(user_query: str, profile: Dict[str, Any]) -> str:
        """
        Generates Python code for complex analysis queries.
        """
        # Format schema metadata
        cols = profile.get("columns", [])
        types = profile.get("data_types", {})
        
        schema_lines = []
        for col in cols:
            dtype = types.get(col, "unknown")
            schema_lines.append(f"- '{col}' ({dtype})")
        schema_desc = "\n".join(schema_lines)
        
        system_prompt = (
            "You are an expert Python data analyst. Generate safe, self-contained Python code "
            "to answer the user's question. A pandas DataFrame named `df` is already pre-loaded "
            "in the global scope.\n\n"
            "Rules:\n"
            "1. Operate ONLY on the pre-loaded global variable `df`.\n"
            "2. Print findings or outputs using standard print() calls.\n"
            "3. MATHEMATICAL ACCURACY: Always use explicit parentheses `(...)` around numerators (e.g. `(numerator_left + numerator_right) / denominator`). Never write `a + b / c` without parentheses!\n"
            "4. If visualization is requested, write a plotly interactive plot or matplotlib figure "
            "to the file path `output_chart.html` or `output_chart.png`.\n"
            "5. Return ONLY executable Python code. Do not wrap in markdown or add explanations. "
            "Do not import forbidden libraries (os, sys, subprocess, requests, socket)."
        )
        
        prompt = (
            f"Dataset columns:\n{schema_desc}\n\n"
            f"User request: {user_query}\n\n"
            "Generate the Python script now:"
        )
        
        logger.info(f"Generating Python code snippet for: '{user_query}'")
        raw_code = OllamaClient.call_model(prompt=prompt, system_prompt=system_prompt)
        
        # Clean markdown wrappers if present
        clean_code = raw_code.strip()
        if clean_code.startswith("```python"):
            clean_code = clean_code.split("```python", 1)[1]
        elif clean_code.startswith("```"):
            clean_code = clean_code.split("```", 1)[1]
            
        if clean_code.endswith("```"):
            clean_code = clean_code.rsplit("```", 1)[0]
            
        return clean_code.strip()
