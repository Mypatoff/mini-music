# Maintainer: Mypatoff
pkgname=mini-music-git
pkgver=r1.0000000
pkgrel=1
pkgdesc='Tiny MPRIS media controller (now playing, play/pause, next, previous)'
arch=('any')
url='https://github.com/Mypatoff/mini-music'
license=('unknown')
depends=('python' 'python-gobject' 'gtk4' 'libadwaita')
makedepends=('git')
provides=('mini-music')
conflicts=('mini-music')
source=("git+$url.git")
sha256sums=('SKIP')

pkgver() {
  cd mini-music
  printf "r%s.%s" "$(git rev-list --count HEAD)" "$(git rev-parse --short HEAD)"
}

package() {
  cd mini-music
  make PREFIX=/usr DESTDIR="$pkgdir" install
}
