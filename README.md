# mini-music

A tiny media controller for Linux. Shows what's playing, which player it's playing in, and gives you previous / play-pause / next and a seek bar.

Works with anything that speaks MPRIS over D-Bus (Spotify, Brave, Firefox, mpv, VLC, ...). No `playerctl` needed.

## Requirements (Arch)

```
sudo pacman -S python python-gobject gtk4 libadwaita
```

## Install

Arch (builds a package from this repo, installs deps for you):

```
git clone https://github.com/Mypatoff/mini-music.git
cd mini-music
makepkg -si
```

Any distro:

```
sudo make install            # to /usr/local; PREFIX=~/.local for a user install (no sudo)
sudo make uninstall
```

Then run `mini-music`, or find "Mini Music" in your launcher.

## Usage

mini-music runs in the background and pops up when you want it:

| What | How |
|---|---|
| Show / hide | `mini-music --toggle` (bind it to a key) |
| Reveal by mouse | push the pointer into the top-right screen corner; it hides again when you move away |
| Hide | `Esc`, `q`, or `mini-music --hide` |
| Quit the background instance | `Ctrl+Q` or `mini-music --quit` |

Other flags: `--show`, `--hidden` (start without showing), `--corner top-right|top-left|bottom-right|bottom-left`, `--no-hot-corner`.

Keys while it has focus: `space` play/pause, `←`/`→` previous/next. If several players are running, click the player name to switch.

On X11 the popup is an override-redirect window (the same trick dunst uses), so your window manager never tiles it, never steals focus, and it needs no config rules. The hot corner and positioning are X11-only for now; on Wayland the `--toggle` command still works and your compositor places the window.

### i3

```
exec --no-startup-id mini-music --hidden
bindsym $mod+m exec mini-music --toggle
```

## Run from source

```
./mini-music.py --toggle
```
