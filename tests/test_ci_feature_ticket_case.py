"""Hermetic tests for scripts/ci-check-feature-ticket-case.py."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci-check-feature-ticket-case.py"
_spec = importlib.util.spec_from_file_location("ci_feature_ticket_case", _SCRIPT)
gate = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["ci_feature_ticket_case"] = gate
_spec.loader.exec_module(gate)


def test_parse_ticket_from_title_and_branch() -> None:
    assert gate.parse_ticket("feat(HEA-42): widgets", "cursor/hea-42-widgets-2a6d") == "HEA-42"
    assert gate.parse_ticket("hea99 mail", "cursor/feature-2a6d") == "HEA-99"
    assert gate.parse_ticket("no ticket here", "cursor/foo-2a6d") is None


def test_exempt_title_prefixes_and_labels() -> None:
    assert gate.exempt_reason("ci(check): wiring", set()) == "title prefix 'ci('"
    assert gate.exempt_reason("docs(readme): fix", set()) is not None
    assert gate.exempt_reason("feat(hea-1): x", {"no-case"}) == "label 'no-case'"
    assert gate.exempt_reason("feat: x", {"cutover"}) == "label 'cutover'"
    assert gate.exempt_reason("[codex] SUITEFIX tools", set()) is not None
    assert gate.exempt_reason("HARNESS-foo", set()) is not None
    assert gate.exempt_reason("feat(HEA-1): ok", set()) is None


def test_allowed_paths_and_ticket_naming() -> None:
    assert gate.is_allowed_case_path("evals/features/hea99-mail-draft.yaml")
    assert gate.is_allowed_case_path("evals/roundtrip/smoke.yaml")
    assert gate.is_allowed_case_path("hearth-nb/evals/hea235-meal-planning.yaml")
    assert gate.is_allowed_case_path("evals/hea222-document-grounding.yaml")
    assert not gate.is_allowed_case_path("evals/baselines/v2.json")
    assert not gate.is_allowed_case_path("src/foo.py")

    body = "metadata:\n  source: HEA-99\n"
    assert gate.ticket_mentioned("evals/features/hea99-mail-draft.yaml", body, "HEA-99")
    assert not gate.ticket_mentioned(
        "evals/features/hea100-package-tracking.yaml",
        "metadata:\n  source: HEA-100\n",
        "HEA-99",
    )


def test_roundtrip_vs_pydantic_detection() -> None:
    roundtrip = "cases:\n  - name: x\n    message: hi\n"
    pydantic = "cases:\n  - name: x\n    inputs: {prompt: hi}\n"
    assert gate.is_roundtrip_dataset(roundtrip)
    assert gate.is_pydantic_eval_dataset(pydantic)
    assert not gate.is_pydantic_eval_dataset(roundtrip)


def test_evaluate_exempt_without_ticket() -> None:
    rc, msgs = gate.evaluate(title="ci: gate", branch="cursor/x-2a6d", labels=set(), diff_paths=[])
    assert rc == 0
    assert any("exempt" in m for m in msgs)


def test_evaluate_fails_without_case_file() -> None:
    rc, msgs = gate.evaluate(
        title="feat(HEA-77): traces",
        branch="cursor/hea-77-2a6d",
        labels=set(),
        diff_paths=["hearth-nb/src/hearth_nb/tracing.py"],
        run_evals=False,
    )
    assert rc == 1
    assert any("FAIL" in m and "case file" in m for m in msgs)


def test_evaluate_fails_when_the_case_file_cannot_be_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A YAML mistake used to run nothing and pass (HEA-534)."""
    case = tmp_path / "evals" / "features" / "hea77-broken.yaml"
    case.parent.mkdir(parents=True)
    case.write_text("cases:\n  - {name: x, inputs: {prompt: What?, more}\n")
    monkeypatch.setattr(gate, "REPO", tmp_path)
    rc, msgs = gate.evaluate(title="feat(HEA-77): x", branch="b", labels=set(), diff_paths=["evals/features/hea77-broken.yaml"])
    assert rc == 1
    assert any("FAIL no cases could be read" in m for m in msgs)


def test_resolve_pr_diff_fails_closed_when_three_dot_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "ensure_refs_fetched", lambda _b, _h: None)
    monkeypatch.setattr(gate, "git_diff_paths", lambda _b, _h: [])
    monkeypatch.setattr(
        gate,
        "git_diff_paths_two_dot",
        lambda _b, _h: ["scripts/ci-check-feature-ticket-case.py"],
    )
    paths, err = gate.resolve_pr_diff_paths("base", "head", pull_request=True)
    assert paths == []
    assert err is not None
    assert "FAIL" in err
    assert "two-dot" in err


def test_resolve_pr_diff_ok_when_truly_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "ensure_refs_fetched", lambda _b, _h: None)
    monkeypatch.setattr(gate, "git_diff_paths", lambda _b, _h: [])
    monkeypatch.setattr(gate, "git_diff_paths_two_dot", lambda _b, _h: [])
    paths, err = gate.resolve_pr_diff_paths("base", "head", pull_request=True)
    assert paths == []
    assert err is None


def test_evaluate_ok_with_mock_run_disabled() -> None:
    rc, msgs = gate.evaluate(
        title="feat(HEA-235): meal",
        branch="cursor/hea-235-2a6d",
        labels=set(),
        diff_paths=["hearth-nb/evals/hea235-meal-planning-regressions.yaml"],
        run_evals=False,
    )
    assert rc == 0
    assert any("hea235" in m for m in msgs)


def test_run_nb_hermetic_on_fixture_dataset() -> None:
    dataset = Path(__file__).resolve().parents[1] / "hearth-nb/evals/hea235-meal-planning-regressions.yaml"
    if not dataset.is_file():
        pytest.skip("dataset missing")
    code, out = gate.run_nb_fake_ollama_eval(dataset)
    assert not gate.eval_run_failed(out, code), out[-2000:]


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_onboarding_fixture_routes_to_mac_nb_eval(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    dataset = gate.REPO / "evals/features/hea512-qwen4-onboarding-wizard-restart.yaml"
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1)

    def unexpected_ollama(_dataset):
        pytest.fail("Onboarding verification must run the Swift fixture")

    monkeypatch.setattr(gate.sys, "platform", platform)
    monkeypatch.setattr(gate.subprocess, "run", run)
    monkeypatch.setattr(gate, "run_nb_fake_ollama_eval", unexpected_ollama)
    rc = gate.run_ticket_datasets([dataset])

    if platform == "darwin":
        assert rc == 1
        assert commands == [[
            sys.executable, "-m", "hearth_nb.eval", "--engine", "nb", "--dataset", str(dataset),
            "--repeat", str(gate.EVAL_REPEAT), "--seed", str(gate.EVAL_SEED),
        ]]
    else:
        assert rc == 0
        assert commands == []


def test_main_script_importable() -> None:
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--title", "ci(test): gate", "--no-run-eval"],
        cwd=_SCRIPT.parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "FEATURE_TICKET_CASE" in proc.stdout
