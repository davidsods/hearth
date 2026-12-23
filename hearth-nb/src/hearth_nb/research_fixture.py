"""Local search and page fixtures for research test lanes (HEA-320)."""

from __future__ import annotations

import errno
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


def _case_insensitive_dir(path: Path) -> bool:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    name = probe.name
    if not name or name.swapcase() == name:
        return False
    try:
        return os.path.samefile(probe, probe.with_name(name.swapcase()))
    except OSError:
        return False


def sys_platform_darwin() -> bool:
    import sys

    return sys.platform == "darwin"


def _assert_outside_production(path: Path, *, label: str) -> None:
    if _hits_prod(_resolve_expanded(path, label=label)):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot use {label} in production "
            "Application Support Hearth."
        )


def _pin_env_path(key: str, resolved: Path) -> None:
    os.environ[key] = str(resolved)


def _within(resolved: Path, root: Path) -> bool:
    child = str(resolved).rstrip("/")
    base = str(root).rstrip("/")
    if _case_insensitive_dir(root):
        child, base = child.lower(), base.lower()
    return child == base or child.startswith(base + "/")


def _lexical(path: Path | str, *, label: str) -> Path:
    """Expand ``~`` and make absolute without following symlinks.

    ``..`` is refused: abspath() collapses it lexically before symlinks are
    followed, so ``link/..`` could validate as one directory while runtime
    resolution (which follows ``link`` first) reaches another (HEA-330).
    """
    if ".." in Path(os.path.expanduser(str(path))).parts:
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} {label} {path} contains a '..' segment. Refusing to start."
        )
    try:
        return Path(os.path.abspath(os.path.expanduser(str(path))))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"cannot resolve {label} for {RESEARCH_FIXTURE_ENV}") from exc


def _temp_root() -> Path:
    import tempfile

    return _resolve_expanded(Path(tempfile.gettempdir()), label="temp dir")


def _refuse(label: str, detail: str) -> None:
    raise ValueError(f"{RESEARCH_FIXTURE_ENV} {label} {detail}. Refusing to start.")


def _check_child(path: Path, scratch: Path, *, label: str) -> Path:
    """A path that belongs inside the scratch data dir."""
    resolved = _resolve_expanded(path, label=label)
    if _hits_prod(resolved):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot use {label} in production "
            "Application Support Hearth."
        )
    if not _within(resolved, scratch):
        _refuse(label, f"resolves to {resolved}, outside the scratch data dir {scratch}")
    return resolved


def _redirected(lexical: Path, resolved: Path) -> bool:
    """True when the final component or a parent below the system temp/home links differs.

    System links such as macOS ``/tmp`` -> ``/private/tmp`` are not redirects:
    compare against the realpath of the parent plus the final name.
    """
    if lexical.is_symlink():
        return True
    system_links = {Path("/tmp"), Path("/var"), Path("/etc")}
    current = lexical.parent
    while True:
        if current.is_symlink() and current not in system_links:
            return True
        if current == current.parent:
            return False
        current = current.parent


def _check_side_file(path: Path, scratch: Path, *, label: str) -> Path:
    """A configured file (DB override, egress log, explicit token file).

    Allowed inside the scratch data dir, or elsewhere only when neither the path
    nor any parent is a symlink (so the configured location is the used one)
    and it does not resolve into production.
    """
    lexical = _lexical(path, label=label)
    resolved = _resolve_expanded(lexical, label=label)
    if _hits_prod(resolved):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot use {label} in production "
            "Application Support Hearth."
        )
    if _within(resolved, scratch):
        return resolved
    if _redirected(lexical, resolved):
        _refuse(label, f"{lexical} is redirected by a symlink to {resolved}, outside the scratch data dir {scratch}")
    if not _within(resolved, _temp_root()):
        _refuse(label, f"resolves to {resolved}, outside the scratch data dir {scratch} and the temp dir")
    return resolved


def _token_paths_to_check() -> list[tuple[str, Path, bool]]:
    """(label, path, standard_location). Paths only; never reads content."""
    out: list[tuple[str, Path, bool]] = []
    explicit = os.environ.get("HEARTH_NB_TOKEN_FILE", "").strip()
    if explicit:
        out.append(("HEARTH_NB_TOKEN_FILE", Path(explicit), False))
    from hearth_nb.test_bot_token import test_bot_env_path, test_bot_vault_path

    out.append(("the test-bot vault", test_bot_vault_path(), True))
    out.append(("the test-bot env file", test_bot_env_path(), True))
    return out


def _check_token_paths(scratch: Path, pinned: dict[str, str]) -> None:
    for label, path, standard in _token_paths_to_check():
        lexical = _lexical(path, label=label)
        resolved = _resolve_expanded(lexical, label=label)
        if _hits_prod(resolved):
            _refuse(label, f"resolves into production Application Support Hearth ({resolved})")
        if standard:
            # The standard test-bot locations live in the user's home by design.
            # Accept them only when no component below the home dir is a symlink.
            home = _lexical(Path.home(), label="home")
            real_home = _resolve_expanded(home, label="home")
            try:
                expected = real_home / lexical.relative_to(home)
            except ValueError:
                expected = lexical
            if resolved != expected:
                _refuse(label, f"{lexical} is redirected by a symlink to {resolved}")
        elif not _within(resolved, scratch):
            if _redirected(lexical, resolved):
                _refuse(label, f"{lexical} is redirected by a symlink to {resolved}")
            if not _within(resolved, _temp_root()):
                _refuse(label, f"resolves to {resolved}, outside the scratch data dir {scratch}")
        pinned[str(lexical)] = str(resolved)


_PINNED: dict[str, str] = {}


def pinned_research_fixture_paths() -> dict[str, str]:
    return dict(_PINNED)


def recheck_research_fixture_path(path: Path, *, label: str) -> None:
    """Re-resolve a runtime path on use; refuse if it moved since startup (HEA-330)."""
    if not _configured_fixture() or not _PINNED:
        return
    key = str(_lexical(path, label=label))
    expected = _PINNED.get(key)
    if expected is None:
        return
    now = str(_resolve_expanded(path, label=label))
    if now != expected:
        _refuse(label, f"{path} now resolves to {now}, not the validated {expected}")


def _fd_real_path(fd: int) -> str | None:
    """Where the kernel says an open descriptor really lives (darwin F_GETPATH, linux /proc)."""
    import sys

    try:
        if sys.platform == "darwin":
            import fcntl

            return fcntl.fcntl(fd, 50, b"\0" * 1024).split(b"\0", 1)[0].decode()
        return os.readlink(f"/proc/self/fd/{fd}")
    except (OSError, ImportError, ValueError):
        return None


def _is_pinned_location(real: str) -> bool:
    return any(_within(Path(real), Path(root)) for root in _PINNED.values())


def open_fixture_guarded(path: Path, flags: int, mode: int = 0o600, *, label: str) -> int:
    """Open ``path`` for a fixture lane without following a swapped-in symlink (HEA-417).

    The leaf is opened with O_NOFOLLOW, then the descriptor's real location is checked
    against the paths validated at startup, so a swap of the leaf or of a parent
    directory after ``recheck_research_fixture_path`` is refused at the open itself.
    """
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), mode)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            _refuse(label, f"{path} was replaced by a symlink")
        raise
    if _PINNED:
        real = _fd_real_path(fd)
        if real is None or not _is_pinned_location(real):
            os.close(fd)
            _refuse(label, f"{path} opened outside the validated location ({real})")
    return fd


def fixture_read_bytes(path: Path, *, label: str) -> bytes:
    if not _configured_fixture():
        return path.read_bytes()
    with os.fdopen(open_fixture_guarded(path, os.O_RDONLY, label=label), "rb") as handle:
        return handle.read()


def fixture_read_text(path: Path, *, label: str) -> str:
    return fixture_read_bytes(path, label=label).decode("utf-8")


def fixture_write_text(path: Path, text: str, *, label: str) -> None:
    if not _configured_fixture():
        path.write_text(text, encoding="utf-8")
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    with os.fdopen(open_fixture_guarded(path, flags, label=label), "w", encoding="utf-8") as handle:
        handle.write(text)


def fixture_open_append(path: Path, *, label: str):
    """Text-mode append handle (a context manager) for log files."""
    if not _configured_fixture():
        return path.open("a", encoding="utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    return os.fdopen(open_fixture_guarded(path, flags, label=label), "a", encoding="utf-8")


def contain_research_fixture_paths(data_dir: Path) -> Path:
    """Resolve and contain every runtime path of the fixture lane; return the resolved data dir.

    The scratch root is the data dir as configured (``~`` expanded, symlinks not
    followed): if the data dir itself is a symlink, its target must stay inside
    that configured location. After this returns, HEARTH_DATA_DIR,
    HEARTH_HEARTH_DB and HEARTH_EGRESS_LOG hold only resolved paths.
    """
    lexical = _lexical(data_dir, label="HEARTH_DATA_DIR")
    scratch = _resolve_expanded(lexical, label="HEARTH_DATA_DIR")
    if _hits_prod(scratch) or _hits_prod(lexical):
        raise ValueError(
            f"{RESEARCH_FIXTURE_ENV} cannot use HEARTH_DATA_DIR in production "
            "Application Support Hearth."
        )
    if lexical.is_symlink() or _redirected(lexical, scratch):
        _refuse("HEARTH_DATA_DIR", f"{lexical} is reached through a symlink to {scratch}; configure the real scratch directory")
    from hearth_nb.settings import get_settings

    db_override = ""
    try:
        db_override = (get_settings().hearth_db or "").strip()
    except Exception:
        for key, value in os.environ.items():
            if key.upper() == "HEARTH_HEARTH_DB" and value.strip():
                db_override = value.strip()
                break
    pinned: dict[str, str] = {str(lexical): str(scratch)}
    # Without an override the default hearth.db is checked before the nb
    # workspace so an ``nb`` symlink keeps its HEA-320 "hearth.db" message.
    children = [("traces.db", "traces.db")]
    if not db_override:
        children.append(("hearth.db", "nb/hearth.db"))
    children += [("nb workspace", "nb"), ("nb/skills", "nb/skills")]
    for label, rel in children:
        pinned[str(scratch / rel)] = str(_check_child(scratch / rel, scratch, label=label))
        pinned[str(lexical / rel)] = pinned[str(scratch / rel)]
    if db_override:
        db = _check_side_file(Path(db_override), scratch, label="HEARTH_HEARTH_DB")
        pinned[str(_lexical(db_override, label="HEARTH_HEARTH_DB"))] = str(db)
        _pin_env_path("HEARTH_HEARTH_DB", db)
    egress = os.environ.get("HEARTH_EGRESS_LOG", "").strip()
    if egress:
        log = _check_side_file(Path(egress), scratch, label="HEARTH_EGRESS_LOG")
        pinned[str(_lexical(egress, label="HEARTH_EGRESS_LOG"))] = str(log)
        _pin_env_path("HEARTH_EGRESS_LOG", log)
        logger_mod = __import__("sys").modules.get("hearth_nb.egress_logger")
        if logger_mod is not None and getattr(logger_mod, "_log_path", None) is not None:
            logger_mod._log_path = log
    _check_token_paths(scratch, pinned)
    if os.environ.get("HEARTH_DATA_DIR") is not None:
        _pin_env_path("HEARTH_DATA_DIR", scratch)
    _PINNED.clear()
    _PINNED.update(pinned)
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
