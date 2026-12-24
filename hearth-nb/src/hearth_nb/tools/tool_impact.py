"""Tool → approval impact labels (no nanobot imports).

Shared by :mod:`hearth_nb.approvals` (bound approval ids) and
:mod:`hearth_nb.tools.registry` without pulling the tool registry stack.
"""

from __future__ import annotations

TOOL_IMPACT_BY_NAME: dict[str, str] = {
    "send_outbound_message": "outbound",
    "send_email": "outbound",
    "create_event": "outbound",
    "update_event": "outbound",
    "run_shortcut": "outbound",
    "apple_reminders_add": "outbound",
    "schedule_task": "outbound",
    "schedule_page_watch": "outbound",
    "unschedule_task": "destructive",
    "propose_skill": "behavior",
    "cancel_reminder": "destructive",
    "update_reminder": "destructive",
    "complete_reminder": "destructive",
    # search_web / research_web_page are not OUTBOUND-gated (HEA-201).
    "delete_note": "destructive",
    "forget_person": "destructive",
    "forget_memory": "destructive",
    "correct_memory": "destructive",
    "clear_list": "destructive",
    "apply_file_organize_plan": "destructive",
}
