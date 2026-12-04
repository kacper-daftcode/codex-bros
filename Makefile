PYTHON ?= python3
SHELL_SCRIPTS ?= devhost/devhost devhost/remote/remote-setup.sh

.PHONY: test check

test:
	$(PYTHON) -m unittest discover -s tests -v

check: test
	$(PYTHON) -m py_compile src/gateway_proxy.py src/configure_gateway.py src/build_catalog.py devhost/remote/devhost_merge.py devhost/remote/devhost_host.py
	$(PYTHON) -c 'import json, sys; [json.load(open(path)) for path in sys.argv[1:]]' templates/*.json devhost/*.json devhost/remote/*.json
	$(PYTHON) -c 'import sys, tomllib; [tomllib.load(open(path, "rb")) for path in sys.argv[1:]]' templates/*.toml.example
	$(PYTHON) -c 'import plistlib, sys; [plistlib.load(open(path, "rb")) for path in sys.argv[1:]]' templates/*.plist
	for script in $(SHELL_SCRIPTS); do bash -n "$$script" || exit 1; done
	@if command -v shellcheck >/dev/null 2>&1; then shellcheck $(SHELL_SCRIPTS); else echo "shellcheck not installed; skipped"; fi
