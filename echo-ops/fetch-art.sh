#!/bin/bash
# Paintings for the idle page (optional). Downloads the works listed in art-20261125/manifest.json from their museums and Wikimedia
# Commons over HTTPS, checks each file's sha256, turns them into 960x480 pictures and puts them in Home Assistant's www/art folder.
# The downloads are only decoded, never run. Usage: bash echo-ops/fetch-art.sh      (after "echo_setup.py venvs" and "install")
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
CONF=${ECHO_ASSISTANT_CONF:-$HOME/.config/echo-assistant}
set -a; . "$CONF/echo.env"; set +a
OUT=$ECHO_HA_CONFIG_DIR/www/art
if [ -d "$OUT" ] && [ -n "$(ls -A "$OUT")" ]; then echo "REFUSED: $OUT is not empty"; exit 1; fi
NEW=$ECHO_DATA_DIR/art-new-$(date +%Y%m%d-%H%M%S)
cd /
# a museum may have changed a file since: that picture is left out and named, and the list holds only the ones that arrived
"$ECHO_DATA_DIR/venvs/main/bin/python" -I "$HERE/art-20261125/art_fetch.py" rebuild "$HERE/art-20261125/manifest.json" "$NEW/originals" "$NEW/pictures" || echo "some pictures are missing, see FAILED above"
python3 -I - "$HERE/art-20261125/list.json" "$NEW/pictures" <<'PY'
import json, os, sys
have = [e for e in json.load(open(sys.argv[1])) if os.path.exists(os.path.join(sys.argv[2], e["f"]))]
if not have:
    sys.exit("no picture arrived; nothing was installed")
json.dump(have, open(os.path.join(sys.argv[2], "list.json"), "w"), ensure_ascii=False)
print(len(have), "pictures")
PY
mkdir -p "$OUT"
cp "$NEW/pictures/"* "$OUT/"
echo "pictures are in $OUT; $NEW can be deleted"
