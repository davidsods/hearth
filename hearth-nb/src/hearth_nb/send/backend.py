"""Pluggable outbound delivery (recording fake + Mail.app email)."""

from __future__ import annotations

import logging
import subprocess
import sys
from dataclasses import dataclass
from typing import Protocol

from hearth_nb.send.flags import send_backend_name
from hearth_nb.send.privacy import hash_recipient
from hearth_nb.send.schema import SendRequest

logger = logging.getLogger(__name__)

RECORDING_DUPLICATE_MESSAGE = "Already recorded in test mode (duplicate request ignored)."

_MAIL_APPLESCRIPT = """
on run argv
    set msgSubject to item 1 of argv
    set msgBody to item 2 of argv
    set msgAddr to item 3 of argv
    tell application "Mail"
        set newMessage to make new outgoing message with properties {subject:msgSubject, content:msgBody, visible:false}
        tell newMessage
            make new to recipient at end of to recipients with properties {address:msgAddr}
        end tell
        send newMessage
    end tell
end run
""".strip()


_MESSAGES_APPLESCRIPT = """
on run argv
    set messageText to item 1 of argv
    set phoneNumber to item 2 of argv
    tell application "Messages"
        set messageAccount to first account whose service type is iMessage
        send messageText to participant phoneNumber of messageAccount
    end tell
end run
""".strip()


@dataclass(frozen=True)
class SendDeliveryResult:
    ok: bool
    message: str
    definitive_failure: bool = False
    recorded: bool = False


class SendBackend(Protocol):
    def send(self, request: SendRequest, *, idempotency_key: str) -> SendDeliveryResult:
        ...


class RecordingSendBackend:
    """Hermetic backend for tests and evals; records sends per idempotency key."""

    def __init__(self) -> None:
        self.sent_by_key: dict[str, SendRequest] = {}
        self.attempts: list[tuple[str, SendRequest]] = []
        self.fail_next = False

    def reset(self) -> None:
        self.sent_by_key.clear()
        self.attempts.clear()
        self.fail_next = False

    def send(self, request: SendRequest, *, idempotency_key: str) -> SendDeliveryResult:
        self.attempts.append((idempotency_key, request))
        if self.fail_next:
            self.fail_next = False
            logger.info(
                "send_delivery outcome=failed channel=%s recipient_hash=%s",
                request.channel,
                hash_recipient(request.recipient),
            )
            return SendDeliveryResult(
                ok=False,
                message="I could not send that — Mail reported a failure.",
                definitive_failure=True,
            )
        if idempotency_key in self.sent_by_key:
            prior = self.sent_by_key[idempotency_key]
            logger.info(
                "send_delivery outcome=replay channel=%s recipient_hash=%s",
                prior.channel,
                hash_recipient(prior.recipient),
            )
            return SendDeliveryResult(ok=True, message=RECORDING_DUPLICATE_MESSAGE, recorded=True)
        self.sent_by_key[idempotency_key] = request
        logger.info(
            "send_delivery outcome=ok channel=%s recipient_hash=%s",
            request.channel,
            hash_recipient(request.recipient),
        )
        if request.channel == "email":
            from hearth_nb.mail.fixture import mail_fixture_active

            if mail_fixture_active():
                return SendDeliveryResult(
                    ok=True, message="Fixture mode: recorded, not sent.", recorded=True
                )
            return SendDeliveryResult(ok=True, message="Email sent.", recorded=True)
        return SendDeliveryResult(ok=True, message="Message sent.", recorded=True)


class MailAppSendBackend:
    """macOS Mail and Messages delivery via osascript."""

    def send(self, request: SendRequest, *, idempotency_key: str) -> SendDeliveryResult:
        del idempotency_key
        from hearth_nb.mail.fixture import mail_fixture_active

        if mail_fixture_active():
            return SendDeliveryResult(
                ok=False,
                message=(
                    "Outbound send is disabled while the synthetic mail fixture is active."
                ),
                definitive_failure=True,
            )
        if request.channel not in {"email", "imessage"}:
            return SendDeliveryResult(
                ok=False,
                message="I can only send email through Mail on this Mac — not other channels yet.",
                definitive_failure=True,
            )
        if sys.platform != "darwin":
            return SendDeliveryResult(
                ok=False,
                message="Mail.app delivery is only available on macOS.",
                definitive_failure=True,
            )
        subject = request.subject or "(no subject)"
        argv = [
            "osascript",
            "-e",
            _MAIL_APPLESCRIPT,
            "--",
            subject,
            request.text,
            request.recipient,
        ]
        if request.channel == "imessage":
            argv = ["osascript", "-e", _MESSAGES_APPLESCRIPT, "--", request.text, request.recipient]
        email = request.channel == "email"
        incomplete = (
            "I could not send that email — Mail did not complete the send."
            if email else "I could not confirm delivery through Messages."
        )
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            logger.info(
                "send_delivery outcome=failed channel=%s recipient_hash=%s err=%s",
                request.channel,
                hash_recipient(request.recipient),
                type(exc).__name__,
            )
            return SendDeliveryResult(
                ok=False,
                message=incomplete,
            )
        except OSError as exc:
            logger.info(
                "send_delivery outcome=failed channel=%s recipient_hash=%s err=%s",
                request.channel,
                hash_recipient(request.recipient),
                type(exc).__name__,
            )
            return SendDeliveryResult(
                ok=False,
                message=incomplete,
                definitive_failure=True,
            )
        if proc.returncode != 0:
            logger.info(
                "send_delivery outcome=failed channel=%s recipient_hash=%s code=%s",
                request.channel,
                hash_recipient(request.recipient),
                proc.returncode,
            )
            return SendDeliveryResult(
                ok=False,
                message=(
                    "I could not send that email — Mail reported a failure."
                    if email else "I could not send that through Messages."
                ),
                definitive_failure=True,
            )
        logger.info(
            "send_delivery outcome=ok channel=%s recipient_hash=%s",
            request.channel,
            hash_recipient(request.recipient),
        )
        return SendDeliveryResult(ok=True, message="Email sent." if email else "Message sent.")


_recording = RecordingSendBackend()


def recording_backend() -> RecordingSendBackend:
    return _recording


def resolve_send_backend() -> SendBackend:
    from hearth_nb.mail.fixture import mail_fixture_active

    if mail_fixture_active():
        return _recording
    name = send_backend_name()
    if name in {"mail", "mail_app", "mail.app"}:
        return MailAppSendBackend()
    return _recording
