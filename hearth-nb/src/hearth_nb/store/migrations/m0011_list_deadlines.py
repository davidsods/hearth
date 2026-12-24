"""Keep list completion and deadlines, and link reminders to their items."""

import sqlite3

def upgrade(conn: sqlite3.Connection) -> None:
    for table, definition in (
        ("list_items", "due_at TEXT"), ("list_items", "due_date TEXT"), ("list_items", "checked_at TEXT"),
        ("reminders", "list_item_id INTEGER REFERENCES list_items(id) ON DELETE CASCADE"),
    ):
        if not conn.execute("SELECT 1 FROM pragma_table_info(?) WHERE name=?", (table, definition.split()[0])).fetchone():
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders_list_item ON reminders (list_item_id)")
