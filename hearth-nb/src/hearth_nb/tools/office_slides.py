"""Prepare an approval for a local PowerPoint deck built from a structured outline."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from pydantic import BaseModel, Field, StringConstraints, ValidationError

from hearth_nb.approval_prompt import GATED_ARG_DISPLAY_MAX_CHARS
from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.approvals_store import CREATE_PRESENTATION_ACTION
from hearth_nb.documents.files import safe_file_key
from hearth_nb.flags import flag_env_value
from hearth_nb.tools.file_search import path_allowed_for_read

FLAG = "HEARTH_NB_CREATE_PRESENTATION_ENABLED"
_DISABLED = "Creating presentations from Telegram is disabled."
_ALLOWED_FOLDER = "Choose an existing allowed folder for the presentation."
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,99}\.pptx")
_REQUEST = re.compile(
    r"^\s*(?:please[ ,]+)?(?:create|make)\s+(?:a\s+)?(?:PowerPoint\s+)?"
    r"(?:presentation|slide deck)\s*:[ \t]*([^\r\n]*)(?:\r?\n|$)",
    re.IGNORECASE,
)
_OUTLINE_HELP = (
    "Start with 'Create a presentation: Your title', then put each 'Slide: Slide title' "
    "and each '- bullet' on its own line in the same message."
)
_SlideText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00-\x1f\x7f]+$"),
]


class _BulletSlide(BaseModel):
    title: _SlideText
    bullets: list[_SlideText] = Field(min_length=1)


class _Outline(BaseModel):
    title: _SlideText
    slides: list[_BulletSlide] = Field(min_length=1)


def presentation_title(text: str) -> str | None:
    match = _REQUEST.match(text)
    return match[1].strip() if match else None


def request_telegram_presentation(
    text: str, *, title: str, gate: ApprovalGate, chat_id: str,
    user_id: str | None, data_dir: Path,
) -> str:
    if not flag_env_value(FLAG):
        return _DISABLED
    if not user_id or not chat_id.strip():
        return "A verified Telegram sender is required to approve a presentation."
    slides: list[dict[str, Any]] = []
    for line in text.strip().splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("slide:"):
            slides.append({"title": line.partition(":")[2].strip(), "bullets": []})
        elif slides and line.startswith(("- ", "* ", "• ")):
            slides[-1]["bullets"].append(line[2:].strip())
        else:
            return _OUTLINE_HELP
    if not title or not slides or any(not slide["title"] or not slide["bullets"] for slide in slides):
        return _OUTLINE_HELP
    stem = re.sub(r"[^A-Za-z0-9]+", "-", title)[:100].strip("-") or "Presentation"
    writer = OfficeSlides(gate, allowed_roots=[], chat_files_root=Path(data_dir).resolve())
    return writer.request(
        chat_id=chat_id, user_id=user_id, folder=None, filename=f"{stem}.pptx",
        title=title, slides=slides,
    )


class OfficeSlides:
    """One presentation executor per gate, with roots supplied by trusted caller code."""

    def __init__(
        self, gate: ApprovalGate, *, allowed_roots: Sequence[Path],
        chat_files_root: Path | None = None,
    ) -> None:
        self._gate = gate
        self._roots = [root.resolve(strict=True) for root in allowed_roots]
        self._chat_files_root = chat_files_root
        gate.register_executor(CREATE_PRESENTATION_ACTION, self._save_approved)

    def request(
        self,
        *,
        chat_id: str,
        user_id: str,
        folder: Path | None,
        filename: str,
        title: str,
        slides: list[dict[str, Any]],
    ) -> str:
        if not chat_id.strip() or not user_id.strip():
            return "A verified user and chat are required to approve a presentation."
        if not _FILENAME.fullmatch(filename):
            return "Choose a simple filename ending in .pptx."
        try:
            outline = _Outline(title=title, slides=slides)
        except ValidationError:
            return "Provide a presentation title and at least one slide with a title and bullets."
        root = self._chat_files_root
        if root is not None:
            folder = root / "files" / safe_file_key(chat_id)
            identity_path = root
        else:
            folder = path_allowed_for_read(folder, self._roots) if folder is not None else None
            if folder is None or not folder.is_dir():
                return _ALLOWED_FOLDER
            identity_path = folder
        try:
            info = identity_path.stat()
        except OSError:
            return _ALLOWED_FOLDER

        destination = str(folder / filename)
        if len(repr(destination)) > GATED_ARG_DISPLAY_MAX_CHARS:
            return "Choose a shorter path so the full destination fits in the approval prompt."
        return self._gate.request(
            chat_id,
            user_id=user_id,
            action_type=CREATE_PRESENTATION_ACTION,
            impact=ImpactTag.OUTBOUND,
            summary=f"Save the presentation to {destination}",
            payload={
                "destination": destination,
                "folder_identity": [info.st_dev, info.st_ino],
                "outline": outline.model_dump(),
            },
        )

    def _save_approved(self, payload: dict[str, Any]) -> str:
        destination = Path(payload["destination"])
        folder, filename = destination.parent, destination.name
        root = self._chat_files_root
        if root is not None:
            if not flag_env_value(FLAG):
                return _DISABLED
            if folder != root / "files" / safe_file_key(payload["_hearth_chat_id"]):
                return _ALLOWED_FOLDER
        elif path_allowed_for_read(folder, self._roots) != folder:
            return _ALLOWED_FOLDER
        if not _FILENAME.fullmatch(filename):
            return _ALLOWED_FOLDER
        try:
            with ExitStack() as cleanup:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                directory = os.open(root if root is not None else folder, flags)
                cleanup.callback(os.close, directory)
                info = os.fstat(directory)
                if [info.st_dev, info.st_ino] != payload["folder_identity"]:
                    return _ALLOWED_FOLDER

                data = _render(_Outline.model_validate(payload["outline"]))
                if root is not None:
                    for component in ("files", folder.name):
                        with suppress(FileExistsError):
                            os.mkdir(component, mode=0o700, dir_fd=directory)
                        directory = os.open(component, flags, dir_fd=directory)
                        cleanup.callback(os.close, directory)
                # Stage the complete deck before publishing without replacing the destination.
                staged = f".presentation-{uuid4().hex}.tmp"
                fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                cleanup.callback(os.unlink, staged, dir_fd=directory)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                try:
                    os.link(staged, filename, src_dir_fd=directory, dst_dir_fd=directory)
                except FileExistsError:
                    return f"A file already exists at {destination}. Choose a different filename."
        except (OSError, ValueError):
            return f"I couldn't save the presentation to {destination}."
        return f"Saved the presentation to {destination}."


def _render(outline: _Outline) -> bytes:
    from pptx import Presentation

    deck = Presentation()
    deck.core_properties.title = outline.title
    cover = deck.slides.add_slide(deck.slide_layouts[0])
    cover.shapes.title.text = outline.title
    for section in outline.slides:
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = section.title
        body = slide.placeholders[1].text_frame
        body.paragraphs[0].text = section.bullets[0]
        for bullet in section.bullets[1:]:
            body.add_paragraph().text = bullet
    result = BytesIO()
    deck.save(result)
    return result.getvalue()
