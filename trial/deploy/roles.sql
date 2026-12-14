-- The app's own database login, trial_app: it reads citata's knowledge base and writes only citata's access log, and
-- reads and writes the trial database. Loads, confirmation, `init` and backups keep the owner (POSTGRES_USER), so
-- nothing the app runs can change a law's text or switch off citata's controls (an owner or superuser could).
-- Idempotent. Run as the owner, from trial/deploy, with .env loaded (set -a; . ./.env; set +a):
--   docker compose exec -T db psql -v ON_ERROR_STOP=1 -U citata -d citata \
--     -v app_password="$TRIAL_APP_PASSWORD" < roles.sql
SELECT :'app_password' = '' AS no_password \gset
\if :no_password
DO $$ BEGIN RAISE EXCEPTION 'roles.sql: give the password with -v app_password=... (TRIAL_APP_PASSWORD from .env)'; END $$;
\endif
SELECT format('CREATE ROLE trial_app LOGIN PASSWORD %L', :'app_password')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trial_app') \gexec
SELECT format('ALTER ROLE trial_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',
              :'app_password') \gexec

\connect citata
GRANT CONNECT ON DATABASE citata TO trial_app;
GRANT USAGE ON SCHEMA kb TO trial_app;
GRANT SELECT ON ALL TABLES IN SCHEMA kb TO trial_app;
GRANT INSERT ON kb.access_log TO trial_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA kb GRANT SELECT ON TABLES TO trial_app;  -- tables the owner makes later
-- ParadeDB's operators and score live in its own schemas
SELECT format('GRANT USAGE ON SCHEMA %I TO trial_app', nspname)
  FROM pg_namespace WHERE nspname IN ('pdb', 'paradedb') \gexec

\connect trial
GRANT CONNECT ON DATABASE trial TO trial_app;
GRANT USAGE ON SCHEMA trial TO trial_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA trial TO trial_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA trial TO trial_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA trial GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO trial_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA trial GRANT USAGE ON SEQUENCES TO trial_app;
