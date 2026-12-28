"""Verify all remaining EDA/DSL LLM consumers route via subllm.complete (PLF-17367)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from twinstudio.artifact_group_review import review_artifact_group
from twinstudio.eda_chat import EdaChatMessage, respond_to_eda_chat
from twinstudio.eda_firmware_audit import audit_firmware
from twinstudio.eda_operation_planner import propose_eda_operation
from twinstudio.kicad_dsl import KicadDslError, eda_litellm_route, inspect_file
from twinstudio.scad_dsl import inspect_scad, nl_to_scad_dsl
from twinstudio.svg_dsl import analyze_svg_with_llm, inspect_svg, nl_to_svg_dsl

SCH = """(kicad_sch (version 20211123) (generator eeschema)
  (global_label "GP1" (shape input) (at 10 10 0) (fields_autoplaced))
)\n"""

SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><text id="t1">OLD</text></svg>'
SCAD = "T = 2;\ncube([10, 10, T]);\n"


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        subllm_enabled=True,
        subllm_application="twinstudio",
        subllm_function="eda-nl2dsl",
        subllm_audit_function="eda-firmware-audit",
        subllm_chat_function="eda-conflict-chat",
        litellm_model="",
        litellm_api_base="",
        litellm_api_key="",
    )


def _install_fake_subllm(monkeypatch, handler, *, transport: str = "cli"):
    calls: list[dict] = []

    def complete(application, function, messages, **kwargs):
        assert "provider_order" not in kwargs
        assert "generation_limits" not in kwargs
        calls.append({"application": application, "function": function, "messages": messages, "kwargs": kwargs})
        return handler(application, function, messages, kwargs)

    def resolve(application, function):
        return SimpleNamespace(
            application=application,
            function=function,
            provider="anthropic-cli",
            model="claude-sonnet-4",
            transport=transport,
        )

    def available_routes(*_args, **_kwargs):
        raise AssertionError("available_routes must not be called when subllm.complete is available")

    monkeypatch.setitem(
        sys.modules,
        "subllm",
        SimpleNamespace(complete=complete, resolve=resolve, available_routes=available_routes),
    )
    return calls


def _resp(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        content=json.dumps(payload),
        provider="anthropic-cli",
        model="claude-sonnet-4",
    )


def test_eda_litellm_route_stays_strict_for_non_openai_transport(monkeypatch) -> None:
    _install_fake_subllm(monkeypatch, lambda *_a: _resp({}), transport="cli")
    with pytest.raises(KicadDslError, match="unsupported SubLLM transport"):
        eda_litellm_route(_settings())


def test_artifact_group_review_uses_subllm_complete(monkeypatch, tmp_path: Path) -> None:
    src = tmp_path / "fw.py"
    src.write_text("x = 1\n", encoding="utf-8")
    calls = _install_fake_subllm(
        monkeypatch,
        lambda *_a: _resp({"summary": "Poprawna grupa plików.", "findings": [], "next_steps": []}),
    )

    review = review_artifact_group(tmp_path, "firmware", ["fw.py"], "Sprawdź.", _settings())

    assert review.mode == "subllm:anthropic-cli/claude-sonnet-4"
    assert review.summary == "Poprawna grupa plików."
    assert calls[0]["function"] == "eda-firmware-audit"
    assert calls[0]["kwargs"]["timeout_seconds"] == 45.0


def test_eda_firmware_audit_uses_subllm_complete(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    (root / "p.kicad_sch").write_text(SCH, encoding="utf-8")
    fw = tmp_path / "code.py"
    fw.write_text("import board\nPIN = board.GP1\n", encoding="utf-8")
    doc = inspect_file(root, "p.kicad_sch")
    calls = _install_fake_subllm(
        monkeypatch,
        lambda *_a: _resp({"verdict": "review", "summary": "Sprawdź ERC.", "findings": []}),
    )

    report = audit_firmware(doc, SCH, [fw], "Porównaj GPIO.", _settings())

    assert report.mode == "subllm:anthropic-cli/claude-sonnet-4"
    assert report.review is not None and report.review.verdict == "review"
    assert calls[0]["function"] == "eda-firmware-audit"
    assert calls[0]["kwargs"]["timeout_seconds"] == 30.0


def test_eda_operation_planner_uses_subllm_complete(monkeypatch) -> None:
    calls = _install_fake_subllm(
        monkeypatch,
        lambda *_a: _resp({
            "decision": "propose",
            "operation": "reroute_component_nets",
            "input": {},
            "why": "Popraw routing.",
            "interpretation": "Ponowne trasowanie.",
            "limitations": [],
        }),
    )

    proposal, mode = propose_eda_operation(
        prompt="Popraw routing",
        source={"path": "pcb/panel.kicad_pcb"},
        operations=[{"id": "reroute_component_nets"}],
        project_context={},
        settings=_settings(),
    )

    assert mode == "subllm:anthropic-cli/claude-sonnet-4"
    assert proposal.operation == "reroute_component_nets"
    assert calls[0]["kwargs"]["timeout_seconds"] == 45.0


def test_eda_chat_uses_subllm_complete_with_function_fallback(monkeypatch) -> None:
    def handler(_app, function, _messages, _kwargs):
        if function == "eda-conflict-chat":
            raise RuntimeError("chat function unavailable")
        return _resp({
            "summary": "Analiza konfliktu zakończona poprawnie na podstawie faktów.",
            "facts": [{"severity": "info", "code": "parity_ok", "message": "Zgodne."}],
            "questions": [],
            "proposed_actions": [],
            "limitations": [],
        })

    calls = _install_fake_subllm(monkeypatch, handler)
    response = respond_to_eda_chat(
        {"paths": ["panel.kicad_pcb"]},
        [EdaChatMessage(role="user", content="Co poprawić?")],
        _settings(),
    )

    assert [c["function"] for c in calls] == ["eda-conflict-chat", "eda-nl2dsl"]
    assert response.mode == "subllm:eda-nl2dsl:anthropic-cli/claude-sonnet-4"
    assert response.requires_human_review is True
    assert calls[0]["kwargs"]["timeout_seconds"] == 90.0


def test_svg_dsl_and_vision_use_subllm_complete(monkeypatch) -> None:
    doc = inspect_svg(SVG, "drawing.svg")
    target = doc.elements[0].target
    _install_fake_subllm(
        monkeypatch,
        lambda *_a: _resp({
            "source": doc.source.model_dump(mode="json"),
            "prompt": 'zmień napis "OLD" na "NEW"',
            "operations": [{"op": "set_text", "target": target, "value": "NEW"}],
        }),
    )

    change, mode = nl_to_svg_dsl('zmień napis "OLD" na "NEW"', doc, _settings())
    assert mode == "subllm:anthropic-cli/claude-sonnet-4"
    assert change.operations[0].value == "NEW"

    _install_fake_subllm(
        monkeypatch,
        lambda *_a: _resp({"findings": [{"severity": "info", "code": "SVG-OK-001", "message": "Czytelne.", "target": target}]}),
    )
    analysis = analyze_svg_with_llm(SVG, "drawing.svg", _settings(), use_llm=True)
    assert analysis.vision["status"] == "ok"
    assert analysis.vision["mode"] == "subllm:anthropic-cli/claude-sonnet-4"


def test_eda_firmware_audit_falls_back_when_subllm_complete_absent(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    (root / "p.kicad_sch").write_text(SCH, encoding="utf-8")
    fw = tmp_path / "code.py"
    fw.write_text("import board\nPIN = board.GP1\n", encoding="utf-8")
    doc = inspect_file(root, "p.kicad_sch")

    class Route:
        provider = "zai"
        model = "glm-5.3"
        transport = "openai-compatible"

        @staticmethod
        def litellm_kwargs():
            return {"model": "zai/glm-5.3", "api_key": "test", "api_base": "https://example.test"}

    review = {"verdict": "review", "summary": "Sprawdź ERC.", "findings": []}
    captured: dict = {}

    def completion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(review)))])

    monkeypatch.setitem(sys.modules, "subllm", SimpleNamespace(resolve=lambda *_a: Route()))
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=completion))
    report = audit_firmware(doc, SCH, [fw], "Porównaj GPIO.", _settings())

    assert report.mode == "subllm:zai/glm-5.3"
    assert "response_format" not in captured


def test_scad_dsl_uses_subllm_complete(monkeypatch) -> None:
    doc = inspect_scad(SCAD, "box.scad")
    target = doc.variables[0].target
    calls = _install_fake_subllm(
        monkeypatch,
        lambda *_a: _resp({
            "source": doc.source.model_dump(mode="json"),
            "prompt": "ustaw T na 4",
            "operations": [{"op": "set_variable", "target": target, "value": 4}],
        }),
    )

    change, mode = nl_to_scad_dsl("ustaw T na 4", doc, _settings())

    assert mode == "subllm:anthropic-cli/claude-sonnet-4"
    assert change.operations[0].value == 4
    assert calls[0]["kwargs"]["timeout_seconds"] == 30.0
