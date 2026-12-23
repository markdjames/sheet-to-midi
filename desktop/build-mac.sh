#!/usr/bin/env bash
# Builds "Sheet to MIDI.app" with everything it needs inside (Python, Audiveris with its own
# Java, English OCR data), and a .dmg of it. Run on an Apple silicon Mac with uv installed:
#
#   desktop/build-mac.sh      → dist/Sheet-to-MIDI-<version>-mac-arm64.dmg
#                               dist/Audiveris-<version>-source.tar.gz
#
# Audiveris (AGPL-3.0) goes in unmodified, as a separate program. Publish its source archive
# beside every .dmg: the licence asks for it.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "$(uname -sm)" != "Darwin arm64" ]; then
  echo "This builds on an Apple silicon Mac only, not $(uname -sm)." >&2
  exit 1
fi

AUDIVERIS="5.9.0"  # keep in step with scripts/install-audiveris.sh
AUDIVERIS_SHA256="fbe70eda961b48cfed83a24407169bf87a9d4654e09730f3dbb495af792931cd"
AUDIVERIS_REPO="https://github.com/Audiveris/audiveris"
TESSDATA_LICENSE="https://raw.githubusercontent.com/tesseract-ocr/tessdata/4.1.0/LICENSE"

APP_VERSION="$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -1)"
export APP_VERSION
APP="dist/Sheet to MIDI.app"
DMG="dist/Sheet-to-MIDI-$APP_VERSION-mac-arm64.dmg"
SOURCE="dist/Audiveris-$AUDIVERIS-source.tar.gz"

work="$(mktemp -d)"
cleanup() {
  hdiutil detach "$work/mount" -quiet 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT

uv sync --locked --no-dev --extra desktop --group package
rm -rf "$APP" "$DMG"
uv run --no-sync pyinstaller --noconfirm --distpath dist --workpath "$work/build" \
  desktop/sheet-to-midi.spec
rm -rf dist/sheet-to-midi  # the same files as the .app, outside a bundle

curl -fsSL --retry 3 -o "$work/audiveris.dmg" \
  "$AUDIVERIS_REPO/releases/download/$AUDIVERIS/Audiveris-$AUDIVERIS-macosx-arm64.dmg"
echo "$AUDIVERIS_SHA256  $work/audiveris.dmg" | shasum -a 256 -c -
# The image shows Audiveris's licence and waits for a "Y" before it opens.
PAGER=cat hdiutil attach "$work/audiveris.dmg" -nobrowse -readonly -mountpoint "$work/mount" \
  <<< "Y" > "$work/attach.log" || { tail -20 "$work/attach.log" >&2; exit 1; }
resources="$APP/Contents/Resources"
ditto "$work/mount/Audiveris.app" "$resources/Audiveris.app"

scripts/install-ocr-data.sh "$resources/tessdata"

curl -fsSL --retry 3 -o "$SOURCE" "$AUDIVERIS_REPO/archive/refs/tags/$AUDIVERIS.tar.gz"
mkdir -p "$resources/licenses"
tar -xzOf "$SOURCE" "audiveris-$AUDIVERIS/LICENSE" > "$resources/licenses/Audiveris-AGPL-3.0.txt"
cp LICENSE "$resources/licenses/Sheet-to-MIDI-MIT.txt"
uv run --no-sync python desktop/collect_licenses.py "$resources/licenses/packages"
curl -fsSL --retry 3 -o "$resources/licenses/tessdata-Apache-2.0.txt" "$TESSDATA_LICENSE"
cat > "$resources/licenses/README.txt" <<TXT
Sheet to MIDI is free software under the MIT licence (Sheet-to-MIDI-MIT.txt).

It contains Audiveris $AUDIVERIS, unmodified, as a separate program (Audiveris.app).
Audiveris is free software under the GNU AGPL-3.0. Its source code is published beside this
app's download, and at $AUDIVERIS_REPO/tree/$AUDIVERIS

It also contains Tesseract's English data (tessdata), under the Apache License 2.0, and Python
with the packages listed in the packages folder, each beside its own licence. The licences of
the scripts its page uses are beside them, in ../sheet_to_midi/static/vendor.
TXT

# Apple silicon runs nothing without a signature. "-" is an ad-hoc one: no Apple account, so
# macOS still asks the person to allow the app the first time. Signed again because files were
# added; not --deep, which would replace the signatures inside Audiveris.app.
codesign --force --sign - "$APP"
codesign --verify --strict "$APP"

# "Resource busy" comes and goes while macOS scans the new files, so try a few times.
for attempt in 1 2 3 4 5; do
  uv run --no-sync dmgbuild -s desktop/dmg-settings.py -D app="$APP" "Sheet to MIDI" "$DMG" && break
  [ "$attempt" -lt 5 ] || exit 1
  sleep 5
done
du -sh "$APP" "$DMG"
