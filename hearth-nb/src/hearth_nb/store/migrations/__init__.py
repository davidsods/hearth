from hearth_nb.store.migrations.m0001_core_tables import upgrade as upgrade_0001_core_tables
from hearth_nb.store.migrations.m0002_notebook import upgrade as upgrade_0002_notebook
from hearth_nb.store.migrations.m0003_persisted_approvals import (
    upgrade as upgrade_0003_persisted_approvals,
)
from hearth_nb.store.migrations.m0004_chat_history import upgrade as upgrade_0004_chat_history
from hearth_nb.store.migrations.m0005_thread_photos import upgrade as upgrade_0005_thread_photos

__all__ = [
    "upgrade_0001_core_tables",
    "upgrade_0002_notebook",
    "upgrade_0003_persisted_approvals",
    "upgrade_0004_chat_history",
    "upgrade_0005_thread_photos",
]