"""CLI entry for the Hearth daemon."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from hearth_daemon import PRODUCT_NAME, __version__
from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import MissingConfigError, Settings
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.ollama_client import OllamaUnavailableError, check_ollama
from hearth_daemon.session import ConversationService
from hearth_daemon.telegram_bot import build_telegram_app
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> None:
    """Load config, verify Ollama, then run the Telegram long-poll loop."""
    raise SystemExit(_run(argv))


def _run(argv: list[str] | None = None) -> int:
    """Return a process exit code (used by tests and `python -m`)."""
    from hearth_daemon import __version__
    from hearth_daemon.doctor import run_doctor

    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--doctor", "doctor"):
        return run_doctor(Settings())
    if args and args[0] in ("--version", "-V", "version"):
        print(__version__)
        return 0

    settings = Settings()
    configure_logging(settings.log_level)
    logger.info("Starting %s daemon v%s", PRODUCT_NAME, __version__)

    try:
        settings.require_telegram_token()
    except MissingConfigError as exc:
        logger.error("%s", exc)
        return 1

    if not settings.telegram_allowed_chat_ids and not settings.telegram_allow_unrestricted:
        logger.warning(
            "Telegram allowlist is empty and HEARTH_TELEGRAM_ALLOW_UNRESTRICTED is false — "
            "all chats will be denied. Set HEARTH_TELEGRAM_ALLOWED_CHAT_IDS or, for local "
            "dogfooding only, HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true."
        )

    try:
        asyncio.run(_async_main(settings))
    except KeyboardInterrupt:
        logger.info("%s daemon interrupted; shutting down.", PRODUCT_NAME)
        return 0
    except MissingConfigError as exc:
        logger.error("%s", exc)
        return 1
    except OllamaUnavailableError as exc:
        logger.error("%s", exc)
        return 1
    except Exception:
        logger.exception("%s daemon crashed", PRODUCT_NAME)
        return 1
    return 0


async def _async_main(settings: Settings) -> None:
    await check_ollama(settings)

    db_path = settings.sqlite_path()
    memory = MemoryStore(db_path)
    logger.info("SQLite memory at %s", db_path)

    skills = SkillRegistry(memory, settings.skills_dir())
    logger.info("Skills directory at %s", settings.skills_dir())

    approvals = ApprovalGate(memory)
    register_default_executors(approvals, skill_registry=skills)

    agent = build_agent(settings)
    conversation = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
    )
    application = build_telegram_app(settings, conversation)

    stop_event = asyncio.Event()

    def _request_stop(*_: object) -> None:
        logger.info("Shutdown signal received.")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            # Windows / restricted environments
            signal.signal(sig, lambda *_a: _request_stop())

    await application.initialize()
    await application.start()
    assert application.updater is not None
    await application.updater.start_polling(drop_pending_updates=True)
    logger.info(
        "%s is online on Telegram (model=%s). Send a message to your bot. "
        "No inbound ports are opened by the daemon (long-poll only).",
        PRODUCT_NAME,
        settings.ollama_model,
    )

    try:
        await stop_event.wait()
    finally:
        logger.info("Stopping %s…", PRODUCT_NAME)
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        memory.close()
        logger.info("%s stopped.", PRODUCT_NAME)


if __name__ == "__main__":
    sys.exit(main())
