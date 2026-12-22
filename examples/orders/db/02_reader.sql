-- Dynocel only needs SELECT. The default privileges cover tables created later.
CREATE ROLE dynocel_reader LOGIN PASSWORD 'example-only';
GRANT USAGE ON SCHEMA public TO dynocel_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dynocel_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO dynocel_reader;
