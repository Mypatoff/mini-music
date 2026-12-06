PREFIX ?= /usr/local
DESTDIR ?=

bindir = $(DESTDIR)$(PREFIX)/bin
appdir = $(DESTDIR)$(PREFIX)/share/applications

install:
	install -Dm755 mini-music.py "$(bindir)/mini-music"
	install -Dm644 mini-music.desktop "$(appdir)/mini-music.desktop"

uninstall:
	rm -f "$(bindir)/mini-music" "$(appdir)/mini-music.desktop"

.PHONY: install uninstall
