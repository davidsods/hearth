"""Work on synthetic pictures in a synthetic allowed folder, then read the new files back (HEA-545)."""

import io
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def _write(path, spec):
    """A two-color picture. ``details`` adds a camera, a date and a made-up GPS position."""
    from PIL import Image

    size = tuple(spec["size"])
    image = Image.new("RGB", size, "white")
    image.paste("navy", (size[0] // 2, 0, *size))
    exif = Image.Exif()
    if spec.get("details"):
        exif[0x010F], exif[0x0132] = "FixtureCam", "2026:05:01 10:00:00"
        gps = exif.get_ifd(0x8825)
        gps[1], gps[2], gps[3], gps[4] = "N", (18.0, 20.0, 1.0), "W", (64.0, 55.0, 1.0)
    image.save(path, **({"exif": exif} if len(exif) else {}))


def _read(path):
    """[format, width, height], after checking that nothing but the picture is in the file."""
    from PIL import Image

    data = path.read_bytes()
    with Image.open(io.BytesIO(data)) as image:
        assert not dict(image.getexif()) and not image.getexif().get_ifd(0x8825) and "exif" not in image.info, path
        assert b"FixtureCam" not in data and b"2026:05:01" not in data, path
        return [image.format, *image.size]


@contextmanager
def use_image_toolkit_eval_fixture(metadata):
    script = metadata.get("image_toolkit")
    if not script:
        yield None
        return

    from hearth_nb.app import chat
    from hearth_nb.documents.files import safe_file_key
    from hearth_nb.settings import reload_settings
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, and ``saved``: [format, width, height] of each file a yes made."""
        with TemporaryDirectory(prefix="hea545-") as temporary:
            root = Path(temporary).resolve()
            folder = root / "allowed"
            folder.mkdir()
            for name, spec in script["files"].items():
                _write(folder / name, spec)
            _write(root / "private.jpg", {"size": [50, 50], "details": True})
            originals = {path: path.read_bytes() for path in folder.iterdir()}
            results = Path(settings.data_dir) / "files" / safe_file_key(chat_id)
            seen = set(results.glob("*.*"))  # repeats share one data folder
            with patch.dict(os.environ, {"HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1"}):
                reload_settings()
                for turn in script["turns"]:
                    pending = gate.get_pending(chat_id)
                    text = turn["say"].replace("{outside}", str(root / "private.jpg"))
                    reply = await chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                    assert all(phrase in reply for phrase in turn["reply"]), reply
                    new = set(results.glob("*.*")) - seen
                    seen |= new
                    assert sorted(map(_read, new)) == sorted(turn.get("saved", [])), new
                    assert {path: path.read_bytes() for path in folder.iterdir()} == originals
                    if (now := gate.get_pending(chat_id)) and now != pending:
                        mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
            if gate.get_pending(chat_id):
                await chat("no", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    try:
        yield replay
    finally:
        reload_settings()
