#!/usr/bin/env bash
# Re-render the article figures from their SVG sources.
#
# Headless Chrome clips roughly the bottom 12% of the viewport, so each SVG
# carries empty paper below its content and the page background matches the
# artboard — the clipped strip is invisible either way.
set -euo pipefail
cd "$(dirname "$0")"

CHROME=${CHROME:-google-chrome}
W=1200
H=720

for f in old-vs-new mrtr-across-death; do
  cat > _r.html <<EOF
<!doctype html><meta charset="utf-8">
<style>html,body{margin:0;padding:0;background:#faf8f4}
img{display:block;width:${W}px;height:${H}px}</style>
<img src="$f.svg">
EOF
  "$CHROME" --headless --disable-gpu --no-sandbox --hide-scrollbars \
    --force-device-scale-factor=2 --window-size=$W,$H \
    --screenshot="$f.png" _r.html
  echo "rendered $f.png"
done
rm -f _r.html
