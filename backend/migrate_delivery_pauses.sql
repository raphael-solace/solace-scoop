ALTER TABLE users ADD COLUMN IF NOT EXISTS delivery_paused boolean NOT NULL DEFAULT false;
ALTER TABLE users ADD COLUMN IF NOT EXISTS delivery_pause_reason text;
