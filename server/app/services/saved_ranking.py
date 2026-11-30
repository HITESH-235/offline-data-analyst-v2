"""Execute a saved ranking again with only its verified output limit increased."""
import copy
import json
import uuid

from fastapi import HTTPException

from app.analysis.operations import matches, validate_plan
from app.models.chat import DBChatHistory
from app.services.analysis_package import finalize
from app.services.planned_analysis import run
from app.services.request_control import checkpoint, current_request


def expand(request, db, emit):
    from app.services.dataset_context import pin

    with pin(db, request[0]) as snapshot:
        return _expand(request, db, emit, snapshot.evidence())


def _expand(request, db, emit, dataset_evidence):
    project, analysis, output, limit = request
    message = db.query(DBChatHistory).filter_by(project_id=project, id=analysis, role='assistant').first()
    if not message or not message.metadata_json or len(message.metadata_json) > 8 * 1024 * 1024:
        raise HTTPException(404, 'Saved analysis not found.')
    from app.services.metadata_service import MetadataService
    from app.services.dataset_context import require_current
    from app.services.ranking_source import is_ranking, source_version

    try:
        metadata = json.loads(message.metadata_json)
    except ValueError:
        raise HTTPException(409, 'This saved analysis has invalid provenance.') from None
    if not isinstance(metadata, dict) or metadata.get('analysis_deleted'):
        raise HTTPException(404, 'Saved analysis not found.')
    pack = metadata.get('analysis_package') or {}
    table = next((t for t in pack.get('tables', []) if t['id'] == output), None)
    if not table:
        raise HTTPException(404, 'Saved calculation output not found.')
    params, result, source = (table.get(k) for k in ('parameters', 'result', 'source'))
    if not all(isinstance(value, dict) for value in (params, result, source)) or not source.get('tables'):
        raise HTTPException(409, 'This saved analysis has incomplete provenance.')
    if (pack.get('status') != 'complete' or table.get('completion_status') != 'complete'
            or not is_ranking(table.get('tool'), params) or not matches('aggregation', params, result)):
        raise HTTPException(409, 'This output is not a verified grouped ranking.')
    if limit <= params['limit']:
        raise HTTPException(400, 'Choose a limit larger than the saved ranking limit.')
    version = result.get('ranking_source_version')
    if not version:
        raise HTTPException(409, 'This saved ranking has no verifiable source version. Run a new ranking from the current dataset.')
    require_current(db, project, metadata.get('dataset_context'), allow_context_free_legacy=True)
    if result.get('documented_metric'):
        raise HTTPException(409, 'Run a fresh opt-in metric request for a larger ranking.')
    if version != source_version(source, MetadataService.request_catalog().get('tables', {})):
        raise HTTPException(409, 'The saved ranking source or metadata changed. Run a new ranking from the current dataset.')

    params = {**copy.deepcopy(params), 'limit': limit}
    presentation = {key: True for key in ('table_requested', 'table_in_chat') if pack.get('presentation', {}).get(key)}
    question = metadata.get('question') or 'Saved grouped ranking'
    envelope = {'intent': 'SIMPLE', 'analysis_plan': {
        'source': copy.deepcopy(source), 'outputs': [{'id': output, 'kind': 'aggregation', 'parameters': params}],
        'chart_scope': pack.get('chart_scope') or {}, 'presentation': presentation,
    }}
    try:
        plan = validate_plan(envelope)['analysis_plan']
        authority = next((unit.get('authority') for unit in (result.get('unit_evidence') or {}).values()
                          if unit.get('basis')=='explicit_user'),None)
        raw, contract = run(plan, db, emit,user_authority=authority)
    except ValueError as error:
        raise HTTPException(409, 'The saved ranking no longer validates: ' + str(error)) from None
    raw['analysis_plan'] = plan
    ident = str(uuid.uuid4())
    answer = finalize(raw, question, project, ident, contract)
    fresh = answer['analysis_package']
    if fresh['status'] != 'complete' or len(fresh['tables']) != 1:
        raise HTTPException(409, 'Expansion did not produce a complete verified ranking.')
    expanded, = fresh['tables']
    fresh_result = expanded['result']
    if (expanded['id'] != output or expanded['source'] != source or expanded['parameters'] != params
            or fresh_result.get('ranking_source_version') != version
            or fresh_result['data'][:len(result['data'])] != result['data']):
        raise HTTPException(409, 'The verified ranking source, scope or ordering changed during expansion.')

    expansion = {'analysis_id': analysis, 'output_id': output, 'limit': limit,
                 'available_groups': fresh_result['result_scope']['full_group_count']}
    fresh['ranking_expansion'] = expansion
    content = answer['content']
    if limit > expansion['available_groups']:
        content += f"\n\nRequested {limit:,} groups. Only {expansion['available_groups']:,} exist in the selected population."
    read_metadata = message.metadata_json
    record = {'question': question, 'analysis_package': fresh, 'results': fresh_result,
              'analysis_status': 'complete', 'calculation': answer['calculation'], 'report_action': 'ranking_expansion',
              'dataset_context': dataset_evidence}
    response = {'id': ident, 'question': question, 'content': content, 'result': fresh_result,
                'tables': source['tables'], 'analysisPackage': fresh, 'analysisStatus': 'complete',
                'calculation': answer['calculation'], 'datasetContext': dataset_evidence}
    emit('publishing')
    db.add(DBChatHistory(id=ident, project_id=project, role='assistant', type='table',
                         content=content, metadata_json=json.dumps(record, allow_nan=False)))
    db.flush() # SQLite serializes writes during the final check of the original.
    checkpoint()
    require_current(db, project, metadata.get('dataset_context'), allow_context_free_legacy=True)
    original = db.query(DBChatHistory.metadata_json).filter_by(project_id=project, id=analysis).scalar()
    if original != read_metadata:
        raise HTTPException(409, 'The original saved ranking changed during expansion.')
    control = current_request.get()
    with control.publication():
        db.commit()
        control.outcome = (response, False)
        control.data['published_ms'] = control.elapsed()
    return response, False
