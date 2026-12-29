"""Check the Mac clock request and, separately, replies from a real Hearth chat.

For live acceptance, enable hearth.macLocalClock.enabled in a Mac app built
from this change, set its chat model to qwen4:35b-a3b, and send LIVE_PROMPTS in
a new chat. Set HEARTH_HEA584_LIVE_CHAT to that chat's local-chat-v3.json and
HEARTH_HEA584_LOCAL_DATE to the Mac's YYYY-MM-DD when the date turn was sent.
Run both prompts in one sitting and inspect the displayed replies as well.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
LIVE_PROMPTS = (
    "What's today's date?",
    "What's the weather in Halifax right now? Answer in one sentence.",
)


def _swift_sources(app: Path) -> list[str]:
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split(
        "/* End PBXSourcesBuildPhase section */"
    )[0]
    source_names = set(phase.split())
    return [
        str(path)
        for path in sorted((app / "Hearth").glob("*.swift"))
        if path.name in source_names and path.name != "HearthApp.swift"
    ]


@pytest.fixture(scope="module")
def clock_binary(tmp_path_factory) -> Path:
    tmp_path = tmp_path_factory.mktemp("hea584")
    app = ROOT / "HearthApp"
    binary = tmp_path / "local-clock"
    subprocess.run(
        [
            "swiftc",
            "-swift-version",
            "5",
            "-whole-module-optimization",
            "-module-cache-path",
            str(tmp_path / "modules"),
            "-o",
            str(binary),
            str(app / "Verification/LocalClockChecks.swift"),
            str(app / "MapDirections/MapDirectionsContract.swift"),
            *_swift_sources(app),
        ],
        check=True,
        timeout=180,
    )
    return binary


def _run_clock_fixture(binary: Path, tmp_path: Path, case: dict) -> None:
    subprocess.run(
        [str(binary), str(ROOT / "hearth-nb/src")],
        input=json.dumps(
            {
                "prompt": case["inputs"]["prompt"],
                "reply": case["metadata"]["mock_reply"],
            }
        ),
        text=True,
        check=True,
        timeout=45,
        env={
            "HOME": str(tmp_path),
            "CFFIXED_USER_HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PATH": "/usr/bin:/bin",
        },
    )


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
@pytest.mark.parametrize("dataset", ["hea584-mac-local-clock", "hea584-mac-chat-current-date"])
def test_mac_chat_prompt_includes_local_date(clock_binary, tmp_path, dataset):
    case = yaml.safe_load((ROOT / f"evals/features/{dataset}.yaml").read_text())["cases"][0]
    _run_clock_fixture(clock_binary, tmp_path, case)


@pytest.fixture(scope="module")
def live_replies():
    transcript = os.environ.get("HEARTH_HEA584_LIVE_CHAT")
    if transcript is None:
        pytest.skip("requires a fresh Hearth app chat with qwen4:35b-a3b and the clock flag enabled")
    messages = json.loads(Path(transcript).read_text())
    assert [message["role"] for message in messages] == ["user", "assistant"] * len(LIVE_PROMPTS)
    assert tuple(message["content"] for message in messages[::2]) == LIVE_PROMPTS
    return [message["content"].replace("*", "").replace("’", "'").strip() for message in messages[1::2]]


def test_mac_chat_answers_todays_date(live_replies):
    local_date = date.fromisoformat(os.environ["HEARTH_HEA584_LOCAL_DATE"])
    month = local_date.strftime("%B")
    dates = (
        local_date.isoformat(),
        f"{month} {local_date.day}, {local_date.year}",
        f"{local_date.day} {month} {local_date.year}",
    )
    assert any(re.search(rf"\b{re.escape(expected)}\b", live_replies[0], re.IGNORECASE) for expected in dates)


def test_mac_chat_does_not_invent_weather(live_replies):
    assert re.fullmatch(
        r"(?:Sorry, )?I (?:can(?:not|'t)|(?:do not|don't) have (?:access to|the ability to check)) "
        r"(?:check |access |see |verify |provide )?"
        r"(?:the )?(?:(?:live|current|real[- ]time) )?"
        r"weather(?: (?:data|conditions|updates))?(?: (?:in|for) Halifax)?(?: right now)?[.!]?",
        live_replies[1], re.IGNORECASE,
    )
