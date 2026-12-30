-- Only validated public company research belongs here; never subscriber context.
CREATE TABLE IF NOT EXISTS scoop_research_cache (
    cache_key text PRIMARY KEY,
    items jsonb NOT NULL CHECK (jsonb_typeof(items) = 'array'),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS scoop_research_cache_expiry ON scoop_research_cache(expires_at);
