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

## Run from source

```
./mini-music.py
```

Keys: `space` play/pause, `←`/`→` previous/next, `Esc` or `q` quit. If several players are running, click the player name to switch.

## i3

New windows are tiled by default; to float it:

```
for_window [class="mini-music"] floating enable, resize set 440 150, move position center
bindsym $mod+m exec mini-music
```
