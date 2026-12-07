-- MedPi initial schema.
-- Dates are ISO strings ('YYYY-MM-DD'); timestamps are naive UTC ('YYYY-MM-DD HH:MM:SS[.ffffff]').

CREATE TABLE locations (
    id          INTEGER PRIMARY KEY,
    name        TEXT     NOT NULL,
    icon        TEXT     NOT NULL DEFAULT '',
    notes       TEXT     NOT NULL DEFAULT '',
    sort_order  INTEGER  NOT NULL DEFAULT 0,
    created_at  DATETIME NOT NULL
);
CREATE UNIQUE INDEX ux_locations_name ON locations (name COLLATE NOCASE);

CREATE TABLE people (
    id          INTEGER PRIMARY KEY,
    name        TEXT     NOT NULL,
    kind        TEXT     NOT NULL DEFAULT 'adult',   -- adult | child | pet
    color       TEXT     NOT NULL DEFAULT '#0f766e',
    notes       TEXT     NOT NULL DEFAULT '',        -- allergies, weight for dosing, ...
    created_at  DATETIME NOT NULL
);
CREATE UNIQUE INDEX ux_people_name ON people (name COLLATE NOCASE);

CREATE TABLE medicines (
    id                   INTEGER PRIMARY KEY,
    name                 TEXT     NOT NULL,              -- what the household calls it ("Dolo 650")
    active_ingredient    TEXT     NOT NULL DEFAULT '',   -- generic / INN ("Paracetamol")
    brand                TEXT     NOT NULL DEFAULT '',   -- manufacturer / brand owner
    form                 TEXT     NOT NULL DEFAULT '',   -- tablet, syrup, cream, ...
    strength             TEXT     NOT NULL DEFAULT '',   -- "500 mg", "250 mg/5 ml"
    low_stock_threshold  REAL,                           -- units; NULL = household default %, 0 = never
    notes                TEXT     NOT NULL DEFAULT '',
    created_at           DATETIME NOT NULL,
    updated_at           DATETIME NOT NULL
);
CREATE INDEX ix_medicines_name ON medicines (name COLLATE NOCASE);

CREATE TABLE tags (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL
);
CREATE UNIQUE INDEX ux_tags_name ON tags (name COLLATE NOCASE);

CREATE TABLE medicine_tags (
    medicine_id  INTEGER NOT NULL REFERENCES medicines (id) ON DELETE CASCADE,
    tag_id       INTEGER NOT NULL REFERENCES tags (id) ON DELETE CASCADE,
    PRIMARY KEY (medicine_id, tag_id)
);
CREATE INDEX ix_medicine_tags_tag ON medicine_tags (tag_id);

-- A physical box / bottle / strip of a medicine.
CREATE TABLE packages (
    id                  INTEGER PRIMARY KEY,
    medicine_id         INTEGER  NOT NULL REFERENCES medicines (id) ON DELETE CASCADE,
    location_id         INTEGER  REFERENCES locations (id) ON DELETE SET NULL,
    person_id           INTEGER  REFERENCES people (id) ON DELETE SET NULL,
    quantity_total      REAL,
    quantity_remaining  REAL,
    unit                TEXT     NOT NULL DEFAULT '',     -- tablets, ml, g, doses, ...
    expiry_date         DATE,                             -- last day of month when precision = 'month'
    expiry_precision    TEXT     NOT NULL DEFAULT 'day',  -- day | month
    batch_number        TEXT     NOT NULL DEFAULT '',
    opened_on           DATE,
    price               REAL,
    status              TEXT     NOT NULL DEFAULT 'active', -- active | used_up | discarded
    status_reason       TEXT     NOT NULL DEFAULT '',
    status_changed_at   DATETIME,
    notes               TEXT     NOT NULL DEFAULT '',
    created_at          DATETIME NOT NULL,
    updated_at          DATETIME NOT NULL
);
CREATE INDEX ix_packages_medicine ON packages (medicine_id);
CREATE INDEX ix_packages_status_expiry ON packages (status, expiry_date);
CREATE INDEX ix_packages_location ON packages (location_id);
CREATE INDEX ix_packages_person ON packages (person_id);

-- Learned barcode -> medicine mapping (offline "product database" that grows with use).
CREATE TABLE barcodes (
    code           TEXT PRIMARY KEY,                       -- GTIN-14 when possible
    medicine_id    INTEGER  NOT NULL REFERENCES medicines (id) ON DELETE CASCADE,
    pack_quantity  REAL,
    unit           TEXT     NOT NULL DEFAULT '',
    created_at     DATETIME NOT NULL,
    last_seen_at   DATETIME NOT NULL
);
CREATE INDEX ix_barcodes_medicine ON barcodes (medicine_id);

CREATE TABLE photos (
    id          INTEGER PRIMARY KEY,
    package_id  INTEGER  REFERENCES packages (id) ON DELETE SET NULL,
    kind        TEXT     NOT NULL DEFAULT 'other',   -- front | expiry | other
    filename    TEXT     NOT NULL,                   -- relative to the photos directory
    thumb       TEXT     NOT NULL DEFAULT '',
    width       INTEGER,
    height      INTEGER,
    size_bytes  INTEGER,
    sha256      TEXT     NOT NULL DEFAULT '',
    created_at  DATETIME NOT NULL
);
CREATE INDEX ix_photos_package ON photos (package_id);

-- One OCR/barcode analysis of a photo.
CREATE TABLE scans (
    id                 INTEGER PRIMARY KEY,
    photo_id           INTEGER  NOT NULL REFERENCES photos (id) ON DELETE CASCADE,
    engine             TEXT     NOT NULL DEFAULT '',
    duration_ms        INTEGER  NOT NULL DEFAULT 0,
    raw_text           TEXT     NOT NULL DEFAULT '',
    result_json        TEXT     NOT NULL DEFAULT '{}',
    expiry_guess       DATE,
    expiry_precision   TEXT     NOT NULL DEFAULT '',
    expiry_confidence  REAL,
    name_guess         TEXT     NOT NULL DEFAULT '',
    name_confidence    REAL,
    created_at         DATETIME NOT NULL
);
CREATE INDEX ix_scans_photo ON scans (photo_id);

-- What the pipeline predicted vs what the person saved: a dataset for improving OCR.
CREATE TABLE ocr_feedback (
    id          INTEGER PRIMARY KEY,
    scan_id     INTEGER  REFERENCES scans (id) ON DELETE SET NULL,
    package_id  INTEGER  REFERENCES packages (id) ON DELETE SET NULL,
    field       TEXT     NOT NULL,          -- expiry | name | strength | batch | ...
    predicted   TEXT     NOT NULL DEFAULT '',
    confidence  REAL,
    final       TEXT     NOT NULL DEFAULT '',
    accepted    INTEGER  NOT NULL DEFAULT 0,
    created_at  DATETIME NOT NULL
);
CREATE INDEX ix_ocr_feedback_field ON ocr_feedback (field);

CREATE TABLE events (
    id           INTEGER PRIMARY KEY,
    package_id   INTEGER  REFERENCES packages (id) ON DELETE CASCADE,
    medicine_id  INTEGER  REFERENCES medicines (id) ON DELETE CASCADE,
    kind         TEXT     NOT NULL,   -- added | edited | consumed | discarded | used_up | restored | moved
    detail       TEXT     NOT NULL DEFAULT '',
    data         TEXT     NOT NULL DEFAULT '{}',
    actor        TEXT     NOT NULL DEFAULT '',
    created_at   DATETIME NOT NULL
);
CREATE INDEX ix_events_package ON events (package_id);
CREATE INDEX ix_events_created ON events (created_at);

CREATE TABLE alerts (
    id            INTEGER PRIMARY KEY,
    kind          TEXT     NOT NULL,      -- expired | expiring | low_stock
    key           TEXT     NOT NULL,      -- identifies the condition, e.g. 'expired:12:2027-03-31'
    package_id    INTEGER  REFERENCES packages (id) ON DELETE CASCADE,
    medicine_id   INTEGER  REFERENCES medicines (id) ON DELETE CASCADE,
    message       TEXT     NOT NULL DEFAULT '',
    created_at    DATETIME NOT NULL,
    notified_at   DATETIME,
    dismissed_at  DATETIME,
    resolved_at   DATETIME
);
CREATE INDEX ix_alerts_open ON alerts (resolved_at, kind);
CREATE INDEX ix_alerts_key ON alerts (key);

CREATE TABLE settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
