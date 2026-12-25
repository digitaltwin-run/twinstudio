"""AS-IS project versus a proposed variant: a hypothesis must never read as a fact."""

from __future__ import annotations

import csv
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from twinstudio.dsl import (
    candidate_result,
    compile_dsl,
    make_execution_record,
    parse_dsl,
    write_evolution_artifacts,
)
from twinstudio.evolution import ProjectEvolutionEngine
from twinstudio.evolution_models import CandidateEvaluation, EvolutionCandidate
from twinstudio.settings import settings

SOURCE = Path(__file__).resolve().parents[1] / "examples" / "evolution" / "rpi5-hinge-evolution.twin"
OUTSIDE = {"prototype", "experiment", "realization", "verification", "learning"}


@pytest.fixture()
def compiled(project_snapshot):
    source = SOURCE.read_text(encoding="utf-8")
    parsed = parse_dsl(source)
    before = project_snapshot.model_dump_json()
    compilation = compile_dsl(
        project_snapshot, parsed.document, ProjectEvolutionEngine(replace(settings, litellm_model="")), actor="creator@example.test"
    )
    assert project_snapshot.model_dump_json() == before, "comparing a variant changed the AS-IS project"
    return source, parsed, compilation


def test_run_names_the_as_is_source_and_version(project_snapshot, compiled) -> None:
    run = compiled[2].evolution_run
    assert (run.project_id, run.base_revision) == (project_snapshot.project_id, project_snapshot.revision)
    assert run.uri.startswith(f"poa://{project_snapshot.tenant}/{project_snapshot.project_id}@{project_snapshot.revision}/")


def test_phases_that_the_engine_does_not_do_are_not_completed(compiled) -> None:
    stages = {item.phase: item for item in compiled[2].evolution_run.stages}
    assert {"realization", "verification"} <= set(stages)
    for phase, stage in stages.items():
        assert stage.status == ("not_started" if phase in OUTSIDE else "completed"), phase
        assert (stage.completed_at is None) == (phase in OUTSIDE)
        assert bool(stage.diagnostics) == (phase in OUTSIDE)


def test_reports_say_that_nothing_was_implemented(project_snapshot, compiled, tmp_path) -> None:
    source, parsed, compilation = compiled
    execution = make_execution_record(
        project_snapshot, source, parsed.source_format, parsed.document, compilation, actor="creator@example.test", dry_run=True
    )
    records, _ = write_evolution_artifacts(tmp_path, project_snapshot, compilation, execution)
    files = {record.name: Path(record.path).read_text(encoding="utf-8") for record in records}
    report = files["evolution-report.md"]
    assert f"`{project_snapshot.project_id}` at revision `{project_snapshot.revision}`" in report
    assert "verification" in next(line for line in report.splitlines() if line.startswith("- Phases not started:"))
    assert report.count("- Result: `NOT_IMPLEMENTED`") == len(compilation.evolution_run.selected_candidate_ids) > 0
    rows = list(csv.DictReader(files["evolution-candidates.csv"].splitlines()))
    assert rows and {row["result"] for row in rows} <= {"NOT_IMPLEMENTED", "REJECTED"}
    assert "PASS" not in report


@pytest.mark.parametrize("status", ["realized", "verified"])
def test_a_fact_needs_evidence(status: str) -> None:
    fields = {"title": "Hinge", "summary": "Variant", "status": status, "overall_score": 1.0}
    for evaluations in ([], [CandidateEvaluation(dimension="novelty", score=1.0, evidence_uris=[" "])]):
        with pytest.raises(ValidationError, match="requires evidence_uris"):
            EvolutionCandidate(**fields, evaluations=evaluations)
    proven = CandidateEvaluation(dimension="novelty", score=1.0, evidence_uris=["poa://demo/x@main/artifact/test-1"])
    candidate = EvolutionCandidate(**fields, evaluations=[proven])
    assert candidate_result(candidate) == {"realized": "REALIZED_NOT_VERIFIED", "verified": "VERIFIED"}[status]
