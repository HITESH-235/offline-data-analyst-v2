import os
from typing import Dict, Any
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.storage.sqlite.session import get_db
from app.analysis_engine import AnalysisEngine
from app.api.v1.plan_body import PlanJSONRoute

router = APIRouter(prefix="/analysis", tags=["Analysis"], route_class=PlanJSONRoute)

@router.post("/execute-plan", status_code=status.HTTP_200_OK)
def execute_analysis_plan(
    plan_request: Dict[str, Any], 
    db: Session = Depends(get_db)
):
    from app.services.dataset_context import pin

    project_id = plan_request.get('project_id')
    if project_id is not None and not isinstance(project_id, str):
        raise HTTPException(400, 'Invalid project ID.')
    with pin(db, project_id) as snapshot:
        return _execute_analysis_plan(plan_request, db, snapshot.evidence())


def _execute_analysis_plan(plan_request, db, dataset_evidence):
    dataset_id = plan_request.get("dataset_id")
    plan = plan_request.get("plan")
    
    if not dataset_id or not plan:
        raise HTTPException(status_code=400, detail="Missing dataset_id or plan in request.")
        
    try:
        from app.analysis.operations import stamp, validate
        from app.analysis.checked_numeric import check_display_values
        from app.analysis.source_units import bind_units
        from app.services.metadata_service import MetadataService
        evidence = {}
        evidence_kind = None
        catalog = MetadataService.request_catalog().get('tables', {})
        plan = AnalysisEngine.normalize_plan(plan)
        for kind in ('aggregation','calendar_aggregate','statistics','comparison_summary','filters'):
            if kind in plan:
                parameters = plan[kind]
                if kind=='filters':
                    bind_units('filtering', validate('filtering', {'filters':parameters}), {'tables':[dataset_id]},
                               catalog)
                    continue
                if kind=='statistics' and isinstance(parameters,dict) and 'statistics' not in parameters:
                    from app.analysis.statistics import DEFAULT_STATISTICS
                    parameters = {**parameters,'statistics':list(DEFAULT_STATISTICS)}
                plan[kind], units = bind_units(kind, validate(kind,parameters), {'tables':[dataset_id]},
                    catalog, user_authority='structured_request')
                if units:
                    if evidence_kind:
                        raise ValueError('Run unit-bearing calculations as separate typed operations.')
                    evidence_kind, evidence = kind, units
        results = AnalysisEngine.execute_plan(db, dataset_id=dataset_id, plan=plan)
        if evidence:
            results['unit_evidence']=evidence
            stamp(evidence_kind,plan[evidence_kind],results)
        for field in ('data','statistics','verification'):
            check_display_values(results.get(field))
        if dataset_evidence['datasets'] or dataset_evidence['legacy_documentation']:
            results['dataset_context'] = dataset_evidence
        return results
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis calculation error: {e}")

@router.post("/charts/generate", status_code=status.HTTP_201_CREATED)
def generate_chart(
    chart_request: Dict[str, Any],
    db: Session = Depends(get_db)
):
    from app.services.dataset_manager import DatasetManager
    from app.services.chart_engine import ChartEngine
    
    project_id = chart_request.get("project_id")
    dataset_id = chart_request.get("dataset_id")
    chart_type = chart_request.get("chart_type")
    x_col = chart_request.get("x")
    y_col = chart_request.get("y")
    color_col = chart_request.get("color")
    title = chart_request.get("title")
    
    if not project_id or not dataset_id or not chart_type or not x_col:
        raise HTTPException(status_code=400, detail="Missing required parameters: project_id, dataset_id, chart_type, and x are required.")
        
    db_dataset = DatasetManager.get_dataset(db, dataset_id=dataset_id)
    if not db_dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
        
    try:
        df = DatasetManager.load_dataset_dataframe(db_dataset)
        file_path = ChartEngine.generate_and_save_chart(
            db=db,
            project_id=project_id,
            df=df,
            chart_type=chart_type,
            x_col=x_col,
            y_col=y_col,
            color_col=color_col,
            title=title
        )
        return {"status": "success", "chart_path": file_path, "filename": os.path.basename(file_path)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate chart: {e}")

@router.post("/reports/generate", status_code=status.HTTP_201_CREATED)
def generate_report(
    report_request: Dict[str, Any],
    db: Session = Depends(get_db)
):
    from app.services.report_service import ReportService
    
    project_id = report_request.get("project_id")
    title = report_request.get("title")
    content = report_request.get("content")
    
    if not project_id or not title or not content:
        raise HTTPException(status_code=400, detail="Missing required parameters: project_id, title, and content are required.")
        
    try:
        report_data = ReportService.generate_report(
            db=db,
            project_id=project_id,
            title=title,
            content_markdown=content
        )
        return {
            "status": "success",
            "markdown_filename": report_data["markdown_filename"],
            "pdf_filename": report_data["pdf_filename"]
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate report: {e}")
