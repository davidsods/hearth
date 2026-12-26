# License audit (HEA-61)

Hearth (`davidsods/hearth`) is **proprietary / closed source** — see [`LICENSE`](../LICENSE). This document lists **runtime** third-party components shipped with or required to run the distributed product, with licenses verified from package metadata or upstream license files as of **2026-12-03**. Anything not directly verified is marked **needs check**.

**Automated CI check** (direct + transitive runtime installs, [`pip-licenses`](https://pypi.org/project/pip-licenses/) **5.x**, MIT + policy script):

```bash
bash scripts/license-check-all.sh   # hearth-daemon + hearth-nb (HEA-123)
bash scripts/license-check.sh        # hearth-daemon only
```

**Allowlist** (per dependency, after OR/AND parsing): MIT, Apache-2.0, BSD, ISC, PSF, MPL-2.0, CNRI-Python. **LGPL** only for named exceptions in [`license-exceptions.yml`](license-exceptions.yml) (`python-telegram-bot`, `chardet`). Fail on **GPL**, **AGPL**, **SSPL**, or **UNKNOWN** unless listed there with a one-line reason (e.g. `sigstore-models` recorded as MIT; `dulwich` as elected Apache-2.0).

| LGPL exception | License | Reason |
|----------------|---------|--------|
| **chardet** (hearth-nb, transitive) | **LGPL-2.1+** (PyPI) | Documented in `license-exceptions.yml`: transitive via nanobot-ai; no GPL/AGPL rule |
| **python-telegram-bot** (hearth-daemon **22.5**; hearth-nb **22.8** in `requirements.hashes.lock`, HEA-135) | **LGPL-3.0-only** (PyPI) | Named exception in `license-exceptions.yml`; same allowlist entry as the daemon Telegram channel — see summary table |

**Regenerate Python wheelhouse metadata** (same versions as [`pyproject.toml`](../pyproject.toml)):

```bash
pip install --target /tmp/hearth-lic-audit \
  pydantic-ai==2.77.0 pydantic-evals==2.77.0 pydantic-settings==2.16.3 \
  python-dotenv==1.2.4 httpx==0.28.1 python-telegram-bot==22.5 \
  APScheduler==3.11.3 dateparser==1.5.1 ddgs==9.16.1 trafilatura==2.4.0 \
  simpleeval==1.0.8 Pint==0.24.4 pypdf==7.2.0 python-docx==1.2.0 \
  opentelemetry-sdk==1.45.3
# Then read License / License-Expression from each *.dist-info/METADATA
```

Attributions for distributions belong in [`NOTICE`](../NOTICE).

---

## Summary — flagged licenses

| Component | License (verified source) | Why it matters |
|-----------|---------------------------|----------------|
| **python-telegram-bot** 22.5 (daemon) / **22.8** (hearth-nb, HEA-135) | **LGPL-3.0-only** (PyPI `license_expression`) | Named LGPL exception (with **chardet** on hearth-nb). Copyleft on **library** code; obligations if you redistribute a modified LGPL library or combine in ways that trigger LGPL redistribution terms. Typical pip use in a private venv / bundled wheels needs legal review for your distribution shape. |
| **Llama 3.2** (default Ollama model) | **Llama 3.2 Community License** ([Meta](https://www.llama.com/llama3_2/license/)) | Not OSI “open source”; **use and redistribution conditions** (attribution, acceptable use, commercial MAU threshold). Hearth does not ship weights; users pull via `ollama pull`. |
| **regex** (pydantic-ai transitive) | **Apache-2.0 AND CNRI-Python** (wheel METADATA) | CNRI-Python has **notice** requirements on redistribution. |
| **certifi** (transitive) | **MPL-2.0** (wheel METADATA) | Weak copyleft for **file-level** changes only; usually low risk when unmodified. |
| **cryptography** (transitive) | **Apache-2.0 OR BSD-3-Clause** (wheel METADATA) | Dual-licensed; comply with one chosen license’s notice terms. |
| All other audited Python wheels in the bundle set | Permissive (MIT, BSD, Apache-2.0, ISC, Unlicense, etc.) | Standard **preserve copyright / license notice** on redistribution. |

---

## Python — direct dependencies (`pyproject.toml`)

| Package | Version | License | Verified from | Obligations (summary) |
|---------|---------|---------|---------------|------------------------|
| pydantic-ai | 2.77.0 | MIT | PyPI `license_expression` | MIT notice |
| pydantic-evals | 2.77.0 | MIT | wheel METADATA | MIT notice |
| pydantic-settings | 2.16.3 | MIT | wheel METADATA | MIT notice |
| python-dotenv | 1.2.4 | BSD-3-Clause | wheel METADATA | BSD notice |
| httpx | 0.28.1 | BSD-3-Clause | wheel METADATA | BSD notice |
| python-telegram-bot | 22.5 | **LGPL-3.0-only** | PyPI `license_expression` | LGPL compliance if redistributing library / derivative of library — **needs check** for bundled `.app` layout |
| APScheduler | 3.11.3 | MIT | PyPI | MIT notice |
| dateparser | 1.5.1 | BSD-3-Clause | PyPI | BSD notice. Bumped from 1.2.2 so htmldate (trafilatura) and reminders can share one pin. |
| ddgs | 9.16.1 | MIT | PyPI | MIT notice. Web search backend (HEA-72). |
| trafilatura | 2.4.0 | Apache-2.0 | PyPI | Apache notice. Only article extractor (HEA-72). |
| simpleeval | 1.0.8 | MIT | PyPI / GitHub `pyproject.toml` | MIT notice. Arithmetic only; no functions or names passed in (HEA-79). |
| Pint | 0.24.4 | BSD-3-Clause | PyPI / upstream LICENSE | BSD notice. Transitive flexparser (BSD-3-Clause), flexcache (BSD), platformdirs (MIT). |
| pypdfium2 (hearth-nb) | 5.15.2 | BSD-3-Clause OR Apache-2.0, bundles PDFium (BSD-3-Clause / Apache-2.0) | wheel METADATA (2026-12-26) | BSD and Apache notices; the wheel ships the notices of PDFium's own parts. FreeType is used under its FTL option. Not PyMuPDF (AGPL). |
| pypdf | 7.2.0 | BSD-3-Clause | PyPI `License-Expression` (2026-12-04) | BSD notice. PDF text only. Not PyMuPDF (AGPL). |
| python-docx | 1.2.0 | MIT | PyPI `License-Expression` (2026-12-04) | MIT notice. Word (.docx) text. Pulls lxml (BSD-3-Clause) and typing_extensions (PSF-2.0). |
| opentelemetry-sdk | 1.45.3 | Apache-2.0 | wheel METADATA (`License-Expression`) | Apache-2.0 notice; used for local-only turn tracing (HEA-77), no network exporter. Already a transitive of pydantic-ai; now a direct pin. |
| llm-context-budget | 0.1.0 | MIT | wheel `License` + `licenses/LICENSE` | MIT notice. Packs chat history (recent turns verbatim, older turns summarized). No runtime dependencies. |

---

## Python — bundled transitives (`Hearth.app` wheelhouse)

Release packaging ([`package-bundled-daemon.sh`](../scripts/package-bundled-daemon.sh)) installs **all** dependencies of the packages above into `Contents/Resources/hearth-daemon/wheels/`. A full `pip install --target` at the pinned versions resolved **95** distributions (2026-12-03). All were classified from wheel `METADATA` except where noted **needs check**.

### Representative stack (not exhaustive)

| Package | Version | License |
|---------|---------|---------|
| pydantic | 2.14.4 | MIT |
| pydantic_core | 2.50.5 | MIT |
| pydantic-ai-slim | 2.77.0 | MIT |
| pydantic-graph | 2.77.0 | MIT |
| openai | 3.62.2 | Apache-2.0 |
| anthropic | 2.16.0 | Apache-2.0 |
| google-genai | 2.34.0 | Apache-2.0 |
| google-auth | 2.63.2 | Apache-2.0 |
| starlette | 1.10.0 | BSD-3-Clause |
| uvicorn | 0.55.0 | BSD-3-Clause |
| mcp | 2.3.0 | MIT |
| fastmcp-slim | 4.2.6 | Apache-2.0 |
| opentelemetry-* | various | Apache-2.0 |
| requests | 2.34.2 | Apache-2.0 |
| PyYAML | 6.0.4 | MIT |
| tiktoken | 0.14.0 | MIT (see full text in METADATA) |
| regex | 2026.12.2 | Apache-2.0 AND CNRI-Python |
| certifi | 2026.11.20 | MPL-2.0 |
| courlan | 1.5.0 | Apache-2.0 |
| htmldate | 1.11.0 | Apache-2.0 |
| charset-normalizer | 3.5.3 | MIT |
| urllib3 | 2.8.0 | MIT |
| lxml | 6.2.1 | BSD-3-Clause |
| primp | 2.0.2 | MIT |
| click | 8.5.1 | BSD-3-Clause |

Packages with **needs check** in METADATA (missing `License` field): `exceptiongroup`, `markdown-it-py`, `mdurl`, `prompt_toolkit`, `wcwidth` — confirm from upstream repos before release.

Complete machine-generated list (2026-12-03): see agent audit attachment in HEA-61 PR or re-run the regenerate command above.

---

## Bundled interpreter — python-build-standalone

| Component | Role | License |
|-----------|------|---------|
| **python-build-standalone** CPython 3.12 install-only tarballs | Embedded relocatable Python in `Hearth.app` | **needs check** — upstream ships root [`LICENSE`](https://github.com/astral-sh/python-build-standalone/blob/main/LICENSE) plus per-component files (`LICENSE.cpython.txt`, OpenSSL, ncurses, etc.). Ship the **license bundle from the exact release tarball** used in the build (`HEARTH_PYTHON_BUILD_STANDALONE_RELEASE`, default `20250205` in `package-bundled-daemon.sh`). |

CPython itself is **PSF License** in upstream artifacts; third-party libs in the standalone build add **multiple permissive notices** (see `python-licenses.rst` in that repo).

---

## macOS app — Swift / Apple

| Component | Role | License |
|-----------|------|---------|
| **HearthApp** (Swift) | Menu bar app, daemon lifecycle | Proprietary (Hearth) |
| **Apple SDKs** (SwiftUI, AppKit, …) | System frameworks | Apple Apple SDK / Xcode license — not redistributed |
| **Sparkle** 2.6.4 | Auto-update (planned; SPM **not** linked yet) | **MIT** — [Sparkle `LICENSE`](https://github.com/sparkle-project/Sparkle/blob/2.6.4/LICENSE) (includes embedded **bsdiff** BSD-style, **sais-lite**, **ed25519**, etc.) |
| **`scripts/tg/*.swift`** | Mac verify helpers (`swiftc` on tester Mac) | Proprietary (Hearth); no SPM deps |

CI downloads Sparkle binaries for **appcast signing** only ([`macos-app-release.yml`](../.github/workflows/macos-app-release.yml)); they are **not** yet embedded in shipped `Hearth.app`.

---

## Inference stack (user-installed, referenced by product)

| Component | Role | License | Verified from |
|-----------|------|---------|---------------|
| **Ollama** | Local model server; `hearth-daemon` calls OpenAI-compatible API | **MIT** | [ollama/ollama `LICENSE`](https://github.com/ollama/ollama/blob/main/LICENSE) |
| **llama3.2** (default `HEARTH_OLLAMA_MODEL`) | Model weights pulled by user (`ollama pull llama3.2`) | **Llama 3.2 Community License** | [Meta license text](https://www.llama.com/llama3_2/license/) |

### Llama 3.2 — product obligations (non-exhaustive)

From Meta’s Llama 3.2 Community License (read the full agreement before shipping):

- Comply with the **Acceptable Use Policy** (incorporated by reference).
- If you **distribute** Llama Materials or certain derivative products, provide the **license copy**, **“Built with Llama”** attribution where required, and retain the **NOTICE** text specified in §1.b.iii.
- **>700M MAU** commercial threshold requires a separate Meta license (unlikely for Hearth beta; still note for scale).

Hearth **does not** vendor model weights in the git repo or `.app`; users download via Ollama. Documentation still references `llama3.2` as the default.

---

## Not shipped in the product (build / dev only)

| Component | License | Notes |
|-----------|---------|-------|
| **pytest**, **pytest-asyncio** | MIT (typical) | **needs check** — dev extra only |
| **pytest-timeout** 2.x | **MIT** | Dev extra only. Default per-test timeout (HEA-204). |
| **hatchling** | MIT (typical) | **needs check** — build backend only |
| **shellcheck** (CI) | GPL-3.0 | CI runner only, not distributed |
| **Telethon** 1.46.0 | **MIT** ([upstream LICENSE](https://codeberg.org/Lonami/Telethon/src/branch/v1/LICENSE)) | Optional `roundtrip` extra only. Live user-client for `scripts/telegram_roundtrip.py`. Not installed into `Hearth.app`. Direct deps **pyaes** (MIT) and **rsa** (Apache-2.0). Optional **cryptg** is not required and is not listed. |
| **Pyrogram**, **Hydrogram** | LGPL-3.0 | Considered as MTProto user clients and **not** used. |

---

## Release checklist (legal)

1. Refresh this audit when `pyproject.toml` dependencies or `HEARTH_PYTHON_BUILD_STANDALONE_RELEASE` changes.
2. Update [`NOTICE`](../NOTICE) with any new **attribution strings** required by flagged components.
3. Include **third-party license files** inside release artifacts where required (LGPL, python-build-standalone bundle, Sparkle when linked).
4. Do **not** paste full license texts here unless copied verbatim from upstream; link to source files instead.
---

## Considered, not adopted — place-name resolution (HEA-82)

No dependency added. Litecoder 0.3.2 (MIT) and geonamescache 3.0.2 (MIT) were evaluated for expanding city abbreviations in web search and rejected (no bundled data / ~35 MB and no abbreviation aliases). `src/hearth_daemon/place_names.py` is a small first-party alias table.
