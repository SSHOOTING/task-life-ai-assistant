CREATE TABLE r3_sources (
    event_id TEXT PRIMARY KEY REFERENCES raw_events(event_id),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    excluded INTEGER NOT NULL DEFAULT 0 CHECK(excluded IN (0,1)),
    purged_at TEXT
);
CREATE TABLE r3_commands (
    user_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    fingerprint TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(user_id, request_id)
);
CREATE TABLE r3_trace_sources (
    trace_entry_id INTEGER NOT NULL REFERENCES trace_entries(trace_entry_id),
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    PRIMARY KEY(trace_entry_id,source_event_id)
);
CREATE TABLE r3_diary (
    entry_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    fragment_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    source_version INTEGER NOT NULL,
    source_type TEXT NOT NULL CHECK(source_type IN ('quick_note','evening_share','unknown')),
    original TEXT NOT NULL,
    occurred_on TEXT,
    linked_task_id TEXT REFERENCES tasks(record_id),
    excluded INTEGER NOT NULL DEFAULT 0 CHECK(excluded IN (0,1)),
    state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','withdrawn','deleted')),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id,fragment_id)
);
CREATE INDEX r3_diary_day ON r3_diary(user_id,occurred_on);
CREATE TABLE r3_plans (
    plan_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    day TEXT NOT NULL,
    version INTEGER NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    items_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id,day)
);
CREATE TABLE r3_plan_history (
    plan_id TEXT NOT NULL REFERENCES r3_plans(plan_id),
    version INTEGER NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    items_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(plan_id,version)
);
CREATE TABLE r3_experiences (
    experience_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    source_version INTEGER NOT NULL,
    entry_id TEXT REFERENCES r3_diary(entry_id),
    selection_start INTEGER NOT NULL,
    selection_end INTEGER NOT NULL,
    original TEXT NOT NULL,
    text TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('candidate','confirmed','cancelled','withdrawn','deleted')),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX r3_experiences_user ON r3_experiences(user_id,state);
CREATE TABLE r3_cases (
    user_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    event_id TEXT NOT NULL REFERENCES raw_events(event_id),
    version INTEGER NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(user_id,case_id)
);
CREATE TABLE r3_case_history (
    user_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(user_id,case_id,version),
    FOREIGN KEY(user_id,case_id) REFERENCES r3_cases(user_id,case_id)
);
CREATE TABLE r3_reviews (
    sequence INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    review_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    case_version INTEGER NOT NULL,
    round INTEGER NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(user_id,review_id),
    FOREIGN KEY(user_id,case_id) REFERENCES r3_cases(user_id,case_id)
);
