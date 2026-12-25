"""HEA-514: Check again stays detection-only when Qwen is off, and retry preflights the edited model."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ONBOARDING = (ROOT / "HearthApp/Hearth/OnboardingView.swift").read_text(encoding="utf-8")
PREFLIGHT = (ROOT / "HearthApp/Hearth/MacPreflightService.swift").read_text(encoding="utf-8")


def _check_again_action() -> str:
    start = ONBOARDING.index('Button("Check again")')
    return ONBOARDING[start : start + 420]


def test_check_again_is_detection_only_when_qwen_flag_is_off():
    action = _check_again_action()
    assert "MacPreflightService.checkAgainRunsPreflightAndPull()" in action
    enabled, _, disabled = action.partition("} else {")
    assert "await refreshOllamaSetup()" in enabled
    assert "await refreshDetection()" in disabled
    assert "refreshOllamaSetup" not in disabled
    assert "pullChosenModelIfNeeded" not in disabled
    assert "static func checkAgainRunsPreflightAndPull" in PREFLIGHT
    assert "qwenEnabled" in PREFLIGHT.split("static func checkAgainRunsPreflightAndPull", 1)[1][:240]


def test_retry_passes_normalized_user_selection_into_preflight_and_pull():
    assert "selectedModel: config.ollamaModel, userEdited: didEditModel" in ONBOARDING
    assert "repoRoot: working.repoRootURL, selectedModel: selected" in ONBOARDING
    assert "EnvConfigStore.normalizedModel(selectedModel)" in PREFLIGHT
    assert 'arguments += ["--base-model", preferredModel]' in PREFLIGHT
    pull = ONBOARDING.split("private func pullChosenModelIfNeeded", 1)[1]
    assert "MacPreflightService.automaticPullModel(" in pull
    assert "chosenModel: preflight.chosenModel, selectedModel: config.ollamaModel" in pull
    assert "OllamaService.pullModel(model)" in pull
    helper = PREFLIGHT.split("static func automaticPullModel", 1)[1][:500]
    assert "selected == qwen || selected == nanbeige" in helper
