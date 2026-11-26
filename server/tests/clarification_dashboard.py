"""Launch real V2 API against disposable fixtures and a supplied model draft."""
import csv
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import uvicorn

# Refuse to run against defaults that might point to a developer workspace.
root = Path(os.environ["CLARIFICATION_TEST_ROOT"]).resolve()
if not root.is_dir() or any(root.iterdir()):
    raise SystemExit("CLARIFICATION_TEST_ROOT must be an empty directory.")
(root / "datasets").mkdir()
os.environ.update(
    WORKSPACE_DIR=str(root / "workspace"),
    DATASETS_DIR=str(root / "datasets"),
    METADATA_DB_URL=f"sqlite:///{root / 'test.sqlite'}",
    LLM_PROVIDER="ollama",
    DEBUG="False",
)

from app.llm.client import OllamaClient
from app.models.project import DBProject
from app.services.metadata_service import MetadataService
from app.services.request_control import current_request
from app.storage.sqlite.session import SessionLocal
from main import app

fixtures = Path(__file__).parent / "fixtures" / "clarification_dashboard"
cases = json.loads((fixtures / "cases.json").read_text())
drafts = {}
documented = {}
for case in cases:
    dataset = case["dataset"]
    path = ":memory:" if dataset.endswith(".csv") else root / "datasets" / dataset.split("::")[0]
    with sqlite3.connect(path) as db:
        db.executescript((fixtures / case["setup"]).read_text())
        case["expected"] = db.execute(case["oracle"]).fetchall()
        if dataset.endswith(".csv"):
            rows = db.execute("SELECT * FROM observations")
            with (root / "datasets" / dataset).open("w") as output:
                csv.writer(output).writerows([[column[0] for column in rows.description], *rows])
    options = {}
    for field, option in case["options"].items():
        documented.setdefault(option["tables"][-1], {})[field] = case["unit"]
        options[field] = {
            "source": {"tables": option["tables"], "join_keys": option.get("joins", [])},
            "chart_scope": {"preference": case["chart"]},
            "presentation": {"table_requested": True},
            "outputs": [{"kind": "aggregation", "parameters": {
                "group_by": [case["group"]],
                "filters": [{"column": option["date"], "operator": op, "value": day,
                             "value_type": "date", "date_part": "date"}
                            for op, day in ((">=", "2025-01-01"), ("<", "2026-01-01"))],
                "measures": [{"id": "volume", "column": field, "operation": "sum",
                              "label": case["label"]}],
            }}],
        }
    drafts[case["question"]] = {
        "intent": "SIMPLE", "context_action": "clarify", "clarification_options": options,
    }
with SessionLocal() as db:
    db.add_all(DBProject(id=str(i), name=case["project"]) for i, case in enumerate(cases))
    db.commit()
(root / "expectations.json").write_text(json.dumps(cases))


@app.on_event("startup")
def document_fixture_units():
    for dataset_id, units in documented.items():
        profile = MetadataService.get_profile(dataset_id)
        profile["documented_semantics"] = {"units": units}
        Path(MetadataService._get_profile_path(dataset_id)).write_text(json.dumps(profile))
    MetadataService.generate_catalog_index()


def fixture_model(*, prompt, **_):
    matches = [draft for question, draft in drafts.items() if question in prompt]
    with current_request.get().model_call():
        (draft,) = matches
        return json.dumps(draft)


with patch.object(OllamaClient, "call_model", side_effect=fixture_model), patch(
    "urllib.request.OpenerDirector.open", side_effect=AssertionError("External calls blocked")
):
    uvicorn.run(app, host="0.0.0.0", port=8000)
