"""Register hearth-nb custom pydantic-evals types for root dataset schema loads."""

from __future__ import annotations


def register_hearth_nb_schema_evaluators() -> None:
    from hearth_nb.eval.send_evaluators import register_send_evaluators

    register_send_evaluators()