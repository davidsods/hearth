"""Local search and page fixtures for research test lanes (HEA-320)."""

from __future__ import annotations

import os
import re
from pathlib import Path

from pydantic import BaseModel, TypeAdapter

# Same truthy set as the mail fixture. Kept local (not imported from
# hearth_nb.mail.fixture) so web search does not load mail modules when the
# mail flag is off (test_flag_off_subprocess_never_imports_mail_runtime).
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_TEST_DAEMON_ENV = "HEARTH_NB_TEST_DAEMON"


def test_lane_marker_active() -> bool:
    return (os.environ.get(_TEST_DAEMON_ENV) or "").strip().lower() in _TRUTHY

RESEARCH_FIXTURE_ENV = "HEARTH_NB_RESEARCH_FIXTURE"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_PATH = _REPO_ROOT / "evals/fixtures/research/reliability-research.json"


class FixturePage(BaseModel):
    title: str
    body: str


class FixtureTopic(BaseModel):
    anchors: str
    keywords: str
    pages: dict[str, FixturePage]


_TOPICS = TypeAdapter(list[FixtureTopic])


def _configured_fixture() -> str:
    return os.environ.get(RESEARCH_FIXTURE_ENV, "").strip()


_LAUNCH_AGENT_LABEL_ENV = "HEARTH_LAUNCH_AGENT_LABEL"
_PROD_LAUNCH_AGENT_LABEL = "com.hearth.nb"
_PRODUCTION_OPT_IN_ENV = "HEARTH_NB_PRODUCTION_TOKEN"


def production_caller_active() -> bool:
    """Mirror telegram_token_source.production_caller_opted_in without importing token code."""
    if os.environ.get(_LAUNCH_AGENT_LABEL_ENV, "").strip() == _PROD_LAUNCH_AGENT_LABEL:
        return True
    return (os.environ.get(_PRODUCTION_OPT_IN_ENV) or "").strip().lower() in _TRUTHY


def research_fixture_active() -> bool:
    return (
        bool(_configured_fixture())
        and test_lane_marker_active()
        and not production_caller_active()
    )


def _fixture_path(raw: str) -> Path:
    if raw.lower() in _TRUTHY:
        return _DEFAULT_PATH
    return _REPO_ROOT / Path(raw).expanduser()


def _assert_outside_production(path: Path, *, label: str) -> None:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot resolve {label} for {RESEARCH_FIXTURE_ENV}") from exc
    # Only reached when the research fixture is configured.
    from hearth_nb.mail.fixture import _fixture_data_dir_hits_prod, prod_hearth_app_support_dirs

    for prod in prod_hearth_app_support_dirs():
        if _fixture_data_dir_hits_prod(resolved, prod):
            raise ValueError(
                f"{RESEARCH_FIXTURE_ENV} cannot use {label} in production "
                "Application Support Hearth."
            )


def validate_research_fixture_env(*, data_dir: Path | None = None) -> None:
    raw = _configured_fixture()
    if not raw:
        return
    if not test_lane_marker_active():
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} is set but this process is not on a test lane. "
            "Run under the test daemon (HEARTH_NB_TEST_DAEMON). Refusing to start."
        )
    if production_caller_active():
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot run in the production daemon "
            f"({_PROD_LAUNCH_AGENT_LABEL} or {_PRODUCTION_OPT_IN_ENV}). Refusing to start."
        )
    if data_dir is not None:
        _assert_outside_production(data_dir.expanduser(), label="HEARTH_DATA_DIR")
    from hearth_nb.settings import get_settings
    from hearth_nb.store.db import resolve_hearth_db_path

    # Use the store's case-insensitive settings for the override check.
    # Fall back to an environment scan if settings cannot be loaded.
    db_override = ""
    try:
        db_override = (get_settings().hearth_db or "").strip()
    except Exception:
        for key, value in os.environ.items():
            if key.upper() == "HEARTH_HEARTH_DB" and value.strip():
                db_override = value.strip()
                break
    if db_override:
        _assert_outside_production(Path(db_override).expanduser(), label="HEARTH_HEARTH_DB")
    if data_dir is None:
        data_dir = get_settings().data_dir
    _assert_outside_production(resolve_hearth_db_path(data_dir), label="hearth.db")
    _assert_outside_production(data_dir.expanduser() / "nb", label="nb workspace")
    _assert_outside_production(_fixture_path(raw), label="the research fixture file")


def _load_topics() -> list[FixtureTopic]:
    validate_research_fixture_env(data_dir=Path(os.environ.get("HEARTH_DATA_DIR", "data")))
    path = _fixture_path(_configured_fixture())
    try:
        return _TOPICS.validate_json(path.read_bytes())
    except (OSError, ValueError):
        return []


def fixture_search_urls(query: str) -> list[str]:
    words = set(re.findall(r"[a-z0-9]+", query.lower()))
    best_score = 1
    urls: list[str] = []
    for topic in _load_topics():
        anchors = set(topic.anchors.split())
        score = len(words & anchors.union(topic.keywords.split()))
        if score > best_score and words & anchors:
            urls = [url for url in topic.pages if url.startswith("https://")]
            best_score = score
    return urls


def fixture_page_text(url: str) -> str | None:
    if not url.startswith("https://"):
        return None
    for topic in _load_topics():
        if page := topic.pages.get(url):
            return f"Title: {page.title}\n\n{page.body}"
    return None
