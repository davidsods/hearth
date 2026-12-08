# HEA-94 live Telegram round trips. CASES selects evals/roundtrip/<name>.yaml.
# smoke = fast (~2 min on M-series Mac); full = nightly breadth. REPEATS defaults
# to the suite YAML repeats, then 5. The report is outside the repo (mode 0600).
# Does not update eval baselines.

# Use the interpreter that has the roundtrip extra. Prefer the checkout venv,
# then the installed app venv, unless PYTHON is set.
ifeq ($(origin PYTHON), undefined)
PYTHON := $(shell if [ -x .venv/bin/python ]; then echo .venv/bin/python; elif [ -x "$$HOME/Library/Application Support/Hearth/venv/bin/python" ]; then printf '%s\n' "$$HOME/Library/Application Support/Hearth/venv/bin/python"; else echo python3; fi)
endif
CASES ?= smoke
REPEATS ?= 5
TARGET ?= old
REPORT ?= $(HOME)/.hearth/roundtrip-report.json
NB_PYTHON ?= .venv-hearth-nb/bin/python

.PHONY: eval-smoke eval-postmerge eval-nightly
eval-smoke:
	"$(PYTHON)" scripts/eval-tier.py smoke

eval-postmerge:
	"$(NB_PYTHON)" scripts/eval-tier.py postmerge

eval-nightly:
	"$(PYTHON)" scripts/eval-tier.py nightly

.PHONY: roundtrip
roundtrip:
	PYTHONPATH=src:hearth-nb/src "$(PYTHON)" scripts/telegram_roundtrip.py run \
		--cases "$(CASES)" \
		--repeats "$(REPEATS)" \
		--target "$(TARGET)" \
		--report "$(REPORT)"
