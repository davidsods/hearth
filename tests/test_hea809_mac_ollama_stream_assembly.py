"""Drive ordinary Mac chat with synthetic Ollama responses from the HEA-809 eval."""

import yaml

from test_hea559_stop_reply import ROOT, run_workspace_check
from test_hea559_stop_reply import pytestmark as pytestmark
from test_hea559_stop_reply import stop_reply_checks as stop_reply_checks


def test_hea809_mac_guards_completed_ollama_stream(stop_reply_checks, tmp_path):
    dataset = ROOT / "evals/features/hea809-mac-ollama-stream-assembly.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    run_workspace_check(stop_reply_checks, tmp_path, {
        "prompt": case["inputs"]["prompt"], **case["metadata"],
    }, "ollama-stream")
