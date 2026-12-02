import json, os, sqlite3, subprocess, sys, time, urllib.request, urllib.error, uuid
from datetime import datetime, timezone
from pathlib import Path

idx=int(sys.argv[1]); schema=sys.argv[2]; requested_warm=sys.argv[3]=='warm'
root=Path('workspace/evaluations/m4-final-reliability-2026-12-02').resolve()
base='http://127.0.0.1:18029/api/v1'
model='qwen2.5-coder:7b'
run_id=f'{idx:02d}-{schema}-{"warm" if requested_warm else "cold"}'
out=root/'attempts'/run_id; out.mkdir(parents=True,exist_ok=True)
fixture=root/'fixtures'/f'{schema}.sqlite'
context=json.loads((root/'fixtures'/f'{schema}-context.json').read_text())
question={'dispatch':'Show yield by sector for 2025 with a chart.',
          'production':'Show yield by region for 2025 with a chart.'}[schema]


def ollama_ps():
    p=subprocess.run(['docker','exec','ollama','ollama','ps'],text=True,capture_output=True)
    return p.stdout

def write_json(name,obj): (out/name).write_text(json.dumps(obj,indent=2,ensure_ascii=False))
def api_json(method,path,payload=None,headers=None,timeout=30):
    data=json.dumps(payload).encode() if payload is not None else None
    h={'Content-Type':'application/json',**(headers or {})}
    req=urllib.request.Request(base+path,data=data,headers=h,method=method)
    with urllib.request.urlopen(req,timeout=timeout) as resp:
        body=resp.read()
        return resp.status,json.loads(body) if body else None

def stream_post(path,payload,name,timeout=630):
    data=json.dumps(payload).encode()
    req=urllib.request.Request(base+path,data=data,headers={'Content-Type':'application/json'},method='POST')
    started=time.monotonic(); events=[]; status=None; err=None
    try:
        with urllib.request.urlopen(req,timeout=timeout) as resp:
            status=resp.status
            with (out/name).open('wb') as capture:
                for line in resp:
                    capture.write(line); capture.flush()
                    if line.strip():
                        try: events.append(json.loads(line))
                        except Exception: pass
    except urllib.error.HTTPError as e:
        status=e.code; err=e.read().decode('utf-8','replace')
    except Exception as e:
        err=f'{type(e).__name__}: {e}'
    return status,events,round(time.monotonic()-started,3),err

if not requested_warm:
    subprocess.run(['docker','exec','ollama','ollama','stop',model],capture_output=True,text=True)
    for _ in range(20):
        before=ollama_ps()
        if model not in before: break
        time.sleep(.25)
else:
    before=ollama_ps()

before=ollama_ps()
observed_warm=model in before
(out/'ollama-before.txt').write_text(before)
(out/'request.json').write_text(json.dumps({'schema':schema,'question':question,'model':model,
    'requested_residency':'warm' if requested_warm else 'cold','observed_residency':'warm' if observed_warm else 'cold',
    'request_deadline_seconds':600},indent=2))

# One fresh project per attempt prevents the prior saved report from being interpreted as follow-up context.
project_name=f'm4-final-reliability-{run_id}-{uuid.uuid4().hex[:6]}'
code,project=api_json('POST','/projects/',{'name':project_name})
write_json('project.json',project)
# Multipart upload using only stdlib; the same frozen SQLite file is used each time.
boundary='----M4'+uuid.uuid4().hex
file_bytes=fixture.read_bytes(); filename='observations.sqlite'
body=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
      'Content-Type: application/vnd.sqlite3\r\n\r\n').encode()+file_bytes+f'\r\n--{boundary}--\r\n'.encode()
req=urllib.request.Request(base+f'/datasets/project/{project["id"]}',data=body,
    headers={'Content-Type':f'multipart/form-data; boundary={boundary}'},method='POST')
with urllib.request.urlopen(req,timeout=60) as resp: upload=json.loads(resp.read())
write_json('upload.json',upload)
ctx_req=urllib.request.Request(base+f'/datasets/project/{project["id"]}/{upload["id"]}/context',
    data=json.dumps(context).encode(),headers={'Content-Type':'application/json'},method='PUT')
with urllib.request.urlopen(ctx_req,timeout=30) as resp: attached=json.loads(resp.read())
write_json('context-attach.json',attached)

request={'project_id':project['id'],'database_id':upload['id'],'message':question}
start_iso=datetime.now(timezone.utc).isoformat()
status,events,elapsed,error=stream_post('/chat/message/stream',request,'chat.ndjson')
write_json('request-result.json',{'status_code':status,'elapsed_seconds':elapsed,'error':error,'events':len(events),'started_at':start_iso})
request_id=next((event.get('request_id') for event in events if event.get('request_id')),None)
final=next((event.get('result') for event in reversed(events) if event.get('result')),None)
if final is None and events:
    final=events[-1].get('result')
if final is not None: write_json('chat-result.json',final)
confirmation_elapsed=None; confirm_result=None; confirm_error=None
if final and final.get('analysis_status')=='clarification' and final.get('clarification',{}).get('options'):
    options=final['clarification']['options']
    option=next((item.get('id') for item in options if item.get('id')=='run_report'),None)
    if option:
        cstatus,cevents,confirmation_elapsed,confirm_error=stream_post('/chat/clarification/stream',
            {'project_id':project['id'],'clarification_id':final['clarification']['id'],'option_id':option},
            'confirmation.ndjson')
        confirm_result=next((event.get('result') for event in reversed(cevents) if event.get('result')),None)
        write_json('confirmation-meta.json',{'status_code':cstatus,'elapsed_seconds':confirmation_elapsed,
                                             'error':confirm_error,'events':len(cevents)})
        if confirm_result is not None: write_json('confirmed-result.json',confirm_result)
result=confirm_result or final
try:
    code,analyses=api_json('GET',f'/projects/{project["id"]}/analyses',timeout=60)
except Exception as e:
    code,analyses=None,[]
    write_json('analyses-error.json',{'error':str(e)})
write_json('analyses.json',analyses)
(out/'ollama-after.txt').write_text(ollama_ps())
if request_id:
    diag_path=root/'data'/'workspace'/'evaluations'/'request-deadlines'/f'{request_id}.json'
    if diag_path.exists():
        diag=json.loads(diag_path.read_text()); write_json('request-diagnostics.json',diag)
    else: diag={}
else: diag={}

expected={
'dispatch': {'ids':[101,102,105,106], 'rows':{'North':120,'South':75}, 'measure':'amount_eur',
             'group':'sector','unit':'EUR','label':'Cleared yield','tables':{'receipts','settlements','territories'},
             'filter_groups':[[('record_year','==',2025,'number'),('settlement_year','==',2025,'number')],
                              [('record_state','==','cleared','string'),('state','==','cleared','string')]],},
'production': {'ids':[201,202,205,206,207], 'contributors':[201,202,205,206], 'rows':{'North':25,'South':10},
                'measure':'mass_kg','group':'region_name','unit':'kg','label':'Usable yield',
                'tables':{'readings','production_runs','regions'},
                'filter_groups':[[('reading_year','==',2025,'number'),('run_year','==',2025,'number')],
                               [('run_finalized','==',1,'number'),('finalized','==',1,'number')],
                               [('classification','==','commercial','string')]]}}[schema]
if schema=='dispatch':
    sql='''SELECT r.receipt_id,t.sector,r.amount_eur FROM receipts r JOIN settlements s USING(settlement_id) JOIN territories t USING(territory_id) WHERE s.settlement_year=2025 AND s.state='cleared' ORDER BY r.receipt_id'''
    grouped='''SELECT t.sector,SUM(r.amount_eur) FROM receipts r JOIN settlements s USING(settlement_id) JOIN territories t USING(territory_id) WHERE s.settlement_year=2025 AND s.state='cleared' GROUP BY t.sector ORDER BY t.sector'''
else:
    sql='''SELECT x.reading_key,g.region_name,x.mass_kg FROM readings x JOIN production_runs p USING(run_code) JOIN regions g USING(region_code) WHERE p.run_year=2025 AND p.finalized=1 AND x.classification='commercial' ORDER BY x.reading_key'''
    grouped='''SELECT g.region_name,SUM(x.mass_kg) FROM readings x JOIN production_runs p USING(run_code) JOIN regions g USING(region_code) WHERE p.run_year=2025 AND p.finalized=1 AND x.classification='commercial' GROUP BY g.region_name ORDER BY g.region_name'''
with sqlite3.connect(fixture) as db:
    contributors=db.execute(sql).fetchall(); expected_rows=db.execute(grouped).fetchall()
write_json('independent-sql.json',{'contributors':contributors,'grouped':expected_rows})

planner_calls=diag.get('model_calls',[]); plan_diag=(final or {}).get('planner_diagnostics',[])
first_valid=bool(plan_diag and plan_diag[0].get('accepted'))
repairs=sum(c.get('purpose')=='schema_repair' for c in planner_calls)
report=None
if result and result.get('analysis_status')=='complete':
    result_obj=result.get('results') or {}
    label=expected['label']
    if isinstance(result_obj,dict) and result_obj.get('data'):
        actual_rows=sorted((row.get(expected['group']),row.get(label)) for row in result_obj['data'])
    else: actual_rows=[]
    actual_source={x.split('::')[-1] for x in (result.get('analysis_plan',{}).get('source',{}).get('tables') or [])}
    output=(result.get('analysis_plan',{}).get('outputs') or [{}])[0]
    params=output.get('parameters') or {}
    measure=(params.get('measures') or [{}])[0]
    chart_pref=(result.get('analysis_plan',{}).get('chart_scope') or {}).get('preference')
    charts=(result.get('analysis_package',{}).get('charts') or [])
    saved=next((item for item in analyses if item.get('id')==result.get('id')),None)
    saved_result=(saved or {}).get('result') or {}
    saved_pkg=(saved or {}).get('analysisPackage') or {}
    reopened_rows=sorted((row.get(expected['group']),row.get(label)) for row in saved_result.get('data',[]))
    reopened_charts=saved_pkg.get('charts') or []
    chart_table_ok=False
    if reopened_charts:
        table_id=reopened_charts[0].get('table_id')
        table=next((t for t in saved_pkg.get('tables',[]) if t.get('id')==table_id),None)
        chart_table_ok=bool(table and table.get('result',{}).get('data')==saved_result.get('data'))
    unit_ok=result_obj.get('units')=={label:expected['unit']}
    actual_filters={(f.get('column'),f.get('operator'),f.get('value'),f.get('value_type')) for f in params.get('filters',[])}
    filters_ok=(len(actual_filters)==len(expected['filter_groups']) and
                all(sum(tuple(choice) in actual_filters for choice in group)==1
                    for group in expected['filter_groups']))
    calculation_correct=(actual_source==expected['tables'] and measure.get('column')==expected['measure'] and measure.get('operation')=='sum'
        and params.get('group_by')==[expected['group']] and actual_rows==expected_rows and filters_ok
        and unit_ok and saved is not None and reopened_rows==expected_rows)
    chart_preference_match=(chart_pref=='required')
    chart_output_ok=(len(charts)==1 and chart_preference_match and chart_table_ok)
    semantically_correct=calculation_correct and chart_output_ok
    report={'analysis_status':'complete','first_pass_valid':first_valid,'repairs':repairs,
        'model_calls':diag.get('model_call_count'),'token_usage':diag.get('token_usage'),
        'prompt_budget':diag.get('planner_prompt_budgets'),'model_durations_ms':[c.get('duration_ms') for c in planner_calls],
        'request_elapsed_ms':diag.get('elapsed_ms'),'chat_http_elapsed_s':elapsed,'confirmation_elapsed_s':confirmation_elapsed,
        'residency_requested':'warm' if requested_warm else 'cold','residency_observed':'warm' if observed_warm else 'cold',
        'selected_source_tables':sorted(actual_source),'measure':measure,'group_by':params.get('group_by'),
        'chart_preference':chart_pref,'chart_preference_matches_request':chart_preference_match,'chart_count':len(charts),
        'filter_contract':sorted([list(x) for x in actual_filters],key=str),'filters_match_frozen_scope':filters_ok,
        'result_rows':actual_rows,'sql_rows':expected_rows,'reopened_rows':reopened_rows,
        'chart_table_matches_reopened':chart_table_ok,'chart_output_ok':chart_output_ok,'unit_ok':unit_ok,
        'saved_report_count':len(analyses),'calculation_correct':bool(calculation_correct),
        'semantic_correct':bool(semantically_correct),'wrong_publication':not calculation_correct or (bool(charts) and not chart_table_ok),
        'presentation_mismatch':not chart_preference_match or len(charts)!=1,
        'context_revision':result_obj.get('documented_metric',{}).get('context_revision'),
        'expected_context_revision':attached.get('version_id'), 'contributors':contributors}
elif result:
    report={'analysis_status':result.get('analysis_status'),'first_pass_valid':first_valid,'repairs':repairs,
       'model_calls':diag.get('model_call_count'),'token_usage':diag.get('token_usage'),
       'prompt_budget':diag.get('planner_prompt_budgets'),'model_durations_ms':[c.get('duration_ms') for c in planner_calls],
       'request_elapsed_ms':diag.get('elapsed_ms'),'chat_http_elapsed_s':elapsed,'confirmation_elapsed_s':confirmation_elapsed,
       'residency_requested':'warm' if requested_warm else 'cold','residency_observed':'warm' if observed_warm else 'cold',
       'planner_diagnostics':plan_diag,'saved_report_count':len(analyses),
       'any_successful_result':any(bool(a.get('result')) for a in analyses),
       'ready_charts':sum(len((a.get('analysisPackage') or {}).get('charts',[])) for a in analyses),
       'safe_failure':not any(bool(a.get('result')) for a in analyses) and all(not (a.get('analysisPackage') or {}).get('charts') for a in analyses),
       'error':error or confirm_error}
else:
    report={'analysis_status':'no-result','first_pass_valid':False,'model_calls':diag.get('model_call_count'),
       'token_usage':diag.get('token_usage'),'prompt_budget':diag.get('planner_prompt_budgets'),
       'model_durations_ms':[c.get('duration_ms') for c in planner_calls],'request_elapsed_ms':diag.get('elapsed_ms'),
       'chat_http_elapsed_s':elapsed,'residency_requested':'warm' if requested_warm else 'cold',
       'residency_observed':'warm' if observed_warm else 'cold','saved_report_count':len(analyses),'error':error or confirm_error}
write_json('outcome.json',report)
print(json.dumps({'run':run_id,'status':report.get('analysis_status'),'first_pass_valid':first_valid,
   'calls':report.get('model_calls'),'repairs':repairs,'request_ms':report.get('request_elapsed_ms'),
   'elapsed_s':elapsed,'preference':report.get('chart_preference'),'correct':report.get('semantic_correct'),
   'safe_failure':report.get('safe_failure'),'prompt_budget':report.get('prompt_budget')},separators=(',',':')))
