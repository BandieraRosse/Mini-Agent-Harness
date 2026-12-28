.DEFAULT_GOAL := run

ifeq ($(OS),Windows_NT)
PYTHON ?= python
else
PYTHON ?= python3
endif
VENV ?= .venv
ARGS ?=

.PHONY: run install dev check check-full audit check-docs complexity test test-fast test-full test-changed test-repeat test-profile test-browser coverage
run check check-full audit test test-fast test-full test-changed test-repeat:
	@$(PYTHON) scripts/dev.py --venv "$(VENV)" $@ $(ARGS)

install dev complexity check-docs test-profile test-browser coverage:
	@$(PYTHON) scripts/dev.py --venv "$(VENV)" $@

.PHONY: deploy release rollback
export VERSION
deploy release rollback:
	$(PYTHON) -m scripts.release $@ $(if $(filter 1,$(VERIFY)),--verify)
