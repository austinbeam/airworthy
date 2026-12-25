-- All times are stored as ISO strings; meter readings as REAL hours.

CREATE TABLE IF NOT EXISTS aircraft (
    id            INTEGER PRIMARY KEY,
    tail          TEXT NOT NULL UNIQUE,
    make_model    TEXT,
    engine        TEXT,
    home_base     TEXT,
    -- Meter values at the moment the aircraft was set up, used until flights arrive.
    hobbs_base    REAL,
    tach_base     REAL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per logbook flight. source_key makes imports idempotent.
CREATE TABLE IF NOT EXISTS flights (
    id            INTEGER PRIMARY KEY,
    aircraft_id   INTEGER NOT NULL REFERENCES aircraft(id),
    source        TEXT NOT NULL DEFAULT 'manual',  -- manual | foreflight_csv | foreflight_api
    source_key    TEXT UNIQUE,
    date          TEXT NOT NULL,                   -- YYYY-MM-DD
    route_from    TEXT,
    route_to      TEXT,
    route         TEXT,
    time_out      TEXT,                            -- HHMM local, as ForeFlight exports it
    time_in       TEXT,
    total_time    REAL,
    hobbs_start   REAL,
    hobbs_end     REAL,
    tach_start    REAL,
    tach_end      REAL,
    oil_added_qt  REAL,
    fuel_added_gal REAL,
    fuel_used_gal REAL,
    landings      INTEGER,
    remarks       TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS flights_by_date ON flights(aircraft_id, date);

-- Recurring maintenance / inspection items. Due is the earliest of any limit set.
CREATE TABLE IF NOT EXISTS items (
    id                INTEGER PRIMARY KEY,
    aircraft_id       INTEGER NOT NULL REFERENCES aircraft(id),
    name              TEXT NOT NULL,
    category          TEXT NOT NULL DEFAULT 'inspection', -- inspection | ad | component | admin
    reference         TEXT,                               -- e.g. "14 CFR 91.409", AD number
    required          TEXT,                               -- vfr | ifr when a rule requires it, else NULL
    interval_months   INTEGER,
    interval_days     INTEGER,
    interval_hours    REAL,
    meter             TEXT NOT NULL DEFAULT 'tach',       -- tach | hobbs
    end_of_month      INTEGER NOT NULL DEFAULT 0,         -- calendar-month items due at month end
    warn_days         INTEGER NOT NULL DEFAULT 30,
    warn_hours        REAL NOT NULL DEFAULT 10,
    last_done_date    TEXT,
    last_done_hours   REAL,
    -- One-off items (e.g. ELT battery expiry) use fixed due values instead of intervals.
    due_date_fixed    TEXT,
    due_hours_fixed   REAL,
    notes             TEXT,
    active            INTEGER NOT NULL DEFAULT 1
);

-- History of each time an item was signed off.
CREATE TABLE IF NOT EXISTS item_log (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    done_date   TEXT NOT NULL,
    done_hours  REAL,
    by_whom     TEXT,
    notes       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 14 CFR 91.171 VOR checks.
CREATE TABLE IF NOT EXISTS vor_checks (
    id           INTEGER PRIMARY KEY,
    aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
    date         TEXT NOT NULL,
    place        TEXT,
    method       TEXT NOT NULL,  -- VOT | ground checkpoint | airborne checkpoint | dual VOR | airborne radial
    bearing_error REAL,          -- degrees (nav 1)
    bearing_error_2 REAL,        -- degrees (nav 2, dual checks)
    signed_by    TEXT NOT NULL,
    notes        TEXT
);

CREATE TABLE IF NOT EXISTS squawks (
    id           INTEGER PRIMARY KEY,
    aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
    opened       TEXT NOT NULL,
    title        TEXT NOT NULL,
    detail       TEXT,
    grounding    INTEGER NOT NULL DEFAULT 0,
    closed       TEXT,
    resolution   TEXT
);

-- Oil added outside of a logged flight (e.g. topped off in the hangar).
CREATE TABLE IF NOT EXISTS oil_adds (
    id           INTEGER PRIMARY KEY,
    aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
    date         TEXT NOT NULL,
    hours        REAL,           -- tach at the time, if known
    quarts       REAL NOT NULL,
    oil_change   INTEGER NOT NULL DEFAULT 0,  -- 1 = full change, resets the consumption interval
    notes        TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- What each recent change replaced, so it can be undone. ops is JSON:
-- [{"table": ..., "id": ..., "row": null | {the row before the change}}]
CREATE TABLE IF NOT EXISTS undo (
    id          INTEGER PRIMARY KEY,
    label       TEXT NOT NULL,
    ops         TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
