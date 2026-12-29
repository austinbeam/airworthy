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
CREATE TABLE IF NOT EXISTS pilots (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE COLLATE NOCASE,
    is_default    INTEGER NOT NULL DEFAULT 0       -- the owner: flights are theirs unless told otherwise
);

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
    pilot_id      INTEGER REFERENCES pilots(id),   -- who flew it
    imported      TEXT,                            -- JSON: what the ForeFlight entry last said, to tell its edits from ours
    gone          TEXT,                            -- 'ask' when its ForeFlight entry disappeared, 'kept' once the owner keeps it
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
    schedule          TEXT,                               -- nav: expires with the 28-day nav database cycles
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

-- Uploaded scans, photos and documents. The bytes live in <data>/files, named by hash.
CREATE TABLE IF NOT EXISTS files (
    id           INTEGER PRIMARY KEY,
    aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
    kind         TEXT NOT NULL DEFAULT 'logbook',  -- logbook | document | photo
    book         TEXT,                             -- airframe | engine | propeller | avionics, for logbooks
    title        TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    mime         TEXT NOT NULL,
    pages        INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Logbook pages whose entries have all been typed in (or that have none).
CREATE TABLE IF NOT EXISTS pages_read (
    file_id  INTEGER NOT NULL,
    page     INTEGER NOT NULL,
    PRIMARY KEY (file_id, page)
);

-- What the maintenance logbooks say, one row per entry.
CREATE TABLE IF NOT EXISTS log_entries (
    id           INTEGER PRIMARY KEY,
    aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
    book         TEXT NOT NULL DEFAULT 'airframe',
    date         TEXT,
    tach         REAL,
    total_time   REAL,
    text         TEXT NOT NULL,
    signed_by    TEXT,
    check_note   TEXT,                             -- what was hard to read, until someone confirms it
    file_id      INTEGER,
    page         INTEGER,
    title        TEXT,                             -- the breakdown: see app/breakdown.py
    summary      TEXT,
    system       TEXT,
    hobbs        REAL,
    details      TEXT,                             -- JSON: work, parts and tests
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS log_entries_by_date ON log_entries(aircraft_id, date);

-- Ties a logbook entry or a file to the item, squawk, expense or AD it backs up.
CREATE TABLE IF NOT EXISTS links (
    id         INTEGER PRIMARY KEY,
    source     TEXT NOT NULL,   -- entry | file
    source_id  INTEGER NOT NULL,
    target     TEXT NOT NULL,   -- item | squawk | expense | ad
    target_id  INTEGER NOT NULL,
    UNIQUE (source, source_id, target, target_id)
);

-- Running total time for the airframe, engine and prop, carried forward by a meter.
CREATE TABLE IF NOT EXISTS clocks (
    id             INTEGER PRIMARY KEY,
    aircraft_id    INTEGER NOT NULL REFERENCES aircraft(id),
    component      TEXT NOT NULL,   -- airframe | engine | propeller
    total          REAL NOT NULL,   -- total time when the meter read meter_reading
    meter          TEXT NOT NULL,
    meter_reading  REAL NOT NULL,
    basis          TEXT,            -- "since new", "since overhaul"
    UNIQUE (aircraft_id, component)
);

CREATE TABLE IF NOT EXISTS expenses (
    id           INTEGER PRIMARY KEY,
    aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
    date         TEXT NOT NULL,
    category     TEXT NOT NULL,
    amount       REAL NOT NULL,
    vendor       TEXT,
    notes        TEXT,
    monthly      INTEGER NOT NULL DEFAULT 0,  -- 1 = repeats every month until ended
    ended        TEXT
);

-- Airworthiness directives: from the aircraft's AD record, and found in the Federal Register.
CREATE TABLE IF NOT EXISTS ad_notices (
    id            INTEGER PRIMARY KEY,
    aircraft_id   INTEGER NOT NULL REFERENCES aircraft(id),
    document      TEXT NOT NULL,             -- Federal Register document number, or 'ad:<number>'
    ad_number     TEXT,
    title         TEXT NOT NULL,
    abstract      TEXT,
    url           TEXT,
    published     TEXT NOT NULL,
    proposed      INTEGER NOT NULL DEFAULT 0,
    term          TEXT,
    status        TEXT NOT NULL DEFAULT 'new',  -- new | earlier | applies | done | not_applicable | superseded
    note          TEXT,                      -- how it was complied with, or why it doesn't apply
    file_id       INTEGER,                   -- the page of the AD record that says so
    page          INTEGER,
    UNIQUE (aircraft_id, document)
);

-- Flights planned in ForeFlight, in any aircraft.
CREATE TABLE IF NOT EXISTS planned_flights (
    id          INTEGER PRIMARY KEY,
    plan_id     TEXT NOT NULL UNIQUE,
    tail        TEXT NOT NULL,
    date        TEXT NOT NULL,             -- at the departure airport
    local_time  TEXT,
    route_from  TEXT,
    route_to    TEXT,
    route       TEXT,
    rules       TEXT,
    altitude    INTEGER,
    departs     TEXT NOT NULL,             -- UTC
    arrives     TEXT NOT NULL,
    ete_min     INTEGER,
    fuel_gal    REAL                       -- total with taxi, no reserve
);

-- Fuel used per flight, sent from burnplan. flight_id is set once the logbook entry is here.
CREATE TABLE IF NOT EXISTS burns (
    id           INTEGER PRIMARY KEY,
    key          TEXT NOT NULL UNIQUE,
    aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
    date         TEXT NOT NULL,
    route_from   TEXT,
    route_to     TEXT,
    gallons      REAL NOT NULL,
    minutes      INTEGER,
    flight_id    INTEGER
);
