#!/bin/bash
# Puts the version on origin/main in the public download repository. From then on
# every installed copy offers it as an update, so only run this when it's meant to go out.
set -eu

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
public=${1:-https://github.com/Shrimp0927/byte-stream-download}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

git -C "$root" fetch --quiet origin main
mkdir "$work/source"
git -C "$root" archive FETCH_HEAD | tar -x -C "$work/source"
cp -R "$root/wheels" "$work/source/wheels"
bash "$work/source/scripts/build.sh"
version=$(sed -n 's/^version = "\(.*\)"/\1/p' "$work/source/pyproject.toml")

git clone --quiet "$public" "$work/public"
cd "$work/public"
git rm -rq --ignore-unmatch . # the new copy takes the place of everything
git -C "$root" archive FETCH_HEAD | tar -x -C "$work/public"
rm -rf "$work/public/.github" # the workflows only run in the private repository
mkdir -p "$work/public/download"
cp "$work/source/dist/ByteStream.zip" ByteStream.zip
cp ByteStream.zip "download/ByteStream-$version.zip" # a name of its own, as old copies linger in caches
sum=$({ sha256sum ByteStream.zip 2>/dev/null || shasum -a 256 ByteStream.zip; } | cut -d' ' -f1)
printf '{"version": "%s", "file": "download/ByteStream-%s.zip", "sha256": "%s"}\n' "$version" "$version" "$sum" >latest.json
git add -A
git commit --quiet -m "Byte Stream $version"
git push --quiet origin HEAD:main
echo "Published $version"
