# esrgan-4k-upscale

Two scripts that upscale video with Real-ESRGAN and then deliberately put some of the original
back, because raw Real-ESRGAN output on real footage looks like plastic. `upscale.sh` does a
whole file. `patch.py` re-upscales only the frames you changed and splices them into an existing
master, frame-exactly, so a two-shot revision doesn't cost you another full render.

It ships as a Claude Skill (`SKILL.md`), but the scripts are plain bash and Python and work fine
on their own.

---

## The problem

Say you have a 720x1280 cut and you need a 4K deliverable.

Plain ffmpeg scaling gives you the honest answer. `scale=2160:3840:flags=lanczos` invents nothing,
so you get exactly the detail you started with, spread over nine times the pixels. It looks soft.
Everyone can tell. It is the correct thing to do and it is also disappointing.

Real-ESRGAN gives you the other kind of disappointment. It genuinely reconstructs plausible
detail — edges snap, small text becomes legible again. Then you watch it at full size and
something is off. Skin looks waxed, skies look painted, and hair turns into strands of clean
spaghetti. Nothing in the frame is wrong exactly, but the whole thing reads as rendered rather
than photographed.

This repo is the third option: run Real-ESRGAN, then undo about 30% of it.

---

## The de-plasticize finish

This is the only real idea in the repo, so it gets the longest section.

### Why raw ESRGAN output looks synthetic

Real-ESRGAN was trained to take degraded input and produce clean output. It is very good at that,
and "clean" is the problem. On its way to a sharp frame it removes sensor noise, compression
dither, and the low-contrast micro-texture that covers every real surface — pores, fabric weave,
wall stipple, the faint mottling in a sky. All of it is replaced with smooth confident gradients
and hard decisive edges.

Your eye has strong priors about this. Real optics never produce a perfectly smooth gradient
sitting next to a perfectly hard edge; rendered images do it constantly. So a frame with sharp
edges and no micro-texture trips the same detector that spots CGI in a live-action movie, and it
trips it before you can articulate why.

There is a second failure that only shows up in motion. Each frame is upscaled independently,
with no knowledge of its neighbours, so the hallucinated fine detail differs slightly every
frame. Flat areas develop a faint crawl. Scrub at quarter speed across a wall and you will see
the texture boil.

### What the fix does

After the ESRGAN pass, the script scales the **original** up to the same size with lanczos,
composites it back over the ESRGAN result at 30% opacity, and adds light temporal grain. The
filter graph, exactly as the script builds it for a 320x240 source at x3:

```
[0:v]crop=960:720:0:0,setsar=1[up]
[1:v]scale=960:720:flags=lanczos,setsar=1[lz]
[lz][up]blend=all_opacity=0.30[b]
[b]noise=alls=7:allf=t+u[o]
```

Input 0 is the ESRGAN frame sequence, input 1 is the original video. The crop trims the odd pixel
that an odd source dimension produces (721 x 3 = 2163, and x264 will not encode that in yuv420p).

The input order to `blend` is load-bearing, and getting it backwards is silent. ffmpeg weights the
**first** input by `all_opacity` and the second by the remainder:

```
[A][B]blend=all_opacity=X  ->  X*A + (1-X)*B
```

Measured on solid colours: black over white at `X=0.30` gives 178/255, which is 70% white. So the
lanczos original has to come **first** for `BLEND` to mean "how much original". With the two
inputs the other way round, `BLEND=0.30` returns 70% original and 30% model — visibly softer, and
the opposite of what every line of this README says. Both scripts this grew out of had it
backwards for months without anyone noticing, which is the whole argument for writing the
measurement down.

The lanczos layer contributes no new detail. It can't; the detail was never there. What it does
carry is the original's real noise field and its real gradient roughness, and mixing that back in
re-seeds the mid-frequency texture ESRGAN ironed off. Meanwhile 70% of the structural gain
survives, so edges stay sharp and small text stays legible. Nobody looking at the result mistakes
it for a plain lanczos upscale.

The grain does the temporal half. `allf=t+u` means a fresh uniform noise field every frame, which
is what a real camera does anyway, and it buries the frame-to-frame inconsistency in something the
eye already expects to be inconsistent. Strength 7 of 100 is barely visible on a still and quite
noticeable on flat areas in motion. That is the point.

### Check it on your own footage

Don't take my word for any of the above. Run the same clip twice:

```bash
scripts/upscale.sh --blend 0    --grain 0 cut.mp4 /tmp/raw.mp4
scripts/upscale.sh --blend 0.30 --grain 7 cut.mp4 /tmp/finished.mp4
```

Pause both on a face at 100% zoom. In `raw.mp4` the cheeks and forehead are smooth in a way skin
never is, and the hairline is suspiciously crisp. In `finished.mp4` the pores come back and the
hairline softens.

Then scrub both slowly across a wall, a sky, or an out-of-focus background. In `raw.mp4` the
texture crawls. In `finished.mp4` the grain sits on top of the crawl and it stops reading as an
artifact.

If your footage is a screencast, a chart, or line art — anything that genuinely has no grain —
skip the finish: `--blend 0 --grain 0`. Adding noise to a clean synthetic source makes it look
worse and costs bitrate.

---

## Install

**ffmpeg and ffprobe** on `PATH`. Any recent build; developed against 8.1.

**A Vulkan-capable GPU.** The upscaler is the ncnn/Vulkan build of Real-ESRGAN. On Apple Silicon
this runs through MoltenVK and works well. There is no CPU path worth using.

**The `realesrgan-ncnn-vulkan` binary and its `models/` directory**, from the
[Real-ESRGAN releases page](https://github.com/xinntao/Real-ESRGAN/releases). Unzip it somewhere
permanent, keep `models/` next to the binary, and point `RESRGAN_BIN` at it. On macOS you also
have to clear the quarantine flag or Gatekeeper kills it without saying anything:

```bash
xattr -dr com.apple.quarantine /path/to/realesrgan-ncnn-vulkan-dir
```

Then:

```bash
git clone https://github.com/Gladgithub/esrgan-4k-upscale.git
cd esrgan-4k-upscale
chmod +x scripts/upscale.sh          # only needed if you downloaded a zip
export RESRGAN_BIN=/path/to/realesrgan-ncnn-vulkan
```

Nothing to build. `patch.py` needs Python 3.8+ and imports only the standard library.

---

## Usage

### Upscale a whole file

```bash
scripts/upscale.sh input.mp4 output.mp4
```

It probes the input's dimensions and frame rate with ffprobe, extracts every frame, runs
Real-ESRGAN at the configured integer scale, then encodes H.264 with the de-plasticize finish and
remuxes the original audio untouched. A video with no audio track is fine. Scratch frames go to a
temp directory that is deleted on exit, including on Ctrl-C.

Before it touches the GPU it prints the input geometry, the output geometry, an estimate of how
much scratch disk the run will eat, and how much you actually have. `--dry-run` stops right there.
Use it — the estimate has saved me from a full disk more than once, and a run that dies at frame
1800 of 2000 leaves you with nothing.

A vertical 720x1280 source at the default x3 gives 2160x3840. A 1080x1920 source at x2 gives the
same. Some real invocations:

```bash
# default: realesr-animevideov3, x3, blend 0.30, grain 7
scripts/upscale.sh cut_v4.mp4 cut_v4_4K.mp4

# 1080x1920 to 4K. animevideov3 handles x2; realesrgan-x4plus does not, it is 4x only.
scripts/upscale.sh --scale 2 --blend 0.35 --grain 9 interview.mp4 interview_4k.mp4

# x4plus on a 540x960 source, which lands on 2160x3840 exactly
scripts/upscale.sh --scale 4 --model realesrgan-x4plus phone_clip.mp4 phone_4k.mp4

# screencast: no finish, tighter encode
scripts/upscale.sh --blend 0 --grain 0 --crf 14 demo.mp4 demo_4k.mp4
```

Every flag has an environment variable behind it, and the flag wins. `--scale 2` and
`RESRGAN_SCALE=2` do the same thing. `patch.py` has no equivalent flags and reads the environment
variables only, which is why they exist.

### Patch changed ranges into an existing master

You render a 4K master. Then you change two shots. Re-upscaling the whole film to fix 18 seconds
of it is a waste of an evening, and avoiding that is the entire reason `patch.py` exists.

```bash
python3 scripts/patch.py \
  --base   cut_v4_4K.mp4 \
  --source cut_v5.mp4 \
  --out    cut_v5_4K.mp4 \
  --ranges 12.5-18.0,46.0-51.25
```

`--base` is the existing high-res master. `--source` is the new full-length low-res timeline.
`--ranges` lists the spans that changed. For each range the script cuts that span out of the
source, hands it to `upscale.sh` with the same settings, and concatenates it with the untouched
spans lifted out of the base. Audio comes from `--base` unless you point `--audio-from` elsewhere.

**Ranges are in seconds by default.** `12.5-18.0` is twelve and a half seconds to eighteen
seconds. `1:23.5` and `00:01:23.500` parse too. The end is exclusive. Pass `--frames` and the same
syntax means frame numbers instead:

```bash
python3 scripts/patch.py --base v4_4K.mp4 --source v5.mp4 --out v5_4K.mp4 \
  --frames --ranges 288-576,1104-1248
```

Seconds get converted with floor on the start and ceil on the end, so a range widens by at most
one frame on each side rather than narrowing. Re-upscaling a frame you didn't need to costs a
second. Leaving a stale frame behind costs a re-render and an embarrassing email.

`--dry-run` prints the full span-by-span plan, the percentage of the film being redone, a time
estimate and a disk estimate, then stops. Run it first. If the plan says you are re-upscaling 94%
of the frames, the script will tell you to go use `upscale.sh` instead, and it will be right.

The hard requirement is that `--base` and `--source` have identical frame counts and frame rates.
That is what makes the splice frame-exact. If your edit changed any duration the premise is broken
and you need a full re-upscale; the script checks up front and refuses, rather than quietly
producing a file that drifts against its own audio.

Use the same `BLEND`, `GRAIN`, model and scale that built the base. A patch rendered with a
different finish is a visible rectangle of differently-textured footage sitting in the middle of
your film. The script cannot detect this — it has no idea what settings the base was made with —
so it is on you.

---

## Options

### upscale.sh

Flag and environment variable are interchangeable; the flag wins.

| Flag | Env | Default | What it does |
|---|---|---|---|
| | `RESRGAN_BIN` | *(required)* | Path to the `realesrgan-ncnn-vulkan` binary. |
| `--scale N` | `RESRGAN_SCALE` | `3` | Integer scale. Must be 2, 3 or 4. |
| `--model NAME` | `RESRGAN_MODEL` | `realesr-animevideov3` | ncnn model name, no extension. |
| `--models DIR` | `RESRGAN_MODELS` | `<dir of RESRGAN_BIN>/models` | Model directory. |
| `--blend F` | `BLEND` | `0.30` | Fraction of the lanczos original mixed back over the model output. 0 disables. |
| `--grain N` | `GRAIN` | `7` | ffmpeg `noise` strength, 0-100. 0 disables. |
| `--crf N` | `CRF` | `16` | x264 quality. Lower is bigger and better. |
| `--workroot DIR` | `WORKROOT` | next to the output | Where scratch frames land. Point at a fast disk with room. |
| `--keep-frames` | `KEEP_FRAMES=1` | off | Don't delete the work directory. |
| `--force` | `FORCE=1` | off | Push past the model/scale and output-size objections. |
| `--dry-run` | `DRY_RUN=1` | off | Preflight and disk estimate, then stop. |
| | `FRAME_FMT` | `png` | Extracted frame format, `png` or `jpg`. jpg is ~5x smaller and costs a generation of chroma before the model ever runs. |
| | `UP_FMT` | `jpg` | Format the upscaler writes. |
| | `AUDIO_CODEC` | `copy` | Falls back to AAC 192k on its own if the copy is illegal in the container. |
| | `UPSCALER_CMD` | unset | Full command template. Overrides `RESRGAN_BIN` entirely — see below. |

### patch.py

| Flag | What it does |
|---|---|
| `--base` | The existing high-res master. |
| `--source` | The low-res timeline the base was upscaled from. Same frame count and rate. |
| `--out` | Where the new master goes. |
| `--ranges A-B,C-D` | Spans that changed. Seconds unless `--frames`. Repeatable. End-exclusive. |
| `--frames` | Read `--ranges` as frame numbers. |
| `--audio-from FILE` | Take audio from here instead of `--base`. |
| `--upscale-script PATH` | Path to `upscale.sh`. Defaults to the copy next to `patch.py`, or `$UPSCALE_SH`. |
| `--dry-run` | Print the plan and stop. |
| `--keep-temp` | Leave the scratch directory for inspection. |

`patch.py` passes the whole environment through to `upscale.sh`, so `BLEND`, `GRAIN`,
`RESRGAN_MODEL` and the rest work as normal. `DRY_RUN` is the one exception: it is stripped from
the child environment, because a stray `DRY_RUN=1` would turn every span into a silent no-op. Use
`--dry-run` on `patch.py` instead.

`RESRGAN_SCALE` is derived from the base and source dimensions if you don't set it. If you do set
it and it disagrees with the geometry, the run is refused rather than producing segments that
can't concatenate. Three more of its own:

| Env | Default | What it does |
|---|---|---|
| `PATCH_CUT_CRF` | `12` | Quality of the low-res segment handed to the upscaler. Deliberately high — the model amplifies whatever artifacts it is fed. |
| `PATCH_REUSE_PRESET` | `fast` | x264 preset for reused spans. They are already-final pixels; there is nothing to gain from `slow`. |
| `UPSCALE_SEC_PER_FRAME` | `1.0` | Time-estimate input only. The script prints your real measured figure when it finishes; set it and the next estimate is honest. |

### Picking values

From using this rather than from any principled study.

`BLEND` below about 0.15 and the plastic look returns. Above about 0.45 you have thrown away most
of what you spent the GPU time on and you are watching a slightly gritty lanczos upscale. 0.30
suits AI-generated and lightly compressed footage. Real camera footage with visible grain takes
0.35 to 0.40.

`GRAIN` at 7 is subtle. 12 to 15 is clearly visible and suits deliberately filmic material. Past
about 20 you are mostly fighting the encoder — grain is expensive to compress, and x264 starts
smearing it into blocks unless you drop `CRF` as well.

`RESRGAN_MODEL` matters more than people expect. `realesr-animevideov3` is the default because it
is noticeably steadier frame to frame on synthetic and AI-generated footage, and because it
supports x2, x3 and x4. `realesrgan-x4plus` reconstructs more detail on real camera footage and
flickers more, and it only does x4 — the script checks the name against your scale and stops
before extracting 2000 frames it would only have to throw away. Test both on ten seconds before
committing to a full run.

---

## Running it without a GPU

`UPSCALER_CMD` replaces the entire upscaler invocation with a template of your own. The script
substitutes `{in_dir}`, `{out_dir}`, `{model}`, `{scale}`, `{models_dir}` and `{fmt}`, each as one
shell-quoted token, and everything downstream is unchanged.

`examples/stub-upscaler.sh` is a working stand-in: it lanczos-scales each frame instead of running
a model, which is the whole contract `upscale.sh` needs.

```bash
export UPSCALER_CMD="$PWD/examples/stub-upscaler.sh -i {in_dir} -o {out_dir} -s {scale} -f {fmt}"
scripts/upscale.sh input.mp4 output.mp4
```

The result is a plain lanczos upscale, so it proves nothing about image quality. It exercises the
extract, blend, grain, encode, mux and splice paths on a machine with no Vulkan at all, which is
how the frame-exactness of `patch.py` gets checked. Use it in CI and after touching either script.

Setting `RESRGAN_BIN` to a stub also works, but the generated command line then includes `-n`,
`-m`, `-j 2:4:2` and `-f`, so the stub has to tolerate all of them. The example accepts and
ignores them; anything you write yourself may not.

---

## Install as a Claude Skill

```bash
git clone https://github.com/Gladgithub/esrgan-4k-upscale.git ~/.claude/skills/esrgan-4k-upscale
```

`SKILL.md` at the repo root is what Claude reads. After that you can ask in plain language —
"upscale cut_v4.mp4 to 4K", "shots 2 and 4 changed, patch those into the existing master" — and
Claude works out the invocation, including converting timecodes into the right units and checking
that base and source still agree before anything starts.

The scripts do not depend on the skill. Ignore `SKILL.md` if you would rather type the commands.

---

## Limitations

**It is slow.** Not "needs optimising" slow, structurally slow. Every frame goes through a neural
network individually. A one-minute clip at 24fps is 1440 frames, each decoded, run through the
GPU, and read back for the finish pass. On an M2 at x3 from a 720p source that is roughly 2-6
frames per second, so budget 5-10 minutes per minute of footage plus encode time, and rather more
on anything larger. Start it and go do something else.

**It is disk-hungry.** The scratch directory holds full-resolution PNGs of every input frame plus
JPEGs of every output frame at the upscaled size, at the same time. A one-minute vertical cut at
x3 peaks around 5 GB. The script estimates this before it starts and warns if the estimate is
close to your free space, but the estimate is rough — PNG size swings by a factor of three with
content. `FRAME_FMT=jpg` cuts the extract stage by about 5x if you are tight. Cleanup happens on
exit and on Ctrl-C, but not if you `kill -9` it.

**Scale must be exactly 2, 3 or 4.** The ncnn models are fixed-factor and there is no
arbitrary-scale path. If your target isn't one of those multiples of your source, upscale past it
and downscale to target with a normal lanczos scale. Do it in that order — a lanczos downscale of
a good upscale is fine, the reverse is not.

**H.264 above 4096px is a delivery problem.** Vertical 4K at 2160x3840 is fine. Go past 4096 on
either axis and the script warns you, because a lot of hardware decoders and social uploads will
refuse the file or fall back to software decode and stutter. Past 8192 libx264 simply fails and
the script stops first.

**`patch.py` needs base and source to share a frame count and frame rate.** Any edit that changes
a duration invalidates the approach entirely. Audio is copied wholesale from `--base` without
being examined, so if your revision touched the audio, use `--audio-from` or do a full re-upscale.

**Reused spans are re-encoded, not stream-copied.** Segments have to start on a keyframe to
concatenate cleanly and your edits never land on keyframes, so untouched footage takes one extra
generation of H.264 loss per patch. At CRF 16 a single pass is hard to see. Six passes on the same
master is not, so re-run the full upscale from source periodically and start again from a clean
one. Rate control also resets at every seam, which at CRF 16 is invisible and at CRF 30 is not.

**No temporal consistency model.** Each frame is upscaled in isolation. The grain masks the
resulting shimmer well enough for delivery. It does not fix it, and on a long slow shot of a flat
surface you may still catch it.

**The tested path is narrow.** Vertical 720x1280 AI-generated footage at 24fps,
`realesr-animevideov3` at x3, macOS on Apple Silicon. Input dimensions are probed rather than
assumed and other geometries work in testing, but that is the route with the mileage on it. Look
at the first ten seconds of anything else before you trust a two-hour run.

---

## Credits

The actual upscaling is [Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN) by Xintao Wang,
Liangbin Xie, Chao Dong and Ying Shan — *Real-ESRGAN: Training Real-World Blind Super-Resolution
with Pure Synthetic Data*, ICCV Workshops 2021. BSD-3-Clause. The binary these scripts call is the
ncnn/Vulkan port, built on Tencent's [ncnn](https://github.com/Tencent/ncnn), also BSD-3-Clause.

This repository contains no model code and no reimplementation of anything. It is a wrapper: two
scripts that shell out to ffmpeg and to somebody else's binary, plus one opinion about what to do
with the result. The interesting engineering is theirs. The 30% blend is the part I would defend.

## Licence

MIT. See [LICENSE](LICENSE).
