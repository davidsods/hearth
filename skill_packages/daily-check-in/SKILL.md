# Daily check-in

A short morning routine: calendar glance, top reminders, and one focus item.

## Instructions

When the user asks for a daily check-in (or invokes this skill):

1. Greet them briefly using their preferred name if known.
2. Use `list_calendar_events` for today (stub OK if empty) and summarize anything in the next few hours.
3. Use `list_reminders` and mention up to three open items.
4. Ask what one focus item they want to accomplish today.
5. Keep the whole reply under eight sentences unless they ask for more detail.

Do not send email or create calendar events unless the user explicitly requests it.