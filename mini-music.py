#!/usr/bin/env python3
"""mini-music: a tiny MPRIS media controller (GTK4 + libadwaita).

Shows what is playing and in which player, with prev / play-pause / next and
a seek bar. Works with anything that speaks MPRIS: Spotify, Firefox, Chromium,
mpv, VLC, mpd (via mpd-mpris), etc.

Keys: space = play/pause, left/right = previous/next, Esc or q = quit.
Click the player name to cycle through players when several are running.
"""
import hashlib
import os
import sys
import threading
import urllib.request
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
OBJ_PATH = "/org/mpris/MediaPlayer2"
ROOT_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "mini-music"
)

CSS = b"""
.art { border-radius: 10px; }
.art-box { border-radius: 10px; background: alpha(currentColor, 0.08); }
.where { font-size: 0.85em; }
.where-multi:hover { text-decoration: underline; }
.time { font-size: 0.8em; font-feature-settings: "tnum"; }
scale trough { min-height: 4px; }
"""


def fmt_time(us):
    s = max(0, int(us // 1_000_000))
    return f"{s // 60}:{s % 60:02d}"


class Mpris:
    """Thin synchronous-with-timeout wrapper around the session bus."""

    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._identity = {}

    def _call(self, name, path, iface, method, args, reply):
        return self.bus.call_sync(
            name, path, iface, method, args, GLib.VariantType(reply) if reply else None,
            Gio.DBusCallFlags.NONE, 250, None,
        )

    def player_names(self):
        try:
            r = self._call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                           "org.freedesktop.DBus", "ListNames", None, "(as)")
        except GLib.Error:
            return []
        return [n for n in r.unpack()[0] if n.startswith(MPRIS_PREFIX)]

    def props(self, name, iface=PLAYER_IFACE):
        try:
            r = self._call(name, OBJ_PATH, PROPS_IFACE, "GetAll",
                           GLib.Variant("(s)", (iface,)), "(a{sv})")
            return r.unpack()[0]
        except GLib.Error:
            return None

    def identity(self, name):
        if name not in self._identity:
            p = self.props(name, ROOT_IFACE) or {}
            fallback = name[len(MPRIS_PREFIX):].split(".instance")[0].title()
            self._identity[name] = p.get("Identity") or fallback
        return self._identity[name]

    def command(self, name, method):
        self.bus.call(name, OBJ_PATH, PLAYER_IFACE, method, None, None,
                      Gio.DBusCallFlags.NONE, -1, None, None)

    def set_position(self, name, track_id, pos_us):
        self.bus.call(name, OBJ_PATH, PLAYER_IFACE, "SetPosition",
                      GLib.Variant("(ox)", (track_id, int(pos_us))), None,
                      Gio.DBusCallFlags.NONE, -1, None, None)


class MiniMusic(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Mini Music",
                         default_width=440, default_height=150, resizable=False)
        self.mpris = Mpris()
        self.players = {}
        self.current = None
        self.pinned = False  # user picked a player by hand
        self.art_url = None
        self.art_cache = {}
        self._refresh_source = 0

        self._build_ui()
        self._wire_keys()

        # React instantly to player changes; the timer keeps the position fresh.
        bus = self.mpris.bus
        bus.signal_subscribe(None, PROPS_IFACE, "PropertiesChanged", OBJ_PATH,
                             None, Gio.DBusSignalFlags.NONE, self._on_signal)
        bus.signal_subscribe("org.freedesktop.DBus", "org.freedesktop.DBus",
                             "NameOwnerChanged", None, None,
                             Gio.DBusSignalFlags.NONE, self._on_signal)
        GLib.timeout_add(1000, self._tick)
        self.refresh()

    # ---------- UI ----------
    def _build_ui(self):
        # Gtk.Image (not Picture) so the art is pinned to pixel_size instead of
        # growing to the texture's native size.
        self.art_picture = Gtk.Image(pixel_size=110)
        self.art_picture.add_css_class("art")
        placeholder = Gtk.Image(icon_name="audio-x-generic-symbolic", pixel_size=40,
                                opacity=0.5)
        self.art_stack = Gtk.Stack()
        self.art_stack.add_named(placeholder, "placeholder")
        self.art_stack.add_named(self.art_picture, "art")
        self.art_stack.add_css_class("art-box")
        self.art_stack.set_overflow(Gtk.Overflow.HIDDEN)
        self.art_stack.set_size_request(110, 110)
        self.art_stack.set_valign(Gtk.Align.CENTER)
        self.art_stack.set_halign(Gtk.Align.START)
        self.art_stack.set_hexpand(False)

        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("title-4")
        self.artist = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.artist.add_css_class("dim-label")
        self.where = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.where.add_css_class("where")
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self.cycle_player())
        self.where.add_controller(click)

        self.pos_label = Gtk.Label(label="0:00", xalign=0)
        self.len_label = Gtk.Label(label="0:00", xalign=1)
        for lbl in (self.pos_label, self.len_label):
            lbl.add_css_class("time")
            lbl.add_css_class("dim-label")
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.scale.set_draw_value(False)
        self.scale.set_hexpand(True)
        self.scale.connect("change-value", self._on_seek)

        seek = Gtk.Box(spacing=8)
        seek.append(self.pos_label)
        seek.append(self.scale)
        seek.append(self.len_label)

        self.btn_prev = self._button("media-skip-backward-symbolic", "Previous", "Previous")
        self.btn_play = self._button("media-playback-start-symbolic", "Play / Pause", "PlayPause")
        self.btn_next = self._button("media-skip-forward-symbolic", "Next", "Next")
        self.btn_play.add_css_class("suggested-action")
        self.btn_play.add_css_class("circular")
        controls = Gtk.Box(spacing=6, halign=Gtk.Align.START)
        for b in (self.btn_prev, self.btn_play, self.btn_next):
            controls.append(b)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        info.append(self.title)
        info.append(self.artist)
        info.append(self.where)
        info.append(seek)
        info.append(controls)

        row = Gtk.Box(spacing=14, margin_top=12, margin_bottom=12,
                      margin_start=12, margin_end=14)
        row.append(self.art_stack)
        row.append(info)

        handle = Gtk.WindowHandle()
        handle.set_child(row)
        self.set_content(handle)

    def _button(self, icon, tip, method):
        b = Gtk.Button(icon_name=icon, tooltip_text=tip)
        b.connect("clicked", lambda *_: self.send(method))
        return b

    def _wire_keys(self):
        keys = Gtk.EventControllerKey()

        def on_key(_c, keyval, _code, _state):
            name = Gdk.keyval_name(keyval)
            if name in ("Escape", "q"):
                self.close()
            elif name == "space":
                self.send("PlayPause")
            elif name == "Right":
                self.send("Next")
            elif name == "Left":
                self.send("Previous")
            else:
                return False
            return True

        keys.connect("key-pressed", on_key)
        self.add_controller(keys)

    # ---------- behaviour ----------
    def send(self, method):
        if self.current:
            self.mpris.command(self.current, method)
            self._schedule_refresh()

    def cycle_player(self):
        names = list(self.players)
        if len(names) < 2 or self.current not in names:
            return
        self.current = names[(names.index(self.current) + 1) % len(names)]
        self.pinned = True
        self.render()

    def _on_seek(self, _scale, _scroll, value):
        p = self.players.get(self.current)
        if p:
            track = p.get("Metadata", {}).get("mpris:trackid")
            if track:
                self.mpris.set_position(self.current, track, value * 1_000_000)
        return False  # let the slider move

    def _on_signal(self, *_args):
        self._schedule_refresh()

    def _schedule_refresh(self):
        if not self._refresh_source:
            self._refresh_source = GLib.timeout_add(60, self._deferred_refresh)

    def _deferred_refresh(self):
        self._refresh_source = 0
        self.refresh()
        return False

    def _tick(self):
        self.refresh()
        return True

    def refresh(self):
        players = {}
        for name in self.mpris.player_names():
            p = self.mpris.props(name)
            if p is not None:
                players[name] = p
        self.players = players

        if self.current not in players:
            self.current, self.pinned = None, False
        if not self.pinned:
            cur = players.get(self.current)
            if cur is None or cur.get("PlaybackStatus") != "Playing":
                playing = [n for n, p in players.items()
                           if p.get("PlaybackStatus") == "Playing"]
                if playing:
                    self.current = playing[0]
                elif self.current is None and players:
                    self.current = next(iter(players))
        self.render()

    def render(self):
        p = self.players.get(self.current)
        if not p:
            self.title.set_label("Nothing playing")
            self.artist.set_label("Start a player and it will show up here")
            self.where.set_label("")
            self.pos_label.set_label("0:00")
            self.len_label.set_label("0:00")
            self.scale.set_sensitive(False)
            self.scale.set_value(0)
            for b in (self.btn_prev, self.btn_play, self.btn_next):
                b.set_sensitive(False)
            self.btn_play.set_icon_name("media-playback-start-symbolic")
            self._set_art(None)
            return

        meta = p.get("Metadata", {})
        status = p.get("PlaybackStatus", "Stopped")
        artists = meta.get("xesam:artist") or []
        if isinstance(artists, str):
            artists = [artists]
        album = meta.get("xesam:album")
        sub = ", ".join(artists)
        if album:
            sub = f"{sub} · {album}" if sub else album

        self.title.set_label(meta.get("xesam:title") or "Unknown title")
        self.artist.set_label(sub or "Unknown artist")

        glyph = {"Playing": "▶", "Paused": "⏸"}.get(status, "■")
        where = f"{glyph}  {self.mpris.identity(self.current)}"
        n = len(self.players)
        if n > 1:
            idx = list(self.players).index(self.current) + 1
            where += f"   ({idx}/{n} players — click to switch)"
        self.where.set_label(where)
        if n > 1:
            self.where.add_css_class("where-multi")
        else:
            self.where.remove_css_class("where-multi")

        can_control = p.get("CanControl", True)
        self.btn_prev.set_sensitive(can_control and p.get("CanGoPrevious", True))
        self.btn_next.set_sensitive(can_control and p.get("CanGoNext", True))
        self.btn_play.set_sensitive(can_control)
        self.btn_play.set_icon_name(
            "media-playback-pause-symbolic" if status == "Playing"
            else "media-playback-start-symbolic")

        length = int(meta.get("mpris:length") or 0)
        pos = int(p.get("Position") or 0)
        self.pos_label.set_label(fmt_time(pos))
        self.len_label.set_label(fmt_time(length) if length else "–:––")
        seekable = bool(length) and p.get("CanSeek", False) and bool(meta.get("mpris:trackid"))
        self.scale.set_sensitive(seekable)
        self.scale.set_range(0, max(1, length / 1_000_000))
        self.scale.set_value(min(pos, length) / 1_000_000 if length else 0)

        self._set_art(meta.get("mpris:artUrl"))

    # ---------- album art ----------
    def _set_art(self, url):
        if url == self.art_url:
            return
        self.art_url = url
        if not url:
            self.art_stack.set_visible_child_name("placeholder")
            return
        tex = self.art_cache.get(url)
        if tex:
            self._show_art(tex)
            return
        self.art_stack.set_visible_child_name("placeholder")
        threading.Thread(target=self._load_art, args=(url,), daemon=True).start()

    def _load_art(self, url):
        try:
            parsed = urlparse(url)
            if parsed.scheme == "file":
                data = open(unquote(parsed.path), "rb").read()
            elif parsed.scheme in ("http", "https"):
                os.makedirs(CACHE_DIR, exist_ok=True)
                cached = os.path.join(CACHE_DIR, hashlib.sha1(url.encode()).hexdigest())
                if os.path.exists(cached):
                    data = open(cached, "rb").read()
                else:
                    req = urllib.request.Request(url, headers={"User-Agent": "mini-music"})
                    data = urllib.request.urlopen(req, timeout=5).read(8_000_000)
                    with open(cached, "wb") as f:
                        f.write(data)
            else:
                return
            GLib.idle_add(self._art_loaded, url, data)
        except Exception as e:  # noqa: BLE001 - art is best-effort
            print(f"art load failed: {e}", file=sys.stderr)

    def _art_loaded(self, url, data):
        try:
            tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
        except GLib.Error:
            return False
        self.art_cache[url] = tex
        if url == self.art_url:
            self._show_art(tex)
        return False

    def _show_art(self, tex):
        self.art_picture.set_from_paintable(tex)
        self.art_stack.set_visible_child_name("art")


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id="org.local.MiniMusic",
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_activate(self):
        win = self.props.active_window
        if not win:
            css = Gtk.CssProvider()
            css.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            win = MiniMusic(self)
        win.present()


if __name__ == "__main__":
    GLib.set_prgname("mini-music")
    sys.exit(App().run(sys.argv))
