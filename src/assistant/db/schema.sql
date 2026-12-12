-- Assistant state. Schema version 8 (PRAGMA user_version); see MIGRATIONS in store.py.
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
  todo_task_id            TEXT,            -- Phase 5b: the mirrored To Do task's id
  created_at              TEXT NOT NULL,
  updated_at              TEXT NOT NULL,
  redraft_requested       INTEGER NOT NULL DEFAULT 0, -- v4: `assistant redraft` or
                                           -- `run --retry-errors` asked for a new draft
  research_status         TEXT,            -- v5, Phase 4: NULL not researched yet | done
                                           -- | skipped (no lookup needed) | error
  closed_via              TEXT,            -- v6: reply | hand | bulk | todo (v7); NULL
                                           -- while active
  closed_at               TEXT,            -- v6: when it was closed; NULL while active
  todo_list_id            TEXT,            -- v7, Phase 5b: To Do list of todo_task_id
  todo_state              TEXT,            -- v7: NULL not mirrored | creating (a POST may
                                           -- have been sent) | synced | removed (deleted or
                                           -- moved in To Do; never recreated) | failed
  todo_status             TEXT,            -- v7: To Do status last pushed or seen
                                           -- (notStarted, completed, ...)
  todo_note               TEXT             -- v7: why the last To Do write failed
);
CREATE INDEX IF NOT EXISTS idx_tasks_conv ON tasks(conversation_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_todo ON tasks(todo_task_id)
  WHERE todo_task_id IS NOT NULL;

-- The To Do list tasks are mirrored to (Phase 5b, v7), found by name, and its delta link.
-- Switches the tool keeps for itself (Phase 5c, v8). `writes_paused`: set by `assistant pause`
-- (value = when), removed by `assistant resume`.
CREATE TABLE IF NOT EXISTS app_state (
  key         TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS todo_lists (
  list_id       TEXT PRIMARY KEY,
  display_name  TEXT NOT NULL,
  delta_link    TEXT,
  synced_at     TEXT
);

-- One reply draft per conversation (v4), covering every open reply task in it (draft_tasks).
-- task_id is the first task covered, kept from v3. A draft is live while creating, created or
-- stale; at most one live draft per conversation (idx_drafts_live_conv).
CREATE TABLE IF NOT EXISTS drafts (
  id                   INTEGER PRIMARY KEY,
  task_id              INTEGER NOT NULL REFERENCES tasks(id),
  graph_draft_id       TEXT,               -- Outlook draft id (immutable); NULL while local only
  body_text            TEXT NOT NULL,      -- our text, without the quoted thread
  open_questions       TEXT,               -- JSON list
  model                TEXT NOT NULL,
  status               TEXT NOT NULL DEFAULT 'created',
                                           -- creating | created | stale | sent | abandoned
                                           -- | failed. creating: a createReplyAll may have
                                           -- been sent and the body PATCH is not done yet.
  created_at           TEXT NOT NULL,
  conversation_id      TEXT,               -- v4 columns from here
  reply_to_message_id  TEXT,               -- the message the Outlook draft replies to
  based_on_message_id  TEXT,               -- newest inbound message the text accounts for
  quoted_html          TEXT,               -- body HTML from createReplyAll: the native quote
  change_key           TEXT,               -- after our last PATCH; differs once you edit it
  updated_at           TEXT,
  prompt               TEXT,
  user_edited          INTEGER NOT NULL DEFAULT 0,
  note                 TEXT,               -- why it failed, was abandoned or did not refresh
  sent_overlap         REAL                -- v6: share of the draft's words found, in order, in
                                           -- the sent reply that ended it (sent or abandoned)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_drafts_graph_id ON drafts(graph_draft_id)
  WHERE graph_draft_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_drafts_live_conv ON drafts(conversation_id)
  WHERE status IN ('creating', 'created', 'stale');

CREATE TABLE IF NOT EXISTS draft_tasks (
  draft_id  INTEGER NOT NULL REFERENCES drafts(id),
  task_id   INTEGER NOT NULL REFERENCES tasks(id),
  PRIMARY KEY (draft_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_draft_tasks_task ON draft_tasks(task_id);

-- Search results found for a reply task (Phase 4). Untrusted content, like mail. rank orders
-- a task's hits (1 first); used marks the hits a draft cited in sources_used.
CREATE TABLE IF NOT EXISTS research_hits (
  id           INTEGER PRIMARY KEY,
  task_id      INTEGER NOT NULL REFERENCES tasks(id),
  source_type  TEXT NOT NULL,              -- message | chat | file
  source_id    TEXT,
  title        TEXT,
  snippet      TEXT,
  web_url      TEXT,
  rank         INTEGER,
  used         INTEGER NOT NULL DEFAULT 0,
  author       TEXT,                       -- v5 columns from here
  hit_date     TEXT,
  query_text   TEXT,                       -- the planner's query that found it
  body_text    TEXT,                       -- full text, for the top two mail hits only
  clicked_at   TEXT                        -- v6: first click on it from the review page
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_research_hits_source
  ON research_hits(task_id, source_type, source_id);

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
