# AgentGuard shortcuts.
#   make setup       create ./venv (Python >= 3.10) and install everything
#   make demo-step   guided walkthrough, pausing between acts
# Targets use ./venv when it exists; override with `make demo PYTHON=/path/to/python`.

# Newest Python >= 3.10 on PATH or in Homebrew (Django 5 needs 3.10+).
BOOTSTRAP_PYTHON ?= $(firstword $(foreach v,3.14 3.13 3.12 3.11 3.10,$(shell command -v python$(v) 2>/dev/null || ls /opt/homebrew/bin/python$(v) /usr/local/bin/python$(v) 2>/dev/null)))
PYTHON ?= $(if $(wildcard venv/bin/python),venv/bin/python,python3)

.PHONY: setup demo demo-step test eval scenarios check-python

setup:       ## Create ./venv and install the backend, SDK and demo requirements
	@test -n "$(BOOTSTRAP_PYTHON)" || { echo "Need Python >= 3.10 (e.g. brew install python@3.12)"; exit 1; }
	$(BOOTSTRAP_PYTHON) -m venv venv
	venv/bin/python -m pip install -q --upgrade pip
	venv/bin/python -m pip install -q -r requirements.txt
	venv/bin/python -m pip install -q -e sdk/
	@echo "Ready. Try: make demo-step"

check-python:
	@$(PYTHON) -c "import django" 2>/dev/null || { echo "$(PYTHON) can't import Django. Run 'make setup' first (or pass PYTHON=...)."; exit 1; }

demo: check-python        ## Guided walkthrough, straight through (writes .agentguard/walkthrough/)
	$(PYTHON) scripts/walkthrough.py --auto

demo-step: check-python   ## Guided walkthrough, pausing between acts
	$(PYTHON) scripts/walkthrough.py

test: check-python        ## Every test suite + the explanation-accuracy eval
	PYTHON=$(PYTHON) scripts/test_all.sh

eval:        ## Explanation-accuracy eval only
	SPLUNK_MOCK=1 $(PYTHON) -m seer.eval

scenarios:   ## Regenerate ground-truth scenario fixtures
	$(PYTHON) fixtures/build_scenarios.py
