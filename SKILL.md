---
name: esrgan-4k-upscale
description: Upscale video with Real-ESRGAN plus a de-plasticize finish that blends the original back over the model output, so the result reads as photographed rather than rendered. Use when asked to upscale, enlarge, or raise the resolution of a video to 4K or 2K, to fix waxy/plastic/over-smoothed AI upscaling, or to re-upscale only the shots that changed and splice them frame-exactly into an existing high-res master.
metadata:
  version: 1.0.0
---

# Video upscaling with a de-plasticize finish

Two scripts. `scripts/upscale.sh` upscales a whole file. `scripts/patch.py` re-upscales only
named time ranges and splices them into an existing master, reusing everything that didn't
change. Both apply the same finish: after Real-ESRGAN runs, a lanczos scale of the original is
blended back over the model output at 30% and light temporal grain is added. Without that step
skin looks like wax and flat areas shimmer.

Runs are long — minutes to hours. Preflight properly, because a failure at frame 1800 of 2000
leaves nothing behind.

## Before anything else

Check the upscaler is reachable. `upscale.sh` needs either `RESRGAN_BIN` (path to the
`realesrgan-ncnn-vulkan` binary) or `UPSCALER_CMD` (a command template). Neither one set is the
most common reason this fails, and `patch.py` checks for both before it cuts a single frame.

```bash
echo "${RESRGAN_BIN:-unset}" "${UPSCALER_CMD:-unset}"
command -v ffmpeg ffprobe
```

If neither is set, ask the user where their `realesrgan-ncnn-vulkan` binary lives rather than
guessing at a path. Point them at https://github.com/xinntao/Real-ESRGAN/releases if they don't
have one. On macOS it also needs `xattr -dr com.apple.quarantine` on the unzipped directory or
Gatekeeper kills it silently.

Then probe the input, because the scale factor depends on its real dimensions:

```bash
ffprobe -v error -select_streams v:0 \
  -show_entries stream=width,height,r_frame_rate,nb_frames -of csv=p=0 input.mp4
```

## Which script

Use `patch.py` when all of these hold:

- a high-res master already exists
- a new low-res timeline exists with the **same frame count and frame rate**
- less than roughly 80% of the film changed

Otherwise use `upscale.sh` on the whole file. If any duration changed — a shot got longer, a beat
was trimmed — the patch premise is broken and a full re-upscale is the only correct answer.
`patch.py` checks and refuses, so you cannot get this wrong silently, but it is faster to notice
first.

## Whole file

```bash
scripts/upscale.sh --dry-run input.mp4 output.mp4    # always first
scripts/upscale.sh input.mp4 output.mp4
```

`--dry-run` prints input geometry, output geometry, scratch disk needed and scratch disk
available, then stops. Read the disk line out to the user before starting a long run. A
one-minute vertical cut at x3 peaks around 5 GB of intermediates; a five-minute one will not fit
on a nearly-full laptop SSD. `--workroot DIR` moves the scratch elsewhere and `FRAME_FMT=jpg`
cuts the extract stage by about 5x at the price of a chroma generation before the model runs.

Flags mirror environment variables one to one and the flag wins: `--scale`, `--model`,
`--models`, `--blend`, `--grain`, `--crf`, `--workroot`, `--keep-frames`, `--force`, `--dry-run`.

## Patch changed ranges

```bash
python3 scripts/patch.py \
  --base   master_4k.mp4 \
  --source master_new.mp4 \
  --out    master_4k_v2.mp4 \
  --ranges 12.5-18.0,46.0-51.25 \
  --dry-run
```

Drop `--dry-run` to run it. The dry run prints a span-by-span table, the percentage being
redone, a time estimate and a disk estimate. Show that table to the user and get agreement before
committing to a long job.

**Ranges are seconds by default.** `12.5-18.0` means 12.5s to 18.0s, end exclusive. `1:23.5` and
`00:01:23.500` both parse. Pass `--frames` to give frame numbers instead. Do not mix units in one
invocation — the flag applies to all ranges.

When the user describes ranges in any other form, convert to seconds and pass seconds. Seconds
are converted internally with floor on the start and ceil on the end, which widens a range by at
most one frame per side. That direction is the safe one. Do not hand-convert to frames to "be
precise"; you will round the wrong way.

Audio comes from `--base`. If the revision changed the audio, use `--audio-from new_mix.wav` or
do a full re-upscale.

**Match the base's settings.** Use the same `BLEND`, `GRAIN`, `RESRGAN_MODEL` and scale that
produced the base. A span rendered with a different finish is a visible rectangle of
differently-textured footage in the middle of the film, and nothing in the script can detect it —
the base carries no record of how it was made. If the user doesn't remember, ask; if nobody
knows, a full re-upscale is safer than a guess.

## Choosing the scale

Must be exactly 2, 3 or 4. The ncnn models are fixed-factor.

| Source | Target | Use |
|---|---|---|
| 720x1280 | 2160x3840 | `--scale 3` |
| 1080x1920 | 2160x3840 | `--scale 2` |
| 1920x1080 | 3840x2160 | `--scale 2` |
| 540x960 | 2160x3840 | `--scale 4` |

If the target isn't 2x, 3x or 4x of the source, upscale past it and downscale to target with a
separate lanczos pass. In that order — a lanczos downscale of a good upscale is fine, upscaling a
downscale is not.

`patch.py` derives the scale from base and source dimensions on its own. Leave `RESRGAN_SCALE`
unset there. If you set it and it contradicts the geometry, the run is refused.

## Choosing the model

`realesr-animevideov3` is the default. It supports x2, x3 and x4 and is noticeably steadier frame
to frame, which matters because there is no temporal consistency model anywhere in this pipeline.
Use it for AI-generated footage, animation, screen recordings and anything already compressed.

`realesrgan-x4plus` reconstructs more detail on real camera footage and flickers more. It is
**4x only**. Pairing it with `--scale 2` or `--scale 3` is refused up front — that guard exists
because the failure otherwise arrives after 2000 frames have been written to disk. Every x4-family
model in the standard release is caught by the same check.

On unfamiliar footage, upscale ten seconds with each and compare before committing to the full
run.

## Choosing blend and grain

| Content | `--blend` | `--grain` |
|---|---|---|
| AI-generated, lightly compressed | `0.30` (default) | `7` (default) |
| Real camera footage with visible grain | `0.35`-`0.40` | `9`-`12` |
| Deliberately filmic | `0.35` | `12`-`15` |
| Screencast, charts, line art, UI capture | `0` | `0` |

Below 0.15 the plastic look returns. Above 0.45 you have discarded most of what the GPU time
bought and are watching a gritty lanczos upscale. Grain past 20 mostly fights the encoder — it is
expensive to compress and x264 smears it into blocks unless `--crf` drops too.

Synthetic sources have no grain to restore. Adding some makes them look worse and costs bitrate,
so turn the whole finish off rather than dialling it down.

## Testing without a GPU

`UPSCALER_CMD` replaces the upscaler invocation entirely. Placeholders `{in_dir}`, `{out_dir}`,
`{model}`, `{scale}`, `{models_dir}`, `{fmt}` are substituted as single shell-quoted tokens.

`examples/stub-upscaler.sh` is a working stand-in that lanczos-scales each frame instead of
running a model:

```bash
export UPSCALER_CMD="$PWD/examples/stub-upscaler.sh -i {in_dir} -o {out_dir} -s {scale} -f {fmt}"
```

Any program that reads images from one directory and writes one same-named image per input to
another will drive the whole pipeline. The output is soft and proves nothing about image quality;
it exercises extract, blend, grain, encode, mux and splice on a machine with no Vulkan. Use it to
verify a change to either script rather than burning an hour of GPU time.

## When it fails

| Message | Cause | Fix |
|---|---|---|
| `set RESRGAN_BIN ... or UPSCALER_CMD` | Neither is set | Set one |
| `model 'X' only produces 4x output` | x4-only model with `--scale 2`/`3` | `--scale 4`, or `--model realesr-animevideov3` |
| `scale must be 2, 3 or 4` | Fractional or out-of-range scale | Nearest integer factor, then a separate lanczos resize |
| `frame count mismatch: N in, M out` | Upscaler dropped frames, usually GPU OOM or a full disk | Lower tile/thread counts in `UPSCALER_CMD`, or free disk space |
| `frame counts differ: base has N, source has M` | The edit changed a duration | Full re-upscale; patching is invalid |
| `frame rates differ` | base and source disagree | Conform to CFR first |
| `base is not an integer upscale of source` | Base picked up an extra resize | Full re-upscale |
| `RESRGAN_SCALE=N but base/source implies xM` | Manual override contradicts geometry | Unset `RESRGAN_SCALE` |
| `spliced video runs Xs, expected Ys` | Gap at a concat seam | Rerun with `--keep-temp` and inspect; do not ship the file |
| `--out is the same file as --base or --source` | Overwriting an input | Write elsewhere |

Anything that mentions frame counts or duration drift is a refusal to write a broken file, not a
bug. One frame of drift at the first splice desyncs the audio for everything after it, and it will
not be noticed until the third viewing. Do not work around these checks with `--force`; `--force`
only overrides the model/scale and output-size objections and will not help here.

## Rules

Run `--dry-run` before any real job and report the disk and time estimates.

Do not run two upscales at once. They contend for the same GPU and the same disk and both get
slower.

Do not use `--force` to get past a frame-count or duration check. It does not apply to those, and
the checks are the point of the tool.

Do not patch a master more than about five times in a row. Reused spans are re-encoded rather than
stream-copied — segments have to start on a keyframe and edits never land on one — so every patch
costs the untouched footage a generation of H.264. Re-run the full upscale from source
periodically and start again from a clean master.

Report the real measured `s/frame` that `patch.py` prints when it finishes, and suggest setting
`UPSCALE_SEC_PER_FRAME` to it so the next estimate means something.
