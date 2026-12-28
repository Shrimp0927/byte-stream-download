#!/bin/bash
# Makes dist/ByteStream.zip, the file to send to people.
set -eu

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
ls "$root"/wheels/iroh-*macosx*x86_64.whl >/dev/null 2>&1 || {
  echo "Put the iroh wheel for Intel Macs in wheels/ first. It is on the GitHub releases page, under iroh 2.0.0." >&2
  exit 1
}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

uv build --quiet --wheel --out-dir "$work/wheel" "$root"
for file in app.py session.py software_player.py sync.py icon.svg emotes/laugh.png; do
  unzip -l "$work"/wheel/*.whl | grep -q " byte_stream/$file\$" || { echo "The wheel has no $file" >&2; exit 1; }
done

mkdir -p "$work/ByteStream/parts" "$root/dist"
cp "$root"/wheels/*.whl "$work/ByteStream/parts"
cp "$work"/wheel/*.whl "$root/install.sh" "$root/uninstall.sh" "$root/README.md" "$work/ByteStream"
chmod 755 "$work"/ByteStream/*.sh
rm -f "$root/dist/ByteStream.zip"
(cd "$work" && zip -qrX "$root/dist/ByteStream.zip" ByteStream)
echo "Made $root/dist/ByteStream.zip"
