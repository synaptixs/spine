"""B169 (SSPN-385): the opt-in model paths of RCA and design say what they spent.

`rca --llm`, `design --llm` and the MCP tools' `use_llm=true` made paid calls through a bare client, and
nothing reported a figure — while `sdlc plan`, the other planning surface, puts its spend in every
answer (B116). These run the real commands with only the model call replaced, on the client class
itself, so the metering is the real `BudgetedLLMClient` and `RunBudget`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import typer
from click.testing import CliRunner, Result

from orchestrator.cli import app
from orchestrator.core.llm import CompletionResult

_APP = "def validate(order):\n    if not order:\n        raise ValueError('empty')\n    return order\n"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "app.py").write_text(_APP, encoding="utf-8")
    return tmp_path


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every model call, answered at $0.0123 (or with no known price when `cost_known` is flipped)."""
    seen: list[str] = []

    async def _priced(self: Any, *_a: Any, **kwargs: Any) -> CompletionResult:
        seen.append(kwargs.get("model", ""))
        return CompletionResult(
            text="{}",
            model=kwargs.get("model", "m"),
            prompt_tokens=100,
            completion_tokens=50,
            cost_usd=0.0123,
            latency_ms=1.0,
        )

    monkeypatch.setattr("orchestrator.core.llm.litellm_client.LiteLLMClient.complete", _priced)
    monkeypatch.setattr("orchestrator.sdlc.codegen.resolve_codegen_model", lambda *a, **k: "claude-opus-5")
    monkeypatch.setattr("orchestrator.core.env.load_local_env", lambda *a, **k: 0)
    return seen


def _run(*args: str) -> Result:
    """The CLI with stderr kept apart, so the spend line can be told from the report."""
    command: Any = typer.main.get_command(app)
    return CliRunner(mix_stderr=False).invoke(command, list(args))


def _expected(calls: list[str]) -> str:
    assert calls, "no model call was made, so there is nothing to report"
    return f"${0.0123 * len(calls):.4f}"


# ---- CLI ----------------------------------------------------------------------------------------


def test_rca_llm_says_what_it_spent_on_stderr(repo: Path, calls: list[str]) -> None:
    result = _run("rca", str(repo), "--text", "ValueError: empty", "--llm")
    assert result.exit_code == 0, result.output + result.stderr
    assert f"rca --llm spent {_expected(calls)}" in result.stderr
    assert "spent" not in result.stdout, "the report on stdout stays the same for the same input"


def test_design_llm_says_what_it_spent_on_stderr(repo: Path, calls: list[str]) -> None:
    result = _run("design", str(repo), "--title", "Reject an empty order", "--llm")
    assert result.exit_code == 0, result.output + result.stderr
    assert f"design --llm spent {_expected(calls)}" in result.stderr


def test_without_llm_nothing_is_said_about_spend(repo: Path, calls: list[str]) -> None:
    result = _run("rca", str(repo), "--text", "ValueError: empty")
    assert result.exit_code == 0
    assert not calls and "spent" not in result.stderr


# ---- MCP ----------------------------------------------------------------------------------------


async def test_root_cause_reports_spent_usd_when_it_used_the_model(repo: Path, calls: list[str]) -> None:
    from orchestrator.plugin.server import root_cause

    out = await root_cause(str(repo), "ValueError: empty", use_llm=True)
    assert out["used_llm"] is True
    assert out["spent_usd"] == pytest.approx(0.0123 * len(calls)) and calls
    assert out["spent_estimated"] is False


async def test_design_change_reports_spent_usd_when_it_used_the_model(repo: Path, calls: list[str]) -> None:
    from orchestrator.plugin.server import design_change

    out = await design_change(
        str(repo),
        {"intent_id": "X-1", "title": "Reject an empty order", "acceptance_criteria": ["raises"]},
        True,
    )
    assert "error" not in out, out
    assert out["spent_usd"] == pytest.approx(0.0123 * len(calls)) and calls
    assert out["spent_estimated"] is False


async def test_a_deterministic_answer_carries_no_spend_field(repo: Path, calls: list[str]) -> None:
    from orchestrator.plugin.server import root_cause

    out = await root_cause(str(repo), "ValueError: empty")
    assert "spent_usd" not in out and not calls


@pytest.mark.parametrize(
    ("cost", "known", "said"),
    [
        (0.0123, False, "rca --llm spent about $"),
        (0.0, True, "rca --llm spent nothing that was priced"),
    ],
    ids=["estimated", "nothing-priced"],
)
def test_the_spend_line_says_when_it_is_an_estimate_or_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch, cost: float, known: bool, said: str
) -> None:
    async def _reply(self: Any, *_a: Any, **kwargs: Any) -> CompletionResult:
        return CompletionResult(
            text="{}",
            model="claude-sonnet-5-5",
            prompt_tokens=100,
            completion_tokens=50,
            cost_usd=cost,
            latency_ms=1.0,
            cost_known=known,
        )

    monkeypatch.setattr("orchestrator.core.llm.litellm_client.LiteLLMClient.complete", _reply)
    monkeypatch.setattr(
        "orchestrator.sdlc.codegen.resolve_codegen_model", lambda *a, **k: "claude-sonnet-5-5"
    )
    monkeypatch.setattr("orchestrator.core.env.load_local_env", lambda *a, **k: 0)
    result = _run("rca", str(repo), "--text", "ValueError: empty", "--llm")
    assert said in result.stderr, result.stderr


def test_a_malformed_unpriced_rate_is_a_usage_error_not_a_traceback(
    repo: Path, calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SDLC_UNPRICED_USD_PER_MTOK", "3")
    result = _run("rca", str(repo), "--text", "ValueError: empty", "--llm")
    assert result.exit_code == 2, result.output + result.stderr
    assert "SDLC_UNPRICED_USD_PER_MTOK" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)


# ---- SSPN-442: the model reads what research found ------------------------------------------------


_DESIGN = {
    "root_cause": "validate() raises on an empty order at app.py:3.",
    "approach": "Keep the ValueError and name the order in its message.",
    "files_to_touch": ["app.py"],
    "files_dropped": [],
    "interfaces": [],
    "data_changes": [],
    "risks": [],
    "test_strategy": "Assert the message.",
}


@pytest.fixture()
def prompts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every model call's user prompt, answered with a real design."""
    import json

    seen: list[str] = []

    async def _design(self: Any, messages: Any, **kwargs: Any) -> CompletionResult:
        seen.append(messages[-1].content)
        return CompletionResult(
            text=json.dumps(_DESIGN),
            model=kwargs.get("model", "m"),
            prompt_tokens=100,
            completion_tokens=50,
            cost_usd=0.0123,
            latency_ms=1.0,
        )

    monkeypatch.setattr("orchestrator.core.llm.litellm_client.LiteLLMClient.complete", _design)
    monkeypatch.setattr("orchestrator.sdlc.codegen.resolve_codegen_model", lambda *a, **k: "claude-opus-5")
    monkeypatch.setattr("orchestrator.core.env.load_local_env", lambda *a, **k: 0)
    return seen


def test_design_llm_reads_what_research_found(repo: Path, prompts: list[str]) -> None:
    """B2/B3: `design --llm` runs research first and hands the model its landing sites and the code.

    The ticket names `validate`: tests run with hybrid search off (conftest), and the lexical ranking finds
    nothing for words the code does not use."""
    result = _run("design", str(repo), "--title", "validate() should reject an empty order", "--llm")

    assert result.exit_code == 0, result.output
    (prompt,) = prompts
    assert "RESEARCH - where the ticket lands" in prompt
    assert "app.py" in prompt and "def validate(order):" in prompt
    assert "Keep the ValueError" in result.stdout


def test_design_without_llm_calls_no_model_even_with_the_switch_on(
    repo: Path, prompts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The env switch turns the model on for autorun and `sdlc plan`; `design` asks per call with `--llm`."""
    monkeypatch.setenv("SDLC_MODEL_DESIGN", "1")
    result = _run("design", str(repo), "--title", "Reject an empty order")

    assert result.exit_code == 0, result.output
    assert prompts == []


async def test_design_change_with_llm_reads_what_research_found(repo: Path, prompts: list[str]) -> None:
    from orchestrator.plugin.server import design_change

    out = await design_change(
        str(repo),
        {
            "intent_id": "X-1",
            "title": "validate() should reject an empty order",
            "acceptance_criteria": ["raises"],
        },
        True,
    )

    assert "error" not in out, out
    (prompt,) = prompts
    assert "RESEARCH - where the ticket lands" in prompt and "def validate(order):" in prompt
    assert out["design"]["llm"] is True


async def test_design_change_without_llm_calls_no_model_even_with_the_switch_on(
    repo: Path, prompts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.plugin.server import design_change

    monkeypatch.setenv("SDLC_MODEL_DESIGN", "1")
    out = await design_change(
        str(repo), {"intent_id": "X-1", "title": "Reject an empty order", "acceptance_criteria": ["raises"]}
    )

    assert "error" not in out, out
    assert prompts == [] and out["used_llm"] is False


# ---- review fixes (P6): the timeout and a visible fallback ------------------------------------------


def test_design_llm_uses_the_design_timeout_and_says_when_it_fell_back(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`design --llm` sends the same whole-file prompt autorun does, so it gets the same 600 s timeout; and
    when the model's design is not used, stderr says so -- the printed design is then the rules one."""
    from orchestrator.core.llm import LiteLLMClient

    real = LiteLLMClient  # the class itself, kept before the module attribute is patched below
    made: list[dict[str, Any]] = []

    def _client(*a: Any, **k: Any) -> Any:
        made.append(dict(k))
        return real(*a, **k)

    async def _down(self: Any, *_a: Any, **_k: Any) -> CompletionResult:
        raise RuntimeError("provider down")

    monkeypatch.setattr("orchestrator.core.llm.LiteLLMClient", _client)
    monkeypatch.setattr("orchestrator.core.llm.litellm_client.LiteLLMClient.complete", _down)
    monkeypatch.setattr("orchestrator.sdlc.codegen.resolve_codegen_model", lambda *a, **k: "claude-opus-5")
    monkeypatch.setattr("orchestrator.core.env.load_local_env", lambda *a, **k: 0)

    result = _run("design", str(repo), "--title", "validate() should reject an empty order", "--llm")

    assert result.exit_code == 0, result.output
    assert {"request_timeout_seconds": 600} in made
    assert "the model's design was not used" in result.stderr and "provider down" in result.stderr


async def test_design_change_says_whether_the_model_design_was_used(
    repo: Path, prompts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.plugin.server import design_change

    spec = {
        "intent_id": "X-1",
        "title": "validate() should reject an empty order",
        "acceptance_criteria": ["raises"],
    }
    used = await design_change(str(repo), spec, True)
    assert used["model_design_outcome"] == "model design used" and "model_design_error" not in used

    async def _down(self: Any, *_a: Any, **_k: Any) -> CompletionResult:
        raise RuntimeError("provider down")

    monkeypatch.setattr("orchestrator.core.llm.litellm_client.LiteLLMClient.complete", _down)
    fell = await design_change(str(repo), spec, True)
    assert fell["model_design_outcome"] == "fallback to rules design"
    assert "provider down" in fell["model_design_error"]
    assert fell["design"]["llm"] is False
