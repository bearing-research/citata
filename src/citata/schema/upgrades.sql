-- Which schema upgrades a database has had (citata upgrade). Safe to run again: `citata upgrade` runs it first, so
-- a database made before this table gets it. Insert-only, like the access log.
CREATE TABLE IF NOT EXISTS kb.schema_upgrade (
    seq         bigint GENERATED ALWAYS AS IDENTITY UNIQUE,  -- the order applied (one transaction shares now())
    name        text PRIMARY KEY,
    applied_at  timestamptz NOT NULL DEFAULT now(),
    applied_by  text NOT NULL DEFAULT current_user
);
COMMENT ON TABLE kb.schema_upgrade IS
    'Schema upgrades applied, by name (citata.db.UPGRADES); baseline marks the schema the upgrades start from.';

DROP TRIGGER IF EXISTS schema_upgrade_insert_only ON kb.schema_upgrade;
CREATE TRIGGER schema_upgrade_insert_only BEFORE UPDATE OR DELETE ON kb.schema_upgrade
    FOR EACH ROW EXECUTE FUNCTION kb.refuse_change();
DROP TRIGGER IF EXISTS schema_upgrade_no_truncate ON kb.schema_upgrade;
CREATE TRIGGER schema_upgrade_no_truncate BEFORE TRUNCATE ON kb.schema_upgrade
    FOR EACH STATEMENT EXECUTE FUNCTION kb.refuse_truncate();
