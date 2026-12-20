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


def research_fixture_configured() -> bool:
    return bool(_configured_fixture())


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


def _resolve_expanded(path: Path | str, *, label: str) -> Path:
    """Expand a leading ``~`` first, then realpath (HEA-330)."""
    try:
        return Path(os.path.realpath(os.path.expanduser(str(path))))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"cannot resolve {label} for {RESEARCH_FIXTURE_ENV}") from exc


def _prod_dirs() -> tuple[Path, ...]:
    from hearth_nb.mail.fixture import prod_hearth_app_support_dirs

    return prod_hearth_app_support_dirs()


def _hits_prod(resolved: Path) -> bool:
    from hearth_nb.mail.fixture import _fixture_data_dir_hits_prod

    return any(_fixture_data_dir_hits_prod(resolved, prod) for prod in _prod_dirs())


def _within(resolved: Path, root: Path) -> bool:
    # Case-insensitive like the mail fixture's production comparison (macOS default).
    child = str(resolved).replace("\\", "/").lower().rstrip("/")
    base = str(root).replace("\\", "/").lower().rstrip("/")
    return child == base or child.startswith(base + "/")


def _assert_outside_production(path: Path, *, label: str) -> None:
    resolved = _resolve_expanded(path, label=label)
    if _hits_prod(resolved):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot use {label} in production "
            "Application Support Hearth."
        )


def _assert_contained(path: Path, root: Path, *, label: str, roots_note: str) -> Path:
    resolved = _resolve_expanded(path, label=label)
    if _hits_prod(resolved):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot use {label} in production "
            "Application Support Hearth."
        )
    if not _within(resolved, root):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} {label} resolves to {resolved}, outside {roots_note} "
            f"{root}. Refusing to start."
        )
    return resolved


def _scratch_root(data_dir: Path) -> Path:
    """Resolved data dir, widened to its parent when that parent is a private temp dir.

    The eval harness puts HEARTH_EGRESS_LOG (and sibling scratch files) next to
    the per-case data dir inside one mkdtemp directory, so that directory is the
    lane's scratch root. A parent that is the home dir, ``/`` or the shared temp
    root itself never widens the scratch root.
    """
    import tempfile

    root = _resolve_expanded(data_dir, label="HEARTH_DATA_DIR")
    parent = root.parent
    if parent == root:
        return root
    shared = {_resolve_expanded(Path(tempfile.gettempdir()), label="temp dir")}
    for home in (Path.home(),):
        shared.add(_resolve_expanded(home, label="home"))
    if parent in shared or _hits_prod(root):
        return root
    if any(_within(parent, s) and parent != s for s in shared if s.name.lower() in {"t", "tmp", "temp"}):
        return parent
    # Non-temp scratch (e.g. a dedicated directory under the repo or home): allow
    # siblings only when the parent is not a shared location.
    if parent.name and not any(parent == s for s in shared):
        return parent
    return root


def _token_candidate_paths() -> list[tuple[str, Path]]:
    """Test-vault and token files the Telegram lane may read. Paths only; never reads content."""
    out: list[tuple[str, Path]] = []
    explicit = os.environ.get("HEARTH_NB_TOKEN_FILE", "").strip()
    if explicit:
        out.append(("HEARTH_NB_TOKEN_FILE", Path(explicit)))
    try:
        from hearth_nb.test_bot_token import test_bot_env_path, test_bot_vault_path

        out.append(("the test-bot vault", test_bot_vault_path()))
        out.append(("the test-bot env file", test_bot_env_path()))
    except Exception:
        home = Path.home()
        out.append(("the test-bot vault", home / ".hearth/nb-test/secrets/telegram-bot-token"))
        out.append(("the test-bot env file", home / ".hearth/test-bot.env"))
    return out


def _assert_token_paths_contained(scratch_root: Path) -> None:
    """Refuse token files that resolve into production or escape their own directory via symlink."""
    for label, path in _token_candidate_paths():
        expanded = Path(os.path.expanduser(str(path)))
        if not expanded.is_absolute():
            expanded = Path.cwd() / expanded
        resolved = _resolve_expanded(expanded, label=label)
        if _hits_prod(resolved):
            raise ValueError(
                f"{RESEARCH_FIXTURE_ENV} {label} resolves into production Application Support "
                "Hearth. Refusing to start."
            )
        lexical_parent = _resolve_expanded(expanded.parent, label=label)
        if resolved.parent != lexical_parent and not _within(resolved, scratch_root):
            raise ValueError(
                f"{RESEARCH_FIXTURE_ENV} {label} {expanded} is redirected by a symlink to "
                f"{resolved}. Refusing to start."
            )


def _pin_env_path(key: str, resolved: Path) -> None:
    os.environ[key] = str(resolved)


def contain_research_fixture_paths(data_dir: Path) -> Path:
    """Resolve and contain every runtime path of the fixture lane; return the resolved data dir.

    After this returns, HEARTH_DATA_DIR, HEARTH_HEARTH_DB and HEARTH_EGRESS_LOG
    hold only resolved paths, so later use matches what was validated.
    """
    scratch = _resolve_expanded(data_dir, label="HEARTH_DATA_DIR")
    if _hits_prod(scratch):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot use HEARTH_DATA_DIR in production "
            "Application Support Hearth."
        )
    root = _scratch_root(data_dir)
    note = "the scratch root"
    from hearth_nb.settings import get_settings
    from hearth_nb.store.db import resolve_hearth_db_path

    db_override = ""
    try:
        db_override = (get_settings().hearth_db or "").strip()
    except Exception:
        for key, value in os.environ.items():
            if key.upper() == "HEARTH_HEARTH_DB" and value.strip():
                db_override = value.strip()
                break
    if db_override:
        db = _assert_contained(Path(db_override), root, label="HEARTH_HEARTH_DB", roots_note=note)
        _pin_env_path("HEARTH_HEARTH_DB", db)
    # Without an override the default hearth.db is checked before the nb
    # workspace so an ``nb`` symlink keeps its HEA-320 "hearth.db" message.
    children = [("traces.db", "traces.db")]
    if not db_override:
        children.append(("hearth.db", "nb/hearth.db"))
    children += [("nb workspace", "nb"), ("nb/skills", "nb/skills")]
    for label, rel in children:
        _assert_contained(scratch / rel, scratch, label=label, roots_note="the scratch data dir")
    egress = os.environ.get("HEARTH_EGRESS_LOG", "").strip()
    if egress:
        log = _assert_contained(Path(egress), root, label="HEARTH_EGRESS_LOG", roots_note=note)
        _pin_env_path("HEARTH_EGRESS_LOG", log)
    _assert_token_paths_contained(root)
    if os.environ.get("HEARTH_DATA_DIR") is not None:
        _pin_env_path("HEARTH_DATA_DIR", scratch)
    return scratch


def resolve_research_fixture_settings(settings):
    """Validate explicit settings and return them with the resolved data dir (HEA-330)."""
    if not _configured_fixture():
        return settings
    import dataclasses

    validate_research_fixture_env(data_dir=settings.data_dir)
    if not research_fixture_active():
        return settings
    return dataclasses.replace(
        settings, data_dir=_resolve_expanded(settings.data_dir, label="settings data_dir")
    )


def check_research_fixture_before_token_lookup() -> None:
    """Run the containment check before any Telegram token source lookup (HEA-330)."""
    if not _configured_fixture():
        return
    validate_research_fixture_env(
        data_dir=Path(os.environ.get("HEARTH_DATA_DIR", "data"))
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

    if data_dir is None:
        env_dir = os.environ.get("HEARTH_DATA_DIR")
        data_dir = Path(env_dir) if env_dir else get_settings().data_dir
    contain_research_fixture_paths(Path(data_dir))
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
