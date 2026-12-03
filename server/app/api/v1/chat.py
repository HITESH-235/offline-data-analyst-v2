"""Chat request boundary.

Resolve one complete typed plan, execute it through planned_analysis.run, and
publish once through analysis_package.finalize. Conversation uses the Agent,
and custom Python is subject to the release policy. Persistence stays behind
the request control fence.
"""

import asyncio
import json
import time
import uuid
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse, JSONResponse
import threading
from contextlib import nullcontext
from app.core import constants
from app.core.config import settings
from app.api.v1.plan_body import PlanJSONRoute
from app.services.request_control import RequestControl, RequestStopped, current_request, checkpoint, terminal_stage, phase
from app.storage.sqlite.session import SessionLocal
from app.models.chat import ChatRequest, ClarificationSelection, DBChatHistory
from app.services.dataset_manager import DatasetManager
from app.services.dataset_context import pin, require_current
from app.services.metadata_service import MetadataService
from app.llm.planner import QueryPlanner
from app.llm.agent import Agent

router = APIRouter(prefix="/chat", tags=["Chat"], route_class=PlanJSONRoute)


def stopped_result(control):
    return {"role": "assistant", "type": "text", "analysis_status": control.reason,
            "request_id": control.id,
            "content": "The analysis reached its request deadline. No result was published. Please try again." if control.reason == "timed_out" else "The analysis was cancelled. No result was published."}


async def supervised_events(request, control, connection=None, *, process=None):
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()

    def emit(stage, **payload):
        control.stage(stage)
        event = {"stage": stage, "elapsed_ms": control.elapsed(), "request_id": control.id, **payload}
        try:
            loop.call_soon_threadsafe(events.put_nowait, event)
        except RuntimeError:
            control.stop('cancelled')

    control.progress = emit

    def run():
        token = current_request.set(control)
        try:
            with SessionLocal() as db:
                result, failed = (process or process_chat_message)(request, db, emit)
            # Publication sets outcome under the same fence as the DB commit.
            # The supervisor can observe it even if the worker is descheduled here.
            with control.lock:
                if control.outcome is None:
                    control.check()
                    control.outcome = (result, failed)
        except RequestStopped:
            pass
        except HTTPException as error:
            if not control.stopped.is_set():
                try: emit('failed', error=error.detail, status_code=error.status_code)
                except RequestStopped: pass
        except Exception:
            if not control.stopped.is_set():
                try: emit('failed', error='The analyst could not finish the request.')
                except RequestStopped: pass
        finally:
            current_request.reset(token)

    # A non-cooperative library cannot hold the response or executor shutdown open.
    threading.Thread(target=run, daemon=True, name='analysis-' + control.id).start()
    terminal = {'completed', 'failed', 'incomplete', 'clarification', 'unsupported'}
    last_heartbeat = time.monotonic()
    try:
        while True:
            if connection is not None and await connection.is_disconnected():
                control.stop('cancelled')
                return
            if control.outcome is not None:
                # Preserve ordered stage transitions even when finalization and
                # commit finish between supervisor polls.
                while not events.empty():
                    queued=events.get_nowait()
                    if queued['stage'] not in terminal:yield queued
                result, failed = control.outcome
                stage = terminal_stage(result, failed)
                with control.lock:
                    control.data.update(status=stage, elapsed_ms=control.elapsed())
                    control.persist()
                yield {'stage': stage, 'elapsed_ms': control.elapsed(), 'request_id': control.id, 'result': result}
                return
            remaining = control.deadline - time.monotonic()
            if remaining <= 0:
                control.stop('timed_out')
                yield {'stage': 'timed_out', 'elapsed_ms': control.elapsed(), 'result': stopped_result(control)}
                return
            try:
                event = await asyncio.wait_for(events.get(), min(remaining, 0.1))
            except asyncio.TimeoutError:
                if time.monotonic() - last_heartbeat >= 2:
                    last_heartbeat = time.monotonic()
                    stages = control.data['stages']
                    yield {'stage': stages[-1]['stage'] if stages else 'connecting',
                           'elapsed_ms': control.elapsed(), 'request_id': control.id, 'heartbeat': True}
                continue
            if control.stopped.is_set():
                return
            if event['stage'] in terminal:
                with control.lock:
                    control.data.update(status=event['stage'], elapsed_ms=control.elapsed())
                    control.persist()
                yield event
                return
            yield event
    finally:
        if not control.data.get('status'):
            control.stop('cancelled')


def chat_request_control(request: ChatRequest | ClarificationSelection) -> RequestControl:
    if isinstance(request, ChatRequest) and settings.LLM_PROVIDER == "ollama":
        return RequestControl(settings.OLLAMA_CHAT_REQUEST_TIMEOUT_SECONDS)
    return RequestControl(settings.CHAT_REQUEST_TIMEOUT_SECONDS)


@router.post("/message", status_code=status.HTTP_200_OK)
async def handle_chat_message(request: ChatRequest, connection: Request = None):
    control = chat_request_control(request)
    async for event in supervised_events(request, control, connection):
        if event['stage'] == 'timed_out':
            return JSONResponse(event['result'], status_code=504)
        if 'result' in event:
            return event['result']
        if 'error' in event:
            raise HTTPException(event.get('status_code', 500), event['error'])
    raise HTTPException(499, 'Request cancelled')


@router.post("/message/stream")
async def stream_chat_message(request: ChatRequest):
    return chat_stream(request)


@router.post("/clarification/stream")
async def stream_clarification_selection(request: ClarificationSelection):
    return chat_stream(request)


def chat_stream(request):
    control = chat_request_control(request)

    async def stream():
        try:
            async for event in supervised_events(request, control):
                yield json.dumps(event) + "\n"
        finally:
            if not control.data.get('status'):
                control.stop('cancelled')

    # StreamingResponse cancels the iterator on disconnect, invoking its fence.
    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
        "X-Request-Timeout-Seconds": str(control.data["budget_seconds"])})


def process_chat_message(request, db, emit):
    from app.services.project_service import ProjectService

    checkpoint()
    if not ProjectService.get_project(db, request.project_id):
        raise HTTPException(status_code=404, detail="Project not found")
    with pin(db, request.project_id) as snapshot:
        return _process_chat_message(request, db, emit, snapshot.evidence())


def _process_chat_message(request, db, emit, dataset_evidence):
    control = current_request.get()
    original_emit = emit
    def emit(stage, **payload):
        checkpoint()
        original_emit(stage, **payload)
    checkpoint()
    from app.services.measure_clarification import (
        choice_payload, fence_choice_publication, pending_choice,
        require_current_choice, resolve_clarification,
    )

    project_id = request.project_id
    selection = isinstance(request, ClarificationSelection)
    choice_reference = None
    reused_evidence = None
    reused_context = False
    metric_state = None
    confirmed_metric = None
    reply = None
    if selection:
        choice_reference = request.clarification_id
        state = require_current_choice(db, project_id, choice_reference)
        selected_plan = state['options'].get(request.option_id)
        if selected_plan is None:
            raise HTTPException(400, 'That option is not part of the pending clarification.')
        reused_evidence = state.get('dataset_context')
        require_current(db, project_id, reused_evidence)
        reused_context = True
        user_msg = request.option_id
        question = state['question']
        dataset_id = state.get('dataset_id')
        metric_state = state.get('metric_request')
        confirmed_metric = state.get('metric_choices', {}).get(request.option_id)
    else:
        dataset_id = request.dataset_id
        user_msg = question = request.message
        if request.database_id is not None:
            metric_state = {'database':request.database_id,'table_scope':request.table_scope,'question':question}
            if request.clarification_id:
                choice_reference = request.clarification_id
                state = require_current_choice(db, project_id, choice_reference)
                stored = state.get('metric_request') or {}
                if (state.get('kind') != 'documented_free_text' or stored.get('database') != request.database_id
                        or (request.table_scope is not None and request.table_scope != stored.get('table_scope'))):
                    raise HTTPException(409, 'This response does not identify a pending free-text metric clarification.')
                reused_evidence = state.get('dataset_context')
                require_current(db, project_id, reused_evidence)
                reused_context = True
                metric_state, question, reply = stored, stored['question'], user_msg
        elif request.table_scope is not None or request.clarification_id is not None:
            raise HTTPException(400, 'Set database_id to use a documented metric scope or clarification.')
        elif not dataset_id:
            raise HTTPException(400, 'Select a concrete table or explicitly opt in with database_id.')

    metric_review = None
    profile = {}
    if metric_state is not None:
        from app.services.documented_metrics import MetricReview
        metric_review = MetricReview(metric_state['database'], metric_state.get('table_scope'), question,
                                     reply=reply if reply is not None else metric_state.get('reply'),
                                     confirmed=confirmed_metric, scope_plan=state.get('scope_plan') if reply is not None else None)
    elif not selection:
        # Whole database context has no concrete table profile.
        if "::" not in dataset_id and dataset_id.lower().endswith((".db", ".sqlite")):
            raise HTTPException(
                status_code=400,
                detail="Analysis of a whole database is not supported yet. Select a table under the database in the sidebar, then ask your question. You can still ask to join it with other tables."
            )
        if not DatasetManager.get_dataset(db, dataset_id=dataset_id):
            raise HTTPException(status_code=404, detail="Dataset not found")
        profile = MetadataService.request_profile(dataset_id)
        if not profile:
            raise HTTPException(status_code=404, detail="Dataset profile not found in catalog cache")

    user_history_id = str(uuid.uuid4())
    db_user_msg = DBChatHistory(
        id=user_history_id, project_id=project_id, role="user", content=user_msg, type="text",
    )
    if not selection:
        db.add(db_user_msg)
        db.commit()
        emit("classifying")

    # Classification and table-selection failures terminate this request.
    # Never turn an unavailable model into a new conversation-mode model call.
    intent = None
    context_resolution=None
    completion_contract=None
    planner_diagnostics=[]
    if control: control.data["planner_diagnostics"] = planner_diagnostics
    requested_analysis=None
    measure_choice=None
    scope_authority=None
    choice_needs_confirmation=False
    try:
        from app.analysis.operations import validate_plan
        from app.services.analysis_context import load_context
        from app.services.planned_analysis import UnsupportedOperation, run, validate_context
        from app.services.publication_scope import (
            LIMITED_REPORT_OPTION, grouped_limits, needs_confirmation, proposal,
            require_custom_scope, verify_client_plan,
        )

        if selection:
            history = None
            plan_response = {'intent': 'SIMPLE', 'context_action': 'standalone',
                             'analysis_plan': selected_plan}
        else:
            from app.services.metric_followup import requested_year, year_followup
            year = requested_year(question) if metric_review is not None and reply is None else None
            history = load_context(db, project_id, documented_database=metric_review.database if year else None)
            measure_choice = pending_choice(history) if metric_review is None else None
            with phase('planning'):
                if year is not None:
                    entry, plan_response = year_followup(history, year)
                    require_current(db, project_id, entry.get('dataset_context'))
                    from app.services.documented_metrics import MetricReview
                    confirmed_metric = entry['metric_id']
                    metric_review = MetricReview(metric_review.database, metric_review.table_scope,
                                                 question, confirmed=confirmed_metric)
                elif metric_review is not None:
                    metric_review._definition()
                    plan_response = QueryPlanner.plan_query(metric_review.prompt_question(), {},
                        diagnostics=planner_diagnostics, metric_review=metric_review)
                else:
                    plan_response = QueryPlanner.plan_query(user_msg, {**profile, 'dataset_id': dataset_id},
                        analysis_context=history, diagnostics=planner_diagnostics)
        checkpoint()
        plan_response=validate_plan(plan_response,history=history)
        intent=plan_response['intent']
        if intent == 'COMPLEX' and not constants.CUSTOM_PYTHON_ENABLED:
            raise UnsupportedOperation(constants.CUSTOM_PYTHON_UNAVAILABLE)
        requested_analysis=plan_response.get('analysis_plan')
        action=plan_response.get('context_action','standalone')
        clarification_text=None
        metric_evidence = None
        if metric_review is not None:
            metric_review.review(plan_response, check_plan=False, allow_inherit=not selection and year is not None)
            if requested_analysis:
                metric_evidence = metric_review.check(requested_analysis)
                if reply is not None and state.get('scope_plan'):
                    metric_review.require_scope(state['scope_plan'], requested_analysis)
            if not metric_evidence and not plan_response.get('unsupported_reason'):
                if selection:
                    raise HTTPException(409, 'The stored metric plan cannot be approved. Start a fresh request.')
                template = requested_analysis
                if reply is not None:
                    template = state.get('scope_plan') or template
                clarification_text, measure_choice = metric_review.clarify(template, plan_response.get('clarification'))
                measure_choice['dataset_context'] = dataset_evidence
                if reply is not None and state['prompts'] >= 2 and not measure_choice['options']:
                    clarification_text = 'A fresh request needs an exact documented metric or an explicit aggregation and column.'
                if reply is not None:
                    measure_choice['prompts'] = min(state['prompts'] + 1, 2)
                action = 'clarify'
                requested_analysis = None
            elif intent != 'SIMPLE' and not plan_response.get('unsupported_reason'):
                raise UnsupportedOperation('This opt-in route requires a typed analysis. No custom calculation ran.')
        elif action=='clarify' or plan_response.get('clarification_options'):
            if measure_choice and action != 'standalone':
                choice_reference = history['unresolved_request']['message_id']
                reused_evidence = measure_choice.get('dataset_context')
                require_current(db, project_id, reused_evidence)
                reused_context = True
            requested_analysis,clarification_text,state=resolve_clarification(plan_response,history,user_msg,dataset_id)
            if requested_analysis and measure_choice:
                question = measure_choice['question']
                dataset_id = measure_choice.get('dataset_id', dataset_id)
                choice = (plan_response.get('clarification_reply') or {}).get('choice')
                choice_needs_confirmation = (
                    choice in measure_choice.get('disclosed_choices', [])
                    or needs_confirmation(requested_analysis, dataset_id)
                )
            if not requested_analysis:
                if state and not (measure_choice and action != 'standalone'):
                    state = {**state, 'dataset_context': dataset_evidence}
                measure_choice=state
            action='standalone' if requested_analysis else 'clarify'
        else:
            measure_choice=None
        if action=='clarify':
            agent_result={'type':'text','content':clarification_text,
                          'clarification_required':True,'analysis_status':'clarification'}
        elif plan_response.get('unsupported_reason'):
            agent_result={'failed':True,'unsupported':True,'analysis_status':'unsupported','type':'text',
                          'content':plan_response['unsupported_reason']}
        elif intent=='SIMPLE':
            if not requested_analysis:
                from app.services.request_requirements import RequestIncomplete
                raise RequestIncomplete('No complete typed analysis plan was provided. No substitute calculation was run.')
            baseline=None
            reference=None
            if action=='inherit':
                from app.services.output_identity import referenced_entry, referenced_spec
                reference=plan_response.get('reference_message_id')
                reused_evidence = referenced_entry(history, reference).get('dataset_context')
                require_current(db, project_id, reused_evidence)
                reused_context = True
                validate_context(requested_analysis,history,reference=reference,changed_fields=plan_response.get('changed_fields',[]))
                baseline=referenced_spec(history,reference)
                context_resolution={'reference_message_id':reference,
                    'updated_fields':plan_response.get('changed_fields',[])}
            if selection:
                if state.get('kind')=='analysis_scope' or request.option_id in state.get('disclosed_choices',[]):
                    scope_authority='confirmed_choice'
            elif request.authorized_analysis is not None and not choice_needs_confirmation:
                verify_client_plan(requested_analysis,request.authorized_analysis,history=history,reference=reference)
                scope_authority='structured_request'
            if metric_review:
                requested_analysis = metric_review.bind_labels(requested_analysis, metric_evidence)
            selected_scope = metric_review.table_scope if metric_review else dataset_id
            additional_metric_scope = metric_review and (
                metric_review.needs_scope_approval(metric_evidence) or (reply is not None and not state.get('scope_plan')))
            # A general scope/measure approval (including a legacy saved button)
            # does not authorize a narrower grouped table. Require the exact
            # client specification or a dedicated, disclosed ranking action.
            ranking_authorized = scope_authority == 'structured_request' or (
                selection and state.get('kind') == 'analysis_scope' and request.option_id == LIMITED_REPORT_OPTION)
            needs_ranking_approval = grouped_limits(requested_analysis) and not ranking_authorized
            if needs_ranking_approval or choice_needs_confirmation or (not scope_authority and (
                    additional_metric_scope or needs_confirmation(requested_analysis,selected_scope,baseline))):
                clarification_text,measure_choice=proposal(requested_analysis,question,dataset_id)
                measure_choice['dataset_context'] = dataset_evidence
                if metric_review:
                    measure_choice['metric_request'] = metric_review.state()
                    if confirmed_metric is not None:
                        measure_choice['metric_choices'] = dict.fromkeys(measure_choice['options'], confirmed_metric)
                agent_result={'type':'text','content':clarification_text,
                              'clarification_required':True,'analysis_status':'clarification'}
            else:
                if reused_context:
                    require_current(db, project_id, reused_evidence)
                agent_result,completion_contract=run(requested_analysis,db,emit,user_authority=scope_authority,
                    **({'metric_evidence': metric_evidence} if metric_evidence else {}))
                agent_result['analysis_plan']=requested_analysis
                agent_result['scope_authority']=scope_authority or ('saved_baseline' if baseline else 'model_interpretation')
        else:
            # Conversation and custom Python never substitute for a missing
            # deterministic plan. Python keeps its independent export verifier.
            if intent=='COMPLEX':
                from app.services.request_requirements import validate_structured_plan
                completion_contract=plan_response.get('request_requirements')
                validate_structured_plan(plan_response,completion_contract or {})
                require_custom_scope(completion_contract or {},dataset_id)
            agent_result=Agent.run(user_query=user_msg,intent=intent,profile=profile,
                dataset_id=dataset_id,project_id=project_id,db=db,max_turns=5,emit=emit,
                **({"completion_contract":completion_contract} if completion_contract else {}))
    except HTTPException:
        raise
    except Exception as e:
        from app.analysis.operations import ContractError
        from app.services.output_identity import OutputIdentityError
        from app.llm.table_selector import SourceClarification
        from app.services.request_requirements import RequestIncomplete
        plan_rejection=isinstance(e,ContractError) or bool(planner_diagnostics and not planner_diagnostics[-1].get('accepted'))
        validation_error=(planner_diagnostics[-1]['error'] if plan_rejection and planner_diagnostics and not planner_diagnostics[-1].get('accepted') else str(e))
        if metric_review is not None and isinstance(e, ContractError):
            validation_error = str(e)
        if isinstance(e,RequestIncomplete) or plan_rejection:intent="SIMPLE"
        agent_result = {
            "failed": True,
            **({"clarification_required":True,"analysis_status":"clarification"} if isinstance(e,(OutputIdentityError,SourceClarification)) else {}),
            **({"request_incomplete":True,"validation_error":validation_error} if isinstance(e,RequestIncomplete) or plan_rejection else {}),
            "content": (str(e) if isinstance(e,(UnsupportedOperation,RequestIncomplete)) else
                        'Plan validation stopped before calculation: '+validation_error
                        if plan_rejection else f"Analysis stopped: {e}"),
            "type": "text",
            **({"unsupported":True,"analysis_status":"unsupported"} if isinstance(e,UnsupportedOperation) else {}),
        }

    checkpoint()
    emit("validating")
    # --- Step 5: Save assistant response and return ---
    assistant_id = str(uuid.uuid4())
    if intent in {'SIMPLE','COMPLEX'} and not agent_result.get('clarification_required') and not agent_result.get('unsupported'):
        from app.services.analysis_package import finalize
        with phase("publication_verification"):
            agent_result=finalize(agent_result,question,project_id,assistant_id,completion_contract)
    elif intent=='CONVERSATION':agent_result['analysis_status']='not_applicable'
    failed = agent_result.pop("failed", False)
    content = agent_result.get("content", "")
    msg_type = agent_result.get("type", "text")

    emit("preparing_answer")
    # Build metadata from agent results (code, chart, raw data)
    metadata = {"question": question, "user_message_id": user_history_id}
    if control:
        metadata.update(request_id=control.id, request_stage=terminal_stage(agent_result, failed),
                        elapsed_ms=control.elapsed())
    if planner_diagnostics:
        metadata['planner_diagnostics']=planner_diagnostics
        agent_result['planner_diagnostics']=planner_diagnostics
    if requested_analysis:
        from app.analysis.operations import sanitize
        metadata['requested_analysis']=sanitize(requested_analysis)
    metadata['analysis_failed']=failed
    if measure_choice and not selection and not choice_reference and failed:
        choice_reference = history['unresolved_request']['message_id']
    if failed or agent_result.get('clarification_required'):
        metadata['unresolved_intent']={'question':user_msg,'plan':requested_analysis,
            **({'measure_choice':measure_choice} if measure_choice else {}),
            **({'requirements':completion_contract} if intent=='COMPLEX' else {})}
    if agent_result.get('analysis_package'):metadata['analysis_package']=agent_result['analysis_package']
    if agent_result.get('analysis_status'):metadata['analysis_status']=agent_result['analysis_status']
    if agent_result.get('scalar_answer'):metadata['scalar_answer']=True
    if context_resolution:metadata['context_resolution']=context_resolution
    if not failed:
        from app.services.analysis_context import from_result
        context=from_result(agent_result)
        if context:metadata['analysis_context']=context
    if agent_result.get("calculation"):
        metadata["calculation"] = agent_result["calculation"]
    if agent_result.get("results"):
        metadata["results"] = agent_result["results"]
    if agent_result.get("code"):
        metadata["code"] = agent_result["code"]
    if agent_result.get("artifacts"):
        metadata["artifacts"] = agent_result["artifacts"]
    if agent_result.get("chart_base64"):
        metadata["chart_base64"] = agent_result["chart_base64"]
    # Saved tables and artifacts can reopen even when another output failed.
    # A completed package can also reopen as a summary without a result table.
    if (metadata.get('results') or metadata.get('artifacts')
            or (metadata.get('analysis_package') or {}).get('status') == 'complete'):
        metadata['dataset_context'] = agent_result['dataset_context'] = dataset_evidence

    db_assistant_msg = DBChatHistory(
        id=assistant_id,
        project_id=project_id,
        role="assistant",
        content=content,
        type=msg_type,
        metadata_json=json.dumps(metadata) if metadata else None,
    )
    response = {
        "id": assistant_id,
        "question": question,
        "role": "assistant",
        "content": content,
        "type": msg_type,
        "intent": intent,
        "request_stage": terminal_stage(agent_result, failed),
        **({"elapsed_ms": control.elapsed()} if control else {}),
        **{k: v for k, v in agent_result.items() if k not in ("content", "type")},
    }
    if 'measure_choice' in metadata.get('unresolved_intent', {}):
        response['clarification'] = choice_payload(assistant_id, measure_choice, project_id)
    if selection and failed:
        # The saved choice remains available after a transient calculation error.
        return {"role": "assistant", "type": "text", "content": content,
                "analysis_status": agent_result.get("analysis_status", "failed")}, failed

    # Potentially slow inserts/lock acquisition stay outside the publication fence.
    # If they outlive the budget, SessionLocal rolls back the uncommitted row.
    emit("publishing")
    if choice_reference:
        fence_choice_publication(db, project_id, choice_reference)
    if selection:
        db.add(db_user_msg)
    db.add(db_assistant_msg)
    db.flush()
    if reused_context:
        # Recheck while the history write holds the same SQLite writer lock
        # used by context replacement. A superseded action cannot publish.
        require_current(db, project_id, reused_evidence)
    with control.publication() if control else nullcontext():
        db.commit()
        if control:
            control.outcome = (response, failed)
            control.data['published_ms'] = control.elapsed()
    return response, failed
