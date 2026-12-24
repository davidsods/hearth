"""HEA-467: exercise Telegram's CLI lifecycle with a synthetic Ollama transport."""

import asyncio
import importlib
import io
import sys
import unittest
from contextlib import asynccontextmanager, redirect_stderr
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hearth_nb import __main__ as cli
from hearth_nb.ollama_defaults import QWEN4_BASE_MODEL


class TelegramPreloadTests(unittest.TestCase):
    def test_hanging_generate_does_not_block_telegram_and_is_cancelled_at_shutdown(self):
        self.exercise_startup(hangs=True)

    def test_failed_generate_is_reported_while_telegram_starts(self):
        self.exercise_startup(hangs=False)

    def exercise_startup(self, *, hangs):
        requested = asyncio.Event()
        finished = asyncio.Event()
        settings = SimpleNamespace(
            ollama_base_url="http://127.0.0.1:11434/v1",
            ollama_model=QWEN4_BASE_MODEL,
            ollama_keep_alive="30m",
            ollama_preload_on_startup=True,
        )

        class TransportError(Exception):
            pass

        @asynccontextmanager
        async def lifecycle(*args, **kwargs):
            yield
            self.assertTrue(finished.is_set())

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get(self, url):
                self.assert_endpoint(url, "/api/ps")
                return Mock(**{"json.return_value": {"models": []}})

            async def post(self, url, *, json):
                self.assert_endpoint(url, "/api/generate")
                assert json["model"] == QWEN4_BASE_MODEL
                requested.set()
                try:
                    if hangs:
                        await asyncio.Future()
                    raise TransportError("synthetic Ollama failure")
                finally:
                    finished.set()

            @staticmethod
            def assert_endpoint(url, path):
                assert url == f"http://127.0.0.1:11434{path}"

        async def run_bot():
            await requested.wait()
            self.assertEqual(finished.is_set(), not hangs)

        async def warmup():
            return await runtime.preload_ollama_model(settings)

        transport = SimpleNamespace(AsyncClient=FakeClient, HTTPError=TransportError)
        fakes = {
            "httpx": transport,
            "hearth_nb.app": SimpleNamespace(warmup_ollama=warmup),
            "hearth_nb.channels.telegram": SimpleNamespace(run_telegram_bot=run_bot),
            "hearth_nb.cutover": SimpleNamespace(
                MissingTelegramToken=type("MissingTelegramToken", (Exception,), {}),
                assert_nb_may_use_telegram_source=lambda: None,
            ),
            "hearth_nb.egress": SimpleNamespace(maybe_install_egress_hooks=lambda: None),
            "hearth_nb.egress_hosts": SimpleNamespace(TELEGRAM_API_HOSTS=()),
            "hearth_nb.egress_policy": SimpleNamespace(channel_egress_lifecycle=lifecycle),
            "hearth_nb.os_egress": SimpleNamespace(require_os_egress_sandbox_when_enforced=lambda: None),
        }
        run = asyncio.run
        stderr = io.StringIO()
        with patch.dict(sys.modules, fakes), redirect_stderr(stderr):
            runtime = importlib.import_module("hearth_nb.ollama_runtime")
            with (
                patch.object(runtime, "httpx", transport),
                patch.object(sys, "argv", ["hearth_nb", "telegram"]),
                patch.object(asyncio, "run", lambda coro: run(asyncio.wait_for(coro, timeout=2))),
            ):
                cli.main()
        self.assertTrue(requested.is_set())
        self.assertTrue(finished.is_set())
        self.assertEqual("synthetic Ollama failure" in stderr.getvalue(), not hangs)


if __name__ == "__main__":
    unittest.main()
