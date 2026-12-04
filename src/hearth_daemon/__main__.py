"""CLI entry for the Hearth daemon."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

from hearth_daemon import PRODUCT_NAME, __version__
from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.channels.hub import build_channel_hub
from hearth_daemon.config import MissingConfigError, Settings
from hearth_daemon.crash_reporting import (
    install_asyncio_exception_handler,
    install_unhandled_exception_hook,
    record_error,
)
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.memory import MemoryStore
from hearth_daemon.ollama_client import OllamaUnavailableError, check_ollama
from hearth_daemon.ollama_runtime import preload_ollama_model
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> None:
    """Load config, verify Ollama, then run enabled messaging channel adapters."""
    raise SystemExit(_run(argv))


def _run(argv: list[str] | None = None) -> int:
    """Return a process exit code (used by tests and `python -m`)."""
    from hearth_daemon.doctor import run_doctor
    from hearth_daemon.status_cli import run_status

    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help", "help"):
        print(
            "usage: hearth-daemon [--doctor] [--version]\n"
            "       hearth-daemon traces [--last N] [--id TRACE_ID] [--json]\n"
            "       hearth-daemon diagnostics [--out DIR] [--traces N]\n"
            "       hearth eval capture TRACE_ID [--yes] [--redact]\n"
            "       python -m hearth_daemon [--doctor] [--version]"
        )
        return 0
    if args and args[0] in ("--doctor", "doctor"):
        return run_doctor(Settings())
    if args and args[0] in ("--traces", "traces"):
        from hearth_daemon.traces_cli import run_traces

        return run_traces(args[1:])
    if args and args[0] in ("--diagnostics", "diagnostics"):
        from hearth_daemon.diagnostics import run_diagnostics

        return run_diagnostics(args[1:])
    if args and args[0] in ("--status", "status"):
        return run_status(Settings())
    if args and args[0] in ("--preflight", "preflight"):
        from hearth_daemon.mac_preflight import run_preflight_cli

        return run_preflight_cli(args[1:])
    if args and args[0] == "eval":
        if len(args) >= 2 and args[1] == "capture":
            from hearth_daemon.eval.capture import run_capture

            return run_capture(args[2:])
        from hearth_daemon.eval.__main__ import main as eval_main

        eval_main(args[1:])
        return 0
    if args and args[0] in ("--version", "-V", "version"):
        print(__version__)
        return 0

    settings: Settings | None = None
    settings = Settings()
    configure_logging(settings.log_level)
    logger.info(
        "Ollama configured: model=%s num_ctx=%d",
        settings.ollama_model,
        settings.ollama_num_ctx,
    )
    from hearth_daemon.startup_guard import maybe_backoff_on_startup

    maybe_backoff_on_startup(settings.data_dir)
    install_unhandled_exception_hook(
        settings.data_dir,
        enabled=settings.crash_reporting_enabled,
        max_files=settings.crash_reporting_max_files,
    )
    logger.info("Starting %s daemon v%s", PRODUCT_NAME, __version__)

    if (
        settings.channel_telegram_enabled
        and not settings.telegram_allowed_chat_ids
        and not settings.telegram_allow_unrestricted
    ):
        logger.warning(
            "Telegram allowlist is empty and HEARTH_TELEGRAM_ALLOW_UNRESTRICTED is false — "
            "all Telegram chats will be denied. Set HEARTH_TELEGRAM_ALLOWED_CHAT_IDS or, for local "
            "dogfooding only, HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true."
        )

    try:
        asyncio.run(_async_main(settings))
    except KeyboardInterrupt:
        logger.info("%s daemon interrupted; shutting down.", PRODUCT_NAME)
        return 0
    except MissingConfigError as exc:
        logger.error("%s", exc)
        if settings is not None:
            from hearth_daemon.runtime_status import write_failure_status

            write_failure_status(settings.data_dir, str(exc))
        return 1
    except OllamaUnavailableError as exc:
        logger.error("%s", exc)
        if settings is not None:
            from hearth_daemon.runtime_status import write_failure_status

            write_failure_status(settings.data_dir, str(exc))
        return 1
    except Exception as exc:
        if settings is not None:
            from hearth_daemon.runtime_status import write_failure_status

            write_failure_status(settings.data_dir, str(exc))
            record_error(
                settings.data_dir,
                exc,
                enabled=settings.crash_reporting_enabled,
                max_files=settings.crash_reporting_max_files,
                origin="daemon.main",
            )
        logger.exception("%s daemon crashed", PRODUCT_NAME)
        return 1
    return 0


async def _async_main(settings: Settings) -> None:
    install_asyncio_exception_handler(
        settings.data_dir,
        enabled=settings.crash_reporting_enabled,
        max_files=settings.crash_reporting_max_files,
    )
    await check_ollama(settings)

    preload = await preload_ollama_model(settings)
    if settings.ollama_preload_on_startup and not preload.ok:
        logger.warning("%s", preload.detail)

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
        settings=settings,
    )
    hub = build_channel_hub(settings, conversation)

    stop_event = asyncio.Event()

    def _request_stop(*_: object) -> None:
        logger.info("Shutdown signal received.")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            signal.signal(sig, lambda *_a: _request_stop())

    logger.info(
        "%s is online on channels=%s (model=%s).",
        PRODUCT_NAME,
        ", ".join(hub.adapter_names),
        settings.ollama_model,
    )

    from hearth_daemon.runtime_status import write_working_heartbeat

    async def _heartbeat_loop() -> None:
        while not stop_event.is_set():
            write_working_heartbeat(settings.data_dir)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=30.0)
            except TimeoutError:
                continue

    heartbeat_task = asyncio.create_task(_heartbeat_loop())
    heartbeat_extra: dict[str, object] | None = None
    if settings.ollama_preload_on_startup:
        heartbeat_extra = {
            "model_preload_ok": preload.ok,
            "model_preload_detail": preload.detail,
            "ollama_keep_alive": settings.ollama_keep_alive,
        }
    write_working_heartbeat(settings.data_dir, extra=heartbeat_extra)

    try:
        await hub.run_until_stopped(stop_event)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
    memory.close()
    logger.info("%s stopped.", PRODUCT_NAME)


if __name__ == "__main__":
    sys.exit(main())