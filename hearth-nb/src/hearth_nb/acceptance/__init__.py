"""Use-case acceptance suite for hearth-nb (HEA-182).

HEA-187: :mod:`hearth_nb.acceptance.claim_vs_state` snapshots ``hearth.db`` /
``reminders.db`` (and send tool spans) after each :meth:`AcceptanceSession.say`
turn, including ``python -m hearth_nb.acceptance --real-model`` Mac runs.
"""
