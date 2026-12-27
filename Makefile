PREFIX ?= /usr/local
BINDIR = $(DESTDIR)$(PREFIX)/bin

install: omentop.py
	install -Dm755 omentop.py $(BINDIR)/omentop

uninstall:
	rm -f $(BINDIR)/omentop

check:
	python3 -m py_compile omentop.py
	ruff check omentop.py
	ty check omentop.py

.PHONY: install uninstall check
