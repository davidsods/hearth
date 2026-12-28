"""Read-only macOS Mail.app bridge for hearth-nb (HEA-58)."""

MAIL_READ_TOOL_NAMES = frozenset({"mail_list_recent", "mail_read", "mail_search"})
# Turns that used one of these may quote mail in the reply, so local traces don't keep it.
MAIL_REPLY_TOOL_NAMES = MAIL_READ_TOOL_NAMES | {"mail_questions", "newsletter_digest", "relationship_context"}
