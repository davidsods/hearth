"""Prepare an approval for a local PowerPoint deck built from a structured outline."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from pptx import Presentation
from pydantic import BaseModel, Field, StringConstraints, ValidationError

from hearth_nb.approval_prompt import GATED_ARG_DISPLAY_MAX_CHARS
from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.approvals_store import CREATE_PRESENTATION_ACTION
from hearth_nb.tools.file_search import path_allowed_for_read

_ALLOWED_FOLDER = "Choose an existing allowed folder for the presentation."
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


class OfficeSlides:
    """One presentation executor per gate, with roots supplied by trusted caller code."""

    def __init__(self, gate: ApprovalGate, *, allowed_roots: Sequence[Path]) -> None:
        self._gate = gate
        self._roots = [root.resolve(strict=True) for root in allowed_roots]
        gate.register_executor(CREATE_PRESENTATION_ACTION, self._save_approved)

    def request(
        self,
        *,
        chat_id: str,
        user_id: str,
        folder: Path,
        filename: str,
        title: str,
        slides: list[dict[str, Any]],
    ) -> str:
        if not chat_id.strip() or not user_id.strip():
            return "A verified user and chat are required to approve a presentation."
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,99}\.pptx", filename):
            return "Choose a simple filename ending in .pptx."
        try:
            outline = _Outline(title=title, slides=slides)
        except ValidationError:
            return "Provide a presentation title and at least one slide with a title and bullets."
        folder = path_allowed_for_read(folder, self._roots)
        if folder is None or not folder.is_dir():
            return _ALLOWED_FOLDER
        try:
            info = folder.stat()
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
        if path_allowed_for_read(folder, self._roots) != folder:
            return _ALLOWED_FOLDER
        try:
            with ExitStack() as cleanup:
                directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                cleanup.callback(os.close, directory)
                info = os.fstat(directory)
                if [info.st_dev, info.st_ino] != payload["folder_identity"]:
                    return _ALLOWED_FOLDER

                data = _render(_Outline.model_validate(payload["outline"]))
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
