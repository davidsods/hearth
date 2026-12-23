"""Build and render bound organize plans (HEA-91 slice B)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from hearth_nb.file_organize_display import quote_path_literal
from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_journal import bound_plan_hash
from hearth_nb.file_organize_paths import (
    PinnedRoots,
    assert_destination_available,
    close_pinned_roots,
    default_organize_root_paths,
    pin_organize_roots,
    resolve_existing_file,
)

OrganizeOp = Literal["move", "rename", "trash"]
MAX_ACTIONS = 50
_PLAN_BUILD_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class BoundStep:
    op: OrganizeOp
    root_index: int
    root_dev: int
    root_ino: int
    src_parts: tuple[str, ...]
    dst_parts: tuple[str, ...] | None
    src_identity: dict[str, int]
    trash_name: str | None = None


def _identity_dict(resolved) -> dict[str, int]:
    i = resolved.identity
    return {
        "dev": i.dev,
        "ino": i.ino,
        "size": i.size,
        "mtime_ns": i.mtime_ns,
        "nlink": i.nlink,
    }


def step_to_dict(step: BoundStep) -> dict[str, Any]:
    d: dict[str, Any] = {
        "op": step.op,
        "root_index": step.root_index,
        "root_dev": step.root_dev,
        "root_ino": step.root_ino,
        "src_parts": list(step.src_parts),
        "src_identity": step.src_identity,
    }
    if step.dst_parts is not None:
        d["dst_parts"] = list(step.dst_parts)
    if step.trash_name is not None:
        d["trash_name"] = step.trash_name
    return d


def _resolve_dst_parts(
    pinned: PinnedRoots, src, op: str, to_raw: str
) -> tuple[str, ...]:
    to_path = Path(to_raw).expanduser()
    root = pinned.paths[src.root_index]
    if op == "rename" and not to_path.is_absolute():
        dst = root.joinpath(*src.rel_parts[:-1]) / to_path.name
    elif op == "move" and (
        to_raw.endswith(("/", "\\"))
        or (to_path.is_dir() if to_path.exists() else False)
    ):
        folder = to_path if to_path.is_absolute() else root / to_path
        dst = folder / src.rel_parts[-1]
    elif op == "move" and not to_path.suffix and not to_path.exists():
        dst = (
            (root / to_path / src.rel_parts[-1])
            if not to_path.is_absolute()
            else to_path / src.rel_parts[-1]
        )
    else:
        dst = to_path if to_path.is_absolute() else root / to_path
    try:
        rel = dst.relative_to(root)
    except ValueError as exc:
        raise FileOrganizeValidationError(
            "I won't change files outside your approved folders."
        ) from exc
    parts = rel.parts
    if ".." in parts:
        raise FileOrganizeValidationError(
            "I won't change files outside your approved folders."
        )
    return parts


def format_bound_plan_summary(steps: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for raw in steps:
        op = str(raw.get("op") or "")
        if "root_path" not in raw:
            raise FileOrganizeValidationError("Please preview this organize plan again.")
        root = Path(raw["root_path"])
        src_q = quote_path_literal(root.joinpath(*raw["src_parts"]))
        if op == "trash":
            lines.append(f"• Trash {src_q}")
            continue
        dst_q = quote_path_literal(root.joinpath(*raw["dst_parts"]))
        verb = "Rename" if op == "rename" else "Move"
        lines.append(f"• {verb} {src_q} → {dst_q}")
    return f"Organize {len(steps)} item(s):\n" + "\n".join(lines)


def build_bound_plan(raw_actions: Any) -> tuple[PinnedRoots, list[dict[str, Any]], str]:
    if not isinstance(raw_actions, list) or not raw_actions:
        raise FileOrganizeValidationError("I need at least one file action to preview.")
    if len(raw_actions) > MAX_ACTIONS:
        raise FileOrganizeValidationError(
            f"I can apply at most {MAX_ACTIONS} actions at once."
        )
    pinned = pin_organize_roots(default_organize_root_paths())
    out: list[BoundStep] = []
    deadline = time.monotonic() + _PLAN_BUILD_TIMEOUT_SECONDS
    try:
        for item in raw_actions:
            if time.monotonic() > deadline:
                raise FileOrganizeValidationError(
                    "That organize plan is too large to preview in time. "
                    "Try fewer files or a narrower request."
                )
            if not isinstance(item, dict):
                raise FileOrganizeValidationError(
                    "Each action must be an object with op and from."
                )
            op = str(item.get("op") or "").strip().lower()
            if op not in {"move", "rename", "trash"}:
                raise FileOrganizeValidationError(
                    "Unknown action; use move, rename, or trash."
                )
            src = resolve_existing_file(pinned, Path(str(item.get("from") or "")))
            root_ident = pinned.root_identities[src.root_index]
            if op == "trash":
                out.append(
                    BoundStep(
                        "trash",
                        src.root_index,
                        root_ident.dev,
                        root_ident.ino,
                        src.rel_parts,
                        None,
                        _identity_dict(src),
                        src.rel_parts[-1],
                    )
                )
                continue
            to_raw = str(item.get("to") or "").strip()
            if not to_raw:
                raise FileOrganizeValidationError(f"{op} needs a to path.")
            dst_parts = _resolve_dst_parts(pinned, src, op, to_raw)
            assert_destination_available(
                pinned, root_index=src.root_index, dst_parts=dst_parts, allow_missing_parent=True
            )
            out.append(
                BoundStep(
                    op,
                    src.root_index,
                    root_ident.dev,
                    root_ident.ino,
                    src.rel_parts,
                    dst_parts,
                    _identity_dict(src),
                )
            )
        serial = [
            {**step_to_dict(s), "root_path": str(pinned.paths[s.root_index])} for s in out
        ]
        return pinned, serial, bound_plan_hash(serial)
    except (OSError, ValueError) as exc:
        close_pinned_roots(pinned)
        raise FileOrganizeValidationError("I couldn't validate those file paths.") from exc
    except Exception:
        close_pinned_roots(pinned)
        raise


def build_bound_plan_payload(raw_actions: Any) -> tuple[list[dict[str, Any]], str]:
    pinned, serial, plan_hash = build_bound_plan(raw_actions)
    close_pinned_roots(pinned)
    return serial, plan_hash