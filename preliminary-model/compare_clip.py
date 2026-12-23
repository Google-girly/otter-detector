"""
Run several otter models on one clip and write a side-by-side grid video.

Each model predicts at the image size it was trained at (read from its checkpoint),
all with the same confidence threshold, so the tiles differ only by model.

Run from the project root (otter-detector/):
  python preliminary-model/compare_clip.py ~/Desktop/otterclips/otters-full-2026-11-11-152744.mp4

Writes <clip>-compare.mp4 next to the clip, plus <clip>-compare.csv
(one row per processed frame: time, and each model's box count).
"""

import argparse
import csv
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np
from ultralytics import YOLO
from ultralytics.utils.plotting import colors

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODELS = ["v1", "v2", "v3", "v4", "v4n"]
VAL_BLOCKS_FILE = ROOT / "public-labeling" / "val_blocks.txt"
TILE_W, TILE_H = 640, 360


def val_blocks():
    if not VAL_BLOCKS_FILE.exists():
        return set()
    return {ln.strip() for ln in VAL_BLOCKS_FILE.read_text().splitlines()
            if ln.strip() and not ln.startswith("#")}


def clip_start(path: Path):
    """otters-full-2026-11-11-152744.mp4 -> datetime(2026-11-11 15:27:44), else None."""
    m = re.search(r"(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})(\d{2})", path.name)
    if not m:
        return None
    return datetime.strptime(f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}", "%Y-%m-%d %H:%M:%S")


def label(img, text, org, scale=0.7, bg=(0, 0, 0), fg=(255, 255, 255)):
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
    x, y = org
    cv2.rectangle(img, (x, y), (x + tw + 12, y + th + 12), bg, -1)
    cv2.putText(img, text, (x + 6, y + th + 6), cv2.FONT_HERSHEY_SIMPLEX, scale, fg, 2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("clip")
    ap.add_argument("--models", nargs="+", default=DEFAULT_MODELS, help="names under models/otter_<name>.pt")
    ap.add_argument("--conf", type=float, default=0.4)
    ap.add_argument("--stride", type=int, default=3, help="process every Nth frame (3 = 10 fps from 30 fps)")
    ap.add_argument("--device", default="mps")
    args = ap.parse_args()

    clip = Path(args.clip).expanduser()
    cap = cv2.VideoCapture(str(clip))
    if not cap.isOpened():
        raise SystemExit(f"can't open {clip}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    out_fps = fps / args.stride

    models = []
    for name in args.models:
        m = YOLO(str(ROOT / "models" / f"otter_{name}.pt"))
        imgsz = int((m.ckpt or {}).get("train_args", {}).get("imgsz", 640))
        models.append((name, m, imgsz))
    print("models:", ", ".join(f"{n} @ {s}" for n, _, s in models))

    start = clip_start(clip)
    vblocks = val_blocks()

    def in_val(t: float) -> bool:
        if not start:
            return False
        now = start + timedelta(seconds=t)
        return f"{now:%Y-%m-%d %H}:{now.minute // 10 * 10:02d}" in vblocks

    cols = 3
    rows = -(-(len(models) + 1) // cols)
    W, H = TILE_W * cols, TILE_H * rows
    out_mp4 = clip.with_name(clip.stem + "-compare.mp4")
    out_csv = clip.with_name(clip.stem + "-compare.csv")
    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}",
         "-r", f"{out_fps}", "-i", "-", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", str(out_mp4)],
        stdin=subprocess.PIPE)

    stats = {n: {"frames": 0, "boxes": 0, "val_frames": 0, "val_boxes": 0} for n, _, _ in models}
    n_proc = n_val = 0
    with open(out_csv, "w", newline="") as fcsv:
        w = csv.writer(fcsv)
        w.writerow(["t_sec", "clock", "val_block"] + [n for n, _, _ in models])
        idx = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if idx % args.stride:
                idx += 1
                continue
            t = idx / fps
            idx += 1
            v = in_val(t)
            n_proc += 1
            n_val += v
            clock = (start + timedelta(seconds=t)).strftime("%H:%M:%S") if start else f"{t:7.1f}s"

            tiles, counts = [], []
            raw = cv2.resize(frame, (TILE_W, TILE_H))
            label(raw, f"original  {clock}", (6, 6))
            if v:
                label(raw, "VALIDATION BLOCK (fair test)", (6, TILE_H - 40), 0.6, bg=(0, 140, 0))
            for name, m, imgsz in models:
                r = m.predict(frame, imgsz=imgsz, conf=args.conf, device=args.device, verbose=False)[0]
                img = frame.copy()
                for (x1, y1, x2, y2), c in zip(r.boxes.xyxy.int().tolist(), r.boxes.conf.tolist()):
                    col = colors(0, True)
                    cv2.rectangle(img, (x1, y1), (x2, y2), col, 3)
                    label(img, f"{c:.2f}", (x1, max(0, y1 - 34)), 0.8, bg=col)
                k = len(r.boxes)
                counts.append(k)
                s = stats[name]
                s["frames"] += k > 0
                s["boxes"] += k
                s["val_frames"] += v and k > 0
                s["val_boxes"] += k if v else 0
                tile = cv2.resize(img, (TILE_W, TILE_H))
                label(tile, f"{name}  ({imgsz})   otters: {k}", (6, 6))
                tiles.append(tile)
            tiles.append(raw)
            while len(tiles) < rows * cols:
                tiles.append(np.zeros((TILE_H, TILE_W, 3), np.uint8))
            grid = np.vstack([np.hstack(tiles[i * cols:(i + 1) * cols]) for i in range(rows)])
            ff.stdin.write(grid.tobytes())
            w.writerow([f"{t:.1f}", clock, int(v)] + counts)
            if n_proc % 300 == 0:
                print(f"  {idx}/{total} frames ({idx / max(total, 1):.0%})", flush=True)

    cap.release()
    ff.stdin.close()
    ff.wait()

    print(f"\nprocessed {n_proc} frames ({n_val} in a validation block)\n")
    print(f"{'model':6} {'frames w/ otter':>16} {'avg boxes':>10}   {'val: frames w/ otter':>21} {'avg boxes':>10}")
    for name, _, _ in models:
        s = stats[name]
        print(f"{name:6} {s['frames'] / n_proc:16.0%} {s['boxes'] / n_proc:10.2f}   "
              f"{(s['val_frames'] / n_val if n_val else 0):21.0%} {(s['val_boxes'] / n_val if n_val else 0):10.2f}")
    print(f"\nvideo: {out_mp4}\ncounts: {out_csv}")


if __name__ == "__main__":
    main()
