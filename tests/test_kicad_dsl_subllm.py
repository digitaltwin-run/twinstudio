"""Tests for universal SubLLM transport handling in kicad_dsl (PLF-17367, ticket-006)."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from twinstudio.kicad_dsl import (
    KicadDslError,
    eda_litellm_route,
    eda_llm_status,
    inspect_source,
    local_nl_to_dsl,
    nl_to_dsl,
)

PCB = """(kicad_pcb (version 20221018) (generator pcbnew)
  (footprint "Resistor_SMD:R_0603" (layer "F.Cu")
    (tstamp "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    (at 100 50 0)
    (fp_text reference "R1" (at 0 -1.5) (layer "F.SilkS"))
    (fp_text value "1k" (at 0 1.5) (layer "F.Fab"))
  )
)
"""


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        subllm_enabled=True,
        subllm_application="twinstudio",
        subllm_function="eda-nl2dsl",
        litellm_model="",
        litellm_api_base="",
        litellm_api_key="",
    )


def _gemini_route() -> SimpleNamespace:
    return SimpleNamespace(
        application="twinstudio",
        function="eda-nl2dsl",
        provider="agy",
        model="gemini-3.8-flash",
        transport="gemini-sdk",
    )


def test_eda_llm_status_accepts_non_openai_compatible_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "subllm", SimpleNamespace(resolve=lambda *_a: _gemini_route()))
    status = eda_llm_status(_settings())
    assert status == {
        "enabled": True,
        "available": True,
        "application": "twinstudio",
        "function": "eda-nl2dsl",
        "provider": "agy",
        "model": "gemini-3.8-flash",
        "transport": "gemini-sdk",
    }


def test_nl_to_dsl_uses_subllm_complete_without_litellm_or_provider_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = inspect_source(PCB, "panel.kicad_pcb")
    expected = local_nl_to_dsl("przesuń R1 do x=120 y=75", document)
    captured: dict = {}

    def fake_complete(application, function, messages, **kwargs):
        captured.update(application=application, function=function, messages=messages, kwargs=kwargs)
        return SimpleNamespace(
            content=expected.model_dump_json(),
            provider="agy",
            model="gemini-3.8-flash",
        )

    def fail_litellm(**_kwargs):
        raise AssertionError("litellm must not be invoked when subllm.complete is available")

    monkeypatch.setitem(
        sys.modules,
        "subllm",
        SimpleNamespace(resolve=lambda *_a: _gemini_route(), complete=fake_complete),
    )
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=fail_litellm))

    result, mode = nl_to_dsl("przesuń R1 do x=120 y=75", document, _settings())

    assert mode == "subllm:agy/gemini-3.8-flash"
    assert result == expected
    assert captured["application"] == "twinstudio"
    assert captured["function"] == "eda-nl2dsl"
    assert "provider_order" not in captured["kwargs"]
    payload = json.loads(captured["messages"][1]["content"])
    assert payload["output_schema"]["title"] == "EdaChangeDocument"


def test_nl_to_dsl_subllm_complete_invalid_schema_and_error_fall_back_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = inspect_source(PCB, "panel.kicad_pcb")
    diag_schema: dict = {}

    monkeypatch.setitem(
        sys.modules,
        "subllm",
        SimpleNamespace(
            resolve=lambda *_a: _gemini_route(),
            complete=lambda *_a, **_kw: SimpleNamespace(
                content="not valid json", provider="agy", model="gemini-3.8-flash"
            ),
        ),
    )
    result, mode = nl_to_dsl("przesuń R1 do x=120 y=75", document, _settings(), diagnostics=diag_schema)
    assert mode == "local-fallback:subllm:agy/gemini-3.8-flash:ValidationError"
    assert result.operations[0].x == 120
    assert diag_schema["stage"] == "schema"

    diag_err: dict = {}

    def boom(*_a, **_kw):
        raise RuntimeError("transport unavailable")

    monkeypatch.setitem(
        sys.modules,
        "subllm",
        SimpleNamespace(resolve=lambda *_a: _gemini_route(), complete=boom),
    )
    result2, mode2 = nl_to_dsl("przesuń R1 do x=120 y=75", document, _settings(), diagnostics=diag_err)
    assert mode2 == "local-fallback:subllm:RuntimeError"
    assert result2.operations[0].y == 75
    assert diag_err["stage"] == "request"


def test_eda_litellm_route_still_rejects_non_openai_compatible_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "subllm", SimpleNamespace(resolve=lambda *_a: _gemini_route()))
    with pytest.raises(KicadDslError, match="unsupported SubLLM transport: gemini-sdk"):
        eda_litellm_route(_settings())
