"""
Agent: The multi-turn loop that thinks, acts, and observes.

Flow:
  1. Receives the classified intent + user query
  2. Picks the right tool prompt (SIMPLE / COMPLEX / CONVERSATION)
  3. Loops: ask LLM → parse action → execute tool → feed result back
  4. Stops when LLM says "final_answer" or max turns reached
"""

from app.services.request_control import checkpoint
import json
import ast
import hashlib
import logging
from typing import Dict, Any, Optional
from app.core import constants
from app.services.dataset_manager import DatasetManager
from app.services.metadata_service import MetadataService
from app.llm.client import OllamaClient
from app.llm.prompts import (
    SIMPLE_TOOLS_PROMPT,
    COMPLEX_TOOLS_PROMPT,
    CONVERSATION_TOOLS_PROMPT,
    AGENT_SYSTEM_TEMPLATE,
)

logger = logging.getLogger(__name__)

# Which tools are allowed for each intent
from app.analysis.operations import REGISTRY
ALLOWED_TOOLS = {
    "SIMPLE": set(REGISTRY),
    "COMPLEX": {"run_code"},
    "CONVERSATION": set(),  # no tools
}

# Map intent → tool prompt
TOOL_PROMPTS = {
    "SIMPLE": SIMPLE_TOOLS_PROMPT,
    "COMPLEX": COMPLEX_TOOLS_PROMPT,
    "CONVERSATION": CONVERSATION_TOOLS_PROMPT,
}


class Agent:
    """
    A simple multi-turn agent that:
    - Gets a system prompt with allowed tools for the intent
    - Calls the LLM in a loop
    - Executes tool calls and feeds observations back
    - Returns when the LLM produces a final_answer
    """

    @staticmethod
    def run(
        user_query: str,
        intent: str,
        profile: Dict[str, Any],
        dataset_id: str,
        project_id: Optional[str] = None,
        db: Any = None,
        max_turns: int = 5,
        emit=None,
        analysis_context=None,
        completion_contract=None,
    ) -> Dict[str, Any]:
        """
        Main entry point. Returns a dict with:
          - content: the final text answer
          - type: "text" | "table" | "code"
          - results: (optional) raw data from tool execution
          - code: (optional) generated code for COMPLEX
          - artifacts: typed, persisted chart references
        """

        # Custom execution needs a declared verifiable calculation, not a wording
        # heuristic or a chart inferred from familiar columns.
        from app.services.planned_analysis import UnsupportedOperation

        if intent == 'COMPLEX' and not constants.CUSTOM_PYTHON_ENABLED:
            raise UnsupportedOperation(constants.CUSTOM_PYTHON_UNAVAILABLE)

        specs=(completion_contract or {}).get('outputs',[])
        if intent=='COMPLEX':
            if not specs or any(not spec.get('parameters') for spec in specs):
                raise UnsupportedOperation('Custom analysis requires complete typed output parameters. The requested expression, population and grain cannot be verified without them. No code was run.')
            def declares_join(spec):
                nested = spec['parameters'].get('source') or {}
                return (len(spec.get('source_tables') or []) > 1 or spec.get('join_keys') or spec.get('join_population')
                        or len(nested.get('tables', [])) > 1 or nested.get('join_keys') or nested.get('population'))

            if any(declares_join(spec) for spec in specs):
                raise UnsupportedOperation('Custom joined calculations cannot establish contributing row grain. Use a supported typed join; no code ran.')
            from app.analysis.operations import chart_preference
            if chart_preference((completion_contract or {}).get('chart_scope'))=='required' and not all(spec['kind']=='correlation' for spec in specs):
                raise UnsupportedOperation('The custom-chart contract does not declare verifiable plotted fields and chart type for this calculation. No substitute chart or code was run. Use a supported typed result chart or clarify the request.')

        # --- 0. Table Selection Step (Pre-query routing) ---
        from app.llm.table_selector import TableSelector
        emit = emit or (lambda stage: None)
        if intent in {"SIMPLE", "COMPLEX"}:
            emit("selecting_tables")
        if intent in {'SIMPLE','COMPLEX'}:
            selection = TableSelector.select_tables(user_query,dataset_id,analysis_context=analysis_context) if analysis_context else TableSelector.select_tables(user_query,dataset_id)
        else:
            selection = {}
        selected_tables = list(dict.fromkeys(selection.get("tables_needed", [dataset_id])))
        join_keys = selection.get("join_keys", []) if len(selected_tables) > 1 else []
        source = {"tables": selected_tables, "join_keys": join_keys}
        from app.services.analysis_package import OutputAccumulator
        outputs=OutputAccumulator()
        separate_sources=bool(completion_contract and len(completion_contract['outputs'])>1 and all(s.get('source_tables') for s in completion_contract['outputs']))
        if join_keys or (not separate_sources and len(selected_tables) > 1):
            raise UnsupportedOperation('Custom joined calculations cannot establish contributing row grain. Use a supported typed join; no code ran.')
        logger.info('Resolved analysis source: %s',source)
        steps = []
        failed_calls = {}
        dataframe = None
        try:
            if not separate_sources and intent == 'COMPLEX':
                from app.sandbox.source import SingleSourceInput
                dataframe = SingleSourceInput(selected_tables[0])
        except Exception as error:
            return {
                "failed": True,
                "content": "I could not prepare the tables for analysis: "+str(error),
                "type": "text",
                "calculation": {"steps": [{"tool": "Prepare tables", "status": "failed", "error": str(error), **source}]},
            }
        dataset_id = selected_tables[0]
        chart_expectation = None
        # Fetch targeted profiles ONLY for selected tables
        targeted_profiles = []
        source_documentation = {}
        for t_id in selected_tables:
            p = MetadataService.request_profile(t_id)
            if p:
                targeted_profiles.append(p)
                if p.get('documented_semantics'):source_documentation[t_id]=p['documented_semantics']

        if not targeted_profiles:
            targeted_profiles = [profile]

        correlations=[spec for spec in specs if spec['kind']=='correlation']
        requires_correlation=bool(correlations)
        correlation_request=correlations[0]['parameters'] if intent=='COMPLEX' and len(correlations)==1 else None

        # Combine schema descriptions for selected tables
        if dataframe is not None:
            from app.sandbox.source import verified_frame
            input_frame = verified_frame(dataframe)
            # Describe the actual Python input, not separate pre-join schemas.
            schema_desc = (
                "PYTHON INPUT CONTRACT: `df` is already prepared by the backend.\n"
                + "The selected single table is already loaded: " + json.dumps(dataframe.dataset_id)
                + f"\nInput rows: {len(input_frame)}. Preserve individual observations for distribution/box plots."
                + "\nUse these exact dataframe column names and types: "
                + json.dumps({column: str(dtype) for column, dtype in input_frame.dtypes.items()})
            )
        else:
            schema_desc = "\n\n".join([_format_schema(p) for p in targeted_profiles])
        schema_desc += '\nExplicit dataset documentation: '+json.dumps(source_documentation)
        tool_prompt = TOOL_PROMPTS.get(intent, CONVERSATION_TOOLS_PROMPT)
        if analysis_context:
            schema_desc += '\nRelevant successful analysis context (retain only explicitly referenced facts): '+json.dumps(analysis_context)
        if correlation_request is not None:
            schema_desc += ('\nCORRELATION RESULT CONTRACT: compute df[requested_columns].corr(method="'
                            + correlation_request['method'] + '"). The sandbox captures and validates this numeric matrix. '
                            'Open result displays that same matrix as Table and a heatmap fixed at -1 to +1, centered at zero. '
                            'A PNG or printed matrix alone cannot replace the structured result. Requested columns: '
                            + json.dumps(correlation_request.get('columns', 'explicit typed columns')))

        if completion_contract:
            schema_desc += '\nREQUESTED OUTPUT CONTRACT (satisfy every output; use its output_id):\n'+json.dumps(completion_contract)

        system_prompt = AGENT_SYSTEM_TEMPLATE.format(
            schema_description=schema_desc,
            tool_prompt=tool_prompt,
            max_turns=max_turns,
        )

        # --- 2. Initialize message history ---
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_query},
        ]
        # At most one tool-schema correction in the fallback agent path.
        schema_failures=0
        # Track results across turns
        last_results = None
        last_code = None
        last_artifacts = []
        response_type = "text"

        def finish_answer(content):
            if requires_correlation and (not last_results or last_results.get('analysis_kind') != 'correlation'):
                return {'failed':True,'type':'text','content':'No validated numeric correlation matrix was returned. A chart image alone cannot answer this request.',
                    'calculation':{'steps':steps},'analysis_outputs':outputs.export()}
            if last_results and last_results.get('analysis_kind')=='monthly_revenue':
                from app.analysis.monthly_revenue import explanation
                content=explanation(last_results)
            if last_results and last_results.get('analysis_kind') in {'aggregation','comparison_summary'}:
                from app.analysis.result_operations import explanation as aggregate_explanation
                from app.analysis.comparison_summary import explanation as comparison_explanation
                content=aggregate_explanation(last_results) if last_results['analysis_kind']=='aggregation' else comparison_explanation(last_results)
            if last_results and last_results.get('analysis_kind') == 'correlation':
                from app.analysis.correlation import explanation as correlation_explanation
                content = correlation_explanation(last_results)
            return {'content':content,'type':response_type,'results':last_results,'analysis_outputs':outputs.export(),
                    'calculation':{'steps':steps} if steps else None,'code':last_code,'artifacts':last_artifacts}

        # --- 3. Agent loop ---
        if intent == "CONVERSATION":
            emit("preparing_answer")
        for turn in range(max_turns):
            checkpoint()
            logger.info(f"Agent turn {turn + 1}/{max_turns} | intent={intent}")

            # Call LLM with full message history
            try:
                raw_response = OllamaClient.call_model_chat(messages, json_format=True)
            except Exception:
                if outputs.tables:
                    if steps and steps[-1]['status']=='succeeded':return finish_answer('')
                    return {'failed':True,'type':'text','content':'Execution stopped after an unsuccessful step.','calculation':{'steps':steps},'analysis_outputs':outputs.export()}
                if (last_artifacts or (last_results and last_results.get('analysis_kind') == 'correlation')) and steps and steps[-1]["status"] == "succeeded":
                    return finish_answer("The chart was generated successfully. The model could not prepare the final explanation; open the captured result below.")
                raise
            checkpoint()
            logger.debug(f"Agent raw response: {raw_response}")

            # Parse the LLM's JSON response
            try:
                from app.analysis.json_numbers import loads as load_plan_json
                action = load_plan_json(raw_response)
            except json.JSONDecodeError:
                if steps and steps[-1]["status"] == "failed":
                    break
                return finish_answer(raw_response)

            # --- 4. Handle the action ---

            # Case A: Agent is done, return final answer
            if action.get("action") == "final_answer":
                if steps and steps[-1]["status"] == "failed":
                    break
                return finish_answer(action.get("content", ""))

            # Case B: Agent wants to call a tool
            if action.get("action") == "tool_call":
                tool_name = action.get("tool", "")
                parameters = action.get("parameters", {})
                parameters=dict(parameters)
                output_id=parameters.pop('output_id',None)

                # Validate: is this tool allowed for this intent?
                allowed = ALLOWED_TOOLS.get(intent, set())
                if tool_name not in allowed:
                    observation = f"ERROR: Tool '{tool_name}' is not available. Allowed tools: {list(allowed)}"
                    messages.append({"role": "assistant", "content": raw_response})
                    messages.append({"role": "user", "content": observation})
                    continue

                if tool_name=='aggregation' and isinstance(parameters,dict):
                    from app.services.analysis_package import apply_output_contract
                    parameters=apply_output_contract(parameters,completion_contract,output_id)
                fingerprint = _tool_fingerprint(tool_name, parameters)
                if output_id is not None:fingerprint=(*fingerprint,output_id)
                if fingerprint in failed_calls:
                    error = ("The model repeated a previously failed tool call without correcting it. "
                             "The duplicate was not executed. Original error: " + failed_calls[fingerprint])
                    steps.append({"tool": tool_name, "parameters": parameters, "status": "failed",
                                  "execution_skipped": True, "error": error, **source})
                    return {"failed": True, "type": "text", "content": "I could not complete the calculation. " + error,
                            "calculation": {"steps": steps},'analysis_outputs':outputs.export()}

                # Execute the tool and get the observation
                emit("running_tool")
                if tool_name=='visualization':
                    try:
                        outputs.record(tool_name,parameters,{},source,len(steps),output_id,completion_contract)
                        observation='Chart specification attached to the calculated result. The result data is unchanged.'
                        tool_results={'presentation_only':True}
                    except ValueError as error:
                        observation=str(error);tool_results=None
                else:
                    tool_source=source;tool_frame=dataframe;tool_dataset=dataset_id
                    try:
                        if separate_sources:
                            spec=next((s for s in completion_contract['outputs'] if s['id']==output_id),None)
                            if spec is None:raise ValueError('Multiple source outputs require an explicit output_id.')
                            names=spec['source_tables']
                            if not set(names)<=set(selected_tables):raise ValueError('Output sources must be exact table IDs from the validated selection.')
                            if len(names) != 1:
                                raise ValueError('An independent custom output requires one concrete source.')
                            from app.sandbox.source import SingleSourceInput
                            tool_dataset=names[0];tool_source={'tables':names,'join_keys':[]}
                            tool_frame=SingleSourceInput(tool_dataset)
                        observation, tool_results = _execute_tool(
                            tool_name, parameters, tool_dataset, db, profile, project_id=project_id, dataframe=tool_frame, chart_expectation=chart_expectation,
                            correlation_request=correlation_request
                        )
                        if tool_results is not None:
                            if tool_name=='run_code' and correlation_request is not None and tool_results.get('results') and not tool_results.get('verified_tables'):
                                # A captured matrix was independently recomputed by
                                # the sandbox verifier. Bind it to the declared
                                # typed output, not a name inferred from English.
                                outputs.record('correlation',correlation_request,tool_results['results'],tool_source,len(steps),correlations[0]['id'],completion_contract)
                            else:
                                outputs.record(tool_name,parameters,tool_results,tool_source,len(steps),output_id,completion_contract)
                    except (ValueError,TypeError,KeyError) as error:observation=str(error);tool_results=None

                step = {
                    "tool": tool_name,
                    "parameters": parameters,
                    "status": "succeeded" if tool_results is not None else "failed",
                    **(tool_source if tool_name!='visualization' else source),
                }
                if tool_results is None:
                    step["error"] = observation
                    failed_calls[fingerprint] = observation
                    schema_failures+=1
                steps.append(step)
                if tool_results is None and schema_failures>1:
                    return {'failed':True,'type':'text','content':'Tool schema repair exhausted after one correction. '+observation,
                            'calculation':{'steps':steps},'analysis_outputs':outputs.export()}


                # Track results for the response
                if tool_results:
                    if turn + 1 < max_turns:
                        emit("preparing_answer")
                    if tool_name == "run_code":
                        last_code = parameters.get("code", "")
                        if correlation_request is not None:
                            last_results = tool_results.get('results')
                        elif tool_results.get('verified_tables'):
                            last_results=tool_results['verified_tables'][0]['result']
                        generated = tool_results.get('artifacts', [])
                        if generated:
                            for artifact in generated:
                                artifact['provenance'] = {'step_index':len(steps)-1,'tool':'run_code',
                                    'code_fingerprint':hashlib.sha256(_tool_fingerprint('run_code',parameters)[1].encode()).hexdigest(),**tool_source}
                            step['artifact_ids'] = [artifact['id'] for artifact in generated]
                            # Preserve independently addressable exports; publication validates calculation outputs.
                            last_artifacts.extend(generated)
                        response_type = "table" if last_results and last_results.get('analysis_kind') == 'correlation' else "code"
                    elif tool_name!='visualization':
                        last_results = tool_results
                        response_type = "table" if tool_results.get("columns") and isinstance(tool_results.get("data"), list) else "text"

                # Add this exchange to message history so agent sees what happened
                messages.append({"role": "assistant", "content": raw_response})
                messages.append({"role": "user", "content": f"OBSERVATION:\n{observation}" + ("\nThe tool failed. Correct the cause before retrying; identical failed calls will not run again. The input df is unchanged between calls; use its exact supplied schema." if tool_results is None else "")})
                continue

            # Case C: Unknown action — ask agent to try again
            messages.append({"role": "assistant", "content": raw_response})
            messages.append({"role": "user", "content": "ERROR: Invalid action. Use 'tool_call' or 'final_answer'."})

        if steps and steps[-1]["status"] == "failed":
            return {
                "failed": True,
                "content": f"I could not complete the calculation. {steps[-1]['error']}",
                "type": "text",
                "calculation": {"steps": steps},
                'analysis_outputs':outputs.export(),
            }

        # Max turns exhausted — return whatever we have
        if requires_correlation:
            return finish_answer('')
        return {
            "calculation": {"steps": steps} if steps else None,
            "failed": True,
            "content": "I was unable to fully complete the analysis within the allowed steps.",
            "type": response_type,
            "results": None,
            "code": last_code,
            "artifacts": last_artifacts,
            "analysis_outputs": outputs.export(),
        }


# ============================================================
# Helper: format schema for the prompt
# ============================================================

def _tool_fingerprint(tool_name, parameters):
    """Ignore formatting/comments when recognizing an unchanged failed program."""
    normalized = dict(parameters)
    if tool_name=='comparison_summary':
        from app.analysis.comparison_summary import normalize_parameters
        try:normalized=normalize_parameters(parameters)
        except ValueError:pass
    if tool_name == 'run_code' and isinstance(parameters.get('code'), str):
        try:
            normalized['code'] = ast.dump(ast.parse(parameters['code']), include_attributes=False)
        except SyntaxError:
            normalized['code'] = parameters['code'].strip()
    return tool_name, json.dumps(normalized, sort_keys=True, default=str)


def _format_schema(profile: Dict[str, Any]) -> str:
    """Turn dataset profile into a readable schema string."""
    cols = profile.get("columns", [])
    types = profile.get("data_types", {})

    lines = []
    for col in cols:
        dtype = types.get(col, "unknown")
        lines.append(f"- {col} ({dtype})")
    return "\n".join(lines)


# ============================================================
# Helper: execute a tool call and return (observation_text, raw_results)
# ============================================================

def _execute_tool(
    tool_name: str,
    parameters: Dict[str, Any],
    dataset_id: str,
    db,
    profile: Dict[str, Any],
    project_id: Optional[str] = None,
    *, dataframe=None, chart_expectation=None, correlation_request=None,
) -> tuple:
    """
    Runs the requested tool and returns:
      (observation_string, raw_results_dict)

    The observation is what gets fed back to the agent.
    The raw_results is what gets returned to the frontend.
    """

    # Every built-in operation uses the shared typed registry and executor.
    from app.analysis.operations import REGISTRY,execute,stamp,validate
    if tool_name in REGISTRY:
        try:
            from app.sandbox.source import SingleSourceInput, verified_frame

            frame=verified_frame(dataframe,dataset_id) if isinstance(dataframe,SingleSourceInput) else dataframe
            if frame is None:
                dataset=DatasetManager.get_dataset(db,dataset_id)
                if not dataset:raise ValueError('Dataset not found.')
                frame=DatasetManager.load_dataset_dataframe(dataset)
            from app.analysis.source_units import bind_units
            from app.services.publication_scope import require_custom_scope
            typed=validate(tool_name,parameters)
            require_custom_scope({'outputs':[{'kind':tool_name,'parameters':typed}]},dataset_id)
            bound,units=bind_units(tool_name,typed,{'tables':[dataset_id]},
                                   MetadataService.request_catalog().get('tables',{}))
            results=execute(tool_name,bound,frame)
            if units:
                results['unit_evidence']=units
                stamp(tool_name,typed,results)
            return _summarize_results(results),results
        except Exception as error:
            message=f"Tool '{tool_name}' failed: {error}"
            logger.error(message)
            return message,None

    # --- COMPLEX tool: use SandboxRunner ---
    if tool_name == "run_code":
        if not constants.CUSTOM_PYTHON_ENABLED:
            return constants.CUSTOM_PYTHON_UNAVAILABLE, None
        try:
            from app.sandbox.runner import SandboxRunner

            code = parameters.get("code", "")
            db_dataset = DatasetManager.get_dataset(db, dataset_id)
            if not db_dataset:
                return "ERROR: Dataset not found.", None

            run_result = SandboxRunner.run_code(dataset_id=dataset_id, python_code=code, project_id=project_id, dataframe=dataframe, chart_expectation=chart_expectation, correlation_request=correlation_request)

            SandboxRunner.cleanup(run_result)

            if run_result.get("success"):
                stdout = run_result.get("stdout", "")
                variables = run_result.get("variables", {})
                observation = f"Code executed successfully.\nOutput:\n{stdout}"
                if run_result.get("artifacts"):
                    observation += f"\nCaptured final-chart candidates: {json.dumps([{'id':a['id'],'title':a.get('title'),'population':a.get('population')} for a in run_result['artifacts']])}. Exports alone do not establish completion. Export named analysis_tables and analysis_plans for verified calculation outputs."
                if variables:
                    observation += f"\nVariables: {json.dumps(variables, indent=2)}"
                return observation, {
                    "stdout": stdout,
                    "variables": variables,
                    "artifacts": run_result.get("artifacts", []),
                    "results": run_result.get('results'),
                    "verified_tables":run_result.get('verified_tables',[]),
                }
            else:
                error = run_result.get("error", "Unknown error")
                return f"Code execution failed with error:\n{error}", None

        except Exception as e:
            error_msg = f"Sandbox execution failed: {e}"
            logger.error(error_msg)
            return error_msg, None

    return f"Unknown tool: {tool_name}", None


def _summarize_results(results: Dict[str, Any]) -> str:
    """Turn raw AnalysisEngine results into a compact text observation for the agent."""
    if results.get('analysis_kind') == 'correlation':
        from app.analysis.correlation import explanation as correlation_explanation
        return correlation_explanation(results) + '\nNow return final_answer; the matrix is already available for Open result. No visualization tool is needed.'
    parts = []

    # If statistical summary is present, format clean readable summary
    if results.get("statistics"):
        parts.append("Calculated Statistics:")
        for col, s in results["statistics"].items():
            out_vals = s.get("outlier_values", [])
            parts.append(
                f"- {col}: mean={s.get('mean')}, std={s.get('std')}, min={s.get('min')}, "
                f"median={s.get('median')}, max={s.get('max')}, "
                f"outliers_count={s.get('outliers_count')}, outlier_values={out_vals}"
            )
        parts.append("\nNow respond with your final_answer in valid JSON format.")
        return "\n".join(parts)

    data = results.get("data", [])
    columns = results.get("columns", [])
    row_count = results.get("row_count", 0)

    parts.append(f"Returned {row_count} rows with columns: {columns}")

    audit = results.get('filter_audit')
    if audit:
        parts.append('Validated filter audit: ' + json.dumps(audit))
        parts.append('An unchanged result means every row matched these predicates; it is NOT evidence that a year is absent.')

    # Show first 5 rows as preview
    preview = data[:5]
    if preview:
        parts.append("Preview rows are NOT exhaustive and cannot establish the date range or absence of a year.")
        parts.append(f"Preview (first {len(preview)} rows):")
        for row in preview:
            parts.append(f"  {row}")

    if results.get("correlation"):
        parts.append(f"Correlation: {json.dumps(results['correlation'], indent=2)}")

    if results.get("visualization_blueprint"):
        parts.append(f"Chart blueprint: {json.dumps(results['visualization_blueprint'])}")

    parts.append("\nNow respond with your final_answer in valid JSON format.")
    return "\n".join(parts)
