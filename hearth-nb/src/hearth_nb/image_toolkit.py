"""Strip hidden details from, convert, resize and crop pictures in the allowed folders, after a yes (HEA-545).

Code reads the request; no model is asked. Every copy leaves out the location and camera details, whatever was asked for.
The new picture is made before the question, so the question can give its real size, and made again after the yes.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hearth_nb import image_tools
from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import IMAGE_TOOLKIT_ACTION
from hearth_nb.documents.files import safe_file_key
from hearth_nb.documents.pdf_tools import PdfToolError
from hearth_nb.flags import flag_env_value
from hearth_nb.image_tools import SUFFIXES, Edit, ImageInfo, ImageToolError
from hearth_nb.pdf_toolkit import _copies, _count, _digest, _find, _write_new
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.sheet_analysis import _OTHER_TASK, _named_files

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_IMAGE_TOOLKIT_ENABLED"
TOOL_NAME = "image_toolkit"
MAX_FILES = 10
_TIMEOUT_S = 180
_SUFFIX = r"\.(?:jpe?g|png|webp|heic|heif)"
_FILE = re.compile(rf"[^\s\"'“”‘’<>|,;]+{_SUFFIX}\b", re.I)
_QUOTED_FILE = re.compile(rf"[\"“']([^\"“”'\n]{{1,200}}{_SUFFIX})[\"”']", re.I)
_OUTPUT = re.compile(
    r"[,;]?\s*(?:and\s+)?(?:(?:save|name|call)\s+(?:it|them|that|the\s+(?:new\s+)?(?:file|copy|result|picture|photo|image))\s+(?:as\s+|to\s+)?|\b(?:to|as|into|called|named)\s+)"
    rf"[\"“']?(?P<name>[^\"“”'/\n]{{1,120}}?{_SUFFIX})[\"”']?\s*[.!?]*\s*$", re.I)

_PICTURE = r"(?:photos?|pictures?|pics?|images?|screenshots?|selfies?)"
_THIS_PICTURE = re.compile(
    rf"\b(?:this|that|these|those|my|the|a)\s+(?:[\w-]+\s+)?{_PICTURE}\b|\b(?:this|that|my)\s+(?:jpe?g|png|webp|hei[cf])\b"
    r"|\b(?:re-?size|compress|shrink)\s+(?:this|that|it)\b.*\d\s*(?:[km]b|px|pixels)\b", re.I)
_HIDDEN = (r"(?:exif|meta\s?-?data|geo-?\s?tags?|gps|location|coordinates|camera\s+(?:info|information|details?|data)|hidden\s+(?:details?|info|information|data)"
           r"|where\s+(?:it|they|this)\s+(?:was|were)\s+taken)")
_STRIP = re.compile(rf"\b(?:strip|remove|delete|scrub|clear|erase|wipe|clean|drop|get\s+rid\s+of|take\s+out|without|no)\b.{{0,60}}?\b{_HIDDEN}\b", re.I)
_ABOUT = re.compile(
    rf"\b(?:does|do|has|have|is|are|contain|include|show|check|any|what|which|when|where)\b.*\b(?:{_HIDDEN}|taken|camera|dimensions|resolution|format|megapixels)\b"
    r"|\bhow\s+(?:big|large|wide|tall)\b|\bsize\s+(?:of|is)\b|\b(?:ok(?:ay)?|safe)\s+to\s+(?:share|post|send)\b|\bwhere\s+i\s+(?:live|am|was)\b", re.I)
_CONVERT = re.compile(r"\b(?:convert|change|turn|save|export|make|copy|version|switch|re-?encode)\b", re.I)
_FORMAT = re.compile(r"(?<![\w.])\.?(jpe?gs?|pngs?|web-?ps?|hei[cf]s?|gifs?|tiffs?|bmps?|avifs?|pdfs?)\b", re.I)
_RESIZE = re.compile(r"\b(?:re-?size|shrink|scale|reduce|compress|downsize|down-?scale|smaller|thumbnail|make\b.*\b(?:wide|tall|high))\b", re.I)
_ENLARGE = re.compile(r"\b(?<!no )(?<!not )(?<!n't be )(?<!not be )(?<!isn't )(?:bigger|larger|enlarge|up-?scale|zoom)\b", re.I)  # "no bigger than 50 KB" is a limit
_CROP = re.compile(r"\b(?:crop|trim|cut|square)\b", re.I)
_NOT_NOW = re.compile(r"\b(?:don['’]?t|do\s+not|never)\s+(?:\w+\s+){0,2}(?:strip|remov|delet|convert|resiz|crop|chang|shrink|compress)", re.I)
_KEEP_SOME = re.compile(r"\b(?:except|but\s+(?:keep|not|leave)|keep(?:ing)?|leave|only\s+the)\b", re.I)
_GENERAL_QUESTION = re.compile(r"(?:how|what|why|when|which|who|where|should|is|are|do|does)\b", re.I)

_BYTES = re.compile(r"(?P<n>\d+(?:\.\d+)?)\s*(?P<unit>kb|mb|kilobytes?|megabytes?|megs?|k|m)\b", re.I)
_BOX = re.compile(r"(?P<w>\d{1,3}(?:,\d{3})+|\d+)\s*(?:px|pixels)?\s*(?:x|×|by)\s*(?P<h>\d{1,3}(?:,\d{3})+|\d+)\s*(?:px|pixels)?", re.I)
_PIXELS = re.compile(r"\d\s*(?:px|pixels)\b|\d\s*[x×]\s*\d", re.I)
_RATIO = re.compile(r"\b(\d{1,2})\s*:\s*(\d{1,2})\b")
_PERCENT = re.compile(r"(?P<by>\bby\s+)?(?P<n>\d+)\s*(?:%|percent\b)", re.I)
_HALF = re.compile(r"\b(?:in|by|to)?\s*half\b(?:\s+(?:the|its|of\s+its|of\s+the)?\s*(?:original\s+)?size)?", re.I)
_WIDE = re.compile(r"(?P<n>\d[\d,]*)\s*(?:px|pixels)?\s*(?:wide|in\s+width|width|across)\b|\bwidth\s+(?:of\s+|to\s+)?(?P<n2>\d[\d,]*)\s*(?:px|pixels)?", re.I)
_TALL = re.compile(r"(?P<n>\d[\d,]*)\s*(?:px|pixels)?\s*(?:tall|high|in\s+height|height)\b|\bheight\s+(?:of\s+|to\s+)?(?P<n2>\d[\d,]*)\s*(?:px|pixels)?", re.I)
_SIDE = re.compile(r"(?P<n>\d[\d,]*)\s*(?:px|pixels|p)?(?!\w)", re.I)
_EDGE = r"(?:top|bottom|left|right)"
_EDGES = re.compile(
    rf"(?P<n>\d+)\s*(?P<unit>px|pixels|%|percent)?\s*(?:off|from)\s+(?:of\s+)?(?:the\s+)?"
    rf"(?P<edges>(?:each|every|all)\s+(?:side|edge)s?|(?:all\s+)?(?:four\s+)?(?:sides|edges)|{_EDGE}(?:(?:\s*,\s*|\s+)(?:and\s+)?(?:the\s+)?{_EDGE})*)", re.I)

_EDGE_FIRST = re.compile(rf"\b(?P<edge>{_EDGE})\s+(?P<n>\d+)\s*(?P<unit>px|pixels|%|percent)?(?!\w)", re.I)  # "crop the top 100 pixels off"

ASK_SIZE = 'Tell me the size, like "to 1200 px", "to 50%" or "under 1 MB".'
ASK_CROP = 'Tell me how to crop it, like "to a square", "to 16:9", "to 800 x 600" or "100 px off the top".'
ONLY_FORMATS = "I can save pictures as JPEG, PNG or WebP."


def enabled() -> bool:
    return flag_env_value(FLAG)


def _operation(text: str) -> str | None:
    """``edit``, ``about``, or None when the message is for something else."""
    if _NOT_NOW.search(text) or _OTHER_TASK.match(text):
        return None
    files = _FILE.search(text) or _QUOTED_FILE.search(text)
    question = _GENERAL_QUESTION.match(text)
    if not files:
        if question or not _THIS_PICTURE.search(text):
            return None
        return "edit" if _STRIP.search(text) or re.match(r"(?:(?:please|can\s+you|could\s+you)\s+)*(?:crop|re-?size|convert|compress|shrink)\b", text, re.I) else None
    if question and (_ABOUT.search(text) or _BYTES.search(text) or _ENLARGE.search(text)):
        return "about"
    bare = _FILE.sub(" ", _QUOTED_FILE.sub(" ", text))
    if _STRIP.search(bare) or _CROP.search(bare) or _RESIZE.search(bare) or _BYTES.search(bare) or _ENLARGE.search(bare) or _PIXELS.search(bare):
        return "edit"
    if _CONVERT.search(bare) and (_FORMAT.search(bare) or _OUTPUT.search(text) and len(_FILE.findall(text)) > 1):
        return "edit"
    return "about" if _ABOUT.search(bare) else None


def should_run(ctx: TurnContext) -> bool:
    if not enabled() or not ctx.user_id or scheduled_run_active() or ctx.handler_notes.get("file_read_turn") is not None:
        return False
    text = ctx.user_text.strip()
    return len(text) <= 600 and "\n" not in text and "://" not in text and _operation(text) is not None


async def handle_turn(ctx: TurnContext) -> str | None:
    text = ctx.user_text.strip()
    operation = _operation(text)
    if operation is None:
        return None
    try:
        plan = await asyncio.wait_for(asyncio.to_thread(_plan, ctx, text, operation), _TIMEOUT_S)
    except (ImageToolError, PdfToolError) as exc:
        return str(exc)
    except TimeoutError:
        return "That took too long, so I stopped. Nothing was saved."
    except OSError:
        return "I couldn't open that file."
    # Asked for here, not in the thread: a plan that finishes after the time limit must not leave an approval waiting.
    return plan if isinstance(plan, str) else _propose(ctx, plan)


def _plan(ctx: TurnContext, text: str, operation: str) -> str | dict[str, Any]:
    """An answer, or what to ask approval for."""
    text, wanted = _output_name(text) if operation == "edit" else (text, "")
    named = list(dict.fromkeys(_named_files(text, _FILE, _QUOTED_FILE)))
    if not named:
        raise ImageToolError("Which picture? Give me the file name. It has to be in a folder you've allowed me to read.")
    if len(named) > MAX_FILES:
        raise ImageToolError(f"I can work on up to {MAX_FILES} pictures at a time.")
    if wanted and len(named) > 1:
        raise ImageToolError("I can't give several pictures one name. Ask again without the new name.")
    paths = list(dict.fromkeys(_find(name) for name in named))
    rest = text
    for name in sorted(named, key=len, reverse=True):
        rest = re.sub(rf"[\"“']?{re.escape(name)}[\"”']?", " , ", rest, flags=re.I)
    edit = _edit(rest, wanted) if operation == "edit" else Edit()

    with _copies(ctx.settings.data_dir, paths) as copies:
        infos = [image_tools.inspect(copy) for copy in copies]
        if operation == "about":
            return "\n\n".join(_describe(copy, info) for copy, info in zip(copies, infos, strict=True))
        todo = [(path, copy, info) for path, copy, info in zip(paths, copies, infos, strict=True) if _needed(edit, copy, info)]
        skipped = [_no_need(path, edit) for path in paths if path not in [item[0] for item in todo]]
        if not todo:
            return "\n".join([*skipped, "I didn't make a new file."])
        sources = []
        for path, copy, info in todo:
            made = image_tools.make(copy, edit)
            sources.append({
                "path": str(path), "sha256": _digest(copy), "name": wanted or _new_name(path, edit, SUFFIXES[made.format]),
                "before": [*info.size, copy.stat().st_size, info.format], "after": [*made.size, len(made.data), made.format],
                "location": info.location, "camera": bool(info.camera or info.taken), "filled": made.filled})
    return {"sources": sources, "edit": asdict(edit), "skipped": skipped, "telegram": ctx.trace_channel == "telegram"}


def _output_name(text: str) -> tuple[str, str]:
    """The new file's name, when the message ends with one, and the message without it."""
    match = _OUTPUT.search(text)
    # "to a square and save it as me.png": the name starts at the last joining word, not the first.
    while match and re.search(r",|\b(?:and|then|it|save|px|pixels)\b", match["name"]) and (later := _OUTPUT.search(text, match.start("name"))):
        match = later
    if match is None or not _FILE.search(text[:match.start()]):
        return text, ""
    name = Path(match["name"])
    stem = re.sub(r"[^\w .()-]+", "-", name.stem).strip(" .-")[:80]
    return text[:match.start()], f"{stem}{name.suffix.lower()}" if stem else ""


def _format(word: str) -> str:
    word = re.sub(r"[^a-z]", "", word.casefold())
    kind = "JPEG" if word.startswith(("jpg", "jpeg")) else "PNG" if word.startswith("png") else "WEBP" if word.startswith("webp") else ""
    if not kind:
        raise ImageToolError(ONLY_FORMATS)
    return kind


def _edit(rest: str, wanted: str = "") -> Edit:
    """What to do to the picture. A number that isn't understood means asking, not guessing."""
    strip = _STRIP.search(rest) is not None
    if strip and _KEEP_SOME.search(rest):
        raise ImageToolError("I can't keep some hidden details and remove others. I can only make a copy without any of them.")
    if _ENLARGE.search(rest):
        raise ImageToolError(f"I can only make pictures smaller. {ASK_SIZE}")
    rest = re.sub(rf"\b(?:from|of|in)\s+(?:the\s+|this\s+|my\s+|an?\s+)?(?:{_FORMAT.pattern})", " ", rest, flags=re.I)
    formats = {_format(m[1]) for m in _FORMAT.finditer(rest)}
    if len(formats) > 1:
        raise ImageToolError("I can save one format at a time. Ask again with just one.")
    target = _format(Path(wanted).suffix) if wanted else next(iter(formats), None)
    if wanted and formats and formats != {target}:
        raise ImageToolError("The new name and the format don't match. Ask again with one of them.")
    rest = _FORMAT.sub(" ", rest)

    crop = None
    if _CROP.search(rest):
        crop, rest = _read_crop(rest)
    max_bytes = percent = fit = None
    if match := _BYTES.search(rest):
        max_bytes = int(float(match["n"]) * (1000 if match["unit"].casefold().startswith("k") else 1_000_000))
        rest = rest[:match.start()] + " " + rest[match.end():]
    if match := _PERCENT.search(rest):
        percent = 100 - int(match["n"]) if match["by"] else int(match["n"])
    elif match := _BOX.search(rest):
        fit = (_n(match["w"]), _n(match["h"]))
    elif _WIDE.search(rest) or _TALL.search(rest):
        wide, tall = _WIDE.search(rest), None
        if wide:
            rest = rest[:wide.start()] + " " + rest[wide.end():]
        if tall := _TALL.search(rest):
            rest = rest[:tall.start()] + " " + rest[tall.end():]
        fit, match = (_n(wide["n"] or wide["n2"]) if wide else 0, _n(tall["n"] or tall["n2"]) if tall else 0), None
    elif match := _HALF.search(rest):
        percent = 50
    elif match := _SIDE.search(rest):
        fit = (_n(match["n"]),) * 2
    if match:
        rest = rest[:match.start()] + " " + rest[match.end():]
    if re.search(r"\d", rest) or (percent is not None and not 0 < percent < 100) or max_bytes == 0 or (fit and not any(fit)):
        raise ImageToolError(f"I wasn't sure what size you want. {ASK_SIZE}")
    if _RESIZE.search(rest) and not (max_bytes or percent or fit):
        raise ImageToolError(f"How small should it be? {ASK_SIZE}")
    if not (strip or crop or max_bytes or percent or fit or target):
        raise ImageToolError(f"What should I do with the picture? I can remove its location and camera details, convert, resize or crop it. {ONLY_FORMATS}")
    return Edit(crop, fit, percent, max_bytes, target)


def _n(text: str) -> int:
    return int(text.replace(",", ""))


def _read_crop(rest: str) -> tuple[tuple[str, tuple[int, ...]], str]:
    rest = _EDGE_FIRST.sub(lambda m: f"{m['n']} {m['unit'] or 'px'} off {m['edge']}", rest)
    edges, units, spans = {}, set(), []
    for match in _EDGES.finditer(rest):
        spans.append(match.span())
        units.add("edges_percent" if match["unit"] in ("%", "percent") else "edges_px")
        sides = re.findall(_EDGE, match["edges"], re.I) or ("top", "right", "bottom", "left")
        for side in sides:
            edges[side.casefold()] = int(match["n"])
    if edges:
        if len(units) > 1:
            raise ImageToolError(f"I wasn't sure how to crop it. {ASK_CROP}")
        for start, end in reversed(spans):
            rest = rest[:start] + " " + rest[end:]
        return (units.pop(), tuple(edges.get(side, 0) for side in ("top", "right", "bottom", "left"))), rest
    if re.search(r"\bsquare\b", rest, re.I):
        return ("ratio", (1, 1)), rest
    for pattern, kind in ((_RATIO, "ratio"), (_BOX, "size")):
        if (match := pattern.search(rest)) and all(numbers := tuple(_n(part) for part in match.groups())):
            return (kind, numbers), rest[:match.start()] + " " + rest[match.end():]
    raise ImageToolError(f"I wasn't sure how to crop it. {ASK_CROP}")


def _needed(edit: Edit, copy: Path, info: ImageInfo) -> bool:
    """False when the picture already is what was asked for."""
    if info.hidden or info.format == "HEIC" or edit.crop or edit.percent:
        return True
    if edit.format and edit.format != info.format:
        return True
    if edit.fit and any(limit and side > limit for limit, side in zip(edit.fit, info.size, strict=True)):
        return True
    return edit.max_bytes is not None and copy.stat().st_size > edit.max_bytes


def _no_need(path: Path, edit: Edit) -> str:
    if edit.format or edit.fit or edit.max_bytes:
        return f"{path.name} already fits what you asked for, and it has no location, camera or other hidden details."
    return f"I didn't find any location, camera or other hidden details in {path.name}."


def _new_name(path: Path, edit: Edit, suffix: str) -> str:
    if edit.crop:
        label = "-cropped"
    elif edit.fit or edit.percent or edit.max_bytes:
        label = "-small"
    else:
        label = "" if edit.format else "-clean"
    return f"{path.stem}{label}{suffix}"


def _size(count: int) -> str:
    return f"{count / 1_000_000:.1f} MB" if count >= 1_000_000 else f"{max(1, round(count / 1000))} KB"


def _shown(kind: str) -> str:
    return "WebP" if kind == "WEBP" else kind


def _describe(path: Path, info: ImageInfo) -> str:
    lines = [f"{path.name} is a {_shown(info.format)} picture, {info.size[0]} x {info.size[1]} px, {_size(path.stat().st_size)}.",
             f"- Location: {'saved in the file' if info.location else 'not in the file'}"]
    if info.camera:
        lines.append(f"- Camera: {info.camera}")
    if info.taken:
        taken = re.sub(r"^(\d{4}):(\d{2}):(\d{2})", r"\1-\2-\3", info.taken)
        lines.append(f"- Taken: {taken}")
    if info.location or info.hidden:
        lines.append(f'To make a copy without hidden details, say "remove the metadata from {path.name}".')
    return "\n".join(lines)


# ---------------------------------------------------------------- approval


def _propose(ctx: TurnContext, payload: dict[str, Any]) -> str:
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    ctx.approval_gate = gate = ctx.approval_gate or approval_gate_for(ctx.settings)
    register_image_executor(gate, ctx.settings.data_dir)
    return gate.request(str(ctx.chat_id), action_type=IMAGE_TOOLKIT_ACTION, impact=ImpactTag.OUTBOUND, summary="", user_id=ctx.user_id, payload=payload)


def approval_summary(payload: dict[str, Any]) -> str:
    sources, edit = payload["sources"], payload["edit"]
    where = "in Hearth's files folder and send it here" if payload["telegram"] else "in Hearth's files folder"
    lines = [f"Make a new copy of {_count(len(sources), 'picture')} and save {'it' if len(sources) == 1 else 'them'} {where.replace('send it', 'send ' + ('it' if len(sources) == 1 else 'them'))}:"]
    for source in sources:
        (width, height, size, kind), (new_width, new_height, new_size, new_kind) = source["before"], source["after"]
        changed = f"{width} x {height} px to {new_width} x {new_height} px" if (width, height) != (new_width, new_height) else f"{width} x {height} px"
        lines.append(f"- {Path(source['path']).name} as {source['name']}: {_shown(kind)}{f' to {_shown(new_kind)}' if kind != new_kind else ''}, "
                     f"{changed}, {_size(size)} to {_size(new_size)}")
    if edit["crop"]:
        kind, numbers = edit["crop"]
        if kind.startswith("edges"):
            unit = "%" if kind == "edges_percent" else " px"
            cuts = [f"{n}{unit} off the {side}" for n, side in zip(numbers, ("top", "right", "bottom", "left"), strict=True) if n]
            lines.append(f"I'll cut {', '.join(cuts)}.")
        else:
            lines.append("I'll keep the middle and cut the edges evenly.")
    found = [name for name, there in (("where it was taken", any(s["location"] for s in sources)), ("camera or date details", any(s["camera"] for s in sources))) if there]
    lines.append("The copy won't include location, camera or other hidden details." + (f" The original has {' and '.join(found)}." if found and len(sources) == 1 else ""))
    if any(source["filled"] for source in sources):
        lines.append("JPEG can't have clear areas, so they will be white.")
    lines += payload["skipped"]
    return "\n".join([*lines, "Your original stays as it is." if len(sources) == 1 else "Your originals stay as they are."])


def _make(data_dir: Path, folder: Path, payload: dict[str, Any]) -> list[Path]:
    fields = dict(payload["edit"])
    if fields["crop"]:  # stored as JSON, which has no tuples
        fields["crop"] = (fields["crop"][0], tuple(fields["crop"][1]))
    fields["fit"] = tuple(fields["fit"]) if fields["fit"] else None
    edit = Edit(**fields)
    with _copies(data_dir, [Path(source["path"]) for source in payload["sources"]]) as copies:
        for copy, source in zip(copies, payload["sources"], strict=True):
            if _digest(copy) != source["sha256"]:
                raise ImageToolError(f"{copy.name} changed since you asked. Ask me again.")
        made = [image_tools.make(copy, edit).data for copy in copies]
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    written: list[Path] = []
    try:
        for source, data in zip(payload["sources"], made, strict=True):
            written.append(_write_new(folder, source["name"], data))
    except OSError:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return written


def register_image_executor(gate: ApprovalGate, data_dir: Path) -> None:
    from hearth_nb.tools.gated import run_async_approval

    async def execute(payload: dict[str, Any]) -> str:
        if not enabled() or scheduled_run_active():
            return "Picture tools are turned off. I didn't save anything."
        chat_id = str(payload["_hearth_chat_id"])
        folder = Path(data_dir) / "files" / safe_file_key(chat_id)
        try:
            paths = await asyncio.to_thread(_make, Path(data_dir), folder, payload)
        except (ImageToolError, PdfToolError) as exc:
            return f"{exc} Nothing was saved."
        except OSError:
            return "I couldn't save the picture. Nothing was sent."
        names = ", ".join(f"{path.name} ({_size(path.stat().st_size)}, was {_size(source['before'][2])})" for path, source in zip(paths, payload["sources"], strict=True))
        after = f" I checked {'it' if len(paths) == 1 else 'them'}: no location, camera or other hidden details."
        if not payload["telegram"]:
            return f"Saved {names} in {folder}.{after}"
        from hearth_nb.file_delivery import send_telegram_file

        failed = [path.name for path in paths if not await send_telegram_file(chat_id, path)]
        if failed:
            return f"I saved {names} in {folder}, but sending {', '.join(failed)} in Telegram failed.{after}"
        return f"Saved and sent {names}.{after}"

    gate.register_executor(IMAGE_TOOLKIT_ACTION, lambda payload: run_async_approval(execute(payload)))
