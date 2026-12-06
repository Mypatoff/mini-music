#!/usr/bin/env python3
"""mini-music: a tiny MPRIS media controller (GTK4 + libadwaita).

Shows what is playing and in which player, with prev / play-pause / next and
a seek bar. Works with anything that speaks MPRIS: Spotify, Firefox, Chromium,
mpv, VLC, mpd (via mpd-mpris), etc.

It lives in the background and pops up on demand:
  mini-music --toggle      show / hide (bind this to a key)
  mini-music --show|--hide
  mini-music --hidden      start in the background without showing
  mini-music --quit        stop the background instance
  mini-music --corner top-right|top-left|bottom-right|bottom-left
  mini-music --no-hot-corner

Push the mouse into the chosen screen corner and it slides in; move away and
it hides again. On X11 the popup is an override-redirect window (like dunst):
the window manager never tiles it or steals focus.

Keys (when focused): space = play/pause, left/right = previous/next,
Esc or q = hide, Ctrl+Q = quit.
Click the player name to cycle through players when several are running.
"""
import ctypes
import ctypes.util
import hashlib
import os
import sys
import threading
import urllib.request
import warnings
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("GdkX11", "4.0")
    from gi.repository import GdkX11  # noqa: E402
except (ValueError, ImportError):
    GdkX11 = None

# GdkX11.X11Surface.get_xid is flagged deprecated but is the only way to get the XID.
warnings.filterwarnings("ignore", message=".*GdkX11.*")

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
OBJ_PATH = "/org/mpris/MediaPlayer2"
ROOT_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
ART = 128  # album art size in px
WIN_W, WIN_H = 440, 160  # popup size (also used for placement before it is mapped)
EDGE_GAP = 12  # px between the popup and the screen edge
CORNERS = ("top-right", "top-left", "bottom-right", "bottom-left")
HIDE_DELAY = 1200  # ms the pointer may stay away before an auto-hide popup closes
HIDE_SLACK = 48  # px around the popup that still count as "on it"
CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "mini-music"
)

CSS = b"""
window.mini, window.mini.csd { background: #121212; color: #f4f4f4;
                               box-shadow: none; border-radius: 0; margin: 0; }
window.mini decoration { box-shadow: none; border-radius: 0; margin: 0; }
.card { background-color: #121212; }
.art-box { border-radius: 12px; background: rgba(255,255,255,0.07);
           box-shadow: 0 6px 18px rgba(0,0,0,0.55); }
.art-box image.art { border-radius: 12px; }
.title { font-size: 1.2em; font-weight: 700; }
.artist { color: rgba(255,255,255,0.68); }
.time { font-size: 0.78em; color: rgba(255,255,255,0.55);
        font-feature-settings: "tnum"; }
.chip { background: rgba(255,255,255,0.10); color: rgba(255,255,255,0.8);
        border-radius: 99px; padding: 2px 10px; font-size: 0.78em; }
.chip.multi:hover { background: rgba(255,255,255,0.20); }
button.sec { background: transparent; color: rgba(255,255,255,0.85); box-shadow: none;
             border: none; border-radius: 99px; min-width: 34px; min-height: 34px;
             padding: 0; }
button.sec:hover { background: rgba(255,255,255,0.12); }
button.sec:disabled { color: rgba(255,255,255,0.25); }
button.main { background: #ffffff; color: #121212; box-shadow: none; border: none;
              border-radius: 99px; min-width: 42px; min-height: 42px; padding: 0; }
button.main:hover { background: #e4e4e4; }
button.main:disabled { background: rgba(255,255,255,0.25); color: rgba(0,0,0,0.4); }
scale { min-height: 16px; padding: 0; }
scale trough { background: rgba(255,255,255,0.20); min-height: 4px; border-radius: 99px; }
scale highlight { background: #ffffff; border-radius: 99px; }
scale:disabled highlight { background: rgba(255,255,255,0.35); }
scale slider { background: #ffffff; min-width: 12px; min-height: 12px; margin: -4px;
               border-radius: 99px;
               box-shadow: none; border: none; outline: none; opacity: 0;
               transition: opacity 120ms; }
scale:hover slider { opacity: 1; }
tooltip { background: #2a2a2a; color: #f4f4f4; }
"""

DEFAULT_TINT = (70, 70, 80)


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


class XSetWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("background_pixmap", ctypes.c_ulong), ("background_pixel", ctypes.c_ulong),
        ("border_pixmap", ctypes.c_ulong), ("border_pixel", ctypes.c_ulong),
        ("bit_gravity", ctypes.c_int), ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int), ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong), ("save_under", ctypes.c_int),
        ("event_mask", ctypes.c_long), ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int), ("colormap", ctypes.c_ulong),
        ("cursor", ctypes.c_ulong),
    ]


class X11:
    """The few Xlib calls GTK4 can't do: pointer position, positioning, and
    override-redirect (so a window manager like i3 leaves the popup alone)."""

    CW_OVERRIDE_REDIRECT = 1 << 9

    def __init__(self):
        self.ok = False
        lib = ctypes.util.find_library("X11")
        if not lib or GdkX11 is None or not isinstance(Gdk.Display.get_default(), GdkX11.X11Display):
            return
        x = ctypes.CDLL(lib)
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XDefaultRootWindow.restype = ctypes.c_ulong
        x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x.XQueryPointer.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_uint)]
        x.XChangeWindowAttributes.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.POINTER(XSetWindowAttributes)]
        x.XMoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int]
        x.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        x.XFlush.argtypes = [ctypes.c_void_p]
        self.x = x
        self.dpy = x.XOpenDisplay(None)
        if not self.dpy:
            return
        self.root = x.XDefaultRootWindow(self.dpy)
        self.ok = True

    def pointer(self):
        root, child = ctypes.c_ulong(), ctypes.c_ulong()
        rx, ry, wx, wy = (ctypes.c_int() for _ in range(4))
        mask = ctypes.c_uint()
        self.x.XQueryPointer(self.dpy, self.root, ctypes.byref(root), ctypes.byref(child),
                             ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(wx),
                             ctypes.byref(wy), ctypes.byref(mask))
        return rx.value, ry.value

    def set_override_redirect(self, xid):
        attrs = XSetWindowAttributes()
        attrs.override_redirect = 1
        self.x.XChangeWindowAttributes(self.dpy, xid, self.CW_OVERRIDE_REDIRECT,
                                       ctypes.byref(attrs))
        self.x.XFlush(self.dpy)

    def move(self, xid, x, y):
        self.x.XMoveWindow(self.dpy, xid, int(x), int(y))
        self.x.XRaiseWindow(self.dpy, xid)
        self.x.XFlush(self.dpy)

    def focus(self, xid):
        self.x.XSetInputFocus(self.dpy, xid, 2, 0)  # RevertToParent, CurrentTime
        self.x.XFlush(self.dpy)


class MiniMusic(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Mini Music",
                         default_width=440, default_height=-1, resizable=False,
                         decorated=False)  # plain GTK window: no shadow margin, i3 draws the frame
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self.add_css_class("mini")
        self.tint_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), self.tint_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.set_tint(DEFAULT_TINT)
        self.mpris = Mpris()
        self.players = {}
        self.current = None
        self.pinned = False  # user picked a player by hand
        self.art_url = None
        self.art_cache = {}
        self._refresh_source = 0

        self.x11 = X11()
        self.corner = "top-right"
        self.hot_corner = True
        self.shown = False
        self.autohide = False
        self._away_since = None   # monotonic ms when the pointer left the popup
        self._corner_hits = 0     # consecutive polls with the pointer in the corner
        self._armed = True        # re-arm only after the pointer leaves the corner
        self._geom = (0, 0)       # where the popup currently sits (device px)

        self._build_ui()
        self._wire_keys()
        # Closing (Alt+F4, WM) just hides: the background instance keeps running.
        self.connect("close-request", lambda *_: (self.hide_overlay(), True)[1])

        # React instantly to player changes; the timer keeps the position fresh.
        bus = self.mpris.bus
        bus.signal_subscribe(None, PROPS_IFACE, "PropertiesChanged", OBJ_PATH,
                             None, Gio.DBusSignalFlags.NONE, self._on_signal)
        bus.signal_subscribe("org.freedesktop.DBus", "org.freedesktop.DBus",
                             "NameOwnerChanged", None, None,
                             Gio.DBusSignalFlags.NONE, self._on_signal)
        GLib.timeout_add(1000, self._tick)
        GLib.timeout_add(80, self._poll_pointer)
        self.refresh()

    # ---------- UI ----------
    def set_tint(self, rgb):
        """Gradient background tinted by the album art, kept dark for contrast."""
        r, g, b = rgb
        m = max(r, g, b)
        if m > 150:
            r, g, b = (int(c * 150 / m) for c in (r, g, b))
        css = (f".card {{ background-image: linear-gradient(135deg, "
               f"rgba({r},{g},{b},0.75) 0%, rgba(18,18,18,1) 85%); }}")
        if hasattr(self.tint_provider, "load_from_string"):
            self.tint_provider.load_from_string(css)
        else:
            self.tint_provider.load_from_data(css.encode())

    def _build_ui(self):
        # Gtk.Image (not Picture) so the art is pinned to pixel_size instead of
        # growing to the texture's native size.
        self.art_picture = Gtk.Image(pixel_size=ART)
        self.art_picture.add_css_class("art")
        placeholder = Gtk.Image(icon_name="audio-x-generic-symbolic", pixel_size=44,
                                opacity=0.45)
        self.art_stack = Gtk.Stack()
        self.art_stack.add_named(placeholder, "placeholder")
        self.art_stack.add_named(self.art_picture, "art")
        self.art_stack.add_css_class("art-box")
        self.art_stack.set_overflow(Gtk.Overflow.HIDDEN)
        self.art_stack.set_size_request(ART, ART)
        self.art_stack.set_valign(Gtk.Align.CENTER)
        self.art_stack.set_halign(Gtk.Align.START)
        self.art_stack.set_hexpand(False)

        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("title")
        self.artist = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.artist.add_css_class("artist")

        self.where = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, valign=Gtk.Align.CENTER)
        self.where.add_css_class("chip")
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self.cycle_player())
        self.where.add_controller(click)

        self.pos_label = Gtk.Label(label="0:00", xalign=0, width_chars=4)
        self.len_label = Gtk.Label(label="0:00", xalign=1, width_chars=4)
        for lbl in (self.pos_label, self.len_label):
            lbl.add_css_class("time")
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.scale.set_draw_value(False)
        self.scale.set_hexpand(True)
        self.scale.connect("change-value", self._on_seek)

        seek = Gtk.Box(spacing=8)
        seek.append(self.pos_label)
        seek.append(self.scale)
        seek.append(self.len_label)

        self.btn_prev = self._button("media-skip-backward-symbolic", "Previous", "Previous", "sec")
        self.btn_play = self._button("media-playback-start-symbolic", "Play / Pause", "PlayPause", "main")
        self.btn_next = self._button("media-skip-forward-symbolic", "Next", "Next", "sec")
        controls = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        for b in (self.btn_prev, self.btn_play, self.btn_next):
            controls.append(b)

        bottom = Gtk.CenterBox()
        bottom.set_start_widget(controls)
        bottom.set_end_widget(self.where)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text.append(self.title)
        text.append(self.artist)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True,
                       valign=Gtk.Align.CENTER)
        info.append(text)
        info.append(seek)
        info.append(bottom)

        row = Gtk.Box(spacing=16, margin_top=16, margin_bottom=16,
                      margin_start=16, margin_end=18)
        row.append(self.art_stack)
        row.append(info)

        card = Gtk.Box()  # carries the gradient; margins live on the inner row
        card.add_css_class("card")
        card.append(row)

        handle = Gtk.WindowHandle()
        handle.set_child(card)
        self.set_child(handle)

    def _button(self, icon, tip, method, kind):
        b = Gtk.Button(icon_name=icon, tooltip_text=tip)
        b.add_css_class(kind)
        b.connect("clicked", lambda *_: self.send(method))
        return b

    def _wire_keys(self):
        keys = Gtk.EventControllerKey()

        def on_key(_c, keyval, _code, state):
            name = Gdk.keyval_name(keyval)
            if name == "q" and state & Gdk.ModifierType.CONTROL_MASK:
                self.get_application().quit()
            elif name in ("Escape", "q"):
                self.hide_overlay()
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

    # ---------- show / hide ----------
    def _monitors(self):
        """[(x, y, w, h)] in device pixels."""
        out = []
        mons = Gdk.Display.get_default().get_monitors()
        for i in range(mons.get_n_items()):
            m = mons.get_item(i)
            g, f = m.get_geometry(), m.get_scale_factor()
            out.append((g.x * f, g.y * f, g.width * f, g.height * f))
        return out

    def _monitor_at(self, px, py):
        mons = self._monitors()
        for m in mons:
            if m[0] <= px < m[0] + m[2] and m[1] <= py < m[1] + m[3]:
                return m
        return mons[0] if mons else (0, 0, 1920, 1080)

    def _place(self, px, py):
        mx, my, mw, mh = self._monitor_at(px, py)
        x = mx + EDGE_GAP if "left" in self.corner else mx + mw - WIN_W - EDGE_GAP
        y = my + EDGE_GAP if "top" in self.corner else my + mh - WIN_H - EDGE_GAP
        return x, y

    def show_overlay(self, focus=True, autohide=False):
        self.autohide = autohide
        self._away_since = None
        if self.shown:
            return
        self.refresh()
        self.realize()
        xid = None
        surface = self.get_surface()
        if self.x11.ok and GdkX11 and isinstance(surface, GdkX11.X11Surface):
            xid = surface.get_xid()
            px, py = self.x11.pointer()
            self._geom = self._place(px, py)
            self.x11.set_override_redirect(xid)  # must happen while unmapped
            self.x11.move(xid, *self._geom)
        self.shown = True
        self.present()
        if xid:
            # GDK may reposition on map; assert our position (and focus) afterwards.
            def settle():
                self.x11.move(xid, *self._geom)
                if focus:
                    self.x11.focus(xid)
                return False
            GLib.timeout_add(30, settle)
            GLib.timeout_add(150, settle)

    def hide_overlay(self):
        if not self.shown:
            return
        self.shown = False
        self.autohide = False
        self.set_visible(False)

    def toggle(self):
        if self.shown:
            self.hide_overlay()
        else:
            self.show_overlay(focus=True)

    def _poll_pointer(self):
        """Hot-corner reveal and pointer-leave auto-hide (X11 only)."""
        if not self.x11.ok:
            return True
        px, py = self.x11.pointer()
        if self.shown:
            if self.autohide:
                x, y = self._geom
                near = (x - HIDE_SLACK <= px <= x + WIN_W + HIDE_SLACK
                        and y - HIDE_SLACK <= py <= y + WIN_H + HIDE_SLACK)
                now = GLib.get_monotonic_time() // 1000
                if near:
                    self._away_since = None
                elif self._away_since is None:
                    self._away_since = now
                elif now - self._away_since > HIDE_DELAY:
                    self.hide_overlay()
            return True
        if not self.hot_corner:
            return True
        in_corner = self._in_hot_corner(px, py)
        if not in_corner:
            self._armed, self._corner_hits = True, 0
        elif self._armed:
            self._corner_hits += 1
            if self._corner_hits >= 2:  # ~160 ms dwell, ignores accidental flicks
                self._armed = False
                self.show_overlay(focus=False, autohide=True)
        return True

    def _in_hot_corner(self, px, py):
        mons = self._monitors()
        if not mons:
            return False
        left = min(m[0] for m in mons)
        top = min(m[1] for m in mons)
        right = max(m[0] + m[2] for m in mons) - 1
        bottom = max(m[1] + m[3] for m in mons) - 1
        cx = left if "left" in self.corner else right
        cy = top if "top" in self.corner else bottom
        return abs(px - cx) <= 1 and abs(py - cy) <= 1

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
        if self.shown:
            self.refresh()
        return False

    def _tick(self):
        if self.shown:  # no need to poll players while hidden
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
            self.where.set_visible(False)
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
        self.where.set_visible(True)
        if n > 1:
            idx = list(self.players).index(self.current) + 1
            where += f"  ·  {idx}/{n}"
            self.where.add_css_class("multi")
            self.where.set_tooltip_text("Click to switch player")
        else:
            self.where.remove_css_class("multi")
            self.where.set_tooltip_text(None)
        self.where.set_label(where)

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
            self.set_tint(DEFAULT_TINT)
            return
        hit = self.art_cache.get(url)
        if hit:
            self._show_art(*hit)
            return
        self.art_stack.set_visible_child_name("placeholder")
        self.set_tint(DEFAULT_TINT)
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

    @staticmethod
    def _average_color(data):
        """Average colour of an image (1x1 area-average downscale)."""
        try:
            loader = GdkPixbuf.PixbufLoader()
            loader.write(data)
            loader.close()
            px = loader.get_pixbuf().scale_simple(1, 1, GdkPixbuf.InterpType.HYPER)
            r, g, b = px.get_pixels()[:3]
            return (r, g, b)
        except (GLib.Error, AttributeError):
            return DEFAULT_TINT

    def _art_loaded(self, url, data):
        try:
            tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
        except GLib.Error:
            return False
        color = self._average_color(data)
        self.art_cache[url] = (tex, color)
        if url == self.art_url:
            self._show_art(tex, color)
        return False

    def _show_art(self, tex, color):
        self.art_picture.set_from_paintable(tex)
        self.art_stack.set_visible_child_name("art")
        self.set_tint(color)


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id="org.local.MiniMusic",
                         flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.win = None
        N, S = GLib.OptionArg.NONE, GLib.OptionArg.STRING
        for name, arg, desc in (
            ("toggle", N, "Show the popup, or hide it if it is showing"),
            ("show", N, "Show the popup"),
            ("hide", N, "Hide the popup"),
            ("hidden", N, "Start in the background without showing the popup"),
            ("quit", N, "Stop the background instance"),
            ("corner", S, "Popup / hot corner: " + ", ".join(CORNERS) + " (default top-right)"),
            ("no-hot-corner", N, "Do not reveal the popup when the mouse hits the corner"),
        ):
            self.add_main_option(name, 0, GLib.OptionFlags.NONE, arg, desc,
                                 "CORNER" if arg == S else None)

    def do_command_line(self, cmd):
        opts = cmd.get_options_dict()
        has = opts.contains
        corner = opts.lookup_value("corner", None)
        if corner is not None and corner.get_string() not in CORNERS:
            cmd.printerr(f"mini-music: --corner must be one of: {', '.join(CORNERS)}\n")
            return 2

        first = self.win is None
        if first:
            if has("quit"):
                return 0
            css = Gtk.CssProvider()
            css.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            self.win = MiniMusic(self)
            self.hold()  # keep running in the background while the popup is hidden

        win = self.win
        if corner is not None:
            win.corner = corner.get_string()
        if has("no-hot-corner"):
            win.hot_corner = False

        if has("quit"):
            self.quit()
        elif has("hide"):
            win.hide_overlay()
        elif has("toggle"):
            win.toggle()
        elif has("show"):
            win.show_overlay(focus=True)
        elif not (first and has("hidden")):
            win.show_overlay(focus=True)  # plain launch (or launcher click) shows it
        return 0


if __name__ == "__main__":
    GLib.set_prgname("mini-music")
    sys.exit(App().run(sys.argv))
