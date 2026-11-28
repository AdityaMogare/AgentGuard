# AgentGuard shortcuts. PYTHON defaults to `python`; e.g. `make demo PYTHON=venv/bin/python`.
PYTHON ?= python

.PHONY: demo demo-step test eval scenarios

demo:        ## Guided walkthrough, straight through (writes .agentguard/walkthrough/)
	$(PYTHON) scripts/walkthrough.py --auto

demo-step:   ## Guided walkthrough, pausing between acts
	$(PYTHON) scripts/walkthrough.py

test:        ## Every test suite + the explanation-accuracy eval
	PYTHON=$(PYTHON) scripts/test_all.sh

eval:        ## Explanation-accuracy eval only
	SPLUNK_MOCK=1 $(PYTHON) -m seer.eval

scenarios:   ## Regenerate ground-truth scenario fixtures
	$(PYTHON) fixtures/build_scenarios.py
