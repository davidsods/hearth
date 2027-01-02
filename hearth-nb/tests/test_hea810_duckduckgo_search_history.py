"""The search fallback and Mac privacy view share a host-only history."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml
from ddgs.ddgs import DDGS

from hearth_nb.egress_logger import append_egress_record
from hearth_nb.web_search_runtime import SEARCH_ALL_BACKENDS_FAILED_MESSAGE, search_web_sync

_CASE_PATH = (
    Path(__file__).resolve().parents[2]
    / "evals/features/hea810-duckduckgo-search-history.yaml"
)


def _mac_history():
    # Run the same reader command as DaemonManager with a fresh interpreter.
    data = subprocess.check_output([
        sys.executable, "-c",
        "import json; from hearth_nb.egress_logger import read_page_fetch_history; "
        "print(json.dumps(read_page_fetch_history()))",
    ], timeout=10)
    return json.loads(data)


def test_duckduckgo_history_records_completed_gets_with_only_host_time_and_reason(
    tmp_path, monkeypatch
):
    case = yaml.safe_load(_CASE_PATH.read_text(encoding="utf-8"))["cases"][0]["metadata"]
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(_CASE_PATH.parents[2] / "hearth-nb/src"))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_SEARCH_HISTORY_ENABLED", raising=False)
    monkeypatch.delenv("HEARTH_NB_RESEARCH_FIXTURE", raising=False)
    monkeypatch.setenv("HEARTH_NB_TAVILY_ENABLED", "0")
    # Select the existing sandbox branch to avoid starting a tunnel. Both
    # external providers are faked at their client boundaries.
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "1")
    monkeypatch.setattr(DDGS, "text", lambda self, *args, **kwargs: [])

    status = 200
    requests = []

    def duckduckgo(_transport, request):
        requests.append(request)
        if status is None:
            raise httpx.ConnectError("synthetic transport failure", request=request)
        return httpx.Response(
            status,
            headers={"X-Private": case["response_header"]},
            text=(
                f'<a class="result__a" href="{case["result_url"]}">'
                f'{case["response_text"]}</a>'
            ),
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", duckduckgo)
    assert append_egress_record({
        "kind": "tool", "phase": "request", "reason": "fetch_web_page",
        "host": "page.example", "ts": "2026-01-02T08:01:00Z",
    })
    original_log = log.read_text(encoding="utf-8")
    page_rows = [
        {"timestamp": 1767340860, "host": "page.example", "reason": "Opened a web page"}
    ]
    success = "Search results:\n" + case["result_url"]

    assert search_web_sync(case["query"]) == success
    assert log.read_text(encoding="utf-8") == original_log
    assert _mac_history() == page_rows

    monkeypatch.setenv("HEARTH_NB_SEARCH_HISTORY_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED", "0")
    assert search_web_sync(case["query"]) == success
    assert log.read_text(encoding="utf-8") == original_log
    assert _mac_history() == page_rows

    monkeypatch.setenv("HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED", "1")
    assert search_web_sync(case["query"]) == success
    success_log = log.read_text(encoding="utf-8")

    status = 503
    assert search_web_sync(case["query"]) == SEARCH_ALL_BACKENDS_FAILED_MESSAGE
    completed_log = log.read_text(encoding="utf-8")
    completed_rows = _mac_history()

    status = None
    assert search_web_sync(case["query"]) == SEARCH_ALL_BACKENDS_FAILED_MESSAGE
    assert log.read_text(encoding="utf-8") == completed_log
    assert _mac_history() == completed_rows
    assert [(r.method, r.url.host, r.url.params["q"]) for r in requests] == [
        ("GET", case["provider"], case["query"])
    ] * 5

    assert success_log.startswith(original_log)
    assert completed_log.startswith(success_log)
    success_lines = success_log[len(original_log):].splitlines()
    error_lines = completed_log[len(success_log):].splitlines()
    assert len(success_lines) == len(error_lines) == 1
    expected_rows = list(page_rows)
    for line in success_lines + error_lines:
        record = json.loads(line)
        assert record == {
            "kind": "tool", "phase": "request", "reason": "search_web_duckduckgo_html",
            "host": case["provider"], "ts": record["ts"],
        }
        timestamp = datetime.strptime(record["ts"], "%Y-%m-%dT%H:%M:%SZ")
        expected_rows.append({
            "timestamp": int(timestamp.replace(tzinfo=UTC).timestamp()),
            "host": case["provider"],
            "reason": case["reason"],
        })
    assert completed_rows == expected_rows
