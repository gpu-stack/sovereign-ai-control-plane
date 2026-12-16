-- Auto-create the `langfuse` database on fresh PostgreSQL initialization.
SELECT 'CREATE DATABASE langfuse'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'langfuse')\gexec
