#!/usr/bin/env bash
# Installs a pinned Audiveris release by unpacking its Ubuntu .deb into a prefix.
# The .deb bundles its own Java runtime and Tesseract, so no system Java is needed.
# We unpack rather than `apt install` because the package's post-install script
# registers desktop menus and fails on headless machines (CI, containers).
#
# Usage: scripts/install-audiveris.sh [PREFIX]   (default: $HOME/.local/audiveris)
# Prints the path of the Audiveris launcher; export it as AUDIVERIS_BIN.
set -euo pipefail

VERSION="5.9.0"
UBUNTU="24.04"
SHA256="fc94eec4674cf335a3a66c78e13f9878dc45b59d45e5c2ca32537ef21dc2d8c4"

PREFIX="${1:-$HOME/.local/audiveris}"
BIN="$PREFIX/opt/audiveris/bin/Audiveris"

if [ -x "$BIN" ] && [ -f "$PREFIX/VERSION" ] && [ "$(cat "$PREFIX/VERSION")" = "$VERSION" ]; then
  echo "$BIN"
  exit 0
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
deb="$tmp/audiveris.deb"
url="https://github.com/Audiveris/audiveris/releases/download/${VERSION}/Audiveris-${VERSION}-ubuntu${UBUNTU}-x86_64.deb"

curl -fsSL --retry 3 -o "$deb" "$url"
echo "${SHA256}  ${deb}" | sha256sum -c - >&2

rm -rf "$PREFIX"
mkdir -p "$PREFIX"
dpkg-deb -x "$deb" "$PREFIX"
echo "$VERSION" > "$PREFIX/VERSION"
echo "$BIN"
