"""Cut the motion clips in Supabase into frames that volunteers can label.

Two Supabase projects are involved:
  - clips project   (public-labeling/.env)             -> `clips` bucket + table
  - labeling project (public-labeling/labeling-ui/.env) -> `frames` bucket + `images` table

For every row in `clips` with is_processed = false:
  1. download the mp4 from the private `clips` bucket
  2. extract JPEG frames with ffmpeg (FRAME_FPS, default 1 per second) and drop
     night-mode frames: the cam goes gray ~20 min after sunset, and gray frames
     are left out of labeling (colorfulness under NIGHT_COLORFULNESS)
  3. upload them to the public `frames` bucket at <clip-name>/<clip-name>_00001.jpg
  4. insert one `images` row per frame (storage_path is relative to the bucket,
     which is what labeling-ui/src/supabase.js frameUrl() expects), stamped with
     when it was filmed (captured_at, clip_name, clip_offset_s, time_quality —
     see frame_time() and db/add_captured_at.sql)
  5. mark the clip is_processed = true

Safe to re-run: uploads upsert, existing images rows are skipped, and finished
clips are not touched again. Needs db/volunteer_schema.sql to have been run.

    ../.venv/bin/python clips_to_frames.py               # all unprocessed clips
    ../.venv/bin/python clips_to_frames.py --limit 2     # try a couple first
    ../.venv/bin/python clips_to_frames.py --fps 0.5     # fewer, less-repetitive frames
    ../.venv/bin/python clips_to_frames.py --watch       # keep going: cut each new clip
                                                         # as soon as the recorder uploads it
    ../.venv/bin/python clips_to_frames.py --backfill-times   # stamp frames cut before
                                                              # captured_at existed (assumes 1 fps)
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
import time

import cv2
import numpy as np
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from supabase import create_client

HERE = Path(__file__).resolve().parent
CLIPS_ENV = HERE / ".env"
LABEL_ENV = HERE / "labeling-ui" / ".env"

CLIPS_BUCKET = "clips"
FRAMES_BUCKET = "frames"

# Must match ec2-recorder/motion_recorder.py: clips are named for the minute motion
# tripped, in Pacific time, and start PREROLL_SECONDS before that.
LOCAL_TZ = ZoneInfo("America/Los_Angeles")
PREROLL_SECONDS = 3
CLIP_NAME_RE = re.compile(r"otters-(\d{4}-\d\d-\d\d-\d{4})")
# Hasler-Suesstrunk colorfulness: night-mode (gray) frames score under 10,
# daylight 15+ (same cut used for excluded_frames.txt on 2026-12-22).
NIGHT_COLORFULNESS = 10.0
FRAME_NUM_RE = re.compile(r"_(\d+)\.jpg$")


def clip_start(clip_name: str, clip: dict | None):
    """When the clip's first frame was filmed, and how far to trust it.

    The filename only gives the minute. The clips row is written right after the
    upload finishes, so created_at - duration_s pins the start to a few seconds,
    when that lands inside the filename's minute. If it doesn't (row re-written
    later, or the stream stalled and the reader padded the clip with repeated
    frames, so the video is longer than the real time that passed), fall back.

    Returns (start, quality, offsets_are_real_time)."""
    m = CLIP_NAME_RE.match(clip_name)
    if not m:
        return None, None, False
    minute = datetime.strptime(m[1], "%Y-%m-%d-%H%M").replace(tzinfo=LOCAL_TZ)
    earliest = minute - timedelta(seconds=PREROLL_SECONDS)
    if not clip or not clip.get("duration_s"):
        return earliest, "minute", True           # row gone: trust the minute only
    created = datetime.fromisoformat(clip["created_at"])
    upload_s = (clip.get("size_bytes") or 0) / 1e6  # ~1 MB/s upload guess
    est = created - timedelta(seconds=clip["duration_s"] + upload_s)
    if earliest - timedelta(seconds=10) <= est <= minute + timedelta(seconds=60 + 10):
        return min(max(est, earliest), minute + timedelta(seconds=60)), "seconds", True
    if (created - minute).total_seconds() + 5 < clip["duration_s"]:
        return earliest, "clip", False            # padded clip: offset isn't elapsed time
    return earliest, "minute", True               # row written late: minute only


def frame_time(clip_name: str, clip: dict | None, frame_num: int, fps: float) -> dict:
    """The images-row time fields for frame `frame_num` (1-based) of a clip."""
    start, quality, real = clip_start(clip_name, clip)
    offset = (frame_num - 1) / fps
    if start is None:
        return {"clip_name": clip_name, "clip_offset_s": offset}
    at = start + timedelta(seconds=offset) if real else start
    return {"captured_at": at.isoformat(), "clip_name": clip_name,
            "clip_offset_s": offset, "time_quality": quality}


def client(env_file: Path):
    env = dotenv_values(env_file)
    url, key = env.get("SUPABASE_URL"), env.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        sys.exit(f"SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in {env_file}")
    return create_client(url, key)


def ensure_frames_bucket(sb):
    if FRAMES_BUCKET not in {b.name for b in sb.storage.list_buckets()}:
        sb.storage.create_bucket(FRAMES_BUCKET, options={"public": True})
        print(f"created public bucket '{FRAMES_BUCKET}'")


def ensure_images_table(sb):
    try:
        sb.table("images").select("id").limit(1).execute()
    except Exception:  # noqa: BLE001
        sys.exit("Table 'images' is missing. Run db/volunteer_schema.sql in the "
                 "Supabase SQL Editor first, then re-run this script.")
    try:
        sb.table("images").select("captured_at,clip_name,clip_offset_s,time_quality").limit(1).execute()
    except Exception:  # noqa: BLE001
        sys.exit("images has no captured_at columns yet. Run db/add_captured_at.sql "
                 "in the Supabase SQL Editor first, then re-run this script.")


def colorfulness(jpg: Path) -> float:
    b, g, r = cv2.imread(str(jpg)).astype(np.float32).transpose(2, 0, 1)
    rg, yb = r - g, 0.5 * (r + g) - b
    return float(np.hypot(rg.std(), yb.std()) + 0.3 * np.hypot(rg.mean(), yb.mean()))


def extract(clip_path: Path, out_dir: Path, stem: str, fps: float) -> list[Path]:
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(clip_path),
         "-vf", f"fps={fps}", "-q:v", "2", str(out_dir / f"{stem}_%05d.jpg")],
        check=True,
    )
    return sorted(out_dir.glob("*.jpg"))


def process_clip(src, sb, clip: dict, fps: float) -> int:
    stem = Path(clip["filename"]).stem
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        mp4 = tmp / clip["filename"]
        mp4.write_bytes(src.storage.from_(CLIPS_BUCKET).download(clip["storage_path"]))
        frames_dir = tmp / "frames"
        frames_dir.mkdir()
        frames = extract(mp4, frames_dir, stem, fps)
        n_cut = len(frames)
        frames = [f for f in frames if colorfulness(f) >= NIGHT_COLORFULNESS]
        night = n_cut - len(frames)

        paths = [f"{stem}/{f.name}" for f in frames]
        existing = set()
        for i in range(0, len(paths), 200):  # in batches: hundreds of paths overflow the URL (400)
            existing |= {r["storage_path"] for r in sb.table("images").select("storage_path")
                         .in_("storage_path", paths[i:i + 200]).execute().data}
        new_rows = []
        for f, path in zip(frames, paths):
            sb.storage.from_(FRAMES_BUCKET).upload(
                path, f.read_bytes(),
                {"content-type": "image/jpeg", "upsert": "true"},
            )
            if path not in existing:
                num = int(FRAME_NUM_RE.search(f.name)[1])
                new_rows.append({"filename": f.name, "storage_path": path,
                                 **frame_time(stem, clip, num, fps)})
        if new_rows:
            sb.table("images").insert(new_rows).execute()

    # An all-night clip is marked processed too (with no frames), so it isn't
    # downloaded again on every run; the mp4 stays in the clips bucket.
    src.table("clips").update({"is_processed": True}).eq("id", clip["id"]).execute()
    return len(new_rows), night


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fps", type=float, default=float(os.getenv("FRAME_FPS", 1)))
    ap.add_argument("--limit", type=int, default=0, help="stop after N clips (0 = all)")
    ap.add_argument("--watch", action="store_true",
                    help="keep running and cut new clips as they finish uploading")
    ap.add_argument("--interval", type=float, default=60, help="seconds between checks in --watch mode")
    ap.add_argument("--backfill-times", action="store_true",
                    help="fill captured_at for frames that don't have it yet (cut at 1 fps), then exit")
    args = ap.parse_args()

    src = client(CLIPS_ENV)  # where the clips live
    sb = client(LABEL_ENV)   # where volunteers label

    ensure_images_table(sb)
    if args.backfill_times:
        backfill_times(src, sb)
        return
    ensure_frames_bucket(sb)

    if not args.watch:
        run_once(src, sb, args)
        return
    print(f"watching for new clips every {args.interval:.0f}s (Ctrl-C to stop)", flush=True)
    while True:
        try:
            run_once(src, sb, args, quiet=True)
        except Exception as e:  # noqa: BLE001 — a network blip shouldn't stop the watcher
            print(f"check failed ({e}); retrying", flush=True)
        time.sleep(args.interval)


def backfill_times(src, sb, fps: float = 1.0):
    """Stamp captured_at on frames cut before the column existed. Every frame on
    the site so far was cut at 1 fps (frame counts match clip lengths)."""
    clips = {Path(c["filename"]).stem: c for c in
             src.table("clips").select("filename,duration_s,size_bytes,created_at").execute().data}
    rows, start = [], 0
    while True:
        page = (sb.table("images").select("id,filename,storage_path").is_("captured_at", "null")
                .order("id").range(start, start + 999).execute().data)
        rows += page
        start += 1000
        if len(page) < 1000:
            break
    updates = []
    for r in rows:
        stem = r["storage_path"].split("/")[0]
        num = FRAME_NUM_RE.search(r["filename"])
        if num:
            updates.append({**r, **frame_time(stem, clips.get(stem), int(num[1]), fps)})
    for i in range(0, len(updates), 500):
        sb.table("images").upsert(updates[i:i + 500], on_conflict="id").execute()
    tally = {}
    for u in updates:
        tally[u.get("time_quality")] = tally.get(u.get("time_quality"), 0) + 1
    print(f"stamped {len(updates)} of {len(rows)} frames: {tally}")


def run_once(src, sb, args, quiet=False):
    q = src.table("clips").select("*").eq("is_processed", False).order("created_at")
    if args.limit:
        q = q.limit(args.limit)
    clips = q.execute().data
    if quiet and not clips:
        return
    print(f"{time.strftime('%H:%M')} {len(clips)} unprocessed clip(s), {args.fps} fps", flush=True)

    total = 0
    for i, clip in enumerate(clips, 1):
        try:
            n, night = process_clip(src, sb, clip, args.fps)
        except Exception as e:  # noqa: BLE001
            print(f"[{i}/{len(clips)}] {clip['filename']}: FAILED ({e})")
            continue
        total += n
        skipped = f" ({night} night frames skipped)" if night else ""
        print(f"[{i}/{len(clips)}] {clip['filename']}: {n} frames{skipped}", flush=True)

    count = sb.table("images").select("id", count="exact").eq("is_labeled", False).limit(1).execute().count
    print(f"done: {total} new frames; {count} images waiting to be labeled", flush=True)


if __name__ == "__main__":
    main()
