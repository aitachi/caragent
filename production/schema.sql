CREATE TABLE IF NOT EXISTS sessions(id text PRIMARY KEY, owner text NOT NULL, turn integer NOT NULL DEFAULT 0, created timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS runs(id text PRIMARY KEY, session_id text NOT NULL REFERENCES sessions(id), owner text NOT NULL, request_id text NOT NULL, text text NOT NULL, status text NOT NULL DEFAULT 'queued', result text NOT NULL DEFAULT '', error text NOT NULL DEFAULT '', created timestamptz NOT NULL DEFAULT clock_timestamp(), started timestamptz, finished timestamptz, published timestamptz, attempts integer NOT NULL DEFAULT 0, UNIQUE(owner, request_id));
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON runs(session_id) WHERE status IN ('queued','running','cancelling');
CREATE INDEX IF NOT EXISTS dispatch_pending ON runs(published NULLS FIRST) WHERE status IN ('queued','running','cancelling');
CREATE TABLE IF NOT EXISTS events(seq bigserial PRIMARY KEY, run_id text NOT NULL REFERENCES runs(id), body jsonb NOT NULL);
CREATE INDEX IF NOT EXISTS event_cursor ON events(run_id,seq);
CREATE TABLE IF NOT EXISTS checkpoints(session_id text PRIMARY KEY REFERENCES sessions(id), turn integer NOT NULL, messages jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS messages(run_id text REFERENCES runs(id), pos integer, body jsonb NOT NULL, PRIMARY KEY(run_id,pos));

CREATE INDEX IF NOT EXISTS runs_by_session ON runs(session_id);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS steering text[] NOT NULL DEFAULT '{}';
ALTER TABLE runs ADD COLUMN IF NOT EXISTS steer_closed boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS writes(id bigserial PRIMARY KEY,run_id text REFERENCES runs(id),tool text NOT NULL,args jsonb NOT NULL,status text NOT NULL DEFAULT 'open',created timestamptz NOT NULL DEFAULT now());
