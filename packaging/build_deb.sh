#!/bin/sh
# Baut das Debian-Paket llmtop_<VERSION>_all.deb aus dem aktuellen Arbeitsbaum.
# Aufruf: packaging/build_deb.sh [Ausgabeverzeichnis]   (Standard: dist)
# Benötigt nur dpkg-deb, gzip und md5sum; zur Laufzeit genügt python3.
set -eu
umask 022

root=$(cd "$(dirname "$0")/.." && pwd)
out=${1:-"$root/dist"}
version=$(sed -n 's/^VERSION = "\([0-9][0-9.]*\)".*/\1/p' "$root/llmtop.py")
[ -n "$version" ] || { echo "VERSION nicht gefunden" >&2; exit 1; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
pkg="$work/llmtop_${version}_all"
lib="$pkg/usr/lib/llmtop"
doc="$pkg/usr/share/doc/llmtop"
apps="$pkg/usr/share/applications"
icons="$pkg/usr/share/icons/hicolor/scalable/apps"
mkdir -p "$lib/open_webui" "$lib/pi" "$lib/hermes/llmtop-hermes-metrics" \
         "$doc" "$pkg/usr/bin" "$pkg/DEBIAN" "$apps" "$icons"

for f in llmtop.py llmtop_sources.py llmtop_metrics.py llmtop_adapters.py llmtop_tui.py llmtop_bench.py llmtop_strata.py llmtop_web.py; do
    install -m 644 "$root/$f" "$lib/$f"
done
install -m 644 "$root/open_webui/llmtop_run_metrics.py" "$lib/open_webui/"
install -m 644 "$root/pi/llmtop_run_metrics.ts" "$lib/pi/"
install -m 644 "$root/hermes/llmtop-hermes-metrics/__init__.py" \
               "$root/hermes/llmtop-hermes-metrics/plugin.yaml" \
               "$lib/hermes/llmtop-hermes-metrics/"

cat > "$pkg/usr/bin/llmtop" <<'WRAP'
#!/bin/sh
exec python3 /usr/lib/llmtop/llmtop.py "$@"
WRAP
chmod 755 "$pkg/usr/bin/llmtop"

# Startmenü: TUI (im Terminal) und Weboberfläche, beide mit Symbol
install -m 644 "$root/packaging/llmtop-tui.desktop" "$root/packaging/llmtop-web.desktop" "$apps/"
install -m 644 "$root/packaging/llmtop.svg" "$icons/llmtop.svg"

install -m 644 "$root/README.md" "$doc/README.md"
gzip -9n -c "$root/version.md" > "$doc/changelog.gz"
chmod 644 "$doc/changelog.gz"
cat > "$doc/copyright" <<'COPY'
llmtop
Copyright (c) the llmtop author. All rights reserved.

No open-source license has been granted for this software. The package is
distributed as-is from the project's GitHub repository.
COPY
chmod 644 "$doc/copyright"

cat > "$pkg/DEBIAN/control" <<CTRL
Package: llmtop
Version: $version
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.9)
Maintainer: MrK235 <MrK235@users.noreply.github.com>
Homepage: https://github.com/MrK235/llmtop
Description: terminal monitor for Ollama with system, GPU and run metrics
 llmtop shows the Ollama model status together with CPU, RAM, GPU and VRAM
 sensors and run metrics from Open WebUI, Pi and Hermes Agent in a curses
 TUI or as a one-shot text snapshot (--once). Pure Python standard library.
CTRL

cat > "$pkg/DEBIAN/postinst" <<'POST'
#!/bin/sh
set -e
if [ "$1" = "configure" ] && command -v python3 >/dev/null 2>&1; then
    python3 -m compileall -q /usr/lib/llmtop >/dev/null 2>&1 || true
fi
exit 0
POST
cat > "$pkg/DEBIAN/prerm" <<'PRE'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    find /usr/lib/llmtop -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
fi
exit 0
PRE
chmod 755 "$pkg/DEBIAN/postinst" "$pkg/DEBIAN/prerm"

(cd "$pkg" && find usr -type f -exec md5sum {} + > DEBIAN/md5sums)

mkdir -p "$out"
dpkg-deb --root-owner-group --build "$pkg" "$out/llmtop_${version}_all.deb" >/dev/null
echo "$out/llmtop_${version}_all.deb"
