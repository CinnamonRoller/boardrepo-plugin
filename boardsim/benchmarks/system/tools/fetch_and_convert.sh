#!/usr/bin/env bash
# Re-create benchmarks/system/*/design/*.kicad_pcb.gz from TI's public downloads.
# Usage: fetch_and_convert.sh [workdir]   (needs curl, unzip, gzip, KiCad 7 pcbnew)
# The TI "CAD/CAE symbol" zips (Altium projects) download WITHOUT a TI login as of
# 2026-12; the Gerber zips of the older designs (TIDCDE6, TIDCFI2, TIDCDS4, TIDCGE6)
# redirect to login.ti.com and are not used here.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
sys_dir="$(dirname "$here")"
work="${1:-$(mktemp -d)}"
mkdir -p "$work"
# id  zip-docid  expected-sha256 (as downloaded 2026-12-09; TI may revise files)
while read -r id doc sha; do
  zip="$work/$doc.zip"
  [ -s "$zip" ] || curl -sSL -A "Mozilla/5.0" -o "$zip" "https://www.ti.com/lit/zip/$doc"
  got=$(sha256sum "$zip" | cut -d' ' -f1)
  [ "$got" = "$sha" ] || echo "WARNING: $doc sha256 $got differs from recorded $sha (TI revised it?)"
  mkdir -p "$work/$id" && unzip -qo "$zip" -d "$work/$id"
  pcb=$(find "$work/$id" -name '*.PcbDoc' | head -1)
  python3 -I "$here/convert_altium.py" "$pcb" "$work/TIDA-$id.kicad_pcb"
  mkdir -p "$sys_dir/tida-$id/design"
  gzip -9 -n -c "$work/TIDA-$id.kicad_pcb" > "$sys_dir/tida-$id/design/TIDA-$id.kicad_pcb.gz"
done <<'LIST'
010056 TIDRZV4 408f65d7aff2f315b8a4313e99e098ccf7228b588a8fceaddcb52aee588b4a1e
01485 TIDRSH7 47b604e9088ce073c57a3abef5a7ba84fa055367e2f9248a35aefa6025199379
010956 TIDMD40A 5fe5d9900b8f9fbd3579720197fdee57de2556437f0b809eb18b6372ad0ea4ac
00774 TIDRQU2 7f66c06d47626cd21646ceb29374d9d94559e265ccbd47f7236ecc0057b471ee
010276 TIDMDT1B 0cb7c272c9ba9b9bec5418056f13ff3c9792ed5c415cda900043f5dec5184db3
010250 TIDMBI9 19d6086af7c47942dd1a8b1b4a7fb5ea5679a7b85cf367add35bf6154ea3aa02
LIST
echo "done; sources kept in $work"
