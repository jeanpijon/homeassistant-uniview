#!/bin/sh
# Copy the timeline card (with its translations) from a tag of the fork jeanpijon/ha-surveillance-station, which is a
# fork of larsoss/ha-surveillance-station (MIT), into custom_components/uniview/frontend/. Change the card there, not here.
#
#     tools/sync_card.sh v0.4.6-jp.1
set -eu
tag=${1:?usage: tools/sync_card.sh TAG}
here=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git clone -q -c advice.detachedHead=false --depth 1 --branch "$tag" https://github.com/jeanpijon/ha-surveillance-station "$tmp/src"
commit=$(git -C "$tmp/src" rev-parse --short HEAD)
from="$tmp/src/custom_components/surveillance_station/frontend"
to="$here/custom_components/uniview/frontend"
rm -rf "$to"
mkdir -p "$to"
cp -r "$from/translations" "$to/translations"
printf '/* From jeanpijon/ha-surveillance-station %s (%s), MIT licence, a fork of larsoss/ha-surveillance-station. Do not edit here: tools/sync_card.sh */\n' \
    "$tag" "$commit" | cat - "$from/surveillance-station-card.js" > "$to/surveillance-station-card.js"
cp "$tmp/src/LICENSE" "$to/LICENSE"
echo "card $tag ($commit) copied to custom_components/uniview/frontend"
