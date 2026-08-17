#!/usr/bin/env python3
"""Re-upscale only the parts of a video that changed, and splice them into an existing master.

You have a finished 4K file. You changed six seconds of it. Re-running the whole
upscale costs hours. This costs minutes.

    python3 patch.py --base master_4k.mp4 --source master_720p.mp4 \
        --ranges 12.5-18.0,44.0-51.25 --out master_4k_v2.mp4

    --base    the existing finished high-res file
    --source  the lower-res master the high-res one was made from
    --ranges  the spans that changed. Seconds by default, frame numbers with --frames.
              End is exclusive. Accepts 51.25, 1:23.5 or 00:01:23.500.
    --out     where the new master goes

Everything inside a range is cut out of --source, pushed through upscale.sh, and
spliced back. Everything outside is copied out of --base. Audio comes from --base
unless you point --audio-from somewhere else.

The splice is frame-exact or the script refuses to finish. That is the entire
reason this file exists: one frame of drift at the first patch desynchronises the
audio for everything after it, and you will not notice until the third viewing.

No upscaling happens in this file. It cuts segments, hands them to upscale.sh, and
splices what comes back. The ESRGAN call and the blend-plus-grain finish live in
that one script and nowhere else, so there is no second copy to drift out of sync
with the first. The tool this grew out of kept duplicate timing constants in two
files with a comment saying they had to match. Comments do not enforce anything.

ENVIRONMENT
    Everything upscale.sh reads is inherited by it: UPSCALER_CMD, RESRGAN_BIN,
    RESRGAN_MODELS, RESRGAN_MODEL, RESRGAN_SCALE, BLEND, GRAIN, CRF, FRAME_FMT,
    UP_FMT, AUDIO_CODEC. See upscale.sh for what each one does. UPSCALER_CMD is a
    command template rather than a path, so a GPU-free test run looks like:

      UPSCALER_CMD='my-stub --src {in_dir} --dst {out_dir} -s {scale}' \
        python3 patch.py --base ... --source ... --ranges 1.0-2.0 --out ...

    DRY_RUN is the one exception: it is removed from the child environment,
    because upscale.sh honours it and a stray DRY_RUN=1 would turn every span
    into a silent no-op. Use --dry-run here instead.

    Read by this script as well:
      RESRGAN_SCALE          if unset, derived from base/source dimensions and
                             exported to upscale.sh. If set and it disagrees with
                             those dimensions, the run is refused.
      CRF                    default 16. Used when re-encoding reused spans, so
                             they match the upscaled ones.
      WORKROOT               parent directory for scratch files. Defaults to the
                             directory holding --out. Put it on a fast disk with
                             several GB free.
      PATCH_REUSE_PRESET     x264 preset for reused spans. Default "fast" - these
                             are already-final pixels, there is nothing to gain.
      PATCH_CUT_CRF          quality of the low-res segment handed to the upscaler.
                             Default 12. Low number on purpose: the upscaler
                             amplifies whatever compression artifacts it is given.
      UPSCALE_SEC_PER_FRAME  used only for the time estimate. Default 1.0, which is
                             a guess. Measure your own box once and set it.
      UPSCALE_SH             path to upscale.sh. Defaults to the copy sitting next
                             to this file. --upscale-script wins over it.

WHAT THIS DOES BADLY
    Reused spans are re-encoded, not stream-copied. A stream copy can only cut on
    keyframes and your edits are never on keyframes, so untouched footage takes one
    extra H.264 generation. At CRF 16 you will not see it. It is still not free, and
    patching the same file ten times in a row will eventually show.

    The output is a concatenation of separately-encoded segments. Rate control resets
    at every seam, so a heavily-compressed encode can show a one-frame quality step
    where the segments meet. CRF 16 hides it; CRF 30 will not.

    Frame counts come from the container index when the container has one. If ffprobe
    lies about your file, everything downstream is wrong. The final frame-count check
    catches it, later than you would like but before you ship.

    Colour metadata on reused spans is copied from --base. Segments coming back from
    upscale.sh carry whatever tags it writes. For ordinary SDR footage these agree and
    nobody notices. For anything tagged unusually, you get a warning and should check
    the result yourself.
"""

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- #
# small utilities
# --------------------------------------------------------------------------- #

def die(msg, *extra):
    print(f"patch.py: {msg}", file=sys.stderr)
    for line in extra:
        print(f"          {line}", file=sys.stderr)
    raise SystemExit(2)


def run_quiet(cmd, what):
    """Run a short command. On failure, show the tail of stderr and stop."""
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if p.returncode != 0:
        print(f"patch.py: {what} failed (exit {p.returncode})", file=sys.stderr)
        print("  " + " ".join(str(c) for c in cmd)[:400], file=sys.stderr)
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-12:]
        for line in tail:
            print("  | " + line, file=sys.stderr)
        raise SystemExit(1)
    return p.stdout


def run_streaming(cmd, env, what):
    """Run a long command with its output going straight to the terminal.

    Upscaling a span takes minutes. Swallowing the child's progress output to
    replay it after a crash is a bad trade.
    """
    p = subprocess.run([str(c) for c in cmd], env=env)
    if p.returncode != 0:
        die(f"{what} failed (exit {p.returncode})",
            " ".join(str(c) for c in cmd)[:400])


def fmt_dur(seconds):
    seconds = float(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h >= 1:
        return f"{int(h)}:{int(m):02d}:{s:06.3f}"
    return f"{int(m)}:{s:06.3f}"


def fmt_eta(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit in ("B", "KB") else f"{n:.1f}{unit}"
        n /= 1024.0


def concat_escape(path):
    """Quote a path for the ffmpeg concat demuxer's `file '...'` line."""
    return str(path).replace("\\", "\\\\").replace("'", "'\\''")


# --------------------------------------------------------------------------- #
# probing
# --------------------------------------------------------------------------- #

@dataclass
class Media:
    path: Path
    width: int
    height: int
    fps: Fraction
    frames: int
    frames_from: str
    has_audio: bool
    color: dict
    size_bytes: int

    @property
    def duration(self):
        return float(self.frames / self.fps)

    @property
    def dims(self):
        return f"{self.width}x{self.height}"


def ffprobe_json(path):
    out = run_quiet(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
        f"probing {path.name}",
    )
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        die(f"ffprobe returned something that is not JSON for {path}")


def container_duration(path):
    out = run_quiet(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        f"reading duration of {Path(path).name}",
    )
    try:
        return float(out.strip())
    except ValueError:
        return float("nan")


def count_packets(path):
    """Frame count the slow, always-correct way: demux the whole stream."""
    out = run_quiet(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
        f"counting frames in {Path(path).name}",
    )
    return int(out.strip())


def frame_count(path):
    """Frame count, preferring the container index.

    For the MP4s written here nb_frames is the sample count, which is the frame
    count, and reading it is free. Demuxing a multi-gigabyte 4K segment three
    times to learn the same number is not.
    """
    out = run_quiet(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=nb_frames", "-of", "csv=p=0", str(path)],
        f"counting frames in {Path(path).name}",
    )
    s = out.strip()
    return int(s) if s.isdigit() and int(s) > 0 else count_packets(path)


def probe(path, label):
    path = Path(path)
    if not path.exists():
        die(f"--{label} does not exist: {path}")
    if path.stat().st_size == 0:
        die(f"--{label} is an empty file: {path}")

    streams = ffprobe_json(path).get("streams", [])
    vids = [s for s in streams if s.get("codec_type") == "video"]
    if not vids:
        die(f"--{label} has no video stream: {path}")
    v = vids[0]

    rate = v.get("r_frame_rate") or v.get("avg_frame_rate") or "0/0"
    try:
        fps = Fraction(rate)
    except (ValueError, ZeroDivisionError):
        fps = Fraction(0)
    if fps <= 0:
        die(f"--{label} has an unusable frame rate ({rate}): {path}",
            "Variable-frame-rate sources have to be conformed to CFR first.")

    nb = v.get("nb_frames")
    if nb and str(nb).isdigit() and int(nb) > 0:
        frames, how = int(nb), "container index"
    else:
        frames, how = count_packets(path), "packet count"
    if frames <= 0:
        die(f"could not determine a frame count for --{label}: {path}")

    color = {k: v.get(k) for k in
             ("color_range", "color_space", "color_transfer", "color_primaries")
             if v.get(k) and v.get(k) != "unknown"}

    return Media(
        path=path,
        width=int(v.get("width") or 0),
        height=int(v.get("height") or 0),
        fps=fps,
        frames=frames,
        frames_from=how,
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        color=color,
        size_bytes=path.stat().st_size,
    )


def derive_scale(source, base):
    """The integer factor that turns source dimensions into base dimensions.

    Not a plain divisibility test. upscale.sh trims each axis down to an even
    number after multiplying, because yuv420p cannot encode an odd dimension:
    721 x 3 = 2163 ships as 2162. Testing base.width % source.width would reject
    that pair even though upscale.sh produced it.
    """
    for s in range(2, 9):
        w, h = source.width * s, source.height * s
        if (w - w % 2, h - h % 2) == (base.width, base.height):
            return s
    return None


def color_args(media):
    """x264 flags that carry --base's colour tags onto the spans we re-encode."""
    m = {"color_range": "-color_range", "color_space": "-colorspace",
         "color_transfer": "-color_trc", "color_primaries": "-color_primaries"}
    args = []
    for key, flag in m.items():
        if media.color.get(key):
            args += [flag, media.color[key]]
    return args


# --------------------------------------------------------------------------- #
# range parsing and validation
# --------------------------------------------------------------------------- #

def parse_time(token, what):
    """Seconds as an exact Fraction. Accepts 51.25, 1:23.5, 00:01:23.500."""
    token = token.strip()
    if not token:
        die(f"{what}: empty value")
    parts = token.split(":")
    if len(parts) > 3:
        die(f"{what}: '{token}' has too many colons; use [[hh:]mm:]ss")
    total = Fraction(0)
    for part in parts:
        try:
            total = total * 60 + Fraction(part)
        except (ValueError, ZeroDivisionError):
            die(f"{what}: '{token}' is not a time I can read",
                "Use seconds (51.25), or mm:ss.ms, or hh:mm:ss.ms.")
    if total < 0:
        die(f"{what}: '{token}' is negative")
    return total


def parse_int(token, what):
    token = token.strip()
    try:
        n = int(token)
    except ValueError:
        die(f"{what}: '{token}' is not an integer",
            "--frames was given, so ranges must be whole frame numbers.")
    if n < 0:
        die(f"{what}: '{token}' is negative")
    return n


def parse_ranges(raw_list, use_frames, fps, total_frames):
    """Turn the --ranges text into a sorted list of [start_frame, end_frame) pairs.

    Seconds are converted with floor() on the start and ceil() on the end. That
    biases every range outward by at most one frame each side, which is the safe
    direction: re-upscaling a frame you did not need to costs a second, leaving a
    stale frame behind costs a re-render and a bug report.
    """
    tokens = []
    for chunk in raw_list:
        for tok in chunk.replace(";", ",").split(","):
            tok = tok.strip()
            if tok:
                tokens.append(tok)

    if not tokens:
        die("--ranges is empty. Nothing to patch, nothing to do.")

    parsed = []
    for i, tok in enumerate(tokens, 1):
        what = f"range {i} ('{tok}')"
        if tok.startswith("-"):
            die(f"{what}: starts with '-'. Times and frame numbers are not negative.")
        # "12.5-18.0" and "12.5 - 18.0" both land here as two halves.
        bits = [b for b in tok.split("-") if b.strip() != ""]
        if len(bits) != 2:
            die(f"{what}: expected START-END, for example 12.5-18.0")
        a, b = bits

        if use_frames:
            sf, ef = parse_int(a, what), parse_int(b, what)
            s_disp, e_disp = f"{sf}f", f"{ef}f"
        else:
            st, et = parse_time(a, what), parse_time(b, what)
            if et <= st:
                die(f"{what}: end ({b.strip()}) is not after start ({a.strip()})")
            sf = math.floor(st * fps)
            ef = math.ceil(et * fps)
            s_disp, e_disp = a.strip(), b.strip()

        if ef <= sf:
            die(f"{what}: resolves to frames [{sf}, {ef}), which is empty",
                f"At {float(fps):g} fps a range has to be at least one frame long.")
        if ef > total_frames:
            die(f"{what}: ends at frame {ef} but the file is only {total_frames} "
                f"frames ({fmt_dur(total_frames / fps)})",
                "Ranges are end-exclusive, so the last valid end is "
                f"{total_frames}.")
        parsed.append({"i": i, "start": sf, "end": ef, "text": f"{s_disp}-{e_disp}"})

    for prev, cur in zip(parsed, parsed[1:]):
        if cur["start"] < prev["end"]:
            die(f"range {cur['i']} ({cur['text']}) starts at frame {cur['start']}, "
                f"before range {prev['i']} ({prev['text']}) ends at frame {prev['end']}",
                "Ranges must be sorted and must not overlap. Sort them, or merge "
                "the two into one.")

    # Touching ranges (18.0-20.0 followed by 20.0-25.0) describe one continuous
    # span. Merging them means one upscaler invocation instead of two.
    merged = []
    for r in parsed:
        if merged and r["start"] == merged[-1]["end"]:
            merged[-1]["end"] = r["end"]
            merged[-1]["text"] += f" + {r['text']}"
        else:
            merged.append(dict(r))
    return merged


# --------------------------------------------------------------------------- #
# plan
# --------------------------------------------------------------------------- #

@dataclass
class Span:
    start: int          # inclusive frame index
    end: int            # exclusive frame index
    upscale: bool
    label: str = ""

    @property
    def frames(self):
        return self.end - self.start


def build_spans(ranges, total_frames):
    spans, cur = [], 0
    for r in ranges:
        if r["start"] > cur:
            spans.append(Span(cur, r["start"], False))
        spans.append(Span(r["start"], r["end"], True, r["text"]))
        cur = r["end"]
    if cur < total_frames:
        spans.append(Span(cur, total_frames, False))
    return spans


def print_plan(base, source, spans, upscale_sh, scale, audio_src, sec_per_frame,
               work_parent):
    up_frames = sum(s.frames for s in spans if s.upscale)
    reuse_frames = sum(s.frames for s in spans if not s.upscale)
    total = base.frames

    print()
    print("plan")
    print(f"  base      {base.path}")
    print(f"            {base.dims}  {base.fps} fps  {base.frames} frames  "
          f"{fmt_dur(base.duration)}  ({base.frames_from})")
    print(f"  source    {source.path}")
    print(f"            {source.dims}  {source.fps} fps  {source.frames} frames  "
          f"({source.frames_from})")
    print(f"  upscaler  {upscale_sh}  at x{scale}")
    cmd = os.environ.get("UPSCALER_CMD")
    if cmd:
        print(f"            UPSCALER_CMD={cmd}")
    print(f"  audio     {audio_src if audio_src else 'none (output will be silent)'}")
    print(f"  scratch   {work_parent}")
    print()

    print(f"  {'#':>3}  {'frames':>17}  {'time':>21}  action")
    print(f"  {'-' * 3}  {'-' * 17}  {'-' * 21}  {'-' * 22}")
    for i, s in enumerate(spans, 1):
        rng = f"[{s.start}, {s.end})"
        t = f"{fmt_dur(s.start / base.fps)}-{fmt_dur(s.end / base.fps)}"
        act = "RE-UPSCALE from source" if s.upscale else "reuse from base"
        print(f"  {i:>3}  {rng:>17}  {t:>21}  {act}")
    print()

    pct = 100.0 * up_frames / total if total else 0.0
    print(f"  {up_frames} of {total} frames re-upscaled ({pct:.1f}%), "
          f"{reuse_frames} reused")
    print(f"  estimated upscale time {fmt_eta(up_frames * sec_per_frame)} at "
          f"{sec_per_frame:g} s/frame")
    print(f"  plus re-encoding {reuse_frames} frames of {base.dims} you already had")

    free = shutil.disk_usage(work_parent).free
    need = int(base.size_bytes * 1.6) + 2 * 1024 ** 3
    print(f"  scratch space: {fmt_bytes(free)} free, expect to want roughly "
          f"{fmt_bytes(need)}")
    if free < need:
        print("  WARNING: that may not be enough. Point WORKROOT at a bigger disk.")
    if pct >= 90.0:
        print("  NOTE: you are re-upscaling almost the whole film. Running "
              "upscale.sh directly would be simpler and no slower.")
    if base.color and base.color != source.color:
        print(f"  NOTE: base carries colour tags {base.color}. Reused spans keep "
              "them; newly upscaled spans get whatever upscale.sh writes. Check "
              "the result if that matters to you.")
    print()


# --------------------------------------------------------------------------- #
# segment builders
# --------------------------------------------------------------------------- #

def setpts_expr(fps):
    return f"setpts=N/(({fps.numerator}/{fps.denominator})*TB)"


def rate_args(fps):
    return ["-r", f"{fps.numerator}/{fps.denominator}"]


def extract_from_base(base, span, out, crf, preset):
    """Frame-exact [start, end) out of the finished master, re-encoded.

    Re-encoding is not an oversight. A stream copy can only start on a keyframe,
    and span boundaries land wherever the edit landed.
    """
    run_quiet(
        ["ffmpeg", "-y", "-v", "error", "-i", base.path,
         "-vf", f"trim=start_frame={span.start}:end_frame={span.end},"
                f"{setpts_expr(base.fps)}",
         "-an", "-c:v", "libx264", "-crf", crf, "-preset", preset,
         "-pix_fmt", "yuv420p", *color_args(base), *rate_args(base.fps),
         out],
        f"extracting frames [{span.start}, {span.end}) from base",
    )


def cut_from_source(source, span, out, crf, fps):
    """Frame-exact [start, end) out of the low-res master, ready for the upscaler.

    The silent stereo track is insurance, not a requirement. The upscale.sh in
    this repo copes with a video-only input; older versions of it, and anything
    else you might point --upscale-script at, map the input's audio onto the
    output unconditionally and die on a file that has none. Encoding a few
    seconds of silence is cheaper than that failure mode. It gets stripped again
    before the concat, so the contents never matter.
    """
    run_quiet(
        ["ffmpeg", "-y", "-v", "error",
         "-i", source.path,
         "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
         "-filter_complex",
         f"[0:v]trim=start_frame={span.start}:end_frame={span.end},"
         f"{setpts_expr(fps)}[v]",
         "-map", "[v]", "-map", "1:a:0", "-shortest",
         "-c:v", "libx264", "-crf", crf, "-preset", "medium", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "64k", *rate_args(fps),
         out],
        f"cutting frames [{span.start}, {span.end}) from source",
    )


def strip_audio(src, out):
    """Copy the video stream out on its own. No re-encode.

    Every segment handed to the concat demuxer has to have the same stream
    layout, and the concat demuxer offsets each file by its LONGEST stream, not
    by its video stream. An AAC track overruns its video by up to a frame's worth
    of encoder flush - measured at 0.981s of audio against 0.500s of video on a
    12-frame segment. Leave it in and every upscaled segment shoves the rest of
    the film later by that overrun, with the frame count still looking perfect.
    """
    run_quiet(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:v:0",
               "-an", "-c", "copy", out],
              f"stripping audio from {Path(src).name}")


def verify_frames(path, expected, what):
    got = frame_count(path)
    if got != expected:
        die(f"{what}: expected {expected} frames, got {got} "
            f"({got - expected:+d})",
            "Splicing this would shift everything after it and put the audio out "
            "of sync. Stopping here instead.",
            f"The segment was at {path}; rerun with --keep-temp to hang on to it.")
    return got


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

@dataclass
class Job:
    """Everything the segment builder needs, resolved once."""
    base: Media
    source: Media
    fps: Fraction
    upscale_sh: Path
    env: dict
    work: Path
    crf: str
    cut_crf: str
    reuse_preset: str


def build_segment(job, i, span, nspans):
    """Produce one 4K segment for `span` and return the path to it.

    Upscaled spans are cut out of source, handed to upscale.sh, then stripped of
    the throwaway audio. Reused spans come straight out of base. Either way the
    result is checked before it is allowed anywhere near the concat list.
    """
    seg = job.work / f"seg{i:03d}.mp4"
    head = f"[{i}/{nspans}] frames [{span.start}, {span.end}) {span.frames}f"

    if span.upscale:
        print(f"{head}  re-upscaling ...", flush=True)
        cut = job.work / f"cut{i:03d}.mp4"
        cut_from_source(job.source, span, cut, job.cut_crf, job.fps)
        verify_frames(cut, span.frames, f"source cut for span {i}")

        raw = job.work / f"up{i:03d}.mp4"
        exe = [] if os.access(job.upscale_sh, os.X_OK) else ["bash"]
        run_streaming([*exe, job.upscale_sh, cut, raw], job.env,
                      f"upscale.sh on span {i}")
        if not raw.exists() or raw.stat().st_size == 0:
            die(f"upscale.sh produced no output for span {i}",
                f"Expected it at {raw}.")
        strip_audio(raw, seg)
        cut.unlink(missing_ok=True)
        raw.unlink(missing_ok=True)
    else:
        print(f"{head}  reusing from base ...", flush=True)
        extract_from_base(job.base, span, seg, job.crf, job.reuse_preset)

    if not seg.exists() or seg.stat().st_size == 0:
        die(f"span {i} produced no output at {seg}")
    verify_frames(seg, span.frames, f"span {i}")

    # A wrong scale factor shows up as a size mismatch here. Catching it now
    # beats deciphering it later out of a concat error.
    if span.upscale:
        got = probe(seg, "segment")
        if (got.width, got.height) != (job.base.width, job.base.height):
            die(f"span {i} came back {got.dims}, base is {job.base.dims}",
                "These have to match exactly or the concat is meaningless. "
                "Check RESRGAN_SCALE and RESRGAN_MODEL.")
    return seg


def build_parser():
    ap = argparse.ArgumentParser(
        prog="patch.py",
        description="Re-upscale only the spans that changed and splice them into "
                    "an existing master, frame-exactly.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="example:\n"
               "  python3 patch.py --base v4_4K.mp4 --source v4_720p.mp4 \\\n"
               "      --ranges 12.5-18.0,44.0-51.25 --out v5_4K.mp4\n",
    )
    ap.add_argument("--base", required=True,
                    help="the existing finished high-res master")
    ap.add_argument("--source", required=True,
                    help="the low-res master the base was upscaled from")
    ap.add_argument("--out", required=True, help="new master to write")
    ap.add_argument("--ranges", required=True, action="append", metavar="A-B,C-D",
                    help="spans that changed; repeatable. Seconds unless --frames.")
    ap.add_argument("--frames", action="store_true",
                    help="treat --ranges as frame numbers instead of seconds")
    ap.add_argument("--audio-from", metavar="FILE",
                    help="take audio from here instead of --base")
    ap.add_argument("--upscale-script", metavar="PATH",
                    help="path to upscale.sh (default: next to this script, or "
                         "$UPSCALE_SH)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan and stop")
    ap.add_argument("--keep-temp", action="store_true",
                    help="leave the scratch directory behind for inspection")
    return ap


def main():
    a = build_parser().parse_args()

    crf = os.environ.get("CRF", "16")
    cut_crf = os.environ.get("PATCH_CUT_CRF", "12")
    reuse_preset = os.environ.get("PATCH_REUSE_PRESET", "fast")
    try:
        sec_per_frame = float(os.environ.get("UPSCALE_SEC_PER_FRAME", "1.0"))
    except ValueError:
        die("UPSCALE_SEC_PER_FRAME is not a number")

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            die(f"{tool} is not on PATH")

    out_path = Path(a.out).resolve()
    if not out_path.parent.is_dir():
        die(f"output directory does not exist: {out_path.parent}")

    base = probe(a.base, "base")
    source = probe(a.source, "source")
    if out_path in (base.path.resolve(), source.path.resolve()):
        die("--out is the same file as --base or --source",
            "Write somewhere else; this script reads both of them while it works.")

    # --- the two files must describe the same timeline ---------------------- #
    if base.fps != source.fps:
        die(f"frame rates differ: base is {base.fps} fps, source is {source.fps} fps",
            "Frame numbers would mean different instants in each file, so nothing "
            "downstream can be trusted. Conform them first.")
    if base.frames != source.frames:
        die(f"frame counts differ: base has {base.frames}, source has "
            f"{source.frames} ({source.frames - base.frames:+d})",
            "--source has to be the exact cut that --base was upscaled from. If you "
            "re-edited the low-res master, this is not a patch job any more - "
            "re-upscale the whole thing.")

    fps, total = base.fps, base.frames

    # --- scale factor has to agree with the two resolutions ----------------- #
    if source.width == 0 or source.height == 0:
        die("source reports zero width or height")
    implied = derive_scale(source, base)
    if implied is None:
        die(f"base ({base.dims}) is not an integer upscale of source "
            f"({source.dims})",
            "Real-ESRGAN upscales by fixed integer factors, so a patched segment "
            "could never come out the same size as the base. If the base picked up "
            "an extra resize somewhere, re-upscale the whole thing instead.")

    env = os.environ.copy()
    # upscale.sh reads DRY_RUN from the environment. If the caller happens to have
    # it exported, every span would quietly turn into a no-op and the run would
    # fail late with an empty-output error. patch.py has its own --dry-run.
    env.pop("DRY_RUN", None)
    if "RESRGAN_SCALE" in env:
        if env["RESRGAN_SCALE"].strip() != str(implied):
            die(f"RESRGAN_SCALE={env['RESRGAN_SCALE']} but base/source implies x{implied}",
                f"{source.dims} at x{implied} gives {base.dims}, which is what the "
                "base is. Unset RESRGAN_SCALE and let it be derived.")
    else:
        env["RESRGAN_SCALE"] = str(implied)

    # --- upscaler ----------------------------------------------------------- #
    upscale_sh = Path(a.upscale_script or os.environ.get("UPSCALE_SH")
                      or (HERE / "upscale.sh")).expanduser()
    if not a.dry_run:
        if not upscale_sh.exists():
            die(f"upscale script not found: {upscale_sh}",
                "Pass --upscale-script, or set UPSCALE_SH.")
        if not os.environ.get("UPSCALER_CMD") and not os.environ.get("RESRGAN_BIN"):
            die("neither RESRGAN_BIN nor UPSCALER_CMD is set",
                "upscale.sh needs one of them. Checking now so you find out in a "
                "second rather than after the first span is cut.")

    # --- ranges and spans --------------------------------------------------- #
    ranges = parse_ranges(a.ranges, a.frames, fps, total)
    spans = build_spans(ranges, total)
    covered = sum(s.frames for s in spans)
    if covered != total:  # true by construction; checked anyway, it costs nothing
        die(f"internal error: spans cover {covered} frames, file has {total}")

    audio_src = Path(a.audio_from).resolve() if a.audio_from else base.path
    if a.audio_from:
        audio_media = probe(a.audio_from, "audio-from")
        if not audio_media.has_audio:
            die(f"--audio-from has no audio stream: {audio_src}")
    elif not base.has_audio:
        audio_src = None

    work_parent = Path(os.environ.get("WORKROOT") or out_path.parent).resolve()
    if not work_parent.is_dir():
        die(f"WORKROOT is not a directory: {work_parent}")

    print_plan(base, source, spans, upscale_sh, implied, audio_src, sec_per_frame,
               work_parent)

    if a.dry_run:
        print("dry run, stopping here.")
        return

    # --- do the work -------------------------------------------------------- #
    work = Path(tempfile.mkdtemp(prefix="patch_", dir=work_parent))
    # upscale.sh dumps frames next to its output by default; steering its WORKROOT
    # into our scratch dir means one cleanup path covers everything.
    env["WORKROOT"] = str(work)

    job = Job(base=base, source=source, fps=fps, upscale_sh=upscale_sh, env=env,
              work=work, crf=crf, cut_crf=cut_crf, reuse_preset=reuse_preset)

    started = time.time()
    upscaled_frames = 0
    try:
        pieces = []
        for i, span in enumerate(spans, 1):
            pieces.append(build_segment(job, i, span, len(spans)))
            if span.upscale:
                upscaled_frames += span.frames

        print(f"[concat] joining {len(pieces)} segments ...", flush=True)
        listing = work / "concat.txt"
        listing.write_text(
            "".join(f"file '{concat_escape(p)}'\n" for p in pieces), encoding="utf-8")
        vcat = work / "video.mp4"
        run_quiet(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                   "-i", listing, "-c", "copy", vcat], "concatenating segments")

        got = frame_count(vcat)
        if got != total:
            die(f"spliced video is {got} frames, base is {total} "
                f"({got - total:+d})",
                "Every segment checked out individually, so this is the concat "
                "step losing or duplicating frames. The result would drift against "
                "the audio, so it is not being written.",
                f"Intermediates are in {work} - rerun with --keep-temp to keep them.")

        # The frame count can be right while the timing is wrong: if the concat
        # demuxer opens a gap at a seam, every frame is present but everything
        # after the seam plays late. Duration is the cheap way to see that.
        want_sec = float(total / fps)
        measured = container_duration(vcat)
        drift = measured - want_sec
        if not (abs(drift) <= float(1 / fps)):
            die(f"spliced video runs {measured:.4f}s, expected {want_sec:.4f}s "
                f"({drift:+.4f}s, {drift * float(fps):+.2f} frames)",
                "All the frames are there, so this is a gap at one of the seams "
                "rather than a lost frame. Everything after the gap would play "
                "late against the audio.",
                f"Intermediates are in {work} - rerun with --keep-temp to keep them.")

        print(f"[mux]    {'attaching audio' if audio_src else 'writing (no audio)'} "
              "...", flush=True)
        if audio_src:
            run_quiet(["ffmpeg", "-y", "-v", "error", "-i", vcat, "-i", audio_src,
                       "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                       "-movflags", "+faststart", out_path], "muxing audio")
        else:
            run_quiet(["ffmpeg", "-y", "-v", "error", "-i", vcat, "-c", "copy",
                       "-movflags", "+faststart", out_path], "writing output")

        final = probe(out_path, "out")
        if final.frames != total:
            die(f"final file is {final.frames} frames, base is {total} "
                f"({final.frames - total:+d})",
                "The muxer changed the frame count, which should not happen. Do not "
                "ship this file.")

    finally:
        if a.keep_temp:
            print(f"scratch kept at {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)

    elapsed = time.time() - started
    print()
    print(f"wrote {out_path}")
    print(f"  {final.dims}  {final.fps} fps  {final.frames} frames  "
          f"{fmt_dur(final.duration)}  {fmt_bytes(final.size_bytes)}")
    print(f"  {upscaled_frames} frames re-upscaled, "
          f"{total - upscaled_frames} carried over from base")
    print(f"  took {fmt_eta(elapsed)}", end="")
    if upscaled_frames:
        print(f"  ({elapsed / upscaled_frames:.2f} s per upscaled frame - "
              f"set UPSCALE_SEC_PER_FRAME={elapsed / upscaled_frames:.2f} for a "
              "better estimate next time)")
    else:
        print()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        raise SystemExit(130)
