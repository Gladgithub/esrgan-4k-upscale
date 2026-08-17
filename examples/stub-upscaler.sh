#!/usr/bin/env bash
#
# A fake Real-ESRGAN for machines with no GPU.
#
# Reads every image in the -i directory, lanczos-scales it by -s, writes it to the -o
# directory under the same basename. That is the entire contract upscale.sh needs, so
# this drives the real extract, blend, grain, encode, mux and splice paths without
# Vulkan and without model weights.
#
#   export UPSCALER_CMD="$PWD/examples/stub-upscaler.sh -i {in_dir} -o {out_dir} -s {scale} -f {fmt}"
#   scripts/upscale.sh input.mp4 output.mp4
#   python3 scripts/patch.py --base base.mp4 --source src.mp4 --out out.mp4 --ranges 1.0-2.0
#
# The output is a plain lanczos upscale, so it looks soft and proves nothing about image
# quality. It is for exercising the plumbing: frame counts, splice alignment, container
# handling, error paths. Use it in CI and when changing either script.
#
# -n (model), -m (models dir), -j and -t are accepted and ignored, so this also works
# via RESRGAN_BIN, which generates a longer command line than UPSCALER_CMD does.

set -euo pipefail

IN_DIR=""; OUT_DIR=""; SCALE=3; FMT=jpg

while [ $# -gt 0 ]; do
  case "$1" in
    -i) IN_DIR="${2:?-i needs a directory}"; shift 2 ;;
    -o) OUT_DIR="${2:?-o needs a directory}"; shift 2 ;;
    -s) SCALE="${2:?-s needs a number}"; shift 2 ;;
    -f) FMT="${2:?-f needs a format}"; shift 2 ;;
    -n|-m|-j|-t) shift 2 ;;          # model / models dir / threads / tile size: ignored
    *) shift ;;
  esac
done

[ -d "$IN_DIR" ] || { echo "stub: input directory not found: $IN_DIR" >&2; exit 1; }
mkdir -p "$OUT_DIR"

n=0
for f in "$IN_DIR"/*; do
  [ -f "$f" ] || continue
  base="$(basename "$f")"
  ffmpeg -v error -y -i "$f" -vf "scale=iw*${SCALE}:ih*${SCALE}:flags=lanczos" \
    "$OUT_DIR/${base%.*}.$FMT"
  n=$((n + 1))
done

echo "stub: upscaled $n frames by ${SCALE}x -> $OUT_DIR"
