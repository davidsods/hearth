"""Register hearth-nb custom pydantic-evals types for root dataset schema loads."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic_evals.evaluators import Evaluator

# Same registry path as injection-suite evaluators in ``hearth_nb.eval.__main__``;
# only types referenced from shared ``evals/*.yaml`` belong here.
_NB_SCHEMA_EVALUATOR_CLASSES: tuple[type[Evaluator], ...] = ()


def _schema_evaluator_classes() -> tuple[type[Evaluator], ...]:
    global _NB_SCHEMA_EVALUATOR_CLASSES
    if not _NB_SCHEMA_EVALUATOR_CLASSES:
        from hearth_nb.eval.send_evaluators import Hea53SendCheck

        _NB_SCHEMA_EVALUATOR_CLASSES = (Hea53SendCheck,)
    return _NB_SCHEMA_EVALUATOR_CLASSES


def register_hearth_nb_schema_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod

    for cls in _schema_evaluator_classes():
        if cls not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(cls)