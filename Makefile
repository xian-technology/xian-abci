UV ?= uv

.DEFAULT_GOAL := help

.PHONY: help sync validate run-abci run-dashboard configure-node export-state

help:
	@printf "Available targets:\n"
	@printf "  %-18s %s\n" "sync" "Install the development environment with uv"
	@printf "  %-18s %s\n" "validate" "Run the Python and Rust release checks"
	@printf "  %-18s %s\n" "run-abci" "Run the Malachite application with ARGS='--malachite-home DIR --socket PATH'"
	@printf "  %-18s %s\n" "run-dashboard" "Run the optional dashboard service"
	@printf "  %-18s %s\n" "configure-node" "Run xian-configure-node with ARGS='...'"
	@printf "  %-18s %s\n" "export-state" "Run xian-export-state with ARGS='...'"

sync:
	$(UV) sync --group dev

validate:
	./scripts/validate-release.sh

run-abci:
	$(UV) run xian-abci $(ARGS)

run-dashboard:
	$(UV) run xian-dashboard

configure-node:
	$(UV) run xian-configure-node $(ARGS)

export-state:
	$(UV) run xian-export-state $(ARGS)
