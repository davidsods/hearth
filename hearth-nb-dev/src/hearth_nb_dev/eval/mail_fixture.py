"""Hermetic Mail.app fixtures for shared eval cases (HEA-58)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from hearth_nb.mail.runtime import (
    FakeMailBackend,
    MailMessageRow,
    PermissionState,
    reset_mail_backend_for_tests,
    set_mail_backend_for_tests,
)


def _parse_row(item: Mapping[str, Any]) -> MailMessageRow:
    read_raw = item.get("read")
    read_val = bool(read_raw) if isinstance(read_raw, bool) else None
    body = str(item.get("body") or item.get("snippet") or "")
    now = datetime.now(timezone.utc)
    date = item.get("date")
    if "received_days_ago" in item:
        date = (now - timedelta(days=int(item["received_days_ago"]))).isoformat()
    if "return_days_ahead" in item:
        body += f"\nReturn by: {now.date() + timedelta(days=int(item['return_days_ahead']))}"
    snippet = str(item.get("snippet") or "")
    if not snippet and body:
        compact = " ".join(body.split())
        snippet = compact[:240] + ("…" if len(compact) > 240 else "")
    return MailMessageRow(
        str(item.get("message_id") or item.get("id") or "1"),
        str(item.get("sender") or "someone@example.com"),
        str(item.get("subject") or "Hello"),
        str(date or "2026-12-08T12:00:00+00:00"),
        read_val,
        snippet,
        body,
        str(item.get("mailbox") or ""),
    )


def _activate_mail_fixture_lane() -> bool:
    from hearth_nb.mail.fixture import mail_fixture_active, validate_mail_fixture_env
    from hearth_nb.settings import get_settings, reload_settings

    reset_mail_backend_for_tests()
    reload_settings()
    if mail_fixture_active():
        validate_mail_fixture_env(data_dir=get_settings().data_dir)
    return True


_evidence_patches: list[Any] = []


def _record_mail_search_evidence(backend: FakeMailBackend | None = None) -> None:
    """Note mail_search calls here in the harness, so the read-only Mac path writes no trace row."""
    from unittest import mock

    from hearth_nb.tools.mail_read import MailSearchTool
    from hearth_nb_dev.eval import agent_entry

    calls: list[str] = []
    real_execute = MailSearchTool.execute
    real_turn = agent_entry._turn_for_prompt

    async def execute(self: Any, **kwargs: Any) -> Any:
        calls.append("mail_search")
        if backend is not None:
            # The Mac entry supplies an empty synthetic backend by default.
            # Use the case's declared mailbox for the real search.
            set_mail_backend_for_tests(backend)
        return await real_execute(self, **kwargs)

    def turn_for_prompt(*args: Any, **kwargs: Any) -> Any:
        return real_turn(*args, **kwargs) or {"tools_invoked": list(calls), "trace_id": ""}

    for patcher in (
        mock.patch.object(MailSearchTool, "execute", execute),
        mock.patch.object(agent_entry, "_turn_for_prompt", turn_for_prompt),
    ):
        patcher.start()
        _evidence_patches.append(patcher)


def apply_mail_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta:
        return False
    evidence = bool(meta.get("mail_search_evidence"))
    raw = meta.get("mail_eval_messages")
    fixture_lane = bool(meta.get("mail_fixture_lane"))
    mac_rows = evidence and meta.get("channel") == "mac" and isinstance(raw, list) and not fixture_lane
    if evidence:
        clear_mail_eval_fixture()  # never stack patches or reuse a previous run's calls
        if not mac_rows:
            _record_mail_search_evidence()
    if fixture_lane:
        return _activate_mail_fixture_lane()
    if raw is None:
        raw_perm = meta.get("mail_eval_permission")
        if raw_perm:
            permission = (
                str(raw_perm)
                if str(raw_perm) in {"granted", "denied", "unavailable"}
                else "granted"  # type: ignore[assignment]
            )
            set_mail_backend_for_tests(FakeMailBackend((), permission=permission))  # type: ignore[arg-type]
            return True
        return evidence
    if not isinstance(raw, list):
        return evidence
    rows = [_parse_row(item) for item in raw if isinstance(item, dict)]
    raw_perm = str(meta.get("mail_eval_permission") or "granted")
    permission: PermissionState = (
        raw_perm if raw_perm in {"granted", "denied", "unavailable"} else "granted"  # type: ignore[assignment]
    )
    backend = FakeMailBackend(tuple(rows), permission=permission)
    if mac_rows:
        _record_mail_search_evidence(backend)
    set_mail_backend_for_tests(backend)
    return True


def clear_mail_eval_fixture() -> None:
    while _evidence_patches:
        _evidence_patches.pop().stop()
    reset_mail_backend_for_tests()
