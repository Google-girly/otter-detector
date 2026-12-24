"""
Export the water / land / underwater tags made in the admin page's Locations tab.

Writes locations.csv with one row per tagged otter box. Read-only on Supabase.

Run from public-labeling/:
  ../.venv/bin/python export_locations.py                      # -> locations.csv
  ../.venv/bin/python export_locations.py --sort-into sorted   # also copy frames into folders:
        sorted/water, sorted/water+land, ...  A frame goes in the folder of every
        combination that one of its otters has, so it can be in more than one.
"""

import argparse
import csv
import shutil
import sys
from collections import Counter
from pathlib import Path

import requests
from dotenv import dotenv_values
from supabase import create_client

from export_dataset import FRAMES_BUCKET, LABEL_ENV

HERE = Path(__file__).resolve().parent
TAGS = ("water", "land", "underwater")
COORDS = ("x", "y", "width", "height")


def main():
    ap = argparse.ArgumentParser(description="Location tags -> CSV, and optionally folders of frames")
    ap.add_argument("--out", default="locations.csv")
    ap.add_argument("--sort-into", metavar="DIR")
    args = ap.parse_args()

    env = dotenv_values(LABEL_ENV)
    sb = create_client(env["SUPABASE_URL"], env["SUPABASE_SERVICE_KEY"])
    labels = []
    while True:   # PostgREST returns at most 1000 rows at a time
        page = (sb.table("labels").select("boxes, images!inner(storage_path, captured_at, time_quality)")
                .eq("has_otter", True).order("id").range(len(labels), len(labels) + 999).execute().data)
        labels += page
        if len(page) < 1000:
            break
    rows, folders = [], set()
    for lab in labels:
        img = lab["images"]
        for i, b in enumerate(lab["boxes"] or [], 1):
            tags = b.get("locations") or []
            if tags:
                rows.append([img["storage_path"], img["captured_at"], img["time_quality"], i,
                             *(b[k] for k in COORDS), *(int(t in tags) for t in TAGS)])
                folders.add(("+".join(t for t in TAGS if t in tags), img["storage_path"]))
    if not rows:
        sys.exit("No otters have location tags yet.")
    with open(HERE / args.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["path", "captured_at", "time_quality", "otter", *COORDS, *TAGS])
        w.writerows(sorted(rows, key=lambda r: (r[0], r[3])))
    print(f"{len(rows)} otters -> {HERE / args.out}")
    if not args.sort_into:
        return

    out = HERE / args.sort_into
    if out.exists() and any(out.iterdir()):
        sys.exit(f"{out} already has files; pick a new folder so old tags can't mix in")
    local = {p.name: p for p in HERE.glob("dataset_v*/*/images/*.jpg")}   # skip re-downloading exported frames
    counts, failed = Counter(), 0
    for folder, path in sorted(folders):
        dest = out / folder / Path(path).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.name in local:
            shutil.copy2(local[dest.name], dest)
        else:
            r = requests.get(f"{env['SUPABASE_URL']}/storage/v1/object/public/{FRAMES_BUCKET}/{path}", timeout=60)
            if r.status_code != 200:
                print(f"  SKIP {path} ({r.status_code})")
                failed += 1
                continue
            dest.write_bytes(r.content)
        counts[folder] += 1
    for folder, n in counts.most_common():
        print(f"{n:5}  {out / folder}")
    if failed:
        sys.exit(f"{failed} frames could not be downloaded; delete {out} and run again")


if __name__ == "__main__":
    main()
