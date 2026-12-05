# Spike: nanobot as an eval engine (HEA-121)

Experimental only. The daemon and `Hearth.app` stay on PydanticAI. Nothing here turns the engine on.

Pin: [HKUDS/nanobot](https://github.com/HKUDS/nanobot) **v0.4.2** (`0dc8679`), PyPI `nanobot-ai==0.4.2`, **MIT**. Install with `pip install 'hearth-daemon[nanobot]'` (or `pip install -e ".[nanobot]"`). That extra is not in `project.dependencies`. `scripts/package-bundled-daemon.sh` only vendors those, so the app bundle does not include nanobot.

Select it for one eval process:

```bash
python -m hearth_daemon.eval --engine nanobot --dataset evals/default.yaml --repeat 5 --seed 42
# or: HEARTH_EVAL_ENGINE=nanobot ./scripts/hearth-eval.sh --dataset evals/default.yaml --repeat 5 --seed 42
```

Default is `pydantic`. Unset the env var and omit `--engine` to stay on the current agent.

## Can it hide tools per turn? Yes, by swapping the registry

Hearth hides tools with `turn_policy` plus `PrepareTools` (`advertised_tool_names_for_profile`). Nanobot has no per-turn allowlist on `AgentRunSpec`. The model sees whatever `ToolRegistry.get_definitions()` returns (`nanobot/agent/tools/registry.py`, `get_definitions`), and the runner sends that list (`nanobot/agent/runner.py`, `tools=spec.tools.get_definitions()`). `register` / `unregister` change the set. MCP `enabled_tools` is server config, not a user turn.

The adapter builds a **new registry every turn** from the same Hearth allowlist the PydanticAI path uses. A `tool_profile=none` turn sends no tools. This is not a built-in nanobot policy; it is the registry being per run.

## Can action_verify see tool results before the reply is sent? Yes

`after_execute_tool` runs with the tool result before the next model round (`nanobot/agent/hook.py`, `nanobot/agent/tools/execution.py`). `finalize_content` can replace the candidate final text before the runner accepts it (`nanobot/agent/runner.py`). `after_run` sees `final_content` before `AgentRunner.run` returns, but writing the hook context does not change the returned result. `AgentLoop` publishes the outbound message only after the runner returns (`_prepare_outbound`).

The adapter records each result in `after_execute_tool` and calls `verify_claimed_actions` inside `finalize_content`, so a false "I sent the email" is replaced before `nanobot_chat` returns. `ConversationService` still verifies again before it stores the reply. Hermetic test: `tests/test_nanobot_engine.py`.

## Does it call the network on its own?

Not from `AgentRunner` or the CLI. Update checks live in the web UI and the updater (`nanobot/webui/version_check.py`, `nanobot/release_feed.py`): HTTPS to `pypi.org` and `raw.githubusercontent.com`. They are not on the agent loop. Langfuse runs only if `LANGFUSE_SECRET_KEY` is set **and** the optional `langfuse` extra is installed (`openai_compat_provider.py`). If `api_base` is omitted, the OpenAI-compatible provider defaults to `https://api.openai.com/v1`. Built-in web, shell, and MCP tools would make their own calls; this adapter does not register them. It only wraps Hearth tools, and it refuses a non-local API base.

Leave the web UI off, leave `LANGFUSE_SECRET_KEY` unset, and do not install `nanobot[langfuse]`. Inference should be localhost Ollama only (`HEARTH_OLLAMA_BASE_URL`, default `http://127.0.0.1:11434/v1`). While a Mac run is in progress, unexpected destinations are anything other than that local port.

## License

`nanobot-ai` 0.4.2 is MIT. A clean `pip install nanobot-ai==0.4.2` resolved 107 distributions (2026-12-04). No AGPL and no GPL-only package. PyMuPDF (AGPL) is only in nanobot's `dev` extra and was not installed.

Not plain MIT/Apache/BSD:

| Package | Version | License | Note |
|---------|---------|---------|------|
| dulwich | 1.2.22 | Apache-2.0 OR GPL-2.0-or-later | Dual license. This spike elects Apache-2.0. |
| chardet | 5.2.0 | LGPL-2.1-or-later | Same class as python-telegram-bot, already in the daemon. Not in the app bundle via this extra. |
| certifi | 2026.11.20 | MPL-2.0 | Already on the Hearth transitive list. |
| sigstore-models | 0.0.6 | MIT | Wheel `LICENSE` is MIT. `pip-licenses` prints UNKNOWN because METADATA has no License field. |
| qrcode | 8.2 | BSD | PyPI also has a stale "Other/Proprietary" classifier. License field is BSD. |

Co-install into a venv that already has Hearth **downgrades pins**: `pypdf` 7.2.0 to 6.21.4 (`nanobot-ai` requires `pypdf>=6.21.3,<7`), and it can move `httpx`, `websockets`, `mcp`, and `anthropic`. Use a throwaway venv. Do not install the extra into the daemon environment.

The full name/version/license list is in the HEA-121 PR body.

## Mac eval numbers (Pip fills this in)

Go: pass rate within about 2 points of `main` on the same model, and no unexpected outbound network calls.

Run from a **throwaway** venv, repeat 5, seed 42, `--mode full-agent`, on `llama3.2` and `gpt-oss:20b`. Compare to the same commands on `main` without `--engine nanobot`.

```bash
python3 -m venv /tmp/hearth-nanobot
source /tmp/hearth-nanobot/bin/activate
pip install -U pip
pip install -e ".[nanobot]"
export HEARTH_OLLAMA_MODEL=llama3.2   # then gpt-oss:20b

python -m hearth_daemon.eval --engine nanobot --dataset evals/default.yaml --repeat 5 --seed 42 --mode full-agent
python -m hearth_daemon.eval --engine nanobot --dataset evals/tool-call-accuracy.yaml --repeat 5 --seed 42 --mode full-agent
python -m hearth_daemon.eval --engine nanobot --dataset evals/reliability-telegram-tools.yaml --repeat 5 --seed 42 --mode full-agent
python -m hearth_daemon.eval --engine nanobot --dataset evals/reliability-telegram-documents.yaml --repeat 5 --seed 42 --mode full-agent
```

| Dataset | Model | main pass | nanobot pass | delta (points) | unexpected network |
|---------|-------|-----------|--------------|----------------|--------------------|
| default | llama3.2 | | | | |
| default | gpt-oss:20b | | | | |
| tool-call-accuracy | llama3.2 | | | | |
| tool-call-accuracy | gpt-oss:20b | | | | |
| telegram-tools | llama3.2 | | | | |
| telegram-tools | gpt-oss:20b | | | | |
| documents | llama3.2 | | | | |
| documents | gpt-oss:20b | | | | |

Documents row is `evals/reliability-telegram-documents.yaml`. Telegram-tools row is `evals/reliability-telegram-tools.yaml`.

**Go / no-go:** pending Mac numbers. Code findings do not block the experiment: per-turn tool hiding works by registry, the verifier can run before the reply is returned, and the runner does not phone home when the web UI, Langfuse, and remote API base are left off. The pypdf pin clash means this extra must not land in the daemon venv.
