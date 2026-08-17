#!/usr/bin/env bash
#
# upscale.sh — Real-ESRGAN video upscale with a de-plasticize finish.
#
# Pulls every frame out of a video, runs them through realesrgan-ncnn-vulkan, then
# re-encodes. The last step is the point of this script: it blends a fraction of the
# lanczos-scaled ORIGINAL back over the ESRGAN output and adds a little film grain.
# Raw ESRGAN on photographic footage looks waxy — skin turns to plastic, fabric loses
# its weave. Putting ~30% of the real image back on top fixes that without giving up
# the sharpening.
#
# Usage:
#   RESRGAN_BIN=/path/to/realesrgan-ncnn-vulkan ./upscale.sh in.mp4 out.mp4
#   ./upscale.sh --scale 4 --blend 0.25 --grain 5 in.mp4 out.mp4
#   ./upscale.sh --dry-run in.mp4 out.mp4       # preflight + disk estimate, then stop
#
# Options (each mirrors an env var; the flag wins):
#   --scale N        RESRGAN_SCALE     integer 2, 3 or 4          (default 3)
#   --model NAME     RESRGAN_MODEL     ncnn model name            (default realesr-animevideov3)
#   --models DIR     RESRGAN_MODELS    model directory            (default <bindir>/models)
#   --crf N          CRF               x264 quality, lower=bigger (default 16)
#   --blend F        BLEND             0..1 original blended back (default 0.30)
#   --grain N        GRAIN             ffmpeg noise strength      (default 7, 0 = off)
#   --workroot DIR   WORKROOT          where frames land          (default dirname of OUT)
#   --keep-frames    KEEP_FRAMES=1     don't delete the work dir
#   --force          FORCE=1           push past scale/model and size objections
#   --dry-run        DRY_RUN=1
#
# Other env:
#   UPSCALER_CMD   full command template, overrides RESRGAN_BIN entirely. Placeholders:
#                  {in_dir} {out_dir} {model} {scale} {models_dir} {fmt}
#                  e.g. UPSCALER_CMD='my-upscaler --src {in_dir} --dst {out_dir} -s {scale}'
#                  Each placeholder is substituted as a single shell-quoted token.
#   FRAME_FMT      extracted frame format, png or jpg (default png — jpg is ~8x smaller
#                  and costs you a generation of chroma detail before ESRGAN ever runs)
#   UP_FMT         format the upscaler writes (default jpg)
#   AUDIO_CODEC    default "copy"; falls back to aac 192k automatically if copy fails
#
# This is slow. Frame-by-frame ncnn inference on an M2 runs at roughly 2-6 fps for a
# 720p source at x3, so a 60-second 24fps clip is 5-10 minutes of GPU time plus encode.
# There is no incremental mode here — see patch.py if you only changed part of a cut.

set -euo pipefail

die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
warn() { printf 'warning: %s\n' "$*" >&2; }
note() { printf '%s\n' "$*"; }

# Single-quote a string so it survives eval as exactly one token.
shq() { local s=${1//\'/\'\\\'\'}; printf "'%s'" "$s"; }

# ---------------------------------------------------------------- args

SCALE="${RESRGAN_SCALE:-3}"
MODEL="${RESRGAN_MODEL:-realesr-animevideov3}"
MODELS="${RESRGAN_MODELS:-}"
CRF="${CRF:-16}"
BLEND="${BLEND:-0.30}"
GRAIN="${GRAIN:-7}"
WORKROOT="${WORKROOT:-}"
KEEP_FRAMES="${KEEP_FRAMES:-0}"
FORCE="${FORCE:-0}"
DRY_RUN="${DRY_RUN:-0}"
FRAME_FMT="${FRAME_FMT:-png}"
UP_FMT="${UP_FMT:-jpg}"
AUDIO_CODEC="${AUDIO_CODEC:-copy}"

# Print the header comment as the help text. Ends at the first line that is not a
# comment, so editing the header cannot desync the two — a hardcoded line number
# did exactly that and --help spat out eighteen lines of shell.
usage() { sed -n '2,/^[^#]/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'; exit "${1:-0}"; }

POS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --scale)     SCALE="${2:?--scale needs a value}"; shift 2 ;;
    --model)     MODEL="${2:?--model needs a value}"; shift 2 ;;
    --models)    MODELS="${2:?--models needs a value}"; shift 2 ;;
    --crf)       CRF="${2:?--crf needs a value}"; shift 2 ;;
    --blend)     BLEND="${2:?--blend needs a value}"; shift 2 ;;
    --grain)     GRAIN="${2:?--grain needs a value}"; shift 2 ;;
    --workroot)  WORKROOT="${2:?--workroot needs a value}"; shift 2 ;;
    --keep-frames) KEEP_FRAMES=1; shift ;;
    --force)     FORCE=1; shift ;;
    --dry-run|-n) DRY_RUN=1; shift ;;
    -h|--help)   usage 0 ;;
    --)          shift; while [ $# -gt 0 ]; do POS+=("$1"); shift; done ;;
    -*)          die "unknown option: $1 (try --help)" ;;
    *)           POS+=("$1"); shift ;;
  esac
done

[ "${#POS[@]}" -eq 2 ] || usage 1
IN="${POS[0]}"
OUT="${POS[1]}"

[ -f "$IN" ] || die "input not found: $IN"
[ "$(cd "$(dirname "$IN")" && pwd)/$(basename "$IN")" != "$(cd "$(dirname "$OUT")" 2>/dev/null && pwd)/$(basename "$OUT")" ] \
  || die "input and output are the same file"

mkdir -p "$(dirname "$OUT")" || die "cannot create output directory for $OUT"
[ -n "$WORKROOT" ] || WORKROOT="$(dirname "$OUT")"
[ -d "$WORKROOT" ] || die "workroot does not exist: $WORKROOT"

case "$SCALE" in
  2|3|4) ;;
  *) die "scale must be 2, 3 or 4 — the ncnn models are fixed-factor and there is no
       arbitrary-scale path. Got '$SCALE'. If you want 1.5x or 6x, upscale to the
       nearest integer factor and resize the result with a normal ffmpeg scale filter." ;;
esac

# The x4-only family will refuse anything but -s 4. Catching it here beats catching it
# after 2000 frames have been written to disk.
case "$MODEL" in
  *x4plus*|*x4-*|*-x4)
    if [ "$SCALE" != "4" ] && [ "$FORCE" != "1" ]; then
      die "model '$MODEL' only produces 4x output; you asked for ${SCALE}x.
       Use --scale 4, or switch to --model realesr-animevideov3 which does 2/3/4.
       (--force skips this check if your build differs.)"
    fi ;;
esac

# ---------------------------------------------------------------- preflight

for t in ffmpeg ffprobe; do
  command -v "$t" >/dev/null 2>&1 || die "$t not found on PATH"
done

if [ -n "${UPSCALER_CMD:-}" ]; then
  UP_DESC="UPSCALER_CMD"
  first_tok="${UPSCALER_CMD%% *}"
  command -v "$first_tok" >/dev/null 2>&1 \
    || warn "UPSCALER_CMD starts with '$first_tok', which is not on PATH. Continuing in case
         the template is doing something clever, but expect it to fail."
else
  BIN="${RESRGAN_BIN:-}"
  [ -n "$BIN" ] || die "set RESRGAN_BIN to the realesrgan-ncnn-vulkan binary, or set
       UPSCALER_CMD to a full command template. Prebuilt binaries:
       https://github.com/xinntao/Real-ESRGAN/releases"
  [ -x "$BIN" ] || die "RESRGAN_BIN is not an executable file: $BIN"
  [ -n "$MODELS" ] || MODELS="$(dirname "$BIN")/models"
  M_ARG=""
  if [ -d "$MODELS" ]; then
    M_ARG="-m $(shq "$MODELS")"
    if ! ls "$MODELS" 2>/dev/null | grep -q -- "$MODEL"; then
      warn "no file matching '$MODEL' in $MODELS — the upscaler will probably abort."
    fi
  else
    warn "model directory not found: $MODELS (letting the binary use its own default)"
  fi
  UPSCALER_CMD="$(shq "$BIN") -i {in_dir} -o {out_dir} -n {model} -s {scale} ${M_ARG} -f {fmt} -j 2:4:2"
  UP_DESC="$BIN"
fi

case "$FRAME_FMT" in png|jpg) ;; *) die "FRAME_FMT must be png or jpg, got '$FRAME_FMT'" ;; esac
case "$UP_FMT"    in png|jpg|webp) ;; *) die "UP_FMT must be png, jpg or webp, got '$UP_FMT'" ;; esac

# ---------------------------------------------------------------- probe

# Comma is csv's default separator. Asking for a space instead (csv=p=0:s=' ') is a
# parse error on ffmpeg 8.x — the option-string parser chokes on the literal space —
# so split on commas here and let IFS do the work.
IFS=',' read -r IW IH FPS_R < <(ffprobe -v error -select_streams v:0 \
  -show_entries stream=width,height,r_frame_rate -of csv=p=0 "$IN" | head -1) \
  || die "ffprobe could not read a video stream from $IN"
[ -n "${IW:-}" ] && [ -n "${IH:-}" ] && [ "$IW" -gt 0 ] 2>/dev/null \
  || die "no usable video stream in $IN"

FPS_N=$(awk -v r="$FPS_R" 'BEGIN{split(r,a,"/"); d=(a[2]==""?1:a[2]); printf "%.6f", (d==0?0:a[1]/d)}')
awk -v f="$FPS_N" 'BEGIN{exit !(f>0)}' || die "input reports a frame rate of $FPS_R; refusing to guess"

DUR=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$IN" 2>/dev/null || echo "")
case "$DUR" in ''|N/A) DUR=0 ;; esac
NB=$(ffprobe -v error -select_streams v:0 -show_entries stream=nb_frames -of csv=p=0 "$IN" 2>/dev/null || echo "")
case "$NB" in ''|N/A|0) NB=$(awk -v d="$DUR" -v f="$FPS_N" 'BEGIN{printf "%d", (d*f)+0.5}') ;; esac
[ "$NB" -gt 0 ] 2>/dev/null || NB=0

HAS_AUDIO=1
ffprobe -v error -select_streams a:0 -show_entries stream=codec_type -of csv=p=0 "$IN" 2>/dev/null \
  | grep -q audio || HAS_AUDIO=0

W=$(( IW * SCALE ))
H=$(( IH * SCALE ))
# yuv420p needs even dimensions. 721 * 3 = 2163, and x264 will simply refuse.
WE=$(( W - W % 2 ))
HE=$(( H - H % 2 ))

[ "$HAS_AUDIO" = "1" ] && A_DESC=yes || A_DESC=none
note "input   $(basename "$IN")  ${IW}x${IH} @ ${FPS_R} fps, ${NB} frames, $(awk -v d="$DUR" 'BEGIN{printf "%.1f", d}')s, audio=${A_DESC}"
note "output  ${WE}x${HE}  (${SCALE}x, model $MODEL)"
if [ "$WE" != "$W" ] || [ "$HE" != "$H" ]; then
  note "        trimmed from ${W}x${H} to keep both axes even for yuv420p"
fi

if [ "$WE" -gt 4096 ] || [ "$HE" -gt 4096 ]; then
  warn "OUTPUT IS ${WE}x${HE} — over 4096 on at least one axis.
         libx264 will tag this above Level 5.1 and a lot of players (phones, older TVs,
         hardware decoders, most social uploads) will refuse it or fall back to software
         decode and stutter. Editors generally cope. If this is a delivery master rather
         than an intermediate, drop to --scale $(( SCALE - 1 )) or downscale afterwards."
  if [ "$WE" -gt 8192 ] || [ "$HE" -gt 8192 ]; then
    if [ "$FORCE" != "1" ]; then
      die "${WE}x${HE} exceeds x264's 8192px limit; the encode will fail. Use a smaller
       scale, or --force if you have patched your encoder."
    fi
    warn "past 8192px and --force is set. Expect libx264 to bail."
  fi
fi

# ---------------------------------------------------------------- disk estimate

# Rough, and deliberately so. PNG on live-action frames lands near 1.6 bytes/pixel;
# high-quality JPG near 0.25. Both swing with content — a dark, flat clip compresses far
# better than confetti.
if [ "$FRAME_FMT" = "png" ]; then IN_BPP=1.6; else IN_BPP=0.30; fi
case "$UP_FMT" in png) OUT_BPP=1.6 ;; webp) OUT_BPP=0.20 ;; *) OUT_BPP=0.25 ;; esac

EST_GIB=$(awk -v n="$NB" -v iw="$IW" -v ih="$IH" -v w="$WE" -v h="$HE" \
              -v ib="$IN_BPP" -v ob="$OUT_BPP" \
  'BEGIN{printf "%.1f", (n*iw*ih*ib + n*w*h*ob)/1073741824}')
note "disk    ~${EST_GIB} GiB of intermediate frames in $WORKROOT (${NB} x ${FRAME_FMT} + ${NB} x ${UP_FMT}), deleted on exit"

AVAIL_GIB=$(df -Pk "$WORKROOT" 2>/dev/null | awk 'NR==2{printf "%.1f", $4/1048576}')
if [ -n "$AVAIL_GIB" ]; then
  note "        ${AVAIL_GIB} GiB free"
  if awk -v e="$EST_GIB" -v a="$AVAIL_GIB" 'BEGIN{exit !(e*1.15 > a)}'; then
    warn "that estimate is uncomfortably close to (or past) the free space on this volume.
         Point --workroot at a bigger disk, or set FRAME_FMT=jpg to cut the extract stage
         by roughly 5x. Running out of room mid-upscale leaves a truncated frame set and
         a silently short video."
  fi
fi

if [ "$DRY_RUN" = "1" ]; then
  note ""
  note "dry run — nothing written. Upscaler would be: $UP_DESC"
  exit 0
fi

# ---------------------------------------------------------------- work dir

WORK="$(mktemp -d "$WORKROOT/upscale_work.XXXXXX")"
IN_DIR="$WORK/in"; OUT_DIR="$WORK/out"; mkdir -p "$IN_DIR" "$OUT_DIR"
cleanup() {
  if [ "$KEEP_FRAMES" = "1" ]; then
    printf 'frames kept in %s\n' "$WORK" >&2
  else
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

# ---------------------------------------------------------------- 1. extract

note ""
note "[1/3] extracting frames -> $FRAME_FMT"
ffmpeg -y -v error -stats -i "$IN" "$IN_DIR/f%06d.$FRAME_FMT"
N_IN=$(ls "$IN_DIR" | wc -l | tr -d ' ')
[ "$N_IN" -gt 0 ] || die "no frames were extracted"
note "      $N_IN frames"

# ---------------------------------------------------------------- 2. upscale

CMD="$UPSCALER_CMD"
CMD="${CMD//\{in_dir\}/$(shq "$IN_DIR")}"
CMD="${CMD//\{out_dir\}/$(shq "$OUT_DIR")}"
CMD="${CMD//\{model\}/$(shq "$MODEL")}"
CMD="${CMD//\{scale\}/$(shq "$SCALE")}"
CMD="${CMD//\{models_dir\}/$(shq "${MODELS:-}")}"
CMD="${CMD//\{fmt\}/$(shq "$UP_FMT")}"

note "[2/3] upscaling ${N_IN} frames ${SCALE}x — this is the slow part, expect minutes not seconds"
LOG="$WORK/upscaler.log"
if ! eval "$CMD" >"$LOG" 2>&1; then
  warn "upscaler exited non-zero. Last lines of its output:"
  tail -n 20 "$LOG" >&2 || true
  die "upscale failed (command: ${UP_DESC})"
fi

# Detect what actually landed rather than trusting UP_FMT — a stub or a differently
# configured build may write something else, and a silent format mismatch here shows up
# much later as a confusing 'no such file' from ffmpeg.
FIRST_OUT=$(ls "$OUT_DIR" 2>/dev/null | head -1 || true)
[ -n "$FIRST_OUT" ] || { tail -n 20 "$LOG" >&2 || true; die "upscaler produced no files in $OUT_DIR"; }
GOT_FMT="${FIRST_OUT##*.}"
[ "$GOT_FMT" = "$UP_FMT" ] || warn "upscaler wrote .$GOT_FMT, not .$UP_FMT — using .$GOT_FMT"
N_OUT=$(ls "$OUT_DIR" | wc -l | tr -d ' ')
[ "$N_OUT" -eq "$N_IN" ] || die "frame count mismatch: $N_IN in, $N_OUT out. The upscaler
       skipped frames — usually GPU OOM (lower -t tile size / -j thread counts in
       UPSCALER_CMD) or a full disk. The work dir is about to be deleted; rerun the
       same command with --keep-frames to keep it and look at what landed."
[ -f "$OUT_DIR/f000001.$GOT_FMT" ] || die "upscaled frames are not named f%06d.$GOT_FMT
       (first file: $FIRST_OUT). This script needs the input basenames preserved."

# ---------------------------------------------------------------- 3. finish + encode

# The de-plasticize chain. blend pulls the lanczos-scaled original back over the ESRGAN
# result at BLEND opacity, which restores pore/fabric/noise texture that the model ironed
# flat; noise then re-adds a little temporal grain so the result reads as photographed.
# Both stages are skippable — BLEND=0 GRAIN=0 gives you the naked model output.
#
# Input order matters and is easy to get backwards. ffmpeg's blend weights the FIRST
# input by all_opacity and the second by (1 - all_opacity):
#     [A][B]blend=all_opacity=X  ->  X*A + (1-X)*B
# Verified on solid colours: black over white at X=0.30 gives 178/255, i.e. 70% white.
# So the lanczos original has to be the FIRST input for BLEND to mean "fraction of the
# original". With [up] first, BLEND=0.30 quietly produced 70% original / 30% model —
# nearly the opposite — and disagreed with the BLEND=0 shortcut below, which drops the
# blend entirely and so can only mean "no original".
CHAIN="[0:v]crop=${WE}:${HE}:0:0,setsar=1[up]"
LAST="[up]"
if awk -v b="$BLEND" 'BEGIN{exit !(b>0)}'; then
  CHAIN="$CHAIN;[1:v]scale=${WE}:${HE}:flags=lanczos,setsar=1[lz];[lz][up]blend=all_opacity=${BLEND}[b]"
  LAST="[b]"
fi
if awk -v g="$GRAIN" 'BEGIN{exit !(g>0)}'; then
  CHAIN="$CHAIN;${LAST}noise=alls=${GRAIN}:allf=t+u[o]"
else
  CHAIN="$CHAIN;${LAST}null[o]"
fi

# +faststart is an mp4/mov muxer option; passing it to matroska just warns.
FF_TAIL=()
case "$(printf '%s' "${OUT##*.}" | tr 'A-Z' 'a-z')" in
  mp4|mov|m4v) FF_TAIL=(-movflags +faststart) ;;
esac
# bash 3.2 (what macOS still ships) treats "${arr[@]}" on an empty array as an unbound
# variable under set -u, so every non-mp4 output died here. ${arr[@]+"${arr[@]}"}
# expands to nothing when empty and to the exact elements otherwise, on 3.2 and 5.x alike.

encode() {
  local acodec="$1"; shift
  local amap=()
  if [ "$HAS_AUDIO" = "1" ]; then
    amap=(-map 1:a:0 -c:a "$acodec")
    [ "$acodec" = "copy" ] || amap+=(-b:a 192k)
  else
    amap=(-an)
  fi
  ffmpeg -y -v error -stats \
    -framerate "$FPS_R" -i "$OUT_DIR/f%06d.$GOT_FMT" \
    -i "$IN" \
    -filter_complex "$CHAIN" -map "[o]" "${amap[@]}" \
    -c:v libx264 -crf "$CRF" -preset medium -pix_fmt yuv420p \
    ${FF_TAIL[@]+"${FF_TAIL[@]}"} "$OUT"
}

note "[3/3] encoding H.264 (blend ${BLEND} original + grain ${GRAIN}, crf ${CRF})"
if [ "$HAS_AUDIO" = "0" ]; then
  note "      input has no audio stream — muxing video only"
fi
if ! encode "$AUDIO_CODEC"; then
  if [ "$HAS_AUDIO" = "1" ] && [ "$AUDIO_CODEC" = "copy" ]; then
    warn "stream-copying the audio failed (source codec probably isn't legal in this
         container). Re-encoding to AAC 192k."
    encode aac
  else
    die "encode failed"
  fi
fi

note ""
note "done -> $OUT"
ffprobe -v error -show_entries stream=codec_type,codec_name,width,height \
  -show_entries format=duration,size -of default=noprint_wrappers=1 "$OUT" | tr '\n' ' '
echo
