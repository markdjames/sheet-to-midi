#!/usr/bin/env bash
# Installs the English language data for the Tesseract library Audiveris bundles, pinned by
# checksum, so Audiveris can read titles, lyrics, chord names and tempo words.
#
# This is tesseract-ocr/tessdata's model, not Ubuntu's tesseract-ocr-eng package: Audiveris
# 5.9 always starts Tesseract's legacy engine, and Ubuntu ships the LSTM-only ("fast") model,
# which has no legacy part, so with it Audiveris finds the language but fails to load it.
#
# Usage: scripts/install-ocr-data.sh [DIR]   (default: $HOME/.local/tessdata)
# Prints DIR; export it as TESSDATA_PREFIX (Audiveris takes the folder holding the
# .traineddata files itself, not its parent).
set -euo pipefail

TAG="4.1.0"
SHA256="daa0c97d651c19fba3b25e81317cd697e9908c8208090c94c3905381c23fc047"

DIR="${1:-$HOME/.local/tessdata}"
FILE="$DIR/eng.traineddata"

if [ -f "$FILE" ] && echo "${SHA256}  ${FILE}" | sha256sum -c --status -; then
  echo "$DIR"
  exit 0
fi

mkdir -p "$DIR"
tmp="$(mktemp "$DIR/.eng.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
curl -fsSL --retry 3 -o "$tmp" "https://raw.githubusercontent.com/tesseract-ocr/tessdata/${TAG}/eng.traineddata"
echo "${SHA256}  ${tmp}" | sha256sum -c - >&2
chmod 644 "$tmp"
mv "$tmp" "$FILE"
echo "$DIR"
