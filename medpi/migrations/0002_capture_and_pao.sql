-- Where an expiry date came from, manufacturing date, period-after-opening (PAO),
-- storage hints, photo redaction, and an optional reference product dictionary.

ALTER TABLE packages ADD COLUMN expiry_source TEXT NOT NULL DEFAULT 'manual';  -- gs1|ocr|vlm|manual|computed|assumed|unknown
ALTER TABLE packages ADD COLUMN mfg_date DATE;
ALTER TABLE packages ADD COLUMN pao_days INTEGER;                               -- use within N days of opening
UPDATE packages SET expiry_source = 'unknown' WHERE expiry_date IS NULL;

ALTER TABLE medicines ADD COLUMN default_pao_days INTEGER;
ALTER TABLE medicines ADD COLUMN storage TEXT NOT NULL DEFAULT '';             -- '' | room | fridge

ALTER TABLE photos ADD COLUMN redacted INTEGER NOT NULL DEFAULT 0;

-- Imported product listings (e.g. Singapore HSA register, openFDA NDC) for name matching.
CREATE TABLE reference_products (
    id                  INTEGER PRIMARY KEY,
    source              TEXT NOT NULL DEFAULT '',
    licence_no          TEXT NOT NULL DEFAULT '',
    name                TEXT NOT NULL,
    name_key            TEXT NOT NULL DEFAULT '',
    active_ingredients  TEXT NOT NULL DEFAULT '',
    strength            TEXT NOT NULL DEFAULT '',
    dosage_form         TEXT NOT NULL DEFAULT '',
    manufacturer        TEXT NOT NULL DEFAULT '',
    country             TEXT NOT NULL DEFAULT '',
    atc_code            TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_reference_products_source ON reference_products (source);
CREATE INDEX ix_reference_products_name_key ON reference_products (name_key);
