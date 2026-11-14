"""Rank the unlabeled frames by how much a human label would teach the model.

Runs a model over every `images` row with is_labeled = false (labeling project,
labeling-ui/.env), scores each frame, and writes a ranked CSV. Highest score =
label it first.

Score per frame (0..1, higher = more useful to label):
  - uncertainty: for each box, 1.0 when conf is at --center, falling linearly
    to 0 at conf 0 or conf 1. The frame takes its most uncertain box.
  - disagreement (only with --compare): boxes one model finds at conf >= 0.25
    that the other model has no overlapping box for. v2 misses about half the
    otters, so on its own it is confidently wrong on many frames where it sees
    nothing; checking against the more aggressive v1 brings those frames up.
  score = max(uncertainty, disagreement)

--per-clip caps how many frames from one clip can sit near the top. Frames
from the same clip are near-duplicates, so the next one from that clip only
ranks after every other clip has had its turn.

Predictions are cached in a JSONL file, so an interrupted run picks up where it
left off and a re-rank with different settings doesn't re-run the model.

    ../.venv/bin/python rank_unlabeled.py --limit 50                 # quick try
    ../.venv/bin/python rank_unlabeled.py                            # all, v2 only
    ../.venv/bin/python rank_unlabeled.py --compare ../models/otter_v1.pt
    ../.venv/bin/python rank_unlabeled.py --write-db                 # also set images.priority
                                                                     # (run db/add_priority.sql first)
"""
import argparse
import csv
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import httpx
import numpy as np
from dotenv import dotenv_values
from supabase import create_client
from ultralytics import YOLO

HERE = Path(__file__).resolve().parent
LABEL_ENV = HERE / "labeling-ui" / ".env"
FRAMES_BUCKET = "frames"
PAGE = 1000          # PostgREST caps a select at 1000 rows
BATCH = 16           # frames per model.predict call
MIN_CONF = 0.05      # ask the model for weak boxes too; they're the uncertain ones
AGREE_CONF = 0.25    # a box counts as a "detection" for disagreement at this conf
IOU_MATCH = 0.3


def client():
    env = dotenv_values(LABEL_ENV)
    url, key = env.get("SUPABASE_URL"), env.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        sys.exit(f"SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in {LABEL_ENV}")
    return create_client(url, key)


def fetch_unlabeled(sb, limit: int) -> list[dict]:
    rows, start = [], 0
    while True:
        page = (sb.table("images").select("id, storage_path").eq("is_labeled", False)
                .order("id").range(start, start + PAGE - 1).execute().data)
        rows += page
        if len(page) < PAGE or (limit and len(rows) >= limit):
            break
        start += PAGE
    return rows[:limit] if limit else rows


_local = threading.local()


def download(sb, path: str):
    # The frames bucket is public, so fetch over plain HTTP. Each thread gets its
    # own connection: sharing the Supabase client across threads garbles requests.
    if not hasattr(_local, "http"):
        _local.http = httpx.Client(timeout=30)
    url = sb.storage.from_(FRAMES_BUCKET).get_public_url(path).rstrip("?")
    for attempt in range(4):
        try:
            r = _local.http.get(url)
            r.raise_for_status()
            img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                return img
            raise ValueError("not a readable image")
        except Exception as e:  # noqa: BLE001 — one missing frame shouldn't stop the run
            if attempt == 3:
                print(f"  skip {path}: {e}", file=sys.stderr)
                return None
            time.sleep(2 ** attempt)


def boxes_of(result) -> list[dict]:
    b = result.boxes
    if b is None or not len(b):
        return []
    return [{"xyxy": [round(float(v), 1) for v in xyxy], "conf": round(float(c), 4)}
            for xyxy, c in zip(b.xyxy, b.conf)]


def iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def uncertainty(boxes, center: float) -> float:
    def u(c):
        return 1 - (center - c) / center if c <= center else 1 - (c - center) / (1 - center)
    return max((u(b["conf"]) for b in boxes), default=0.0)


def disagreement(a, b) -> float:
    a = [x["xyxy"] for x in a if x["conf"] >= AGREE_CONF]
    b = [x["xyxy"] for x in b if x["conf"] >= AGREE_CONF]
    if not a and not b:
        return 0.0
    unmatched = sum(not any(iou(x, y) >= IOU_MATCH for y in b) for x in a)
    unmatched += sum(not any(iou(y, x) >= IOU_MATCH for x in a) for y in b)
    return unmatched / (len(a) + len(b))


def load_cache(path: Path) -> dict:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            out[r["id"]] = r
    return out


def predict_all(sb, rows, models: dict, cache_path: Path, device: str, imgsz: int):
    cache = load_cache(cache_path)
    todo = [r for r in rows if r["id"] not in cache
            or any(k not in cache[r["id"]]["preds"] for k in models)]
    print(f"{len(rows)} unlabeled frames, {len(rows) - len(todo)} cached, {len(todo)} to run")
    if not todo:
        return cache

    with open(cache_path, "a") as fh, ThreadPoolExecutor(8) as pool:
        # Download the next batch while the model is working on this one.
        batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
        pending = pool.map(lambda p: download(sb, p), [r["storage_path"] for r in batches[0]])
        for bi, batch in enumerate(batches):
            imgs = list(pending)
            if bi + 1 < len(batches):
                pending = pool.map(lambda p: download(sb, p),
                                   [r["storage_path"] for r in batches[bi + 1]])
            keep = [(r, im) for r, im in zip(batch, imgs) if im is not None]
            if not keep:
                continue
            frames = [im for _, im in keep]
            per_model = {name: m.predict(frames, conf=MIN_CONF, device=device, imgsz=imgsz,
                                         verbose=False)
                         for name, m in models.items()}
            for i, (r, _) in enumerate(keep):
                rec = cache.get(r["id"], {"id": r["id"], "storage_path": r["storage_path"],
                                          "preds": {}})
                for name, results in per_model.items():
                    rec["preds"][name] = boxes_of(results[i])
                cache[r["id"]] = rec
                fh.write(json.dumps(rec) + "\n")
            fh.flush()
            done = min((bi + 1) * BATCH, len(todo))
            if bi % 10 == 0 or done == len(todo):
                print(f"  {done}/{len(todo)}", flush=True)
    return cache


def rank(rows, cache, primary: str, compare: str | None, center: float, per_clip: int):
    scored = []
    for r in rows:
        rec = cache.get(r["id"])
        if not rec:
            continue  # download failed
        p = rec["preds"].get(primary, [])
        unc = uncertainty(p, center)
        dis = disagreement(p, rec["preds"].get(compare, [])) if compare else 0.0
        scored.append({
            "image_id": r["id"],
            "storage_path": r["storage_path"],
            "clip": r["storage_path"].rsplit("/", 1)[0] if "/" in r["storage_path"] else "",
            "score": round(max(unc, dis), 4),
            "uncertainty": round(unc, 4),
            "disagreement": round(dis, 4),
            "max_conf": max((b["conf"] for b in p), default=0.0),
            "n_boxes": sum(b["conf"] >= AGREE_CONF for b in p),
        })
    scored.sort(key=lambda s: (s["score"], s["uncertainty"]), reverse=True)

    if per_clip:
        # Round-robin by clip: a clip's (n+1)th-best frame waits behind every
        # clip's nth-best, so the top of the list covers as many clips as possible.
        seen: dict[str, int] = {}
        for s in scored:
            seen[s["clip"]] = seen.get(s["clip"], 0) + 1
            s["tier"] = (seen[s["clip"]] - 1) // per_clip
        scored.sort(key=lambda s: (s["tier"], -s["score"], -s["uncertainty"]))
        for s in scored:
            del s["tier"]

    for i, s in enumerate(scored, 1):
        s["rank"] = i
    return scored


def write_priority(sb, ranked):
    # priority = how far from the bottom of the list, so ORDER BY priority DESC
    # serves rank 1 first. Rows that already hold the right value are skipped, so
    # an interrupted write can just be re-run.
    n = len(ranked)
    current, start = {}, 0
    while True:
        page = (sb.table("images").select("id, priority").eq("is_labeled", False)
                .order("id").range(start, start + PAGE - 1).execute().data)
        current.update({r["id"]: r["priority"] for r in page})
        if len(page) < PAGE:
            break
        start += PAGE
    todo = [s for s in ranked if current.get(s["image_id"]) != n - s["rank"] + 1]
    print(f"writing images.priority: {n - len(todo)} already set, {len(todo)} to write")

    for i, s in enumerate(todo, 1):
        for attempt in range(5):
            try:
                sb.table("images").update({"priority": n - s["rank"] + 1}) \
                    .eq("id", s["image_id"]).execute()
                break
            except Exception as e:  # noqa: BLE001
                # Supabase drops a connection after ~10k requests; reconnect and retry.
                if attempt == 4:
                    raise
                print(f"  connection dropped ({type(e).__name__}); reconnecting", flush=True)
                time.sleep(2 ** attempt)
                sb = client()
        if i % 500 == 0 or i == len(todo):
            print(f"  {i}/{len(todo)}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", default=str(HERE.parent / "models" / "otter_v2.pt"))
    ap.add_argument("--compare", help="second model for disagreement, e.g. ../models/otter_v1.pt")
    ap.add_argument("--center", type=float, default=0.45,
                    help="confidence counted as most uncertain (default 0.45, the middle "
                         "of the pipeline's 0.25-0.60 review band)")
    ap.add_argument("--per-clip", type=int, default=3,
                    help="frames per clip in each round of the ranking (0 = no cap)")
    ap.add_argument("--limit", type=int, default=0, help="only the first N unlabeled frames")
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--device", default=None, help="mps / cpu / cuda (default: mps if available)")
    ap.add_argument("--out", default=str(HERE / "uncertainty_rank.csv"))
    ap.add_argument("--cache", default=str(HERE / "uncertainty_cache.jsonl"))
    ap.add_argument("--write-db", action="store_true",
                    help="also store the ranking in images.priority (needs db/add_priority.sql)")
    args = ap.parse_args()

    if args.device is None:
        import torch
        args.device = "mps" if torch.backends.mps.is_available() else "cpu"

    sb = client()
    rows = fetch_unlabeled(sb, args.limit)
    if not rows:
        sys.exit("no unlabeled frames")

    models = {Path(args.model).stem: YOLO(args.model)}
    if args.compare:
        models[Path(args.compare).stem] = YOLO(args.compare)
    primary = Path(args.model).stem
    compare = Path(args.compare).stem if args.compare else None

    cache = predict_all(sb, rows, models, Path(args.cache), args.device, args.imgsz)
    ranked = rank(rows, cache, primary, compare, args.center, args.per_clip)

    cols = ["rank", "score", "uncertainty", "disagreement", "max_conf", "n_boxes",
            "clip", "storage_path", "image_id"]
    with open(args.out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(ranked)

    top = ranked[:1000]
    print(f"\nwrote {args.out}  ({len(ranked)} frames)")
    print(f"top 1000: {len({s['clip'] for s in top})} clips, "
          f"score >= {top[-1]['score'] if top else 0:.2f}, "
          f"{sum(s['n_boxes'] == 0 for s in top)} with no box at conf >= {AGREE_CONF}")
    print(f"all: {sum(s['score'] == 0 for s in ranked)} frames scored 0 "
          f"(the model sees nothing; label a sample of these too)")

    if args.write_db:
        write_priority(sb, ranked)


if __name__ == "__main__":
    main()
