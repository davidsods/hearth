# Build vs buy (install runtime)

| Need | Choice | Why |
|------|--------|-----|
| Relocatable Python inside `Hearth.app` | **[python-build-standalone](https://github.com/astral-sh/python-build-standalone)** install-only tarballs | Prebuilt, redistributable, no Xcode/Python install on the tester Mac; same family of artifacts as `uv python install`. |
| Daemon + deps offline in the bundle | **`pip wheel` + `pip download --platform`** wheelhouse | Standard packaging; venv created on first launch from bundled wheels (no editable git checkout). |
| App zip hosting URL | **`HEARTH_DOWNLOAD_BASE`** env / build default | Single switch for public beta host without embedding tokens (HEA-32). |
| Developer editable install | **Existing `git clone` + `pip install -e`** (`HEARTH_INSTALL_MODE=developer`) | Opt-in; not the default stranger path. |
| City abbreviations in web search ("weather in SF") | **Small stdlib alias table** (`place_names.py`), no new dependency | Litecoder (MIT) ships no gazetteer data in its sdist (needs a Who's On First download + heavy deps); geonamescache (MIT) is a ~35 MB wheel without "SF"/"DC"-style aliases. Neither fits an offline bundled daemon (HEA-82). |

We do not embed GitHub tokens, private repo URLs with credentials, or a custom CPython build pipeline.

## Web and document Q&A (HEA-72)

| Need | Choice | Why |
|------|--------|-----|
| Web search | **ddgs 9.16.1** (MIT) | Issue reuse target. HTML scrapers stay as the fallback when a caller injects an httpx client (hermetic tests) or when ddgs returns nothing. SearXNG is AGPL and is not used. |
| Article text | **trafilatura 2.4.0** (Apache-2.0) | Only extractor. readability-lxml and newspaper would be a second extractor. The stdlib tag stripper runs only when trafilatura returns nothing. |
| Dates in extracted pages | **dateparser 1.5.1** (BSD-3-Clause), bumped from 1.2.2 | trafilatura's htmldate 1.11 requires dateparser ≥1.4.3. Reminder parsing uses the same `dateparser.parse` API. |
| Citations and injection | none | ragcite, piragi, awresearch, and rag-citation cite ids or pull embedding models. unplug-ai redacts incompletely and wraps text in a random id. Hearth appends title + URL in code and drops injection lines. |
