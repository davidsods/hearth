"""nb-parity.sh wiring (model env + dual-engine contract)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_nb_parity_script_respects_hearth_ollama_model_env() -> None:
    text = (REPO / "scripts/nb-parity.sh").read_text(encoding="utf-8")
    assert "HEARTH_OLLAMA_MODEL" in text
    assert 'evals/baselines/pre-nb/${MODEL_SLUG}/${STEM}.json' in text
    assert "HEARTH_OLLAMA_MODEL=\"$MODEL\"" in text
    assert "hearth_nb.egress_scope wrap" in text


def test_nb_parity_script_documents_dual_engine_runs() -> None:
    text = (REPO / "scripts/nb-parity.sh").read_text(encoding="utf-8")
    assert "both engines" in text.lower() or "old and nb" in text.lower()
    lower = text.lower()
    assert "do not run the old" in lower and "engine separately" in lower


def test_nb_parity_shell_syntax() -> None:
    import subprocess

    proc = subprocess.run(
        ["bash", "-n", str(REPO / "scripts/nb-parity.sh")],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr