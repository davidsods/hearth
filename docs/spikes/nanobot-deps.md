# Spike: co-install `hearth[dev]` with `nanobot-ai==0.4.2` (HEA-130)

Phase 0 dependency study for **Hearth on nanobot**. Builds on [HEA-121](nanobot.md) (optional `[nanobot]` extra on branch `cursor/hea-121-nanobot-engine-30cb`, PR #120). This spike does **not** change `pyproject.toml` pins — it records what a single eval venv needs.

**Environment:** Linux cloud agent VM, Python **3.12.3**, `virtualenv` for throwaway venvs (`python3 -m venv` unavailable — no `python3.12-venv` deb). Reproduce with:

```bash
python3 -m virtualenv /tmp/hearth-nanobot-spike
source /tmp/hearth-nanobot-spike/bin/activate
pip install -U pip
```

## 1. One venv: does it work?

| Question | Answer |
|----------|--------|
| Can pip resolve `hearth[dev]` + `nanobot-ai==0.4.2` in one shot? | **No.** `pip install -e ".[dev,nanobot]"` fails with `ResolutionImpossible` on **`pypdf`**. |
| Can they live in one venv with a two-step install? | **Yes.** Install Hearth first, then nanobot; pip completes but **`pip check` fails** until `pypdf` pins agree. |
| Do tests pass in that co-install venv? | **694 passed, 3 failed** (`python -m pytest --tb=short -q`, 2026-12-05). Failures are **not** nanobot-related: nested `python3 -m venv` in `tests/test_license_check.py` and `tests/test_bundled_install.py` (same `ensurepip` / `python3.12-venv` gap on this VM). Product tests, including PDF extraction (`tests/ -k pdf`, 2 passed), succeed with **`pypdf==6.21.4`**. |
| Mac Ollama evals | **Not run here.** `reliability-telegram-documents` on `llama3.2` (and the rest of the HEA-121 eval matrix) still belongs on the Mac per [nanobot.md](nanobot.md). |

### Why `pypdf` conflicts

| Package | `pypdf` requirement |
|---------|---------------------|
| `hearth-daemon` (today) | `pypdf==7.2.0` (`pyproject.toml`) |
| `nanobot-ai==0.4.2` | `pypdf>=6.21.3,<7.0.0` ([upstream `pyproject.toml`](https://github.com/HKUDS/nanobot/blob/v0.4.2/pyproject.toml)) |

Nanobot caps below 7.0 across `documents` / `pdf` extras as well. There is **no published `nanobot-ai` 0.4.x** that allows `pypdf` 7.x, so pip cannot satisfy both strict pins in one resolve.

**Runtime note:** Forcing `pypdf==7.2.0` after installing nanobot leaves `pip check` complaining (`nanobot-ai requires pypdf<7`) but **694 pytest passes** still occurred in this spike (same 3 venv-test failures). Hearth’s PDF path uses stable `pypdf` APIs (`PdfReader` / `PdfWriter`); 6.21.4 is the newest version in nanobot’s allowed range.

### Minimal pin recommendation (when we choose one shared eval venv)

To get **`pip check` clean** and **`pip install -e ".[dev,nanobot]"` one-shot success**:

```toml
# pyproject.toml — recommendation only (not applied in HEA-130)
pypdf==6.21.4   # was 7.2.0; matches nanobot-ai==0.4.2 upper bound
```

**Two-step workaround** (no Hearth pin change yet):

```bash
pip install -e ".[dev]"
pip install "nanobot-ai==0.4.2"
# Installs pypdf 6.21.4; pip check: hearth-daemon wants 7.2.0
```

**Eval-only policy (status quo):** Keep nanobot in a **throwaway** venv; do not install `[nanobot]` into the daemon / app wheelhouse (`scripts/package-bundled-daemon.sh`).

### Other version moves when nanobot is added (same venv)

Pip upgrades/downgrades shared dependencies; only **`pypdf`** triggers an explicit `hearth-daemon` metadata conflict. Observed changes after `pip install nanobot-ai==0.4.2` on top of `hearth[dev]`:

| Package | `hearth[dev]` alone | After nanobot |
|---------|---------------------|---------------|
| `pypdf` | 7.2.0 | 6.21.4 |
| `mcp` | 2.3.0 (via `fastmcp-slim` / `pydantic-ai`) | 1.30.0 (nanobot bound `<2`) |
| `anthropic` | 2.17.0 | 0.125.0 (nanobot `>=0.100,<1`) |
| `websockets` | 17.4 | 16.1.1 (nanobot `<17`) |
| `rich` | 15.0.0 | 14.3.4 (nanobot `>=14,<15`) |

`pip check` reported **only** the `pypdf` mismatch in this spike; pytest still passed. Revisit if we wire nanobot into the main daemon venv (MCP / CLI stack).

## 2. License table — distributions nanobot adds to `hearth[dev]`

Set definition: packages present after `pip install -e ".[dev]"` + `nanobot-ai==0.4.2` but **not** in `pip freeze` after `pip install -e ".[dev]"` alone (45 names), plus version swaps above. Licenses from **`pip-licenses`** on the co-install venv (2026-12-05), with wheel/README cross-check where metadata is empty.

**Policy read:** No **AGPL** package and no **GPL-only** package in this set. **LGPL** and **Apache OR GPL-2.0** dual licenses match the HEA-121 audit ([nanobot.md](nanobot.md), [`docs/LICENSES.md`](../LICENSES.md)).

| Package | Version | License | Flag / note |
|---------|---------|---------|-------------|
| aiohappyeyeballs | 2.7.1 | PSF-2.0 | |
| aiohttp | 3.14.5 | Apache-2.0 AND MIT | |
| aiosignal | 1.4.0 | Apache-2.0 | |
| annotated-doc | 0.0.7 | MIT | |
| chardet | 5.2.0 | LGPL-2.1-or-later | **LGPL** — same class as existing `python-telegram-bot` |
| croniter | 6.2.4 | MIT | |
| cssselect | 1.3.0 | BSD | |
| defusedxml | 0.7.1 | PSFL | |
| dulwich | 1.2.22 | Apache-2.0 OR GPL-2.0-or-later | **Dual** — elect Apache-2.0 for product use |
| et_xmlfile | 2.0.0 | MIT | |
| filelock | 4.3.3 | MIT | |
| frozenlist | 1.8.0 | Apache-2.0 | |
| httpx-sse | 0.4.3 | MIT | |
| id | 1.6.1 | Apache-2.0 | |
| Jinja2 | 3.1.6 | BSD | |
| json-repair | 0.64.10 | MIT | PyPI name `json_repair` |
| loguru | 0.8.0 | MIT | |
| lxml_html_clean | 0.4.7 | BSD-3-Clause | |
| MarkupSafe | 3.0.4 | BSD-3-Clause | |
| nanobot-ai | 0.4.2 | MIT | |
| oauth-cli-kit | 0.1.6 | MIT | |
| openpyxl | 3.1.5 | MIT | |
| pillow | 13.0.0 | MIT-CMU | |
| propcache | 0.5.4 | Apache-2.0 | |
| pyOpenSSL | 26.5.1 | Apache-2.0 | |
| python-pptx | 1.0.2 | MIT | |
| qrcode | 8.2 | BSD | Stale “Proprietary” classifier on PyPI; license field is BSD |
| questionary | 2.1.1 | MIT | |
| RapidFuzz | 3.14.7 | MIT | |
| readability-lxml | 0.9 | Apache-2.0 | |
| rfc3161-client | 1.0.9 | Apache-2.0 | |
| rfc8785 | 0.1.4 | Apache-2.0 | |
| securesystemslib | 1.6.0 | MIT | |
| setproctitle | 1.3.8 | BSD-3-Clause | |
| shellingham | 1.5.4 | ISC | |
| sigstore | 4.5.0 | Apache-2.0 | |
| sigstore-models | 0.0.6 | MIT | **Metadata UNKNOWN**; wheel `LICENSE` is MIT |
| sigstore-rekor-types | 0.0.18 | Apache-2.0 | |
| socksio | 1.0.0 | MIT | |
| tuf | 7.0.1 | Apache-2.0 OR MIT | |
| typer | 0.29.3 | MIT | |
| watchfiles | 1.3.0 | MIT | |
| xlsxwriter | 3.3.5 | BSD-2-Clause | |
| yarl | 1.25.1 | Apache-2.0 | |
| multidict | 7.2.1 | Apache-2.0 | |

PyMuPDF (AGPL) appears only under nanobot’s **`dev`** extra and was **not** pulled by `nanobot-ai==0.4.2` alone.

## 3. Bundle size estimate (`site-packages`)

Measured with `du -sb …/site-packages` on the same VM:

| Install | Bytes | Approx. |
|---------|-------|---------|
| `pip install -e ".[dev]"` | 274,155,174 | 261 MiB |
| Above + `nanobot-ai==0.4.2` (co-install) | 514,918,348 | 491 MiB |
| **Delta (nanobot extra in one venv)** | **240,763,174** | **~230 MiB** |

Reference: isolated `pip install nanobot-ai==0.4.2` only (no Hearth) was **~408 MiB** — nanobot shares many transitive wheels with Hearth.

## 4. Summary for Phase 0

1. **One eval venv is feasible** with a **`pypdf==6.21.4`** pin on the Hearth side (or a two-step install and accepted `pip check` noise until then).
2. **Licenses** introduced by the extra are acceptable under repo policy; flag **LGPL (`chardet`)** and **dual Apache/GPL (`dulwich`)** like HEA-121.
3. **~230 MiB** extra under `site-packages` if we ever bundle nanobot alongside the daemon — still exclude from `Hearth.app` unless product explicitly opts in.
4. **pytest** in the co-install venv matches main aside from venv-creation tests on this Linux image; **Ollama document evals** remain Mac-only.