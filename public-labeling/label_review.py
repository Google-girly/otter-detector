"""
Label review: find frames where the model and the volunteer label disagree, and fix
the label on the spot.

Runs locally. Reads the exported dataset (images on disk), the CURRENT labels from the
labeling Supabase project, and a model's predictions; then serves a review page on
http://127.0.0.1:8765. Saving a frame writes its boxes to Supabase exactly the way the
admin page does (update in place, so the volunteer keeps credit). Nothing is written
until you press Save.

Categories (a frame can be in several):
  empty_but_otter  label says "No otters", model sees one
  box_mismatch     model box overlaps a label box, but IoU < 0.5 (disagree on extent)
  missed           a label box with nothing from the model near it
  extra            a model box with no label near it, on a frame that has labels

Run from public-labeling/:
  ../.venv/bin/python label_review.py                       # v4n, conf 0.25, dataset_v4
  ../.venv/bin/python label_review.py --model ../models/otter_v4.pt --conf 0.25
After fixing labels, export a new dataset (export_dataset.py --out dataset_v5) to train on them.
"""

import argparse
import json
from pathlib import Path

import numpy as np
import uvicorn
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from supabase import create_client

HERE = Path(__file__).resolve().parent
LABEL_ENV = HERE / "labeling-ui" / ".env"


def fetch_all(sb, table, cols, **eq):
    out, start = [], 0
    while True:
        q = sb.table(table).select(cols)
        for k, v in eq.items():
            q = q.eq(k, v)
        page = q.range(start, start + 999).execute().data
        out += page
        if len(page) < 1000:
            return out
        start += 1000


def norm_box(b):
    """Volunteer box {x,y,width,height} (may be drawn backwards) -> [x1,y1,x2,y2]."""
    x, y, w, h = b["x"], b["y"], b["width"], b["height"]
    if w < 0:
        x, w = x + w, -w
    if h < 0:
        y, h = y + h, -h
    return [x, y, x + w, y + h]


def iou_matrix(a, b):
    if not len(a) or not len(b):
        return np.zeros((len(a), len(b)))
    a, b = np.asarray(a, float), np.asarray(b, float)
    x1 = np.maximum(a[:, None, 0], b[None, :, 0]); y1 = np.maximum(a[:, None, 1], b[None, :, 1])
    x2 = np.minimum(a[:, None, 2], b[None, :, 2]); y2 = np.minimum(a[:, None, 3], b[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    area = lambda r: (r[:, 2] - r[:, 0]) * (r[:, 3] - r[:, 1])
    return inter / (area(a)[:, None] + area(b)[None, :] - inter + 1e-9)


def keep_locations(old, new):
    """Copy water/land/underwater tags from the old boxes onto the new boxes they overlap."""
    M = iou_matrix([norm_box(b) for b in old], [norm_box(b) for b in new])
    while M.size and M.max() >= 0.5:   # best overlap first, each box used once
        i, j = np.unravel_index(M.argmax(), M.shape)
        if old[i].get("locations"):
            new[j]["locations"] = old[i]["locations"]
        M[i, :] = M[:, j] = 0


def categorize(labels, preds):
    """labels: [[x1,y1,x2,y2]], preds: [[x1,y1,x2,y2,conf]] -> (categories, score)."""
    cats, score = set(), 0.0
    pb = [p[:4] for p in preds]
    M = iou_matrix(pb, labels)
    if not labels and preds:
        cats.add("empty_but_otter")
        score = max(p[4] for p in preds)
    for j in range(len(labels)):
        best = M[:, j].max() if len(pb) else 0
        if best < 0.1:
            cats.add("missed"); score = max(score, 0.5)
        elif best < 0.5:
            cats.add("box_mismatch"); score = max(score, 1 - best)
    if labels:
        for i, p in enumerate(preds):
            if M[i].max() < 0.1:
                cats.add("extra"); score = max(score, p[4])
    return sorted(cats), round(float(score), 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=str(HERE.parent / "models" / "otter_v4n.pt"))
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--dataset", default="dataset_v4")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--device", default="mps")
    args = ap.parse_args()

    ds = HERE / args.dataset
    env = dotenv_values(LABEL_ENV)
    sb = create_client(env["SUPABASE_URL"], env["SUPABASE_SERVICE_KEY"])

    # --- current labels from Supabase (so fixes made elsewhere show up) ---
    print("Fetching labels from Supabase...")
    images = {r["storage_path"]: r["id"] for r in fetch_all(sb, "images", "id, storage_path", is_labeled=True)}
    names = {p["id"]: p.get("full_name") or "" for p in fetch_all(sb, "profiles", "id, full_name")}
    latest = {}
    for lab in sorted(fetch_all(sb, "labels", "image_id, boxes, labeled_by, user_id, created_at"),
                      key=lambda r: r["created_at"]):
        latest[lab["image_id"]] = lab

    # --- model predictions, cached per model+conf so restarts are instant ---
    model_path = Path(args.model).resolve()
    cache = ds / f"preds_{model_path.stem}_{args.conf}.json"
    frames = []
    for split in ("train", "valid"):
        for img in sorted((ds / split / "images").glob("*.jpg")):
            clip = img.stem.rsplit("_", 1)[0]
            frames.append({"split": split, "name": img.name, "path": f"{clip}/{img.name}"})
    if cache.exists():
        preds = json.loads(cache.read_text())
    else:
        from ultralytics import YOLO
        m = YOLO(str(model_path))
        imgsz = int((m.ckpt or {}).get("train_args", {}).get("imgsz", 640))
        print(f"Running {model_path.name} @ {imgsz}, conf {args.conf} on {len(frames)} frames...")
        preds = {}
        for i, f in enumerate(frames, 1):
            r = m.predict(str(ds / f["split"] / "images" / f["name"]), imgsz=imgsz, conf=args.conf,
                          device=args.device, verbose=False)[0]
            preds[f["name"]] = [[*map(lambda v: round(v, 1), b), round(c, 3)]
                                for b, c in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist())]
            if i % 500 == 0:
                print(f"  {i}/{len(frames)}")
        cache.write_text(json.dumps(preds))

    items = []
    for f in frames:
        img_id = images.get(f["path"])
        lab = latest.get(img_id) if img_id else None
        if not lab:
            continue
        boxes = [norm_box(b) for b in (lab["boxes"] or [])]
        p = preds.get(f["name"], [])
        cats, score = categorize(boxes, p)
        items.append({**f, "id": img_id, "labels": boxes, "preds": p, "cats": cats, "score": score,
                      "labeler": names.get(lab.get("user_id")) or lab.get("labeled_by") or ""})
    flagged = [it for it in items if it["cats"]]
    flagged.sort(key=lambda it: (-it["score"], it["name"]))
    counts = {}
    for it in flagged:
        for c in it["cats"]:
            counts[f"{it['split']}:{c}"] = counts.get(f"{it['split']}:{c}", 0) + 1
    print(f"{len(flagged)} of {len(items)} frames flagged: {counts}")

    app = FastAPI()

    @app.get("/", response_class=HTMLResponse)
    def page():
        return (HERE / "label_review.html").read_text()

    @app.get("/api/items")
    def get_items():
        return {"items": flagged, "model": model_path.name, "conf": args.conf}

    @app.get("/img/{split}/{name}")
    def img(split: str, name: str):
        p = (ds / split / "images" / name).resolve()
        if split not in ("train", "valid") or p.parent != (ds / split / "images").resolve() or not p.exists():
            raise HTTPException(404)
        return FileResponse(p)

    @app.put("/api/label/{image_id}")
    def save(image_id: str, payload: dict):
        # Same write as main.py update_label (the admin page): in place, volunteer keeps credit.
        boxes = [{"x": round(b[0], 1), "y": round(b[1], 1), "width": round(b[2] - b[0], 1),
                  "height": round(b[3] - b[1], 1)} for b in payload["boxes"]]
        now = sb.table("labels").select("boxes").eq("image_id", image_id).limit(1).execute().data
        keep_locations(now[0]["boxes"] or [] if now else [], boxes)
        upd = sb.table("labels").update({"boxes": boxes, "has_otter": len(boxes) > 0}) \
            .eq("image_id", image_id).execute()
        if not upd.data:
            sb.table("labels").insert({"image_id": image_id, "boxes": boxes, "labeled_by": "admin",
                                       "has_otter": len(boxes) > 0}).execute()
        sb.table("images").update({"is_labeled": True}).eq("id", image_id).execute()
        for it in flagged:
            if it["id"] == image_id:
                it["labels"] = payload["boxes"]
        return {"ok": True, "n": len(boxes)}

    print(f"\nOpen http://127.0.0.1:{args.port}   (Ctrl+C to stop)")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
