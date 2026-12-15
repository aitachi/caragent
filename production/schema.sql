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
ALTER TABLE runs ADD COLUMN IF NOT EXISTS duo_workorder text NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS writes(id bigserial PRIMARY KEY,run_id text REFERENCES runs(id),tool text NOT NULL,args jsonb NOT NULL,status text NOT NULL DEFAULT 'open',created timestamptz NOT NULL DEFAULT now());

-- DuoAgent 双 Agent 协作（D 系）：结构化交接与复核决定。
-- 幂等键：提案=（工单, 轮次）；裁决=提案（同一提案不会被签两次）；
--         签审=（工单, 轮次, 签审人）。Worker 崩溃后按日志恢复阶段。
CREATE TABLE IF NOT EXISTS duo_handoffs(
  handoff_id text PRIMARY KEY,
  session_id text NOT NULL REFERENCES sessions(id),
  run_id text REFERENCES runs(id),
  workorder_id text NOT NULL,
  round integer NOT NULL,
  from_role text NOT NULL,
  to_role text NOT NULL,
  claim text NOT NULL,
  evidence jsonb NOT NULL DEFAULT '[]',
  workorder_version text NOT NULL DEFAULT '',
  submitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE(workorder_id, round));
CREATE TABLE IF NOT EXISTS duo_verdicts(
  verdict_id text PRIMARY KEY,
  handoff_id text NOT NULL UNIQUE REFERENCES duo_handoffs(handoff_id),
  workorder_id text NOT NULL,
  round integer NOT NULL,
  decision text NOT NULL,
  reasons jsonb NOT NULL DEFAULT '[]',
  by text NOT NULL DEFAULT 'reviewer',
  created_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE IF NOT EXISTS duo_signoffs(
  id bigserial PRIMARY KEY,
  workorder_id text NOT NULL,
  round integer NOT NULL,
  signer text NOT NULL,
  signed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE(workorder_id, round, signer));
CREATE INDEX IF NOT EXISTS duo_handoffs_by_wo ON duo_handoffs(workorder_id);

CREATE TABLE IF NOT EXISTS duo_orders(
  workorder_id text PRIMARY KEY,
  session_id text NOT NULL REFERENCES sessions(id));
INSERT INTO duo_orders SELECT DISTINCT workorder_id,session_id FROM duo_handoffs
ON CONFLICT DO NOTHING;
CREATE UNIQUE INDEX IF NOT EXISTS duo_owner_key ON duo_orders(workorder_id,session_id);
DO $$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conname='duo_bound_owner') THEN
 ALTER TABLE duo_handoffs ADD CONSTRAINT duo_bound_owner FOREIGN KEY(workorder_id,session_id)
 REFERENCES duo_orders(workorder_id,session_id);
 END IF;
END $$;
