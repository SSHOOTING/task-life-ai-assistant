CREATE TABLE IF NOT EXISTS habits (
    habit_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    frequency TEXT NOT NULL CHECK (frequency IN ('daily','weekly')),
    state TEXT NOT NULL CHECK (state IN ('active','paused','dormant','retired')),
    min_version TEXT,
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (user_id, name_key)
);

CREATE TABLE IF NOT EXISTS habit_checkins (
    habit_id TEXT NOT NULL REFERENCES habits(habit_id),
    occurred_on TEXT NOT NULL,
    record_id TEXT NOT NULL UNIQUE REFERENCES tasks(record_id),
    PRIMARY KEY (habit_id, occurred_on)
);

CREATE TABLE IF NOT EXISTS reminders (
    reminder_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    task_id TEXT REFERENCES tasks(record_id),
    text TEXT NOT NULL,
    timezone TEXT NOT NULL,
    repeat_rule TEXT NOT NULL CHECK(repeat_rule IN ('once','daily')),
    scheduled_at TEXT NOT NULL,
    next_fire_at TEXT,
    valid_for_seconds INTEGER NOT NULL CHECK (valid_for_seconds > 0),
    state TEXT NOT NULL CHECK (state IN ('active','cancelled','completed'))
);

CREATE TABLE IF NOT EXISTS reminder_deliveries (
    delivery_id TEXT PRIMARY KEY,
    reminder_id TEXT NOT NULL REFERENCES reminders(reminder_id),
    due_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','sending','sent','failed','expired','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT NOT NULL,
    lease_until TEXT,
    last_code TEXT,
    sent_at TEXT,
    UNIQUE (reminder_id, due_at)
);

CREATE TABLE IF NOT EXISTS action_results (
    event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    action_key TEXT NOT NULL,
    operation TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (event_id, action_key)
);

CREATE TABLE IF NOT EXISTS trace_entries (
    trace_entry_id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    step_key TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('input','parse','persist','reply','delivery','review')),
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (event_id, step_key)
);

CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(state, next_fire_at);
CREATE INDEX IF NOT EXISTS idx_reminders_task ON reminders(user_id, task_id);
CREATE INDEX IF NOT EXISTS idx_deliveries_retry ON reminder_deliveries(status, retry_at);
