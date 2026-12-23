-- Runs once, when the replay database is first created. Counterexamples are rebuilt here from SQL that
-- strangers wrote, so the role that runs them may make temporary tables in one database and nothing else.
CREATE ROLE replay LOGIN PASSWORD 'replay' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE DATABASE scratch;
REVOKE ALL ON DATABASE scratch, postgres, template1 FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE scratch TO replay;
ALTER ROLE replay SET statement_timeout = '5s';
ALTER ROLE replay SET idle_in_transaction_session_timeout = '15s';
\connect scratch
REVOKE ALL ON SCHEMA public FROM PUBLIC;
