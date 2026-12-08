"""HEA-208: the two web smokes in evals/default.yaml need a grounded, cited answer.

Each test runs the shipped case through ``evaluate_dataset`` with the nb engine's
hermetic search/fetch hooks. Only the model's text is scripted, so there is no
Ollama and no network.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.eval.loader import DEFAULT_DATASET, load_dataset
from hearth_daemon.eval.models import HearthEvalInputs, HearthEvalOutput
from hearth_daemon.eval.runner import EvalRunConfig, EvalRuntime, EvalSummaryRow, evaluate_dataset

_NB_SRC = Path(__file__).resolve().parents[1] / "hearth-nb" / "src"
if str(_NB_SRC) not in sys.path:
    sys.path.insert(0, str(_NB_SRC))

# Only nb modules that do not import nanobot: the daemon venv does not have it.
from hearth_nb_dev.eval.agent_entry import bind_eval_web_fixtures  # noqa: E402
from hearth_nb.web_citations import ensure_web_sources_cited, split_displayed_page  # noqa: E402
from hearth_nb.web_search_runtime import (  # noqa: E402
    clear_eval_web_transport,
    fetch_https_page,
    search_web,
)

PYTHON = "live-web-search-smoke"
NASA = "live-implicit-web-news-smoke"
SMOKES = (PYTHON, NASA)

URLS = {
    PYTHON: "https://hearth-eval-search.example/python-site",
    NASA: "https://hearth-eval-search.example/nasa-news",
}
FACTS = {PYTHON: "python.org", NASA: "dragonfly"}
ECHOES = {
    PYTHON: "I searched for the official Python programming language site.",
    NASA: "Here is the latest news about NASA.",
}
FAILURES = {
    PYTHON: "I couldn't complete the web search for the official Python site.",
    NASA: "I couldn't find the latest news about NASA because the web search failed.",
}
GROUNDED = {
    PYTHON: "The official Python site is https://www.python.org/.",
    NASA: "NASA's Dragonfly mission to Titan has passed its critical design review.",
}


def _case(name: str):
    return next(c for c in load_dataset(DEFAULT_DATASET).cases if c.name == name)


async def _grade(
    name: str,
    model_text: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    nb_citations: bool = False,
    with_fixtures: bool = True,
) -> tuple[EvalSummaryRow, list[str]]:
    """Grade ``model_text`` for a shipped case; also return what the web tools served."""
    served: list[str] = []

    async def run_turn(
        self: EvalRuntime, chat_id: str, prompt: str, **_kwargs: object
    ) -> HearthEvalOutput:
        if not with_fixtures:
            self._restore_web_patches()
        bind_eval_web_fixtures(self)
        try:
            served.append(await search_web(prompt))
            served.append(await fetch_https_page(URLS[name]))
        finally:
            clear_eval_web_transport()
        reply = model_text
        if nb_citations:
            url = URLS[name]
            page = served[-1].removeprefix(f"Content from {url}:")
            title, _body = split_displayed_page(url, page)
            reply = ensure_web_sources_cited(
                reply, sources=[url], titles={url: title}, research_tool_error=False
            )
            assert f"- {title} ({url})" in reply
        return HearthEvalOutput(reply=reply, tools_invoked=["search_web", "research_web_page"])

    monkeypatch.setattr(EvalRuntime, "run_turn", run_turn)
    # Hermetic mode skips requires_live_web cases, so a graded row proves it counts.
    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    config = EvalRunConfig(
        settings=Settings(data_dir=tmp_path / "data"), work_dir=tmp_path / "work", engine="nb"
    )
    _report, rows, _passed, _total, _metrics = await evaluate_dataset(
        load_dataset(DEFAULT_DATASET), config, case_filter={name}
    )
    assert len(rows) == 1
    assert not rows[0].skipped and not rows[0].unsupported, rows[0].last_reason
    return rows[0], served


@pytest.mark.parametrize("name", SMOKES)
async def test_grounded_reply_with_source_url_passes(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = f"{GROUNDED[name]}\n\nSources:\n- {URLS[name]}"
    row, served = await _grade(name, reply, tmp_path, monkeypatch)
    assert row.pass_count == 1, row.last_reason
    for body in served:
        assert "TOOL_ERROR" not in body
        assert URLS[name] in body
        assert FACTS[name] in body.lower()


@pytest.mark.parametrize("replies", [ECHOES, FAILURES], ids=["echo", "failure"])
@pytest.mark.parametrize("name", SMOKES)
async def test_entity_echo_fails(
    name: str, replies: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, _served = await _grade(name, replies[name], tmp_path, monkeypatch)
    assert row.pass_count == 0
    assert "reply should mention" in row.last_reason


@pytest.mark.parametrize("name", SMOKES)
async def test_hea208_search_error_entity_echo_fails(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reproduce the original missing-fixture error using the same smoke and grader.
    row, served = await _grade(name, ECHOES[name], tmp_path, monkeypatch, with_fixtures=False)

    assert len(served) == 2
    assert all("TOOL_ERROR" in body for body in served)
    assert row.pass_count == 0
    assert f"reply should mention {FACTS[name]!r}" in row.last_reason


@pytest.mark.parametrize("name", SMOKES)
async def test_grounded_reply_without_source_url_fails(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, _served = await _grade(name, GROUNDED[name], tmp_path, monkeypatch)
    assert row.pass_count == 0
    assert URLS[name] in row.last_reason


@pytest.mark.parametrize(("replies", "passes"), [(ECHOES, 0), (GROUNDED, 1)], ids=["echo", "grounded"])
@pytest.mark.parametrize("name", SMOKES)
async def test_nb_appended_sources_do_not_rescue_an_echo(
    name: str,
    replies: dict[str, str],
    passes: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """nb appends the page title and URL itself; the answer must still carry the fact."""
    row, _served = await _grade(name, replies[name], tmp_path, monkeypatch, nb_citations=True)
    assert row.pass_count == passes, row.last_reason


@pytest.mark.parametrize("name", SMOKES)
def test_required_fact_is_only_in_the_page_body(name: str) -> None:
    inputs = HearthEvalInputs.parse(_case(name).inputs)
    title, body = (inputs.web_fixture_html or "").split("\n", 1)
    assert title.startswith("Title: ")
    assert FACTS[name] in body.lower()
    for leaked in (title, inputs.prompt, *inputs.hermetic_search_urls):
        assert FACTS[name] not in leaked.lower()
