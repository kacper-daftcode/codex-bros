PYTHON ?= python3

.PHONY: test check

test:
	$(PYTHON) -m unittest discover -s tests -v

check: test
	$(PYTHON) -m py_compile src/gateway_proxy.py src/configure_gateway.py src/build_catalog.py
	$(PYTHON) -c 'import json, sys; [json.load(open(path)) for path in sys.argv[1:]]' templates/*.json
	$(PYTHON) -c 'import sys, tomllib; [tomllib.load(open(path, "rb")) for path in sys.argv[1:]]' templates/*.toml.example
	$(PYTHON) -c 'import plistlib, sys; [plistlib.load(open(path, "rb")) for path in sys.argv[1:]]' templates/*.plist
