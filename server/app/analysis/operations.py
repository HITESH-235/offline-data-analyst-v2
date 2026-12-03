"""Typed operation registry: one vocabulary for planning, execution and evidence.

Domain checks (actual columns, date parsing, declared joins) remain mandatory in
executors. Structural validation never drops unknown fields or real predicates.
"""
import copy
import hashlib
import json
import re
from functools import lru_cache
from typing import Annotated, Any, Literal, Union
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

AGGREGATIONS=('mean','sum','count','count_distinct','min','max')
AggregationName=Literal['mean','sum','count','count_distinct','min','max']

class ContractError(ValueError):
    def __init__(self,path,message):
        self.path=path
        super().__init__(path+': '+message)

def optional_default(factory):
    return Field(default_factory=factory,json_schema_extra={'null_as_default':True})

class Typed(BaseModel):
    @model_validator(mode='before')
    @classmethod
    def explicit_null_defaults(cls,value):
        if not isinstance(value,dict):return value
        from app.analysis.field_ownership import normalize_fields
        value=normalize_fields(cls,copy.deepcopy(value))
        for name,field in cls.model_fields.items():
            key=field.alias or name
            if value.get(key,'absent') is None and (field.json_schema_extra or {}).get('null_as_default'):
                value[key]=field.get_default(call_default_factory=True)
        return value

    @classmethod
    def __get_pydantic_json_schema__(cls,core_schema,handler):
        schema=super().__get_pydantic_json_schema__(core_schema,handler)
        for name,field in cls.model_fields.items():
            key=field.alias or name
            if (field.json_schema_extra or {}).get('null_as_default') and key in schema.get('properties',{}):
                original=schema['properties'][key]
                schema['properties'][key]={'anyOf':[original,{'type':'null'}],
                    'description':'Null has the same meaning as omission: use the declared default.'}
        return schema

    model_config=ConfigDict(extra='forbid',strict=True,allow_inf_nan=False)

class Predicate(Typed):
    column:str
    operator:Literal['==','!=','>','<','>=','<=','contains','in']
    value:Any=None
    value_column:str|None=None
    value_type:Literal['date','number','string','boolean']|None=None
    date_part:Literal['date']|None=None
    @field_validator('operator',mode='before')
    @classmethod
    def equality(cls,value):return '==' if value=='=' else value
    @model_validator(mode='after')
    def operand(self):
        reference=self.value_column is not None
        literal='value' in self.model_fields_set and (self.value is not None or not reference)
        if literal==reference:
            raise ValueError('provide exactly one of value (literal) or value_column (column reference)')
        if self.date_part and self.value_type!='date':raise ValueError('date_part requires value_type=date')
        return self

class Column(Typed):column:str
class Constant(Typed):value:float|int
class Expression(Typed):
    op:Literal['multiply','subtract','add']
    args:list[Union[Column,Constant,'Expression']]=Field(min_length=2,max_length=8)
    @model_validator(mode='after')
    def arity(self):
        if self.op=='subtract' and len(self.args)!=2:raise ValueError('subtract requires two arguments')
        return self
Expression.model_rebuild()
Formula=Union[Column,Constant,Expression]

class Transform(Typed):
    column:str
    divide_by:float|int
    as_:str=Field(alias='as')
    unit:str|None=None
    @field_validator('divide_by')
    @classmethod
    def divisor(cls,v):
        import math
        if not math.isfinite(v) or not v:raise ValueError('divide_by must be finite and nonzero')
        return v
class Derived(Typed):
    name:str
    expression:Formula
    unit:str|None=None
class AggregateMeasure(Typed):
    id:str=Field(min_length=1,pattern=r'^[A-Za-z_][A-Za-z0-9_]*$')
    column:str
    operation:AggregationName
    label:str=Field(min_length=1)
    divide_by:float|int|None=None
    unit:str|None=None
    @model_validator(mode='after')
    def conversion(self):
        import math
        if self.divide_by is not None and (not math.isfinite(self.divide_by) or self.divide_by==0):raise ValueError('divide_by must be finite and nonzero')
        return self

class Aggregation(Typed):
    measures:list[AggregateMeasure]=Field(min_length=1)
    group_by:list[str]=optional_default(list)
    filters:list[Predicate]=optional_default(list)
    derived_measures:list[Derived]=optional_default(list)
    fill_missing:dict[str,str|int|float|bool]=optional_default(dict)
    sort_by:str|None=None
    ascending:bool=True
    limit:int|None=Field(default=None,ge=1,le=100000)
    @model_validator(mode='before')
    @classmethod
    def legacy(cls,value):
        from app.analysis.aggregate_specification import from_legacy
        return from_legacy(value) if isinstance(value,dict) else value
    @model_validator(mode='after')
    def identities(self):
        ids=[m.id for m in self.measures];columns=[m.column for m in self.measures];labels=[m.label for m in self.measures]
        if len(ids)!=len(set(ids)) or len(columns)!=len(set(columns)):raise ValueError('measure identities and input columns must be unique; repeated-input operations are unsupported')
        if len(set(labels+self.group_by))!=len(labels)+len(self.group_by):raise ValueError('display labels must be unique and distinct from grouping columns')
        if set(ids)&set(self.group_by):raise ValueError('measure identities must differ from grouping columns')
        if self.sort_by and self.sort_by not in ids+self.group_by+[d.name for d in self.derived_measures]:raise ValueError('sort_by must reference a stable measure id, grouping column, or derived measure')
        if self.limit is not None and not self.sort_by:raise ValueError('A limited result requires sort_by to define the ranking.')
        if set(self.fill_missing)-set(self.group_by):raise ValueError('fill_missing must reference grouping columns')
        return self

class JoinKey(Typed):
    from_table:str
    from_column:str
    to_table:str
    to_column:str
class JoinPopulation(Typed):
    grain_table:str=Field(min_length=1)
    mode:Literal['retain','matched_only']


class Source(Typed):
    tables:list[str]=Field(min_length=1)
    join_keys:list[JoinKey]=optional_default(list)
    database:str|None=None
    population:JoinPopulation|None=None
class Metric(Typed):
    name:str
    aggregation:Literal['sum','count']
    expression:Formula|None=None
    unit:str|None=None
    @model_validator(mode='after')
    def formula(self):
        if self.aggregation=='sum' and self.expression is None:raise ValueError('sum requires an expression')
        return self
class Calendar(Typed):
    source:Source|None=None
    date_column:str
    category_column:str|None=Field(default=None,min_length=1)
    years:list[int]=Field(min_length=1,max_length=10)
    grain:Literal['month','quarter','year']
    metric:Metric
    compare:bool=False
    filters:list[Predicate]=optional_default(list)
    output:dict[str,Any]=optional_default(lambda:{'table':True,'chart':'line'})
    @model_validator(mode='after')
    def comparison(self):
        if any(not 1678<=y<=2260 for y in self.years):raise ValueError('years must be valid calendar years')
        self.years=sorted(set(self.years))
        if self.category_column is not None:
            from app.analysis.calendar import PERIOD_LABELS
            if self.compare:raise ValueError('Category series require chronological years, without compare=true year overlays.')
            if self.category_column in {self.date_column, self.metric.name, PERIOD_LABELS[self.grain]}:
                raise ValueError('The category column must differ from the date, period label, and metric name.')
            if self.metric.name == PERIOD_LABELS[self.grain]:
                raise ValueError('The metric name must differ from the period label.')
            if self.source and (len(self.source.tables)!=1 or self.source.join_keys):
                raise ValueError('Grouped calendar aggregation requires one source table without joins.')
        if self.compare and len(self.years)<2:raise ValueError('comparison requires at least two resolved years; clarify instead of using one year')
        return self
class ColumnComparison(Typed):
    column:str
    value_column:str
    operator:Literal['>','<','>=','<=','==','!=']
    value_type:Literal['date','number']|None=None
    date_part:Literal['date']|None=None
class Comparison(ColumnComparison):
    matched_label:str=Field(default='Matched',min_length=1)
    eligibility_filters:list[Predicate]=Field(default_factory=list,json_schema_extra={'input_aliases':['filters']})
    group_by:list[str]=Field(default_factory=list)
    sort_by:Literal['percentage','matched_count','comparable_count']|None=None
    ascending:bool=False
    count_label:str=Field(default='Count',min_length=1)
    comparison_label:str=Field(default='Comparison',min_length=1)
class EntityMeasurement(Typed):
    name:str=Field(min_length=1)
    expression:Formula
    aggregation:Literal['mean']='mean'
    unit:str|None=None

class EntityComparisonRule(ColumnComparison):
    operator:Literal['>','<']
    value_type:Literal['date','number']
    @model_validator(mode='after')
    def calendar_rule(self):
        if self.column==self.value_column:raise ValueError('comparison operands must differ')
        if (self.value_type=='date') != (self.date_part=='date'):
            raise ValueError('date comparisons require calendar date_part=date; numeric comparisons omit date_part')
        return self

class EntityComparison(Typed):
    population_table:str=Field(min_length=1)
    observations_table:str=Field(min_length=1)
    entity_key:str=Field(min_length=1)
    observation_key:str=Field(min_length=1)
    filters:list[Predicate]=optional_default(list)
    measurement:EntityMeasurement
    comparison:EntityComparisonRule
    matched_label:str=Field(default='Matched',min_length=1)
    unmatched_label:str=Field(default='Not matched',min_length=1)
    entity_label:str=Field(default='Entities',min_length=1)
    group_aggregation:Literal['mean']='mean'
    weighting:Literal['equal_entity']='equal_entity'
    @model_validator(mode='after')
    def bounded_grain(self):
        if self.population_table==self.observations_table:raise ValueError('population and observations must be separate declared tables')
        if self.matched_label.strip().casefold()==self.unmatched_label.strip().casefold():raise ValueError('classification labels must differ')
        labels=['Classification','Comparable '+self.entity_label,'Contributing '+self.entity_label,'Missing Measurement '+self.entity_label,self.measurement.name]
        if any(not v.strip() for v in (self.matched_label,self.unmatched_label,self.entity_label)) or len(set(labels))!=len(labels):raise ValueError('output and classification labels must be distinct and nonempty')
        return self

class EntityValue(Typed):
    column:str=Field(min_length=1)
    label:str=Field(min_length=1)
    unit:str|None=None


class EntityChildSum(EntityValue):
    table:str=Field(min_length=1)
    foreign_key:str=Field(min_length=1)
    filters:list[Predicate]=optional_default(list)
    no_match:Literal['zero','null']
    missing_amounts:Literal['ignore','propagate']


class EntityDerivedMeasure(Typed):
    label:str=Field(min_length=1)
    operation:Literal['add','subtract']
    left:str=Field(min_length=1)
    right:str=Field(min_length=1)


class EntityRollup(Typed):
    parent_table:str=Field(min_length=1)
    entity_key:str=Field(min_length=1)
    parent_values:list[EntityValue]=Field(default_factory=list,max_length=8)
    filters:list[Predicate]=optional_default(list)
    children:list[EntityChildSum]=Field(min_length=1,max_length=4)
    chart_measure:str|None=None
    derived:EntityDerivedMeasure|None=None

    @model_validator(mode='after')
    def bounded_grain(self):
        tables=[self.parent_table, *(child.table for child in self.children)]
        if len(set(tables))!=len(tables):
            raise ValueError('use separate child tables, with one sum per child')
        referenced = {self.chart_measure}
        if self.derived:
            referenced.update((self.derived.left, self.derived.right))
        self.parent_values = [value for value in self.parent_values if not (
            value.column == self.entity_key and value.label == self.entity_key
            and value.unit is None and value.label not in referenced
        )]
        labels=[self.entity_key, *(value.label for value in [*self.parent_values,*self.children])]
        if any(not label.strip() for label in labels) or len(set(labels))!=len(labels):
            raise ValueError('entity key and output labels must be distinct and nonblank')
        chart_labels={child.label for child in self.children}
        if self.derived:
            output_labels=set(labels[1:])
            d=self.derived
            normalized=[label.strip().casefold() for label in [*labels,d.label]]
            if not normalized[-1] or len(set(normalized))!=len(normalized):
                raise ValueError('derived output and input labels must be distinct and unambiguous')
            if d.left not in output_labels or d.right not in output_labels or d.left==d.right:
                raise ValueError('derived operands must name two distinct exact parent-value or child-sum labels')
            chart_labels.add(d.label)
        if self.chart_measure is not None and self.chart_measure not in chart_labels:
            raise ValueError('chart_measure must name one child sum or derived label')
        return self


OperationKind=Literal['aggregation','calendar_aggregate','comparison_summary','correlation','statistics','filtering','monthly_revenue','entity_comparison','entity_rollup']
STAGED_OPERATIONS={'entity_comparison','entity_rollup'}

class Correlation(Typed):
    columns:list[str]|None=None
    method:Literal['pearson','spearman']='pearson'
StatisticName=Literal['count','mean','median','min','max','std','q25','q75','iqr','outliers_count','outliers_percentage','outlier_values']
class Statistics(Typed):
    columns:list[str]=Field(min_length=1)
    statistics:list[StatisticName]=Field(min_length=1)
    return_table:bool=False
    unit:str|None=None
    @model_validator(mode='after')
    def unique(self):
        if len(set(self.columns))!=len(self.columns) or len(set(self.statistics))!=len(self.statistics):raise ValueError('statistics and columns must be distinct')
        return self
class Filtering(Typed):filters:list[Predicate]=Field(default_factory=list)
class Monthly(Typed):
    year:int=Field(ge=1678,le=2260)
    date_column:str
    unit_price_column:str
    quantity_column:str
    discount_column:str
class Visualization(Typed):
    chart_type:Literal['bar','line','scatter','histogram','box','heatmap']
    x:str
    y:str|None=None
    title:str|None=None

REGISTRY={'entity_comparison':EntityComparison,'entity_rollup':EntityRollup,'aggregation':Aggregation,'calendar_aggregate':Calendar,'comparison_summary':Comparison,
          'correlation':Correlation,'statistics':Statistics,'filtering':Filtering,
          'monthly_revenue':Monthly,'visualization':Visualization}

def without_optional_nulls(value):
    if isinstance(value,list):return [without_optional_nulls(v) for v in value]
    if isinstance(value,dict):
        return {k:without_optional_nulls(v) for k,v in value.items()
                if (v is not None or k=='value' and not value.get('value_column'))
                and not (k=='value' and v is None and value.get('value_column'))}
    return value

def predicate_identity(value):
    p={k:copy.deepcopy(v) for k,v in value.items() if k in Predicate.model_fields}
    for key in ('value_column','value_type','date_part'):
        if p.get(key) is None:p.pop(key,None)
    if p.get('value_column') and p.get('value') is None:p.pop('value',None)
    if p.get('operator')=='=':p['operator']='=='
    def canonical_number(item):
        if type(item) is float and item.is_integer():
            return int(item)
        return item

    if isinstance(p.get('value'), list):
        p['value'] = [canonical_number(item) for item in p['value']]
    elif 'value' in p:
        p['value'] = canonical_number(p['value'])
    return p

def validation_issue(error,raw,path):
    """Report input paths, without Pydantic union-branch class names."""
    candidates=[]
    branches={'Column','Constant','Expression'}
    for issue in error.errors(include_input=False):
        node=raw;parts=[];compatible=True;in_formula=False
        for part in issue['loc']:
            branch=part if part in branches else next((name for name in branches if isinstance(part,str) and part.startswith('function-') and re.search(r'\b'+name+r'\]+$',part)),None)
            if branch and in_formula:
                expected=('Expression' if 'op' in node else 'Column' if 'column' in node else 'Constant' if 'value' in node else None) if isinstance(node,dict) else None
                if expected and branch!=expected:compatible=False;break
                continue
            parts.append(part)
            if part in ('expression','derived'):in_formula=True
            if isinstance(node,dict):node=node.get(part)
            elif isinstance(node,list) and isinstance(part,int) and 0<=part<len(node):node=node[part]
            else:node=None
        if compatible:candidates.append((issue,parts))
    issue,parts=min(candidates,key=lambda pair:(pair[0]['type']!='extra_forbidden',len(pair[1]))) if candidates else (error.errors(include_input=False)[0],[])
    suffix=''.join(f'[{part}]' if isinstance(part,int) else '.'+part if re.fullmatch(r'[A-Za-z_]\w*',str(part)) else '['+json.dumps(str(part))+']' for part in parts)
    return ContractError(path+suffix,issue['msg'])

def validate(kind,parameters,path='$.parameters',columns=None):
    if kind not in REGISTRY:raise ContractError(path.rsplit('.',1)[0]+'.kind','unsupported operation '+repr(kind))
    p=copy.deepcopy(parameters)
    if kind=='calendar_aggregate' and isinstance(p,dict) and p.get('compare') is True and isinstance(p.get('years'),list) and len(set(p['years']))<2:
        raise ContractError(path+'.years','comparison requires at least two resolved requested years')
    if kind=='comparison_summary' and isinstance(p,dict):
        if p.get('operator')=='=':p['operator']='=='
    try:
        model=REGISTRY[kind].model_validate(p)
        # Retain explicit literal nulls; omit only absent defaults and optional null fields.
        p=without_optional_nulls(model.model_dump(by_alias=True,exclude_unset=kind!='entity_comparison'))
    except ValidationError as error:
        raise validation_issue(error,p,path) from None
    for key in ('filters','eligibility_filters'):
        if key in p:p[key]=[predicate_identity(v) for v in p[key]]
        if p.get(key)==[]:p.pop(key)
    if kind=='entity_comparison':p.setdefault('filters',[])
    if kind=='calendar_aggregate':
        p.setdefault('filters',[]);p.setdefault('compare',False);p.setdefault('output',{'table':True,'chart':'line'})
    if kind=='aggregation' and columns is not None:
        for c in [*p.get('group_by',[]),*[m['column'] for m in p['measures']]]:
            if c not in columns:raise ContractError(path+'.measures',f'unknown column {c!r}; available: {list(columns)}')
    return p


def output_contract(plan):
    """Canonical operation inputs, not a second model-written output definition."""
    from app.services.output_identity import index_outputs
    index_outputs(plan['outputs'])
    specs = []
    for output in plan['outputs']:
        source = output.get('source') or plan['source']
        spec = {'id':output['id'], 'kind':output['kind'],
                'parameters':validate(output['kind'],output['parameters']),
                'source_tables':source['tables'], 'join_keys':source.get('join_keys',[])}
        if source.get('population'):
            spec['join_population'] = source['population']
        specs.append(spec)
    return {'outputs':specs, 'chart_scope':copy.deepcopy(plan.get('chart_scope') or {})}


def formula_identity(node):
    if not isinstance(node,dict):return node
    if set(node)=={'value'}:
        return {'value':node['value']}
    if 'op' not in node:return copy.deepcopy(node)
    args=[formula_identity(arg) for arg in node['args']]
    return {'op':node['op'],'args':args}

def canonical(kind,p):
    p=validate(kind,p)
    # Defaults are semantic; omitted/empty fields have a single evidence form.
    model=REGISTRY[kind].model_validate(p)
    p=without_optional_nulls(model.model_dump(by_alias=True))
    if kind=='entity_comparison':p['measurement']['expression']=formula_identity(p['measurement']['expression'])
    if kind=='calendar_aggregate' and p.get('metric',{}).get('expression'):
        p['metric']['expression']=formula_identity(p['metric']['expression'])
    for key in ('filters','eligibility_filters'):
        if key in p:p[key]=sorted(p[key],key=lambda v:json.dumps(v,sort_keys=True))
    if kind=='entity_rollup':
        for child in p['children']:
            child['filters']=sorted((predicate_identity(rule) for rule in child['filters']),key=lambda v:json.dumps(v,sort_keys=True))
    # Source is checked separately using resolved IDs and declared join edges.
    if kind=='calendar_aggregate':p.pop('source',None)
    return p

def covers_constraints(kind, parameters, spec):
    """Static request coverage using the same typed definitions as execution.

    This proves plan coverage only. Publication additionally requires the native
    output evidence, actual row scope, values, and ordering checks.
    """
    p=canonical(kind,parameters)
    if spec.get('group_by') is not None and spec['group_by']!=p.get('group_by',[]):return False
    if spec.get('filters') is not None:
        identity=lambda values:sorted((predicate_identity(v) for v in values),key=lambda v:json.dumps(v,sort_keys=True))
        if identity(spec['filters'])!=identity(p.get('eligibility_filters',p.get('filters',[]))):return False
    if spec.get('fill_missing') is not None and spec['fill_missing']!=p.get('fill_missing',{}):return False
    scope=spec.get('scope') or {}
    if scope.get('mode')=='all' and p.get('limit') is not None:return False
    if scope.get('mode')=='top' and scope.get('limit')!=p.get('limit'):return False
    if kind=='aggregation':
        from app.analysis.result_operations import output_definition
        definition=output_definition(p);provenance=definition['measure_provenance']
        if any(c not in definition['columns'] for c in spec.get('columns',[])):return False
        for measure in spec.get('measures',[]):
            matches=[]
            for name,origin in provenance.items():
                if any(origin.get(k)!=measure[k] for k in ('source_column','operation') if k in measure):continue
                if 'output' in measure and measure['output']!=name:continue
                if 'unit' in measure and definition['units'].get(name)!=measure['unit']:continue
                if 'divide_by' in measure and origin.get('transform',{}).get('divide_by')!=measure['divide_by']:continue
                if measure.get('derived') and formula_identity(origin.get('derived'))!=formula_identity(measure['derived']):continue
                matches.append(name)
            if not matches:return False
        if spec.get('sort_by') is not None:
            sort=definition['aliases'].get(spec['sort_by'],spec['sort_by'])
            if sort!=definition['sort_by'] or spec.get('ascending',p['ascending'])!=p['ascending']:return False
    return True

def result_digest(result):
    payload={k:result.get(k) for k in ('columns','data','row_count','units','unit_evidence','analysis_context','measure_provenance','result_scope','source_observation_count','comparison_audit','correlation','statistics','group_populations','visualization_blueprint','entity_audit','entity_rollup_audit','ranking_source_version','join_evidence') if k in result}
    if 'documented_metric' in result:
        payload['documented_metric'] = result['documented_metric']
    if 'category' in (result.get('calendar_chart') or {}):
        payload.update(calendar_chart=result['calendar_chart'],verification=result.get('verification'))
    return hashlib.sha256(json.dumps(payload,sort_keys=True,allow_nan=False).encode()).hexdigest()

def stamp(kind,p,result):
    from app.analysis.checked_numeric import check_display_values
    for field in ('data','statistics','verification'):
        check_display_values(result.get(field))
    result['operation_evidence']={'kind':kind,'parameters':canonical(kind,p),'result_sha256':result_digest(result)}
    return result

def matches(kind,p,result):
    evidence=result.get('operation_evidence') or {}
    try:
        if kind=='statistics':
            from app.analysis.statistics import verifies_selection
            if not verifies_selection(p,result):return False
        return evidence.get('kind')==kind and evidence.get('parameters')==canonical(kind,p) and evidence.get('result_sha256')==result_digest(result)
    except (ValueError,TypeError):return False

def execute(kind,p,frame):
    from app.analysis.joined_aggregation import JoinedSnapshot
    from app.services.request_control import phase

    p=validate(kind,p)
    join_evidence = None
    if kind=='calendar_aggregate' and not isinstance(frame, JoinedSnapshot):
        source=p.get('source') or {}
        if len(source.get('tables',[]))>1 or source.get('join_keys') or source.get('population'):
            raise ValueError('A joined calendar plan requires a verified join snapshot.')
    if isinstance(frame, JoinedSnapshot):
        with phase('join_population_proof'):
            join_evidence = frame.prove(kind, p)
        keys = [key for columns in frame.row_keys.values() for key in columns]
        frame = frame.frame.drop(columns=keys)
        frame.attrs.pop('joined_source', None)
    elif any(getattr(frame, 'attrs', {}).get(key) for key in ('joined_source','joined_aggregation')):
        raise ValueError('Joined calculation requires its verified snapshot and population proof.')
    if kind=='entity_rollup':
        from app.analysis.entity_rollup import calculate
        result=calculate(frame,p)
    elif kind=='entity_comparison':
        from app.analysis.entity_comparison import calculate
        result=calculate(frame,p)
    elif kind=='calendar_aggregate':
        from app.analysis.calendar import calculate
        result=calculate(frame,p)
    else:
        from app.analysis_engine import AnalysisEngine
        plan={kind:p}
        if kind=='correlation':plan={'correlation':True,'correlation_columns':p.get('columns'),'correlation_method':p.get('method','pearson')}
        elif kind=='filtering':plan={'filters':p.get('filters',[])}
        result=AnalysisEngine.execute_plan(None,'prepared',plan,dataframe=frame,validate_tool_arguments=True)
    if join_evidence is not None:
        result['join_evidence']=join_evidence
    return stamp(kind,p,result)


class PlannedOutput(Typed):
    id:str=Field(min_length=1)
    reference_output_id:str|None=Field(default=None,exclude=True)
    kind:OperationKind
    parameters:dict[str,Any]
    source:Source|None=None
class ChartScope(Typed):
    preference:Literal['required','automatic','disabled']='automatic'
    top_n:Literal[5,10,20]=10
    @model_validator(mode='before')
    @classmethod
    def legacy(cls,value):
        if not isinstance(value,dict):return value
        value=copy.deepcopy(value)
        if 'required' in value:
            required=value.pop('required')
            if type(required) is not bool:raise ValueError('required must be boolean')
            preference='required' if required else 'automatic'
            if 'preference' in value and value['preference']!=preference:raise ValueError('conflicting chart preferences')
            value['preference']=preference
        return value

def chart_preference(scope):
    return ChartScope.model_validate(scope or {}).preference
class Presentation(Typed):
    table_in_chat:bool=False
    table_requested:bool=False

class AnalysisPlan(Typed):
    source:Source
    outputs:list[PlannedOutput]=Field(min_length=1,max_length=12)
    chart_scope:ChartScope=optional_default(ChartScope)
    presentation:Presentation=optional_default(Presentation)

class ClarificationReply(Typed):
    choice:str|None=Field(default=None,min_length=1,max_length=160)
    invalid_field:str|None=Field(default=None,min_length=1,max_length=160)

    @model_validator(mode='after')
    def one_answer(self):
        if self.choice and self.invalid_field:
            raise ValueError('give a choice or an invalid field, not both')
        return self

class PlannerEnvelope(Typed):
    intent:Literal['SIMPLE','COMPLEX','CONVERSATION']
    context_action:Literal['standalone','inherit','clarify']='standalone'
    reference_message_id:str|None=None
    clarification:str|None=None
    clarification_options:dict[str,AnalysisPlan]|None=None
    clarification_reply:ClarificationReply|None=None
    unsupported_reason:str|None=None
    reasoning:str|None=None
    analysis_plan:AnalysisPlan|None=None
    # Explicit compatibility inputs; these still pass their original domain validation.
    request_requirements:dict[str,Any]|None=None
    changed_fields:list[str]=optional_default(list)

def canonical_planner_requirements(value):
    """Accept legacy duplicate descriptions at one boundary, then use typed inputs.

    Computational constraints in a redundant description must agree with the
    typed operation. Output labels and count-unit spelling are generated by the
    operation, never invented a second time by the planner. Non-parameterized
    requirements retain the strict legacy verifier for custom/older callers.
    """
    if not isinstance(value,dict) or not isinstance(value.get('outputs'),list):
        return validate_contract(value)
    specs=[]
    for i,raw in enumerate(value['outputs']):
        if not isinstance(raw,dict) or not isinstance(raw.get('parameters'),dict):
            from app.services.analysis_package import validate_requirements
            specs.extend(validate_requirements({'outputs':[raw]})['outputs']);continue
        if set(raw)-OutputRequirement.model_fields.keys():raise ContractError('$.request_requirements','unknown requirement fields')
        kind=raw['kind'];p=validate(kind,raw['parameters'],f'$.request_requirements.outputs[{i}].parameters')
        if kind=='aggregation':
            from app.analysis.aggregate_specification import kernel
            p=kernel(p)
        path=f'$.request_requirements.outputs[{i}]'
        population=p.get('eligibility_filters',p.get('filters',[]))
        if raw.get('filters') is not None:
            expected=sorted((predicate_identity(v) for v in raw['filters']),key=lambda v:json.dumps(v,sort_keys=True))
            actual=sorted(population,key=lambda v:json.dumps(v,sort_keys=True))
            if expected!=actual:raise ContractError(path+'.filters','conflicts with the typed population')
        groups=p.get('group_by',[])
        if kind=='calendar_aggregate':
            from app.analysis.calendar import PERIOD_LABELS
            groups=[PERIOD_LABELS[p['grain']]]
            if p.get('category_column'):groups.append(p['category_column'])
        if raw.get('group_by') is not None and raw['group_by']!=groups:raise ContractError(path+'.group_by','conflicts with typed grouping')
        if raw.get('scope'):
            scope=Scope.model_validate(raw['scope'])
            if (scope.mode=='all' and p.get('limit') is not None) or (scope.mode=='top' and scope.limit!=p.get('limit')):
                raise ContractError(path+'.scope','conflicts with typed table scope')
        if raw.get('sort_by'):
            expected=p.get('sort_by')
            if kind=='calendar_aggregate':expected=groups[0]
            if raw['sort_by']!=expected:raise ContractError(path+'.sort_by','conflicts with typed sorting')
            ascending=True if kind=='calendar_aggregate' else p.get('ascending',True)
            if raw.get('ascending') is not None and raw['ascending']!=ascending:raise ContractError(path+'.ascending','conflicts with typed sort direction')
        for j,m in enumerate(raw.get('measures') or []):
            if not isinstance(m,dict):raise ContractError(path+f'.measures[{j}]','a redundant measure must be a typed object, not a text fragment')
            op=m.get('operation');source=m.get('source_column')
            if kind=='comparison_summary':
                if m.get('derived') is not None or m.get('divide_by') is not None:raise ContractError(path+'.measures','comparison measures do not accept a different derived formula or conversion')
                allowed={'eligible_count','comparable_count','matched_count','percentage','missing_actual_count','missing_comparison_count','comparison_summary'}
                if op not in allowed:raise ContractError(path+'.measures','unsupported comparison measure')
                if source and source not in {p['column'],p['value_column']}:raise ContractError(path+'.measures.source_column','conflicts with comparison operands')
                unit=m.get('unit')
                permitted={'%','percent','percentage'} if op=='percentage' else {'count',p.get('count_label','Count').casefold()}
                if unit and unit.casefold() not in permitted:raise ContractError(path+'.measures.unit','conflicts with the comparison measure dimension')
            elif kind=='calendar_aggregate':
                metric=p['metric']
                if op and op!=metric['aggregation']:raise ContractError(path+'.measures.operation','conflicts with typed calendar aggregation')
                if m.get('derived') and repair_formula_identity(without_optional_nulls(m['derived']))!=formula_identity(metric.get('expression')):
                    raise ContractError(path+'.measures.derived','conflicts with typed calendar formula')
                if m.get('unit')!=metric.get('unit') and m.get('unit') is not None:raise ContractError(path+'.measures.unit','conflicts with typed metric unit')
                if m.get('divide_by') is not None:raise ContractError(path+'.measures.divide_by','conversion must be present in the typed metric formula')
            elif kind=='aggregation':
                if m.get('derived'):
                    if not any(formula_identity(d['expression'])==formula_identity(m['derived']) for d in p.get('derived_measures',[])):
                        raise ContractError(path+'.measures.derived','derived measure omitted from typed aggregation')
                elif source and p['aggregations'].get(source)!={'nunique':'count_distinct'}.get(op,op):
                    raise ContractError(path+'.measures','requested aggregate is omitted or changed in typed parameters')
                transforms=[t for t in p.get('transforms',[]) if t['column']==source]
                if m.get('divide_by') is not None and not any(t['divide_by']==m['divide_by'] for t in transforms):raise ContractError(path+'.measures.divide_by','typed conversion differs')
                if m.get('unit') and not any(t.get('unit')==m['unit'] for t in transforms):raise ContractError(path+'.measures.unit','typed unit differs')
        spec={k:copy.deepcopy(raw[k]) for k in ('id','kind','source_tables','join_keys','join_population','columns') if raw.get(k) is not None}
        spec['parameters']=p;specs.append(spec)
    result={'outputs':specs}
    if value.get('chart_scope') is not None:result['chart_scope']=value['chart_scope']
    return validate_contract(result)


def validate_plan(value,history=None):
    from app.services.output_identity import resolve_outputs
    if isinstance(value,dict) and (value.get('clarification_options') is not None or value.get('clarification_reply') is not None):
        from app.services.measure_clarification import validate_clarification
        return validate_clarification(value,history)
    draft=(value.get('analysis_plan') or {}) if isinstance(value,dict) else {}
    standalone=isinstance(value,dict) and value.get('context_action','standalone')=='standalone'
    raw_outputs=draft.get('outputs') if isinstance(draft,dict) else None
    anonymous={i for i,out in enumerate(raw_outputs) if isinstance(out,dict) and out.get('id') is None} if standalone and isinstance(raw_outputs,list) else set()
    value=resolve_outputs(value,history)
    from app.analysis.column_binding import normalize_plan_columns
    normalize_plan_columns(value)
    if isinstance(value,dict) and (value.get('context_action')=='clarify' or (value.get('unsupported_reason') and not value.get('analysis_plan'))):
        allowed={k:copy.deepcopy(v) for k,v in value.items() if k not in {'analysis_plan','request_requirements','completion_contract','operation','resolved_analysis'}}
        try:return PlannerEnvelope.model_validate(allowed).model_dump(exclude_unset=True)
        except ValidationError as error:raise validation_issue(error,allowed,'$') from None
    if isinstance(value,dict) and value.get('analysis_plan') and value.get('unsupported_reason'):raise ContractError('$.unsupported_reason','do not supply an executable approximation together with an unsupported request')
    if isinstance(value,dict) and value.get('analysis_plan') and value.get('intent')=='CONVERSATION':raise ContractError('$.intent','analysis_plan requires an analytical intent, not CONVERSATION')
    try:plan=PlannerEnvelope.model_validate(value).model_dump(exclude_unset=True)
    except ValidationError as error:
        e=error.errors(include_input=False)[0];path='$'+''.join(f'[{x}]' if isinstance(x,int) else '.'+str(x) for x in e['loc'])
        raise ContractError(path,e['msg']) from None
    if plan.get('analysis_plan') and plan.get('intent')!='SIMPLE':raise ContractError('$.intent','typed plans require SIMPLE intent')
    if plan.get('analysis_plan'):
        ap=plan['analysis_plan']
        for i,out in enumerate(ap['outputs']):
            out['parameters']=validate(out['kind'],out['parameters'],f'$.analysis_plan.outputs[{i}].parameters')
            if out['kind']=='calendar_aggregate':
                params=out['parameters'];nested=params.pop('source',None);owner=out.get('source') or ap['source']
                if params.get('category_column') and (len(owner['tables'])!=1 or owner.get('join_keys')):
                    raise ContractError(f'$.analysis_plan.outputs[{i}].source','grouped calendar aggregation requires one source table without joins')
                if nested:
                    from app.services.planned_analysis import join_identity
                    if (set(nested['tables'])!=set(owner['tables'])
                            or join_identity(nested.get('join_keys',[]))!=join_identity(owner.get('join_keys',[]))
                            or nested.get('population')!=owner.get('population')):
                        raise ContractError(f'$.analysis_plan.outputs[{i}].parameters.source','conflicts with the operation source')
                params.pop('output',None)  # Presentation is owned by chart_scope and metric.name.

        from app.analysis.entity_sources import resolve_plan_sources
        resolve_plan_sources(ap)
        from app.services.change_paths import permissions
        # Schema ownership first; baseline-dependent bounds and unchanged fields
        # are checked inside QueryPlanner's existing validation/repair attempt.
        prior=None
        if plan.get('context_action')=='inherit' and history is not None:
            from app.services.output_identity import referenced_spec
            prior=referenced_spec(history,plan.get('reference_message_id'))
        plan['changed_fields']=permissions(ap,plan.get('changed_fields',[]),prior,check_indices=prior is not None)
        # Exact anonymous duplicates have no distinct requested identity.
        # Preserve named outputs, source overrides, and every stored follow-up ID.
        seen=[]
        distinct=[]
        for i,out in enumerate(ap['outputs']):
            if i in anonymous:
                identity=(out['kind'],out['parameters'],out.get('source') or ap['source'])
                if identity in seen:continue
                seen.append(identity)
            distinct.append(out)
        ap['outputs']=distinct

    if plan.get('request_requirements'):
        from app.services.analysis_package import validate_requirements
        plan['request_requirements']=canonical_planner_requirements(plan['request_requirements'])
        if plan.get('analysis_plan'):
            # Legacy duplicate declarations must agree computationally. They do
            # not become new independently grounded request constraints.
            from app.services.request_requirements import validate_plan_request
            try:validate_plan_request(plan,plan['request_requirements'])
            except ValueError as error:raise ContractError('$.request_requirements',str(error)) from None
            plan.pop('request_requirements')
    return plan

SECRET=re.compile(r'sk-(?:or-v1-)?[A-Za-z0-9_-]{16,}|Bearer\s+\S+',re.I)
def sanitize(value):
    if isinstance(value,dict):return {str(k):('[REDACTED]' if re.sub(r'[_-]','',str(k)).lower() in {'key','apikey','openrouterapikey','token','accesstoken','refreshtoken','secret','password','authorization'} else sanitize(v)) for k,v in value.items()}
    if isinstance(value,list):return [sanitize(v) for v in value[:100]]
    if isinstance(value,str):return SECRET.sub('[REDACTED]',value)[:16000]
    return value

@lru_cache(maxsize=1)
def planner_instructions(*, can_inherit=True):
    # Compact model-facing notation; REGISTRY and validate_plan retain full schemas.
    context_actions = 'standalone|inherit|clarify' if can_inherit else 'standalone|clarify'
    history_fields = ',reference_message_id?:string,changed_fields?:[path]' if can_inherit else ''
    context_rules = "Use standalone for self-contained requests."
    if can_inherit:
        context_rules += (
            " Use inherit only when the question refers to a verified history entry. Set root reference_message_id "
            "and reference_output_id inside each output object. Copy the stored Plan and apply only the declared changes. "
            "Preserve undeclared fields, including chart preference. changed_fields uses typed dot paths (filters.0.value) through source, "
            "outputs.<stored_id>.parameters.<field>, chart_scope, or presentation. Indices refer to the baseline. "
            "An operation replacement declares kind and whole parameters. Ambiguous references clarify."
        )
    return (
        "Return one JSON object. ? marks optional fields; never put ? in keys. Envelope:\n"
        "{intent:SIMPLE|COMPLEX|CONVERSATION,context_action:" + context_actions
        + ",analysis_plan?:Plan,clarification?:string,unsupported_reason?:string" + history_fields + "}\n"
        + context_rules + "\n"
        + """For ambiguity set context_action=clarify. For unsupported work return unsupported_reason alone with intent and context_action. Supported SIMPLE needs analysis_plan. COMPLEX may supply request_requirements={outputs:[{id,kind,parameters,source_tables?:[table],join_keys?:[join]}],chart_scope?:chart_scope} to verify custom Python. Never use COMPLEX for unverifiable work. Omit request_requirements, completion_contract, resolved_analysis and resolved_query for SIMPLE.
Plan={"source":{"tables":[exact_catalog_id],"join_keys"?:[Join],"population"?:{grain_table:table,mode:retain|matched_only}},"outputs":[{kind:Kind,parameters:Params,source?:Source}],chart_scope:{preference:required|automatic|disabled,top_n?:5|10|20},presentation?:{table_in_chat:bool,table_requested:bool}}.
Set chart_scope.preference: disabled if the user says no chart, required if they ask for one, automatic if silent. Table requests do not change chart preference.
Set analysis_plan.source even for the default. Join={from_table,from_column,to_table,to_column}. Use exact catalog IDs and declared same-database joins. Include every column pair of one foreign key per edge. Use source.population for an explicit counting grain; use matched_only only when requested. Standalone uses Default source unless the request selects another. Use output.source only for overrides. Clarify ambiguous sources.
In ordinary joined aggregation use catalog_id.column for ambiguous inputs. Inner joins must preserve contributing rows and cannot retain unmatched rows. Use a supported entity operation when needed; otherwise explain the limitation. Separate outputs may use different populations.
User or documented definitions alone establish formulas, units, conversions and grain. Ambiguous business definitions clarify before calculation. Currency is not implied by column names. Preserve requested measures, population, grouping, weighting and order. Omit unrequested filters. Table limit and chart top_n are independent. Unsupported plotted fields/population/composition must stop, never substitute a chart.
Omit unused fields. outputs contains only objects. Close it before chart_scope or presentation. Formula F={column}|{value:number}|{op:add|subtract|multiply,args:[F,...]}; subtract has two args. Predicate P={column,operator:==|!=|>|<|>=|<=|contains|in,value?:literal,value_column?:column,value_type?:date|number|string|boolean,date_part?:date}; exactly one operand. Calendar comparisons use value_column,value_type=date,date_part=date. Missing values are excluded and audited.
For ungrouped count plus mean/min/max of one numeric column use statistics with every requested metric, not multiple aggregation measures. For a requested statistics table set return_table=true.
Kinds and Params:
aggregation: {measures:[{id,column,operation:mean|sum|count|count_distinct|min|max,label,divide_by?:number,unit?}],group_by?:[column],filters?:[P],derived_measures?:[{name,expression:F,unit?}],fill_missing?:{group_column:replacement},sort_by?:measure_id_or_group_column,ascending?:bool,limit?:integer}. count skips nulls and includes zero and duplicates; count_distinct counts distinct nonnull values. Each measure requires its own id, column, operation and label. divide_by requires an authorized conversion; unknown currency stays unknown.
calendar_aggregate: {date_column,years:[integer],grain:month|quarter|year,metric:{name,aggregation:sum|count,expression?:F,unit?},category_column?:column,compare?:bool,filters?:[P]}. Sum needs expression; count counts rows. Category series require one table and chronological years. compare=true overlays >=2 years without categories.
comparison_summary: {column,value_column,operator:>|<|>=|<=|==|!=,value_type?:date|number,date_part?:date,eligibility_filters?:[P],group_by?:[column],matched_label?,count_label?,comparison_label?,sort_by?:percentage|matched_count|comparable_count,ascending?:bool}. Combined numerator, comparable denominator, percentage and missing counts; all groups including zero matches, undefined percentage if denominator zero, nulls last. Missing right operand counts only left-present rows.
entity_comparison: {population_table,observations_table,entity_key,observation_key,filters?:[P],measurement:{name,expression:F,aggregation:mean,unit?},comparison:{column,value_column,operator:>|<,value_type:date|number,date_part?:date},matched_label?,unmatched_label?,entity_label?,group_aggregation:mean,weighting:equal_entity}. Declared observation foreign key to unique population entities required; average observations per entity BEFORE joining, then classify and average entity means equally. Unmatched includes equality on comparable entities. Audit missing records/scores/dates separately.
statistics: {columns:[column],statistics:[count|mean|median|min|max|std|q25|q75|iqr|outliers_count|outliers_percentage|outlier_values],return_table?:bool,unit?}. Select only requested statistics. count skips nulls and includes zero and duplicates.
correlation: {columns?:[column],method?:pearson|spearman}.
filtering: {filters:[P]}.
Omit ascending without sort_by. Set the measure unit field for known requested units. table_in_chat requires explicit chat placement. Repairs preserve meaning."""
    )

class Scope(Typed):
    mode:Literal['all','top']='all'
    limit:int|None=Field(default=None,ge=1,le=100000)
    @model_validator(mode='after')
    def ranking(self):
        if self.mode=='top' and self.limit is None:raise ValueError('top scope requires limit')
        if self.mode=='all' and self.limit is not None:raise ValueError('all scope cannot impose a table limit')
        return self
class MeasureRequirement(Typed):
    source_column:str|None=None
    operation:str|None=None
    output:str|None=None
    unit:str|None=None
    derived:Formula|None=None
    divide_by:float|int|None=None
class ComparisonMeasureRequirement(Typed):
    operation:Literal['eligible_count','comparable_count','matched_count','percentage','missing_actual_count','missing_comparison_count']
    output:str|None=Field(default=None,description='One exact result column name, never prose or a list of metrics. Omit when operation identifies the measure.')
    source_column:str|None=None
    unit:str|None=None

class OutputRequirement(Typed):
    id:str=Field(min_length=1)
    kind:OperationKind
    parameters:dict[str,Any]|None=None
    columns:list[str]|None=Field(default=None,description="Required RESULT column names, not raw input columns. Omit or use null if typed parameters fully specify the output.")
    source_tables:list[str]|None=None
    join_keys:list[JoinKey]|None=None
    join_population:JoinPopulation|None=None
    group_by:list[str]|None=None
    filters:list[Predicate]|None=None
    measures:list[MeasureRequirement]|None=None
    scope:Scope|None=None
    fill_missing:dict[str,str|int|float|bool]|None=None
    sort_by:str|None=None
    ascending:bool|None=None
class CompletionContract(Typed):
    outputs:list[OutputRequirement]=Field(min_length=1)
    chart_scope:ChartScope|None=None

def _contract_payload(value):
    """Normalize nullable schema fields, preserving data-level null literals.

    Omitted and null optional requirement fields mean no additional constraint.
    Walk model fields, not arbitrary dictionary keys: parameters and predicate
    literals may contain meaningful null values. Required fields and incorrect
    types have already been rejected by Pydantic, before normalization.
    """
    if isinstance(value,BaseModel):
        payload={}
        for name,field in type(value).model_fields.items():
            if name not in value.model_fields_set:continue
            child=getattr(value,name)
            literal_null=isinstance(value,Predicate) and name=='value' and value.value_column is None
            if child is None and field.default is None and not literal_null:continue
            payload[field.serialization_alias or field.alias or name]=_contract_payload(child)
        return payload
    if isinstance(value,list):return [_contract_payload(v) for v in value]
    if isinstance(value,dict):return {k:_contract_payload(v) for k,v in value.items()}
    return value


def validate_contract(value):
    try:model=CompletionContract.model_validate(value)
    except ValidationError as error:
        e=error.errors(include_input=False)[0]
        suffix=''.join(f'[{x}]' if isinstance(x,int) else '.'+str(x) for x in e['loc'])
        raise ContractError('$.completion_contract'+suffix,e['msg']) from None
    result=_contract_payload(model)
    for i,spec in enumerate(result['outputs']):
        if spec['kind']=='comparison_summary':
            expanded=[]
            for j,measure in enumerate(spec.get('measures',[])):
                if measure.get('operation')==spec['kind']:
                    # Compatibility: an operation-wide descriptor describes the
                    # whole output, not a column. Expand it to EVERY native
                    # measure; do not discard it or relax any other requirement.
                    # Per-column constraints belong to atomic measures/columns.
                    if any(k not in {'operation','output'} for k in measure) or not spec.get('parameters'):
                        raise ContractError(f'$.outputs[{i}].measures[{j}]',
                            'An operation-wide comparison descriptor requires typed parameters and cannot override source, formula, units or transformations.')
                    from app.analysis.comparison_summary import measure_requirements
                    parameters=validate('comparison_summary',spec['parameters'])
                    expanded.extend(measure_requirements(parameters))
                    continue
                try:ComparisonMeasureRequirement.model_validate(measure)
                except ValidationError as error:
                    issue=error.errors(include_input=False)[0]
                    suffix=''.join('.'+str(k) for k in issue['loc'])
                    raise ContractError(f'$.outputs[{i}].measures[{j}]'+suffix,
                        'A comparison measure must identify ONE measure (eligible_count, comparable_count, matched_count, percentage, missing_actual_count, missing_comparison_count); output is one exact result column. If typed comparison parameters already specify all requested measures, omit redundant measures. '+issue['msg']) from None
                expanded.append(measure)
            if 'measures' in spec:spec['measures']=expanded
        if spec.get('scope') is not None:spec['scope'].setdefault('mode','all')
        for measure in spec.get('measures') or []:
            if measure.get('operation')=='nunique':measure['operation']='count_distinct'
    return result

def repair_formula_identity(node):
    """Recognize typed-node wrappers only for meaning-preserving schema repair.

    Execution still accepts only the strict Formula schema. A model sometimes
    adds the schema branch name around a valid node (e.g. Constant). Removing
    that wrapper must preserve the complete expression and every leaf value.
    Unknown wrappers remain opaque and cannot be removed by this guard.
    """
    if not isinstance(node,dict):return node
    branch_models={model.__name__.lower():model for model in (Column,Constant,Expression)}
    if len(node)==1:
        name,child=next(iter(node.items()))
        model=branch_models.get(name.lower())
        if model and isinstance(child,dict):
            try:model.model_validate(child)
            except ValidationError:pass
            else:return repair_formula_identity(child)
    if 'op' in node and isinstance(node.get('args'),list):
        return formula_identity({**node,'args':[repair_formula_identity(arg) for arg in node['args']]})
    return formula_identity(node)

def repair_representation(value):
    """Materialize inherited sources before comparing repaired JSON paths."""
    result=copy.deepcopy(value)
    if not isinstance(result,dict):return result
    plan=result.get('analysis_plan')
    if not isinstance(plan,dict) or not isinstance(plan.get('source'),dict):return result
    for out in plan.get('outputs',[]):
        if not isinstance(out,dict):continue
        if out.get('source') is None:out['source']=copy.deepcopy(plan['source'])
        p=out.get('parameters')
        if out.get('kind')=='calendar_aggregate' and isinstance(p,dict) and p.get('source') is None:
            p['source']=copy.deepcopy(out['source'])
    return result

def repair_invariants(value):
    """Keep valid semantic atoms from a rejected representation across schema repair."""
    atoms={}
    def walk(node,path=''):
        if isinstance(node,dict):
            if {'column','operator'} <= node.keys():
                atoms[path]=json.dumps(predicate_identity(node),sort_keys=True)
            if {'op','args'} <= node.keys():
                atoms[path]=json.dumps(repair_formula_identity(node),sort_keys=True)
            for key,val in node.items():
                if key in {'chart_scope','output','scope','result_scope'} and val is not None:
                    normalized=ChartScope.model_validate(val).model_dump() if key=='chart_scope' else without_optional_nulls(val)
                    atoms[path+'.'+key]=json.dumps(normalized,sort_keys=True)
                elif key in {'years','grain','date_column','category_column','compare','divide_by','unit','source_tables','tables','limit','join_keys','group_by','sort_by','ascending','population_table','observations_table','entity_key','observation_key','weighting','group_aggregation','aggregation','id','column','operation','label','left','right','grain_table','mode','choice','invalid_field'}:
                    if val is not None:atoms[path+'.'+key]=json.dumps(val,sort_keys=True)
                elif key=='aggregations' and isinstance(val,dict):
                    for col,op in val.items():
                        if isinstance(op,str):atoms[path+'.aggregations.'+col]={'nunique':'count_distinct','avg':'mean'}.get(op,op)
                elif key in {'filters','eligibility_filters'} and isinstance(val,list):
                    for i,predicate in enumerate(val):
                        if isinstance(predicate,dict):
                            for field,v in predicate_identity(predicate).items():atoms[path+'.'+key+f'[{i}].'+field]=json.dumps(v,sort_keys=True)
                elif key in {'expression','derived'} and isinstance(val,dict):atoms[path+'.'+key]=json.dumps(repair_formula_identity(val),sort_keys=True)
                walk(val,path+'.'+key)
        elif isinstance(node,list):
            for i,val in enumerate(node):walk(val,path+f'[{i}]')
    walk(value)
    return atoms

def guard_repair(original,repaired,invalid_path=None,history=None):
    from app.services.output_identity import resolve_outputs
    from app.analysis.repair_semantics import comparison_drafts
    from app.analysis.column_binding import normalize_plan_columns
    original, repaired, recovered = comparison_drafts(original, repaired, invalid_path)
    original=resolve_outputs(original,history)
    repaired=resolve_outputs(repaired,history)
    normalize_plan_columns(original)
    normalize_plan_columns(repaired)
    if invalid_path and invalid_path.startswith('$.changed_fields'):
        original=copy.deepcopy(original)
        original['changed_fields']=copy.deepcopy(repaired.get('changed_fields',[]))
    raw_repaired=copy.deepcopy(repaired)
    repaired=validate_plan(repaired)
    if isinstance(original,dict) and original.get('analysis_plan'):
        if not repaired.get('analysis_plan'):
            raise ContractError('$.analysis_plan','schema repair cannot remove the requested calculation')
        from app.analysis.repair_semantics import compare_typed_repair
        original,compared=compare_typed_repair(original,raw_repaired)
        if compared:return
        if recovered:
            raise ContractError(invalid_path, 'cannot establish an equivalent repair; clarify instead')
    original=repair_representation(original);repaired=repair_representation(raw_repaired)
    before=repair_invariants(original);after=repair_invariants(repaired)
    def measures(node):
        found=set()
        if isinstance(node,dict):
            metric=node.get('metric')
            if isinstance(metric,dict) and isinstance(metric.get('aggregation'),str):
                found.add(('calendar:'+json.dumps(repair_formula_identity(metric.get('expression')),sort_keys=True),metric['aggregation']))
            if isinstance(node.get('aggregations'),dict):
                found.update((c,{'nunique':'count_distinct','avg':'mean'}.get(op,op)) for c,op in node['aggregations'].items() if isinstance(op,str))
            if node.get('source_column') and node.get('operation') and not node.get('derived'):
                found.add((node['source_column'],{'nunique':'count_distinct'}.get(node['operation'],node['operation'])))
            for value in node.values():found.update(measures(value))
        elif isinstance(node,list):
            for value in node:found.update(measures(value))
        return found
    def facts(node):
        result=set()
        if isinstance(node,dict):
            for key,value in node.items():
                if key in {'unit','divide_by'} and value is not None:result.add((key,str(value)))
                if key in {'tables','source_tables'} and isinstance(value,list):
                    result.update(('source',x) for x in value if isinstance(x,str) and '::' in x)
                if key in {'filters','eligibility_filters'} and isinstance(value,list):
                    for predicate in value:
                        if isinstance(predicate,dict):
                            identity=predicate_identity(predicate)
                            try:Predicate.model_validate(identity)
                            except ValidationError:continue
                            result.add(('predicate',json.dumps(identity,sort_keys=True)))
                if key in {'expression','derived'} and isinstance(value,dict) and ('op' in value or 'column' in value):
                    result.add(('formula',json.dumps(repair_formula_identity(value),sort_keys=True)))
                result.update(facts(value))
        elif isinstance(node,list):
            for value in node:result.update(facts(value))
        return result
    removed=facts(original)-facts(repaired)
    if removed:raise ContractError('$','schema repair changed source, population predicates, formula, units or transformations; clarify instead')
    missing=measures(original)-measures(repaired)
    if missing:raise ContractError('$','schema repair changed requested measure identities '+repr(sorted(missing)))
    # A repair can move a legacy representation into analysis_plan; complete typed
    # evidence still validates there. Within the same representation atoms cannot drift.
    for path,value in before.items():
        same_representation=('analysis_plan' in original)==('analysis_plan' in repaired) if isinstance(original,dict) and isinstance(repaired,dict) else True
        if (path in after and after[path]!=value) or (same_representation and path not in after):
            raise ContractError('$'+path,'schema repair changed a requested calculation field; clarify instead')
