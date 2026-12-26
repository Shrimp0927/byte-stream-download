#!/bin/bash
# Installs Byte Stream for the current user. Run it again to upgrade.
# Everything goes in one folder, plus an app launcher and a byte-stream command;
# uninstall.sh removes all three. Works with the old bash 3.2 that Macs have.
set -eu

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
case "${XDG_DATA_HOME:-}" in /*) share=$XDG_DATA_HOME ;; *) share=$HOME/.local/share ;; esac
data=$share/byte-stream-app
bin=$HOME/.local/bin
tool=$data/tools/byte-stream

say() { printf '%s\n' "$@"; } # one line per argument
stop() { printf '\n%s\n' "$*" >&2; exit 1; }

# --- Can this computer run it? (Limits come from the PySide6, PyAV and iroh packages.) ---
check_computer() {
  # With sudo the files would belong to the administrator, or land in their home folder.
  [ -z "${SUDO_USER:-}" ] || stop "Please run this without sudo. Byte Stream installs just for you and needs no password."
  os=$(uname -s)
  arch=$(uname -m)
  case "$os" in
    Darwin)
      # An Apple Silicon Mac also says x86_64 when Terminal runs under Rosetta.
      if [ "$arch" = x86_64 ] && [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || true)" = 1 ]; then
        exec arch -arm64 /bin/bash "$here/install.sh"
      fi
      version=$(sw_vers -productVersion)
      if [ "${version%%.*}" -lt 13 ]; then
        stop "Sorry, Byte Stream needs macOS 13 or later. This Mac has macOS $version."
      fi
      ;;
    Linux)
      case "$arch" in
        x86_64) need=34 ;;
        aarch64 | arm64) need=39 ;;
        *) stop "Sorry, Byte Stream needs a 64-bit Intel, AMD or ARM computer. This one is $arch." ;;
      esac
      libc=$(getconf GNU_LIBC_VERSION 2>/dev/null || true)
      case "$libc" in
        "glibc 2."*) ;;
        *) stop "Sorry, Byte Stream needs a Linux system built on glibc, such as Ubuntu, Fedora or Arch. Alpine and other musl systems won't work." ;;
      esac
      minor=${libc#glibc 2.}
      if [ "${minor%%.*}" -lt "$need" ]; then
        if [ "$need" = 39 ]; then newer="Ubuntu 24.04, Debian 13, Fedora 40"; else newer="Ubuntu 22.04, Debian 12, Fedora 35"; fi
        stop "Sorry, this Linux is too old for Byte Stream: it has $libc, and 2.$need or later is needed ($newer, or anything newer)."
      fi
      ;;
    *) stop "Sorry, Byte Stream works only on Mac and Linux." ;;
  esac
}

# --- uv fetches Python and the app's parts. Use the one that's here, or get our own. ---
find_uv() {
  if command -v uv >/dev/null 2>&1; then
    uv=uv
    return
  fi
  uv=$data/uv/uv
  [ -x "$uv" ] && return
  say "Getting uv, a small tool that fetches Python..."
  script=$(mktemp)
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh -o "$script" || rm -f "$script"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$script" https://astral.sh/uv/install.sh || rm -f "$script"
  else
    rm -f "$script"
    stop "Please install curl first, then run this again."
  fi
  [ -s "$script" ] || stop "Couldn't download uv from astral.sh. Check your internet connection, then run this again."
  # "Unmanaged" keeps it in our folder and leaves your shell settings alone.
  UV_UNMANAGED_INSTALL=$data/uv sh "$script" || true
  rm -f "$script"
  [ -x "$uv" ] || stop "Couldn't install uv. See the message above, then run this again."
}

install_app() {
  say "Downloading and installing..."
  # Python, downloads and the app all stay in our folder, so nothing is left behind later.
  export UV_TOOL_DIR=$data/tools UV_TOOL_BIN_DIR=$data/bin
  export UV_CACHE_DIR=$data/cache
  export UV_PYTHON_INSTALL_DIR=$data/python UV_PYTHON_INSTALL_BIN=0
  export UV_PYTHON_PREFERENCE=only-managed UV_PYTHON_DOWNLOADS=automatic
  # --no-build: if the newest version of a part has no ready-made package for this
  # computer (PyAV on macOS 13), take an older one that has, instead of compiling it.
  # parts: what has no ready-made package online, which is iroh for Intel Macs.
  PATH=$data/bin:$PATH "$uv" tool install --no-build --force --reinstall-package byte-stream --python 3.13 --find-links "$here/parts" "$wheel" ||
    stop "The install didn't finish. Check your internet connection and free disk space, then run this again."
}

# An app that is still open would keep running the old version, and on a Mac
# opening it again would only bring that one back to the front.
close_app() {
  [ -z "${BYTE_STREAM_UPDATING:-}" ] || return 0 # the app itself runs this, and reopens after
  pgrep -u "$(id -u)" -f "$tool/bin/python" >/dev/null 2>&1 || return 0
  say "Byte Stream is open, so this closes it to update it."
  pkill -u "$(id -u)" -f "$tool/bin/python" || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    pgrep -u "$(id -u)" -f "$tool/bin/python" >/dev/null 2>&1 || return 0
    sleep 0.5
  done
  stop "Byte Stream is still open. Please close it, then run this again."
}

check_version() {
  now=$("$tool/bin/python" -I -c "from importlib.metadata import version; print(version('byte-stream'))")
  [ "$now" = "$version" ] || stop "The install went wrong: this should be version $version, but it is $now. Run uninstall.sh, then run this again."
}

package_dir() { "$tool/bin/python" -I -c "import importlib.util as u; print(u.find_spec('$1').submodule_search_locations[0])"; }

# --- Launchers ---
# They start the app through its own Python. The byte-stream script that uv makes
# failed on one Mac with "no such file or directory", where this worked.
make_command() {
  rm -f "$bin/byte-stream" # may be a link from an older version: don't write through it
  printf '#!/bin/bash\nexec %q -I -m byte_stream.app "$@"\n' "$tool/bin/python" >"$bin/byte-stream"
  chmod +x "$bin/byte-stream"
}

linux_launcher() {
  if [ -f "$(package_dir byte_stream)/icon.svg" ]; then
    cp "$(package_dir byte_stream)/icon.svg" "$data/icon.svg"
  fi
  mkdir -p "$share/applications"
  exec_path=${tool//%/%%}/bin/python # % is special in these files
  cat >"$share/applications/byte-stream.desktop" <<END
[Desktop Entry]
Type=Application
Name=Byte Stream
Comment=Watch a movie with a friend, in sync
Exec="$exec_path" -I -m byte_stream.app
Icon=$data/icon.svg
Terminal=false
Categories=AudioVideo;Video;Player;
StartupWMClass=byte-stream
END
}

mac_launcher() {
  app="$HOME/Applications/Byte Stream.app"
  if [ -e "$app" ] && ! grep -qs 'local\.byte-stream' "$app/Contents/Info.plist"; then
    echo "There is already a different app at $app. Move it away, then run this again."
    exit 1
  fi
  rm -rf "$app"
  mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
  {
    printf '#!/bin/bash\npython=%q\n' "$tool/bin/python"
    cat <<'END'
if [ ! -x "$python" ]; then
  osascript -e 'display alert "Byte Stream needs to be installed again" message "Some of its files are missing. Run install.sh from the ByteStream folder again."'
  exit 1
fi
mkdir -p "$HOME/Library/Logs"
exec "$python" -I -m byte_stream.app "$@" 2>"$HOME/Library/Logs/Byte Stream.log"
END
  } >"$app/Contents/MacOS/byte-stream"
  chmod +x "$app/Contents/MacOS/byte-stream"
  # LSRequiresNativeExecution: without it, a Mac may ask to install Rosetta for a script.
  cat >"$app/Contents/Info.plist" <<END
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Byte Stream</string>
  <key>CFBundleDisplayName</key><string>Byte Stream</string>
  <key>CFBundleIdentifier</key><string>local.byte-stream</string>
  <key>CFBundleExecutable</key><string>byte-stream</string>
  <key>CFBundleIconFile</key><string>icon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSArchitecturePriority</key><array><string>$arch</string></array>
  <key>LSRequiresNativeExecution</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSLocalNetworkUsageDescription</key><string>Byte Stream connects straight to your friend's computer, which may be on this network.</string>
</dict>
</plist>
END
  # The icon is a nicety: without it the app gets the standard one.
  "$tool/bin/python" -I - "$(package_dir byte_stream)/icon.svg" "$app/Contents/Resources/icon.icns" >/dev/null 2>&1 <<'END' || true
import sys
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
svg = QSvgRenderer(sys.argv[1])
if svg.isValid():
    image = QImage(1024, 1024, QImage.Format.Format_ARGB32)
    image.fill(0)
    painter = QPainter(image)
    svg.render(painter)
    painter.end()
    image.save(sys.argv[2], "icns")
END
}

# Opens the app the way Finder does, and says why if it doesn't stay open.
open_on_mac() {
  said=$(open "$app" 2>&1) || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    # The app counts as open once it has been running for a few seconds.
    if pgrep -f "$tool/bin/python -I -m byte_stream.app" >/dev/null; then seen=$((${seen:-0} + 1)); else seen=0; fi
    [ "$seen" -lt 4 ] || return 0
  done
  say "" "Byte Stream is installed, but it didn't open. This is what the Mac said:" \
    "$said" "$(tail -n 15 "$HOME/Library/Logs/Byte Stream.log" 2>/dev/null || true)" \
    "" "It may still open from Terminal with this command:" "  $bin/byte-stream"
  exit 1
}

# --- Linux only: the window and video parts need some libraries from the system. ---
missing_libraries() {
  qt=$(package_dir PySide6)
  for file in "$qt"/Qt{Widgets,Multimedia,MultimediaWidgets,Network,Svg,DBus}.abi3.so \
    "$qt"/Qt/plugins/platforms/libq{xcb,wayland}.so "$qt"/Qt/plugins/multimedia/*.so \
    "$qt"/Qt/plugins/xcbglintegrations/*.so "$qt"/Qt/plugins/wayland-graphics-integration-client/*wayland-egl.so; do
    [ -f "$file" ] && ldd "$file" 2>/dev/null
  done | awk '/not found/ { print $1 }' | sort -u
}

# Prints the package that holds a library, for apt, dnf or pacman.
package_for() {
  case "$1" in
    libEGL.so.*) names="libegl1 libglvnd-egl libglvnd" ;;
    libGL.so.* | libGLX.so.*) names="libgl1 libglvnd-glx libglvnd" ;;
    libX11.so.*) names="libx11-6 libX11 libx11" ;;
    libX11-xcb.so.*) names="libx11-xcb1 libX11-xcb libx11" ;;
    libXext.so.*) names="libxext6 libXext libxext" ;;
    libXrandr.so.*) names="libxrandr2 libXrandr libxrandr" ;;
    libxcb-cursor.so.*) names="libxcb-cursor0 xcb-util-cursor xcb-util-cursor" ;;
    libxcb-icccm.so.*) names="libxcb-icccm4 xcb-util-wm xcb-util-wm" ;;
    libxcb-image.so.*) names="libxcb-image0 xcb-util-image xcb-util-image" ;;
    libxcb-keysyms.so.*) names="libxcb-keysyms1 xcb-util-keysyms xcb-util-keysyms" ;;
    libxcb-render-util.so.*) names="libxcb-render-util0 xcb-util-renderutil xcb-util-renderutil" ;;
    libxcb-util.so.*) names="libxcb-util1 xcb-util xcb-util" ;;
    libxcb.so.*) names="libxcb1 libxcb libxcb" ;;
    libxcb-*.so.*) # libxcb-shape.so.0 is in libxcb-shape0, and so on
      name=${1%%.so.*}
      names="$name${1##*.so.} libxcb libxcb" ;;
    libxkbcommon.so.*) names="libxkbcommon0 libxkbcommon libxkbcommon" ;;
    libxkbcommon-x11.so.*) names="libxkbcommon-x11-0 libxkbcommon-x11 libxkbcommon-x11" ;;
    libwayland-client.so.*) names="libwayland-client0 libwayland-client wayland" ;;
    libwayland-cursor.so.*) names="libwayland-cursor0 libwayland-cursor wayland" ;;
    libwayland-egl.so.*) names="libwayland-egl1 libwayland-egl wayland" ;;
    libpulse.so.*) names="libpulse0 pulseaudio-libs libpulse" ;;
    libva.so.*) names="libva2 libva libva" ;;
    libva-drm.so.*) names="libva-drm2 libva libva" ;;
    libdrm.so.*) names="libdrm2 libdrm libdrm" ;;
    libdbus-1.so.*) names="libdbus-1-3 dbus-libs dbus" ;;
    libfontconfig.so.*) names="libfontconfig1 fontconfig fontconfig" ;;
    libfreetype.so.*) names="libfreetype6 freetype freetype2" ;;
    libglib-2.0.so.* | libgthread-2.0.so.*) names="libglib2.0-0 glib2 glib2" ;;
    libgssapi_krb5.so.*) names="libgssapi-krb5-2 krb5-libs krb5" ;;
    libbrotli*.so.*) names="libbrotli1 libbrotli brotli" ;;
    libbz2.so.*) names="libbz2-1.0 bzip2-libs bzip2" ;;
    libzstd.so.*) names="libzstd1 libzstd zstd" ;;
    libz.so.*) names="zlib1g zlib zlib" ;;
    libstdc++.so.*) names="libstdc++6 libstdc++ gcc-libs" ;;
    *) return ;;
  esac
  printf '%s\n' "$names" | cut -d' ' -f"$2"
}

check_libraries() {
  missing=$(missing_libraries)
  [ -n "$missing" ] || return 0
  say "" "Byte Stream is installed, but your system lacks some libraries it needs to open:"
  printf '%s\n' "$missing" | sed 's/^/  /'

  if command -v apt-get >/dev/null 2>&1; then column=1 command="apt-get install"
  elif command -v dnf >/dev/null 2>&1; then column=2 command="dnf install"
  elif command -v pacman >/dev/null 2>&1; then column=3 command="pacman -S --needed"
  else
    ready=no
    say "Please install them with your system's package manager, then run this again."
    return
  fi
  packages=$(for library in $missing; do package_for "$library" "$column"; done | sort -u | tr '\n' ' ')
  if [ -z "$packages" ]; then
    ready=no
    say "Please install the packages that contain them, then run this again."
    return
  fi
  command="$command ${packages% }"
  [ "$(id -u)" = 0 ] || command="sudo $command"
  say "" "This command adds them:" "  $command"
  ready=no
  answer=
  if [ -t 0 ]; then
    printf '\nRun it now? It may ask for your password. [y/N] '
    read -r answer || true
  fi
  case "$answer" in
    [Yy]*)
      $command || true # split into words on purpose
      missing=$(missing_libraries)
      if [ -z "$missing" ]; then
        ready=yes
      else
        say "" "Still missing:"
        printf '%s\n' "$missing" | sed 's/^/  /'
        say "Byte Stream won't open until these are installed."
      fi
      ;;
    *) say "" "Byte Stream won't open until you've run that command. Then run this installer again to check." ;;
  esac
}

check_computer

wheel=$(find "$here" -maxdepth 1 -name 'byte_stream-*.whl' | sort -V | tail -n 1) # the newest, if older ones are still here
[ -n "$wheel" ] || stop "The app's .whl file should be next to install.sh, but it isn't there. Unzip ByteStream.zip again and run install.sh from the ByteStream folder."

version=$(basename "$wheel" | cut -d- -f2)
say "This installs Byte Stream $version, for watching a movie in sync with a friend."
if [ -d "$tool" ]; then
  say "It's already here, so this replaces it with the version in this folder."
else
  say "It downloads a few hundred MB, so it can take a few minutes."
fi
say "It goes in $data" ""

mkdir -p "$data" "$bin"
find_uv
close_app
install_app
check_version
make_command
ready=yes
if [ "$os" = Darwin ]; then
  mac_launcher
else
  linux_launcher
  check_libraries
fi

if [ "$ready" = yes ] && ! problem=$("$tool/bin/python" -I -c 'import byte_stream.app' 2>&1); then
  stop "Byte Stream was installed but can't start: $(printf '%s\n' "$problem" | tail -n 1)"
fi
[ "$ready" = yes ] || exit 1

say ""
if [ "$os" = Darwin ]; then
  if [ -z "${BYTE_STREAM_UPDATING:-}" ]; then
    say "Opening Byte Stream..."
    open_on_mac
  fi
  say "Done! You have version $version. Next time, open Byte Stream from the Applications folder in your home folder, or press Cmd-Space and type Byte Stream."
else
  say "Done! You have version $version. Open Byte Stream from your apps menu. If it isn't there yet, log out and back in."
fi
say "You can also start it from a terminal: $bin/byte-stream"
