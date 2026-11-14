-- Migration: labeling priority set by rank_unlabeled.py (higher = serve first).
-- Safe to re-run.
ALTER TABLE images ADD COLUMN IF NOT EXISTS priority INTEGER;
CREATE INDEX IF NOT EXISTS images_unlabeled_priority_idx
  ON images (priority DESC NULLS LAST) WHERE NOT is_labeled;
