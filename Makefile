.DEFAULT_GOAL := run

ifeq ($(OS),Windows_NT)
PYTHON ?= python
else
PYTHON ?= python3
endif
VENV ?= .venv
ARGS ?=

.PHONY: run install dev check complexity test test-fast test-changed test-repeat test-profile test-browser coverage
run test-changed test-repeat:
	@$(PYTHON) scripts/dev.py --venv "$(VENV)" $@ $(ARGS)

install dev check complexity test test-fast test-profile test-browser coverage:
	@$(PYTHON) scripts/dev.py --venv "$(VENV)" $@

.PHONY: deploy release rollback
export VERSION
deploy release rollback:
	$(PYTHON) -m scripts.release $@
