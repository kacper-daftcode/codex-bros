PYTHON ?= python3

.PHONY: test check

test:
	$(PYTHON) -m unittest discover -s tests -v

check: test
	$(PYTHON) -m py_compile src/gateway_proxy.py src/configure_gateway.py
