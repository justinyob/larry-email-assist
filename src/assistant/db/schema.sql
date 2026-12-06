-- Assistant state. Schema version 3 (PRAGMA user_version); see MIGRATIONS in store.py.
-- Every pipeline stage reads its work queue from a status column, so a crash resumes cleanly.
-- Applied by store.apply_schema(); safe to run more than once.

CREATE TABLE IF NOT EXISTS sync_state (
  folder        TEXT PRIMARY KEY,          -- inbox | sentitems
  delta_link    TEXT,
  last_sync_at  TEXT
);

CREATE TABLE IF NOT EXISTS messages (
  id                   TEXT PRIMARY KEY,   -- Graph immutable id
  internet_message_id  TEXT,
  conversation_id      TEXT NOT NULL,
  folder               TEXT NOT NULL,
  direction            TEXT NOT NULL,      -- in | out
  message_kind         TEXT NOT NULL DEFAULT 'message',
                                           -- message | meeting_request | meeting_response
                                           -- | meeting_cancel | other  (from @odata.type /
                                           -- meetingMessageType; feeds the meeting prefilter)
  sender               TEXT,
  to_json              TEXT,
  cc_json              TEXT,
  subject              TEXT,
  received_at          TEXT NOT NULL,
  body_text            TEXT,
  unique_body_text     TEXT,               -- body without the quoted thread
  web_link             TEXT,
  removed              INTEGER NOT NULL DEFAULT 0,
  triage_status        TEXT NOT NULL DEFAULT 'pending',  -- pending | done | skipped | error
  triage_category      TEXT,
  triage_json          TEXT,
  resolve_status       TEXT                -- outbound only: pending | done | skipped | error;
                                           -- NULL for inbound. Phase 2 work queue: done means
                                           -- the resolver judged it, skipped means no model
                                           -- call was needed (no matching tasks, not in Sent
                                           -- Items, or a meeting response).
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, received_at);
CREATE INDEX IF NOT EXISTS idx_messages_triage ON messages(triage_status);
CREATE INDEX IF NOT EXISTS idx_messages_resolve ON messages(resolve_status);

CREATE TABLE IF NOT EXISTS tasks (
  id                      INTEGER PRIMARY KEY,
  conversation_id         TEXT NOT NULL,
  source_message_id       TEXT NOT NULL REFERENCES messages(id),
  title                   TEXT NOT NULL,
  detail                  TEXT,
  kind                    TEXT NOT NULL,   -- reply | action | both
  requester               TEXT,
  due_date                TEXT,
  question_text           TEXT,            -- the question to answer (reply | both); added in v2
  status                  TEXT NOT NULL DEFAULT 'open',  -- open | drafted | done | dismissed
  resolved_by_message_id  TEXT,
  resolution_note         TEXT,
  todo_task_id            TEXT,
  created_at              TEXT NOT NULL,
  updated_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_conv ON tasks(conversation_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS drafts (
  id              INTEGER PRIMARY KEY,
  task_id         INTEGER NOT NULL REFERENCES tasks(id),
  graph_draft_id  TEXT,
  body_text       TEXT NOT NULL,
  open_questions  TEXT,                    -- JSON list
  model           TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'created',  -- created | stale | sent | abandoned
  created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_hits (
  id           INTEGER PRIMARY KEY,
  task_id      INTEGER NOT NULL REFERENCES tasks(id),
  source_type  TEXT NOT NULL,              -- message | chat | file
  source_id    TEXT,
  title        TEXT,
  snippet      TEXT,
  web_url      TEXT,
  rank         INTEGER,
  used         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS llm_calls (
  id                 INTEGER PRIMARY KEY,
  stage              TEXT NOT NULL,
  ref_id             TEXT,
  model              TEXT NOT NULL,
  prompt_tokens      INTEGER,
  completion_tokens  INTEGER,
  latency_ms         INTEGER,
  ok                 INTEGER NOT NULL,
  error              TEXT,
  created_at         TEXT NOT NULL
);

-- One resolver verdict per (task, sent reply), added in v3. The unique pair makes resolution
-- idempotent: a reply that is re-queued (e.g. after a late triage) never re-judges a pair or
-- appends the same note twice. reopened_at marks a `yes` you overrode with `assistant reopen`.
CREATE TABLE IF NOT EXISTS resolutions (
  id           INTEGER PRIMARY KEY,
  task_id      INTEGER NOT NULL REFERENCES tasks(id),
  message_id   TEXT NOT NULL REFERENCES messages(id),
  verdict      TEXT NOT NULL,              -- yes | partial | no
  note         TEXT,
  prompt       TEXT,
  model        TEXT,
  created_at   TEXT NOT NULL,
  reopened_at  TEXT,
  UNIQUE (task_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_resolutions_message ON resolutions(message_id);
