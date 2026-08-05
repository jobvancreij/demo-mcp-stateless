#!/usr/bin/env bash
# Re-render the article figures from their SVG sources.
#
# Two Chrome quirks, both handled here rather than by padding the artwork:
#
#  1. The screenshot viewport is ~88 CSS px SHORTER than --window-size, so
#     anything in the bottom of the SVG is silently dropped — a missing footer
#     line looks exactly like a footer you forgot to write. We render into a
#     window taller than the figure (SLACK) so the whole artboard is inside
#     the viewport.
#  2. That leaves a strip of page background under the figure. It matches the
#     artboard colour, so it is invisible — but it publishes as a fat empty
#     margin. If Pillow is available we trim back to the real content box;
#     without it you just get the padded version, which is still correct.
set -euo pipefail
cd "$(dirname "$0")"
trap 'rm -f _r.html' EXIT      # a Chrome failure must not leave it behind

CHROME=${CHROME:-google-chrome}
SLACK=120          # > the ~88px viewport shortfall, with room to spare
MARGIN=28          # CSS px of breathing room kept around the content box

for f in old-vs-new fleet-lifetimes mrtr-across-death ephemeral-trap; do
  # Each figure sizes itself: old-vs-new is a tall, narrow stack so it stays
  # legible on a phone, the other two are wide landscape panels.
  W=$(sed -n '1s/.*[^-]width="\([0-9]*\)".*/\1/p' "$f.svg")
  H=$(sed -n '1s/.*[^-]height="\([0-9]*\)".*/\1/p' "$f.svg")
  cat > _r.html <<EOF
<!doctype html><meta charset="utf-8">
<style>html,body{margin:0;padding:0;background:#faf8f4}
img{display:block;width:${W}px;height:${H}px}</style>
<img src="$f.svg">
EOF
  "$CHROME" --headless --disable-gpu --no-sandbox --hide-scrollbars \
    --force-device-scale-factor=2 --window-size=$W,$((H + SLACK)) \
    --screenshot="$f.png" _r.html 2>/dev/null
  # The heredoc has to be the last thing on its line, so the exit status is
  # inspected afterwards rather than with a `||` chain. Exit 3 means "no
  # Pillow" and is fine; anything else — including the 1 that an uncaught
  # exception produces — is a real failure and must not be reported as a
  # missing dependency.
  set +e
  python3 - "$f.png" "$MARGIN" <<'PY'
import sys
try:
    from PIL import Image, ImageChops
except ImportError:
    sys.exit(3)      # 3, NOT 1: an uncaught exception below also exits 1, and
                     # a real failure reported as "no Pillow" is how a clipped
                     # figure would get published looking deliberate.

path, margin = sys.argv[1], int(sys.argv[2])
im = Image.open(path).convert("RGB")
# The bounding box of everything that differs from the artboard colour: the
# crop follows the real ink, so it stays right even if Chrome's viewport
# shortfall changes on another machine.
board = Image.new("RGB", im.size, (250, 248, 244))
box = ImageChops.difference(im, board).getbbox()
if box is None:
    sys.exit(0)                      # blank render: leave it alone, and let
                                     # the eye catch it rather than a crop
height = min(im.height, box[3] + margin * 2)   # rendered at device-scale 2
im.crop((0, 0, im.width, height)).save(path)
print(f"  trimmed to {im.width}x{height}")
PY
  status=$?
  set -e
  if [ "$status" -eq 3 ]; then
    echo "  (Pillow not available — $f.png keeps its bottom padding)"
  elif [ "$status" -ne 0 ]; then
    echo "trim failed for $f.png (exit $status)" >&2
    exit "$status"
  fi
  echo "rendered $f.png"
done
rm -f _r.html
