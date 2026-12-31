"""Strip, convert, resize and crop pictures, end to end through chat (HEA-545). Synthetic pictures only."""

import asyncio
import hashlib
import io
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageCms, PngImagePlugin

from hearth_nb import app, image_toolkit, image_tools
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.image_tools import Edit, ImageToolError
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.turn_policy import route_turn

_CHAT, _USER = "hea545-chat", "12345"
_SECRETS = (b"FixtureCam", b"Exif\x00\x00", b"2026:05:01", b"SAMPLE-NOTE", b"SAMPLE-VIDEO", b"xmpmeta")


def picture(path: Path, size=(400, 300), *, rotate=False, mode="RGB", details=True, **save) -> Path:
    """Red top-left corner on a two-tone background, so a turn or a crop shows."""
    image = Image.new("RGB", size, "white")
    image.paste("blue", (size[0] // 2, 0, *size))
    image.paste("red", (0, 0, size[0] // 4, size[1] // 4))
    exif = Image.Exif()
    if details:
        exif[0x010F], exif[0x0132] = "FixtureCam", "2026:05:01 10:00:00"
        gps = exif.get_ifd(0x8825)
        gps[1], gps[2], gps[3], gps[4] = "N", (18.0, 20.0, 1.0), "W", (64.0, 55.0, 1.0)
    if rotate:
        exif[0x0112] = 6
    if len(exif):
        save["exif"] = exif
    image.convert(mode).save(path, **save)
    return path


@pytest.fixture
def local(monkeypatch, tmp_path):
    folder = tmp_path / "allowed"
    folder.mkdir()
    for name, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path / "data"), "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "HEARTH_NB_CONNECTION_SCOPES": "0",
        "HEARTH_EGRESS_EVAL_MODE": "1", "HEARTH_FILE_SEARCH_ROOTS": str(folder), "HEARTH_NB_FILE_READ": "1", image_toolkit.FLAG: "1",
        "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "0", "HEARTH_NB_CONFIRM_BUTTONS_ENABLED": "0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr("hearth_nb.file_read_turn._spotlight", lambda *_: [])

    async def route(text, *_args, **_kwargs):
        return route_turn(text)

    monkeypatch.setattr(app, "resolve_turn_route", route)
    settings = app.load_settings()
    picture(folder / "beach.jpg")
    picture(folder / "Summer Trip 2025.png")
    picture(folder / "plain.png", details=False)
    picture(tmp_path / "private.jpg")
    return SimpleNamespace(settings=settings, gate=approval_gate_for(settings), folder=folder, tmp=tmp_path)


def _say(local, text):
    return asyncio.run(app.chat(text, settings=local.settings, chat_id=_CHAT, user_id=_USER, approval_gate=local.gate, source_message_id="11"))


def _confirm(local, reply, answer="yes"):
    pending = local.gate.get_pending(_CHAT)
    mark_confirm_delivered_after_send(local.gate, _CHAT, pending.action_id, user_id=_USER, sent_text=reply)
    return _say(local, answer)


def _made(local):
    return {path.name: path for path in sorted((local.tmp / "data" / "files").rglob("*.*"))}


def _originals(local):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in local.folder.iterdir()}


def assert_clean(data: bytes) -> None:
    with Image.open(io.BytesIO(data)) as image:
        assert not dict(image.getexif()) and not image.getexif().get_ifd(0x8825)
        assert not {"exif", "xmp", "comment", "photoshop", "icc_profile"} & set(image.info)
    assert not any(secret in data for secret in _SECRETS)


# ---------------------------------------------------------------- through chat


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_strip_waits_for_yes_and_leaves_the_original(local, answer):
    before = _originals(local)
    reply = _say(local, "Strip the location metadata from beach.jpg")
    assert "need your approval" in reply and "beach.jpg as beach-clean.jpg" in reply and "400 x 300 px" in reply
    assert "The original has where it was taken and camera or date details" in reply and not _made(local)
    done = _confirm(local, reply, answer)
    assert _originals(local) == before
    if answer == "no":
        assert not _made(local)
        return
    assert "Saved beach-clean.jpg" in done and "no location, camera or other hidden details" in done
    [path] = _made(local).values()
    assert path.stat().st_mode & 0o777 == 0o600
    assert_clean(path.read_bytes())


@pytest.mark.parametrize(("text", "name", "kind", "size"), [
    ("convert beach.jpg to PNG", "beach.png", "PNG", (400, 300)),
    ("save beach.jpg as a webp", "beach.webp", "WEBP", (400, 300)),
    ("Convert Summer Trip 2025.png to jpeg", "Summer Trip 2025.jpg", "JPEG", (400, 300)),
    ("convert beach.jpg to card.png", "card.png", "PNG", (400, 300)),
    ("resize beach.jpg to 200px", "beach-small.jpg", "JPEG", (200, 150)),
    ("resize beach.jpg to 100x100", "beach-small.jpg", "JPEG", (100, 75)),
    ("make beach.jpg 200 pixels wide", "beach-small.jpg", "JPEG", (200, 150)),
    ("resize beach.jpg to 90 px tall", "beach-small.jpg", "JPEG", (120, 90)),
    ("shrink beach.jpg by 25%", "beach-small.jpg", "JPEG", (300, 225)),
    ("shrink beach.jpg to half size", "beach-small.jpg", "JPEG", (200, 150)),
    ("I need Summer Trip 2025.png as a jpg no bigger than 50 KB", "Summer Trip 2025-small.jpg", "JPEG", (400, 300)),
    ("give me a 100x100 version of beach.jpg", "beach-small.jpg", "JPEG", (100, 75)),
    ("beach.jpg must be at most 200 pixels wide", "beach-small.jpg", "JPEG", (200, 150)),
    ("make beach.jpg no larger than 200 px", "beach-small.jpg", "JPEG", (200, 150)),
    ("crop beach.jpg to a square", "beach-cropped.jpg", "JPEG", (300, 300)),
    ("crop beach.jpg to 16:9", "beach-cropped.jpg", "JPEG", (400, 225)),
    ("crop beach.jpg to 200 x 100", "beach-cropped.jpg", "JPEG", (200, 100)),
    ("crop 50 px off the top and left of beach.jpg", "beach-cropped.jpg", "JPEG", (350, 250)),
    ("crop the bottom 10% of beach.jpg", "beach-cropped.jpg", "JPEG", (400, 270)),
    ("crop beach.jpg to a square, resize it to 120px and save it as avatar.png", "avatar.png", "PNG", (120, 120)),
    ("resize beach.jpg to 200px and save as Road Trip.jpg", "Road Trip.jpg", "JPEG", (200, 150)),
    ("compress beach.jpg to 50% and name it card one.webp", "card one.webp", "WEBP", (200, 150)),
    ("remove the gps from beach.jpg, convert it to webp and resize to 200", "beach-small.webp", "WEBP", (200, 150)),
])
def test_what_is_made(local, text, name, kind, size):
    before = _originals(local)
    reply = _say(local, text)
    assert "need your approval" in reply and f"as {name}: " in reply and not _made(local), reply
    done = _confirm(local, reply)
    assert f"Saved {name}" in done, done
    [(made, path)] = _made(local).items()
    with Image.open(path) as image:
        assert (made, image.format, image.size) == (name, kind, size)
    assert_clean(path.read_bytes())
    assert _originals(local) == before


def test_under_a_file_size(local):
    noise = Image.effect_noise((1200, 900), 90).convert("RGB")
    noise.save(local.folder / "noise.jpg", quality=95)
    assert (local.folder / "noise.jpg").stat().st_size > 300_000
    reply = _say(local, "resize noise.jpg under 100KB")
    _confirm(local, reply)
    [path] = _made(local).values()
    assert path.stat().st_size <= 100_000
    assert_clean(path.read_bytes())


def test_several_pictures_at_once(local):
    reply = _say(local, "strip the metadata from beach.jpg, plain.png and Summer Trip 2025.png")
    assert "2 pictures" in reply and "plain.png" in reply and "Your originals stay" in reply
    assert "Saved" in _confirm(local, reply) and list(_made(local)) == ["Summer Trip 2025-clean.png", "beach-clean.jpg"]


@pytest.mark.parametrize(("text", "said"), [
    ("strip the exif from plain.png", "didn't find any location, camera or other hidden details in plain.png"),
    ("resize plain.png to 5000px", "already fits"),
    ("resize beach.jpg", "How small should it be?"),
    ("resize beach.jpg to 200px or 300px", "wasn't sure what size"),
    ("crop beach.jpg", "wasn't sure how to crop it"),
    ("crop beach.jpg to 900 x 900", "400 x 300 px, so I can't crop it"),
    ("crop 200 px off all sides of beach.jpg", "nearly all of it"),
    ("convert beach.jpg to pdf", "JPEG, PNG or WebP"),
    ("convert beach.jpg to gif", "JPEG, PNG or WebP"),
    ("remove the location from beach.jpg but keep the date", "can't keep some hidden details"),
    ("strip the metadata from missing.jpg", "couldn't find a file called missing.jpg"),
    ("strip the metadata from private.jpg", "couldn't find a file called private.jpg"),
    ("strip the location from this photo", "Which picture?"),
    ("convert this HEIC to JPEG", "Which picture?"),
    ("resize this under 1MB", "Which picture?"),
    ("make beach.jpg 2x bigger", "only make pictures smaller"),
])
def test_asks_or_refuses_and_makes_nothing(local, text, said):
    assert said in _say(local, text)
    assert local.gate.get_pending(_CHAT) is None and not _made(local)


def test_outside_the_allowed_folders(local):
    link = local.folder / "link.jpg"
    link.symlink_to(local.tmp / "private.jpg")
    for name in (str(local.tmp / "private.jpg"), "link.jpg"):
        reply = _say(local, f"strip the metadata from {name}")
        assert "need your approval" not in reply and local.gate.get_pending(_CHAT) is None


def test_what_a_picture_says_about_itself(local):
    reply = _say(local, "does beach.jpg have location data?")
    assert "JPEG picture, 400 x 300 px" in reply and "Location: saved in the file" in reply and "Camera: FixtureCam" in reply and "2026-05-01" in reply
    for question in ("is beach.jpg bigger than 1 MB?", "is beach.jpg ok to share or does it show where I live?"):
        assert "Location: saved in the file" in _say(local, question)
    assert "Location: not in the file" in _say(local, "Does plain.png contain any metadata?")


def test_a_file_changed_after_the_question_is_not_used(local):
    reply = _say(local, "strip the metadata from beach.jpg")
    picture(local.folder / "beach.jpg", (200, 200))
    assert "changed since you asked" in _confirm(local, reply) and not _made(local)


def test_turned_off_after_the_question(local, monkeypatch):
    reply = _say(local, "strip the metadata from beach.jpg")
    monkeypatch.setenv(image_toolkit.FLAG, "0")
    _confirm(local, reply)
    assert not _made(local)


def test_never_replaces_a_file(local):
    for expected in (["beach-clean.jpg"], ["beach-clean-2.jpg", "beach-clean.jpg"]):
        _confirm(local, _say(local, "strip the metadata from beach.jpg"))
        assert list(_made(local)) == expected


@pytest.mark.parametrize("sent", [True, False])
def test_sent_in_telegram(local, monkeypatch, sent):
    calls = []

    async def send(chat_id, path):
        calls.append((chat_id, path.name))
        return sent

    monkeypatch.setattr("hearth_nb.file_delivery.send_telegram_file", send)
    payload = {"sources": [{"path": str(local.folder / "beach.jpg"), "sha256": _originals(local)["beach.jpg"], "name": "out.jpg", "before": [400, 300, 5000, "JPEG"]}],
               "edit": {"crop": ["ratio", [1, 1]], "fit": [100, 100], "percent": None, "max_bytes": None, "format": None}, "skipped": [], "telegram": True, "_hearth_chat_id": _CHAT}
    image_toolkit.register_image_executor(local.gate, local.settings.data_dir)
    reply = local.gate._executors[image_toolkit.IMAGE_TOOLKIT_ACTION](payload)
    reply = asyncio.run(reply) if asyncio.iscoroutine(reply) else reply
    assert calls == [(_CHAT, "out.jpg")] and ("Saved and sent out.jpg" in reply if sent else "in Telegram failed" in reply)
    with Image.open(_made(local)["out.jpg"]) as image:
        assert image.size == (100, 100)


@pytest.mark.parametrize("text", [
    "What's in beach.jpg?", "read the text in beach.jpg", "how do I remove exif data from a photo?", "email beach.jpg to Sam",
    "don't strip the metadata from beach.jpg", "resize my expectations", "remind me to crop beach.jpg", "delete beach.jpg",
    "find beach.jpg", "merge lease.pdf and rules.pdf", "show my photos", "remove milk from the list", "What is the location of the party?",
])
def test_leaves_other_turns_alone(text):
    assert image_toolkit._operation(text) is None


def test_flag_off_and_scheduled_runs(local, monkeypatch):
    ctx = SimpleNamespace(user_text="strip the metadata from beach.jpg", user_id=_USER, handler_notes={})
    assert image_toolkit.should_run(ctx)
    monkeypatch.setattr(image_toolkit, "scheduled_run_active", lambda: True)
    assert not image_toolkit.should_run(ctx)
    monkeypatch.setattr(image_toolkit, "scheduled_run_active", lambda: False)
    monkeypatch.delenv(image_toolkit.FLAG)
    assert not image_toolkit.should_run(ctx)


# ---------------------------------------------------------------- the pictures


def _red_corner(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as image:
        rgb = image.convert("RGB")
        near = [(x, y) for x in (3, rgb.width - 4) for y in (3, rgb.height - 4)]
        [(x, y)] = [p for p in near if rgb.getpixel(p)[0] > 200 and rgb.getpixel(p)[1] < 80]
        return x > rgb.width / 2, y > rgb.height / 2


def test_a_turned_photo_is_saved_upright(tmp_path):
    path = picture(tmp_path / "a.jpg", rotate=True)
    assert image_tools.inspect(path).size == (300, 400)
    made = image_tools.make(path, Edit())
    assert made.size == (300, 400) and _red_corner(made.data) == (True, False)


def test_hidden_places_other_than_exif(tmp_path):
    video = picture(tmp_path / "motion.jpg", details=False)
    video.write_bytes(video.read_bytes() + b"SAMPLE-VIDEO" * 50)
    noted = picture(tmp_path / "noted.jpg", details=False, comment=b"SAMPLE-NOTE")
    xmp = picture(tmp_path / "xmp.jpg", details=False, xmp=b"<x:xmpmeta>SAMPLE-NOTE GPSLatitude</x:xmpmeta>")
    text = PngImagePlugin.PngInfo()
    text.add_text("Comment", "SAMPLE-NOTE")
    chunk = picture(tmp_path / "chunk.png", details=False, pnginfo=text)
    webp = picture(tmp_path / "w.webp")
    helper = tmp_path / "helper.jpg"
    first = Image.new("RGB", (100, 80), "red")
    first.save(helper, format="MPO", save_all=True, append_images=[Image.new("RGB", (50, 40), "blue")])
    for path in (video, noted, xmp, chunk, webp, helper):
        assert image_tools.inspect(path).hidden, path.name
        assert_clean(image_tools.make(path, Edit()).data)
    assert image_tools.inspect(xmp).location and image_tools.inspect(webp).location
    assert not image_tools.inspect(picture(tmp_path / "none.jpg", details=False)).hidden


def test_clear_areas(tmp_path):
    path = tmp_path / "clear.png"
    Image.new("RGBA", (60, 60), (255, 0, 0, 0)).save(path)
    kept, filled = image_tools.make(path, Edit()), image_tools.make(path, Edit(format="JPEG"))
    with Image.open(io.BytesIO(kept.data)) as image:
        assert image.mode == "RGBA" and image.getpixel((5, 5))[3] == 0
    with Image.open(io.BytesIO(filled.data)) as image:
        assert filled.filled and min(image.getpixel((5, 5))) > 250


@pytest.mark.parametrize("mode", ["1", "L", "LA", "P", "RGBA", "I;16"])
def test_other_kinds_of_png(tmp_path, mode):
    path = tmp_path / "x.png"
    if mode == "I;16":
        Image.new("I;16", (40, 40), 40000).save(path)
    else:
        Image.new("RGB", (40, 40), "white").convert(mode).save(path)
    with Image.open(io.BytesIO(image_tools.make(path, Edit()).data)) as image:
        value = image.convert("L").getpixel((5, 5))
        assert value == (156 if mode == "I;16" else 255)


def test_a_color_profile_is_applied_before_it_is_dropped(tmp_path):
    path = tmp_path / "lab.jpg"
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    Image.new("RGB", (40, 40), (200, 100, 50)).save(path, quality=100, icc_profile=profile)
    with Image.open(io.BytesIO(image_tools.make(path, Edit()).data)) as image:
        assert all(abs(a - b) <= 4 for a, b in zip(image.getpixel((5, 5)), (200, 100, 50), strict=True))


def test_pictures_that_are_refused(tmp_path, monkeypatch):
    frames = [Image.new("RGB", (40, 40), c) for c in ("red", "blue")]
    frames[0].save(tmp_path / "moving.webp", save_all=True, append_images=frames[1:])
    (tmp_path / "text.jpg").write_text("not a picture")
    gif = tmp_path / "gif.png"
    frames[0].save(gif, format="GIF")
    cut = picture(tmp_path / "cut.jpg")
    cut.write_bytes(cut.read_bytes()[:-900])
    for name, said in (("moving.webp", "animated"), ("text.jpg", "couldn't read"), ("gif.png", "couldn't read"), ("cut.jpg", "damaged")):
        with pytest.raises(ImageToolError, match=said):
            image_tools.make(tmp_path / name, Edit())
    monkeypatch.setattr(image_tools, "MAX_PIXELS", 1000)
    with pytest.raises(ImageToolError, match="too large"):
        image_tools.make(picture(tmp_path / "big.jpg"), Edit())


def test_a_copy_with_details_left_is_not_kept(tmp_path):
    with pytest.raises(ImageToolError, match="still had hidden details"):
        image_tools.check_clean(picture(tmp_path / "a.jpg").read_bytes())
    clean = picture(tmp_path / "b.jpg", details=False).read_bytes()
    image_tools.check_clean(clean)
    with pytest.raises(ImageToolError):
        image_tools.check_clean(clean + b"more")


@pytest.mark.skipif(not shutil.which("sips"), reason="needs macOS sips")
def test_heic(local):
    source = picture(local.tmp / "h.jpg", rotate=True)
    subprocess.run(["/usr/bin/sips", "-s", "format", "heic", str(source), "--out", str(local.folder / "trip.heic")], check=True, capture_output=True)
    assert "HEIC picture, 300 x 400 px" in _say(local, "is there location data in trip.heic?")
    reply = _say(local, "convert trip.heic to jpeg")
    assert "trip.heic as trip.jpg: HEIC to JPEG, 300 x 400 px" in reply
    _confirm(local, reply)
    [path] = _made(local).values()
    assert_clean(path.read_bytes())
    assert _red_corner(path.read_bytes()) == (True, False)


def test_heic_without_sips(tmp_path, monkeypatch):
    monkeypatch.setattr(image_tools, "SIPS", tmp_path / "none")
    path = tmp_path / "a.heic"
    path.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 40)
    with pytest.raises(ImageToolError, match="need macOS"):
        image_tools.inspect(path)
