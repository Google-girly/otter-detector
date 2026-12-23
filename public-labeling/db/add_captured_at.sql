-- Migration: when each frame was filmed, so labels can be joined to visitor
-- counts, weather and water data. Filled by clips_to_frames.py (new frames and
-- --backfill-times for old ones). Safe to re-run.
--
--   captured_at    estimated wall-clock time the frame was filmed
--   clip_name      the clip it was cut from (otters-YYYY-MM-DD-HHMM[-n])
--   clip_offset_s  seconds into that clip
--   time_quality   'seconds' = captured_at good to ~10 seconds
--                  'minute'  = clip start known only to the minute (from its
--                              filename); clip_offset_s is still real time
--                  'clip'    = the stream stalled and the clip holds padded
--                              frames, so offsets are not elapsed time;
--                              captured_at is just the clip's start minute
ALTER TABLE images ADD COLUMN IF NOT EXISTS captured_at TIMESTAMPTZ;
ALTER TABLE images ADD COLUMN IF NOT EXISTS clip_name TEXT;
ALTER TABLE images ADD COLUMN IF NOT EXISTS clip_offset_s REAL;
ALTER TABLE images ADD COLUMN IF NOT EXISTS time_quality TEXT;
CREATE INDEX IF NOT EXISTS images_captured_at_idx ON images (captured_at);
