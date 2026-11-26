-- ============================================================
-- schema_migration_v34.sql -- MIGO 105 split batch: audit trail of split runs
--
-- ADDITIVE ONLY: one new table. No existing table or column is touched, so the
-- normal MIGO 105 flow is unaffected whether this is run before or after deploy.
--
-- The split screen itself stays hidden until MIGO_105_SPLIT_ENABLED=true is set in
-- .env, so running this migration changes nothing for users by itself.
--
-- The material master the screen reads (zmm07_batch_classification) is created and
-- filled by the nightly ZMM07 bot, not by this migration.
--
-- Command:
--   psql -U material_user -d material_inward -f database\schema_migration_v34.sql
--
-- Safe to re-run: everything is IF NOT EXISTS.
-- ============================================================

CREATE TABLE IF NOT EXISTS migo_105_split_runs (
    id                   SERIAL      PRIMARY KEY,
    history_id           INTEGER     NOT NULL REFERENCES history(id) ON DELETE CASCADE,
    username             TEXT        NOT NULL,
    check_only           BOOLEAN     NOT NULL DEFAULT FALSE,   -- admin test run: Check pressed, nothing posted
    entry                JSONB       NOT NULL,                  -- what the user entered (lines, parts, characteristics)
    status               VARCHAR(20) NOT NULL DEFAULT 'queued', -- queued | posted | check_only | blocked | manual_check | failed
    material_doc_number  TEXT,
    sap_messages         JSONB,                                 -- warnings, SAP's Check message, classification messages, read-backs
    error_message        TEXT,
    created_at           TIMESTAMP   DEFAULT CURRENT_TIMESTAMP,
    finished_at          TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_migo_105_split_runs_history ON migo_105_split_runs(history_id, id DESC);
