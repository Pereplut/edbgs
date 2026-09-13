#!/bin/sh
# Creates the database the test suite's `db` tier connects to
# (tests/conftest.py: EDBGS_TEST_DATABASE_URL, default .../edbgs_test).
#
# Mounted into the Postgres container's init directory by
# docker-compose.dev.yml, so it runs once, when the data volume is first
# created. It is a development convenience and is not part of a deployment.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    SELECT 'CREATE DATABASE edbgs_test'
    WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'edbgs_test')\gexec
EOSQL
