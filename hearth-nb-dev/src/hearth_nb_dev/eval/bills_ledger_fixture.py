"""Keep a synthetic list of bills through chat on a fixed day, then check what is stored (HEA-542)."""

import os
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch


@contextmanager
def use_bills_ledger_eval_fixture(metadata):
    script = metadata.get("bills_ledger")
    if not script:
        yield None
        return

    from hearth_nb import bills_ledger
    from hearth_nb.app import chat
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, and ``stored``: name to [amount, status] once the turn is over."""
        with patch.dict(os.environ, {"HEARTH_NB_REMINDERS_ENABLED": "1"}), patch.object(bills_ledger, "_today", lambda: date.fromisoformat(script["today"])):
            ledger = bills_ledger.Ledger(settings.data_dir, chat_id)
            for bill in ledger.all():  # repeats share one data folder
                ledger.delete(bill)
            stored = {}
            for turn in script["turns"]:
                pending = gate.get_pending(chat_id)
                reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert all(phrase in reply for phrase in turn["reply"]), reply
                assert not any(phrase in reply for phrase in turn.get("not", [])), reply
                stored = turn.get("stored", stored)  # nothing may change without the turn saying so
                assert {bill.name: [str(bill.amount), bill.status] for bill in ledger.all()} == stored, turn["say"]
                if (now := gate.get_pending(chat_id)) and now != pending:
                    mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
            if gate.get_pending(chat_id):
                await chat("no", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    yield replay
