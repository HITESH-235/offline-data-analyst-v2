"""Register output identities once; bind follow-ups to successful stored outputs."""
import copy
import uuid
from app.analysis.operations import ContractError

class OutputIdentityError(ContractError):pass


def index_outputs(outputs,where='$.analysis_plan.outputs'):
    indexed={}
    for output in outputs:
        identity=output.get('id')
        if not isinstance(identity,str) or not identity:raise OutputIdentityError(where,'a canonical output must have a registered identity')
        if identity in indexed:raise OutputIdentityError(where,'duplicate output identity '+identity)
        indexed[identity]=output
    return indexed


def planner_history(history):
    """Expose short request-local handles; canonical storage keeps real ids."""
    result=copy.deepcopy(history)
    for i,entry in enumerate(result.get('recent_successes',[]),1):
        entry['message_id']='success_'+str(i)
        entry.pop('dataset_context', None)
    return result


def referenced_entry(history,reference):
    candidates=[e for i,e in enumerate(history.get('recent_successes',[]),1)
                if reference in {e['message_id'],'success_'+str(i)}]
    if not reference or len(candidates)!=1:raise OutputIdentityError('$.reference_message_id','identify one successful stored specification; clarify a missing or ambiguous reference')
    return candidates[0]


def referenced_spec(history,reference):
    prior=referenced_entry(history,reference)
    plan=(prior.get('analysis') or {}).get('plan')
    if not plan:raise OutputIdentityError('$.reference_message_id','this saved result has no stable typed output identities; use a standalone specification')
    index_outputs(plan['outputs'])
    return plan


def resolve_outputs(value,history=None):
    """Consume structural references, leaving only canonical ids and paths.

    Supplied standalone ids are retained as registered legacy/local ids; omitted
    ids are allocated by the system. Once registered, spelling has no semantics.
    A single-output baseline has one structural owner, regardless of draft name.
    Multi-output renames still need explicit references or a unique change anchor.
    """
    result=copy.deepcopy(value)
    root_ref = result.get('reference_output_id') if isinstance(result, dict) else None
    if isinstance(result, dict) and 'reference_output_id' in result:
        plan = result.get('analysis_plan')
        outputs = plan.get('outputs') if isinstance(plan, dict) else None
        path = '$.reference_output_id'
        if (result.get('context_action') != 'inherit' or history is None
                or not isinstance(root_ref, str) or not root_ref
                or not isinstance(outputs, list) or not outputs or any(not isinstance(o, dict) for o in outputs)):
            raise OutputIdentityError(path, 'a root output reference requires a successful follow-up and an identifiable output')
        prior = referenced_spec(history, result.get('reference_message_id'))
        if root_ref not in index_outputs(prior['outputs']):
            raise OutputIdentityError(path, 'unknown stored output reference '+root_ref)
        owners = outputs if len(outputs) == 1 else [
            o for o in outputs if o.get('id') == root_ref or o.get('reference_output_id') == root_ref]
        if len(owners) != 1:
            raise OutputIdentityError(path, 'ambiguous output owner; put reference_output_id inside its output')
        owner = owners[0]
        if 'reference_output_id' in owner and owner['reference_output_id'] != root_ref:
            raise OutputIdentityError(path, 'conflicts with the reference inside its output')
        owner['reference_output_id'] = result.pop('reference_output_id')
    if not isinstance(result,dict) or result.get('context_action')=='clarify' or not isinstance(result.get('analysis_plan'),dict):return result
    plan=result['analysis_plan'];outputs=plan.get('outputs')
    if not isinstance(outputs,list) or any(not isinstance(o,dict) for o in outputs):return result
    inherit=result.get('context_action')=='inherit'
    if not inherit:
        for out in outputs:
            if out.get('reference_output_id'):raise OutputIdentityError('$.analysis_plan.outputs','output references require a successful follow-up baseline')
            out.pop('reference_output_id',None)
            if out.get('id') is None:out['id']='output_'+uuid.uuid4().hex
        index_outputs(outputs)
        return result
    if history is not None:
        result['reference_message_id']=referenced_entry(history,result.get('reference_message_id'))['message_id']
    prior=referenced_spec(history,result.get('reference_message_id')) if history is not None else None
    if prior is None:
        # Schema/repair snapshots lack project state. Consume explicit references,
        # but baseline-dependent reconciliation happens once at request planning.
        for out in outputs:
            ref=out.pop('reference_output_id',None)
            if ref:out['id']=ref
        index_outputs(outputs)
        return result
    existing=index_outputs(prior['outputs']);assigned=set();aliases={};pending=[]
    paths=result.get('changed_fields') or []
    anchors={key for key in existing if any(isinstance(p,str) and any(p=='outputs.'+key+'.'+section or p.startswith('outputs.'+key+'.'+section+'.') for section in ('parameters','source')) for p in paths)}
    def bind(out,target):
        draft=out.get('id')
        if target not in existing:raise OutputIdentityError('$.analysis_plan.outputs.reference_output_id','unknown stored output reference '+str(target))
        if target in assigned:raise OutputIdentityError('$.analysis_plan.outputs','multiple drafts reference the same stored output')
        if draft in existing and draft!=target:raise OutputIdentityError('$.analysis_plan.outputs','crossed output id and reference_output_id declarations')
        if draft and draft!=target:
            if draft in aliases:raise OutputIdentityError('$.analysis_plan.outputs','ambiguous draft output alias')
            aliases[draft]=target
        out['id']=target;out.pop('reference_output_id',None);assigned.add(target)
    for out in outputs:
        ref=out.get('reference_output_id')
        if ref is not None:
            if not isinstance(ref,str) or not ref:raise OutputIdentityError('$.analysis_plan.outputs.reference_output_id','use a nonempty stored output identity')
            bind(out,ref)
        elif out.get('id') in existing:bind(out,out['id'])
        else:pending.append(out)
    unbound=set(existing)-assigned
    if pending:
        targets=unbound if len(existing)==len(outputs)==1 else unbound & anchors
        if len(pending)!=1 or len(unbound)!=1 or len(targets)!=1:
            raise OutputIdentityError('$.analysis_plan.outputs','cannot prove a unique output mapping; use reference_output_id for each existing output. Adding/removing outputs is unsupported in a follow-up')
        bind(pending[0],next(iter(targets)))
    if assigned!=set(existing) or len(outputs)!=len(existing):raise OutputIdentityError('$.analysis_plan.outputs','adding/removing outputs is unsupported in a follow-up; clarify a standalone calculation')
    resolved=[]
    for path in paths:
        matches=[(alias,target) for alias,target in aliases.items() if isinstance(path,str) and path.startswith('outputs.'+alias+'.')]
        if len(matches)>1:raise OutputIdentityError('$.changed_fields','ambiguous output reference in change path')
        if matches:
            alias,target=matches[0];path='outputs.'+target+path[len('outputs.'+alias):]
        resolved.append(path)
    result['changed_fields']=resolved
    index_outputs(outputs)
    return result
