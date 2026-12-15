-- Microdollars avoid floating point errors. Never store provider keys or prompts.
CREATE TABLE IF NOT EXISTS scoop_model_spend (
    bucket text PRIMARY KEY,
    micros bigint NOT NULL DEFAULT 0 CHECK (micros >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
