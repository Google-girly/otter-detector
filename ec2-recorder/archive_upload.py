"""
Upload the full-stream recordings from record_full.sh to the private Supabase
`archive` bucket, so there is a complete record of the otter cam, kept apart
from the motion clips used for training.

The project's upload limit is 50 MB a file, and a 30-minute 720p chunk is
150-330 MB, so each finished chunk is cut into ~4-minute pieces first (stream
copy, no re-encode). Pieces are named by their real start time:

  archive/2026/12/22/otters-full-2026-12-22-124649.mp4   (piece starting 12:46:49)
  archive/2026/12/22/otters-full-2026-12-22-125049.mp4   (piece starting 12:50:49)

A chunk counts as finished once it hasn't changed for 2 minutes (record_full.sh
is still writing the newest one). Uploaded chunks are listed in .uploaded.txt in
the folder, so re-running never uploads twice. Local files are kept unless
--delete-local is given, and then only after every piece uploaded.

Run from the project root (otter-detector/):
  .venv/bin/python ec2-recorder/archive_upload.py                 # upload what's finished, then exit
  .venv/bin/python ec2-recorder/archive_upload.py --watch         # keep going while record_full.sh runs
  .venv/bin/python ec2-recorder/archive_upload.py --watch --delete-local
"""

import argparse
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / "public-labeling" / ".env"     # the clips project
BUCKET = "archive"
MAX_BYTES = 50 * 1024 * 1024
PIECE_SECONDS = 240                          # ~4 min: under 50 MB at the highest bitrate seen (~11 MB/min)
SETTLE_SECONDS = 120                         # a chunk untouched this long is finished
NAME_RE = re.compile(r"otters-full-(\d{4}-\d{2}-\d{2}-\d{6})")


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return float(out.stdout.strip() or 0)


def split(src: Path, out_dir: Path, seconds: int) -> list[Path]:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:v", "-c", "copy",
                    "-f", "segment", "-segment_time", str(seconds), "-reset_timestamps", "1",
                    str(out_dir / "part-%03d.mp4")], check=True)
    return sorted(out_dir.glob("part-*.mp4"))


def pieces(src: Path, tmp: Path) -> list[Path]:
    """Cut src into pieces under MAX_BYTES, halving the piece length if one is still too big."""
    seconds = PIECE_SECONDS
    while True:
        for p in tmp.glob("part-*.mp4"):
            p.unlink()
        parts = split(src, tmp, seconds)
        if all(p.stat().st_size < MAX_BYTES for p in parts) or seconds <= 30:
            return parts
        seconds //= 2


def upload(env, key: str, path: Path):
    url = f"{env['SUPABASE_URL']}/storage/v1/object/{BUCKET}/{key}"
    headers = {"Authorization": f"Bearer {env['SUPABASE_SERVICE_KEY']}",
               "Content-Type": "video/mp4", "x-upsert": "true"}
    for attempt in range(6):
        with open(path, "rb") as f:
            r = requests.post(url, headers=headers, data=f, timeout=600)
        if r.ok:
            return
        if r.status_code not in (429, 500, 502, 503, 504):
            break
        time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"{key}: {r.status_code} {r.text[:200]}")


def archive_chunk(env, src: Path) -> int:
    m = NAME_RE.search(src.name)
    if not m:
        print(f"  skip {src.name}: no timestamp in name")
        return 0
    start = datetime.strptime(m.group(1), "%Y-%m-%d-%H%M%S")
    with tempfile.TemporaryDirectory() as td:
        parts = pieces(src, Path(td))
        offset = 0.0
        for p in parts:
            if p.stat().st_size >= MAX_BYTES:
                raise RuntimeError(f"{src.name}: a piece is still {p.stat().st_size / 1e6:.0f} MB")
            t = start + timedelta(seconds=round(offset))
            key = f"{t:%Y/%m/%d}/otters-full-{t:%Y-%m-%d-%H%M%S}.mp4"
            upload(env, key, p)
            offset += duration(p)
        return len(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="~/Desktop/otter-archive", help="where record_full.sh writes")
    ap.add_argument("--watch", action="store_true", help="keep checking until no chunk has changed for 10 minutes")
    ap.add_argument("--delete-local", action="store_true", help="delete each chunk after all its pieces uploaded")
    args = ap.parse_args()

    env = dotenv_values(ENV)
    if not env.get("SUPABASE_URL") or not env.get("SUPABASE_SERVICE_KEY"):
        sys.exit(f"SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in {ENV}")
    folder = Path(args.dir).expanduser()
    done_file = folder / ".uploaded.txt"

    while True:
        done = set(done_file.read_text().split()) if done_file.exists() else set()
        chunks = sorted(folder.glob("otters-full-*.mp4"))
        now = time.time()
        for src in chunks:
            if src.name in done or now - src.stat().st_mtime < SETTLE_SECONDS:
                continue
            print(f"[archive] {src.name} ({src.stat().st_size / 1e6:.0f} MB)", flush=True)
            try:
                n = archive_chunk(env, src)
            except Exception as ex:  # noqa: BLE001 - log and retry on the next pass
                print(f"  FAILED, will retry: {ex}", flush=True)
                continue
            with open(done_file, "a") as f:
                f.write(src.name + "\n")
            print(f"  uploaded {n} pieces", flush=True)
            if args.delete_local:
                src.unlink()
        if not args.watch:
            return
        newest = max((c.stat().st_mtime for c in chunks), default=0)
        pending = [c for c in chunks if c.name not in done and c.exists()]
        if not pending and time.time() - newest > 600:
            print("[archive] recorder idle and everything uploaded: done", flush=True)
            return
        time.sleep(60)


if __name__ == "__main__":
    main()
