#!/bin/bash
# Removes what install.sh made, and nothing else.
set -eu

case "${XDG_DATA_HOME:-}" in /*) share=$XDG_DATA_HOME ;; *) share=$HOME/.local/share ;; esac
data=$share/byte-stream-app
command=$HOME/.local/bin/byte-stream
app="$HOME/Applications/Byte Stream.app"

# Only remove a byte-stream command that is ours: a small script, or before 0.3 a link.
case "$(readlink "$command" 2>/dev/null || true)" in
  "$data"/*) rm -f "$command" ;;
esac
if grep -qs 'm byte_stream\.app' "$command"; then
  rm -f "$command"
fi
rm -f "$share/applications/byte-stream.desktop"
if grep -qs 'local\.byte-stream' "$app/Contents/Info.plist"; then
  rm -rf "$app"
fi
rm -rf "$data"
case "$(uname -s)" in
  Darwin)
    caches=$HOME/Library/Caches
    rm -f "$HOME/Library/Logs/Byte Stream.log"
    ;;
  *) caches=${XDG_CACHE_HOME:-$HOME/.cache} ;;
esac
rm -rf "$caches/byte-stream" "$caches/Byte Stream" # ours, and the one Qt makes for the app

echo "Byte Stream is removed. Your movies weren't touched."
