-- Runs once, when the Docker volume is empty.
-- The application migration also creates this extension so RDS setup
-- does not depend on this local init script.
CREATE EXTENSION IF NOT EXISTS vector;
