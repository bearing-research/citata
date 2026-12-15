-- Casdoor's own login and database on the same PostgreSQL server, apart from citata's (compose.casdoor.yaml).
-- Idempotent. Run once as the owner, from deploy/, with .env loaded (set -a; . ./.env; set +a); the password goes
-- through the environment, not the command line:
--   docker compose exec -T -e CASDOOR_DB_PASSWORD db \
--     sh -c 'psql -v ON_ERROR_STOP=1 -U citata -d citata -v casdoor_password="$CASDOOR_DB_PASSWORD"' < casdoor.sql
SELECT :'casdoor_password' = '' AS no_password \gset
\if :no_password
DO $$ BEGIN RAISE EXCEPTION 'casdoor.sql: give the password with -v casdoor_password=... (CASDOOR_DB_PASSWORD)'; END $$;
\endif
SELECT format('CREATE ROLE casdoor LOGIN PASSWORD %L', :'casdoor_password')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'casdoor') \gexec
SELECT format('ALTER ROLE casdoor LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',
              :'casdoor_password') \gexec
SELECT 'CREATE DATABASE casdoor OWNER casdoor'
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'casdoor') \gexec
-- only Casdoor (and the owner, for backups) connects to it; Casdoor's login reaches nothing of citata's
REVOKE ALL ON DATABASE casdoor FROM PUBLIC;
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
