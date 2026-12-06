PREFIX ?= /usr/local
DESTDIR ?=

install:
	install -Dm755 mini-music.py $(DESTDIR)$(PREFIX)/bin/mini-music
	install -Dm644 mini-music.desktop $(DESTDIR)$(PREFIX)/share/applications/mini-music.desktop

uninstall:
	rm -f $(DESTDIR)$(PREFIX)/bin/mini-music
	rm -f $(DESTDIR)$(PREFIX)/share/applications/mini-music.desktop

.PHONY: install uninstall
