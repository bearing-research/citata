-- The service's own database login, citata_app: it reads the knowledge base and writes only its access log.
-- Loads, confirmation, `citata init`, `citata upgrade` and backups keep the owner (POSTGRES_USER), so nothing the
-- service runs can change a provision's text or switch off citata's controls (an owner or superuser could).
-- Idempotent: run it again after `citata upgrade` adds tables. Run as the owner, from deploy/, with .env loaded
-- (set -a; . ./.env; set +a); the password goes through the environment, not the command line:
--   docker compose exec -T -e CITATA_APP_PASSWORD db \
--     sh -c 'psql -v ON_ERROR_STOP=1 -U citata -d citata -v app_password="$CITATA_APP_PASSWORD"' < roles.sql
SELECT :'app_password' = '' AS no_password \gset
\if :no_password
DO $$ BEGIN RAISE EXCEPTION 'roles.sql: give the password with -v app_password=... (CITATA_APP_PASSWORD from .env)'; END $$;
\endif
SELECT format('CREATE ROLE citata_app LOGIN PASSWORD %L', :'app_password')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'citata_app') \gexec
SELECT format('ALTER ROLE citata_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',
              :'app_password') \gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO citata_app', current_database()) \gexec
GRANT USAGE ON SCHEMA kb TO citata_app;
GRANT SELECT ON ALL TABLES IN SCHEMA kb TO citata_app;
GRANT INSERT ON kb.access_log TO citata_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA kb GRANT SELECT ON TABLES TO citata_app;  -- tables the owner makes later
-- ParadeDB's operators and score live in its own schemas
SELECT format('GRANT USAGE ON SCHEMA %I TO citata_app', nspname)
  FROM pg_namespace WHERE nspname IN ('pdb', 'paradedb') \gexec
-- the ingestion ledger (schema `ledger`) is the loader's: the service never reads it
