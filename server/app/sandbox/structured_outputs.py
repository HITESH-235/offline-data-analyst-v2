"""Validate explicit Python table exports against canonical calculation plans."""
import numpy as np
import pandas as pd
from app.analysis.operations import execute
from app.services.analysis_package import validate_table


def verify_exports(exports,source):
    from app.sandbox.source import verified_frame

    frame=verified_frame(source)
    if not isinstance(exports,list):raise ValueError('Python table exports must be a list.')
    verified=[];seen=set()
    for export in exports:
        if not isinstance(export,dict) or set(export)!={'id','result','plan'}:raise ValueError('Invalid Python table export contract.')
        if not isinstance(export['id'],str) or not export['id'] or export['id'] in seen:raise ValueError('Python output IDs must be distinct nonempty names.')
        seen.add(export['id'])
        plan=export['plan']
        if not isinstance(plan,dict) or set(plan)!={'tool','parameters'} or plan['tool'] not in {'aggregation','calendar_aggregate','comparison_summary','correlation','filtering','monthly_revenue'}:
            raise ValueError('Python output requires a supported canonical calculation plan.')
        tool=plan['tool'];p=plan['parameters']
        nested = p.get('source') if isinstance(p, dict) else None
        if nested is not None and (not isinstance(nested, dict) or nested.get('tables') != [source.dataset_id]
                                   or nested.get('join_keys') or nested.get('population')):
            raise ValueError('Custom export source contradicts the verified single-source input.')
        from app.analysis.operations import stamp, validate
        from app.analysis.source_units import bind_units
        from app.services.metadata_service import MetadataService
        from app.services.publication_scope import require_custom_scope
        p = validate(tool,p)
        require_custom_scope({'outputs':[{'kind':tool,'parameters':p}]},source.dataset_id)
        bound, units = bind_units(tool,p,{'tables':[source.dataset_id]},
                                  MetadataService.get_catalog_index().get('tables',{}))
        expected=execute(tool,bound,frame)
        if units:
            expected['unit_evidence']=units
            stamp(tool,p,expected)
        actual=export['result'];validate_table(actual)
        if 'units' in actual and actual['units']!=expected.get('units',{}):
            raise ValueError('Python output units differ from canonical output.')
        if actual['columns']!=expected['columns'] or len(actual['data'])!=len(expected['data']):raise ValueError('Python table shape differs from its declared calculation.')
        for left,right in zip(actual['data'],expected['data']):
            for col in expected['columns']:
                a,b=left[col],right[col]
                if a is None or b is None:
                    if a is not None or b is not None:raise ValueError('Python missing values differ from canonical output.')
                elif isinstance(b,(int,float)):
                    if (type(a) not in (int,float) or
                            (a!=b if type(b) is int else not np.isclose(a,b,rtol=1e-10,atol=1e-8))):
                        raise ValueError('Python numeric values differ from canonical output.')
                elif a!=b:raise ValueError('Python labels differ from canonical output.')
        verified.append({'id':export['id'],'tool':tool,'parameters':p,'result':expected})
    return verified
