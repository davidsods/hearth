# Build vs buy (install runtime)

| Need | Choice | Why |
|------|--------|-----|
| Relocatable Python inside `Hearth.app` | **[python-build-standalone](https://github.com/astral-sh/python-build-standalone)** install-only tarballs | Prebuilt, redistributable, no Xcode/Python install on the tester Mac; same family of artifacts as `uv python install`. |
| Daemon + deps offline in the bundle | **`pip wheel` + `pip download --platform`** wheelhouse | Standard packaging; venv created on first launch from bundled wheels (no editable git checkout). |
| App zip hosting URL | **`HEARTH_DOWNLOAD_BASE`** env / build default | Single switch for public beta host without embedding tokens (HEA-32). |
| Developer editable install | **Existing `git clone` + `pip install -e`** (`HEARTH_INSTALL_MODE=developer`) | Opt-in; not the default stranger path. |
| City abbreviations in web search ("weather in SF") | **Small stdlib alias table** (`place_names.py`), no new dependency | Litecoder (MIT) ships no gazetteer data in its sdist (needs a Who's On First download + heavy deps); geonamescache (MIT) is a ~35 MB wheel without "SF"/"DC"-style aliases. Neither fits an offline bundled daemon (HEA-82). |

We do not embed GitHub tokens, private repo URLs with credentials, or a custom CPython build pipeline.
