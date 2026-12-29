#!/usr/bin/env bash
# Force bounded WAL recycling in a disposable cluster.
set -euo pipefail
unset PGHOSTADDR PGSERVICE PGDATA PGOPTIONS
[[ $(postgres --version) == *" 18."* ]]
PGHOST=$(mktemp -d /tmp/lr-wire.XXXXXXXX)
export PGHOST PGUSER=lr_admin PGDATABASE=postgres PGPORT=55494
cd "$PGHOST"
initdb -U lr_admin --auth-host=reject --auth-local=trust --no-locale -E UTF8 -D db >/dev/null
pg_ctl -D db -l log -o "-c listen_addresses= -k $PGHOST -p $PGPORT -c wal_level=logical -c max_slot_wal_keep_size=0" start >&2
trap 'pg_ctl -D db stop -m fast >&2' EXIT
psql -XAtq -v ON_ERROR_STOP=1 <<'SQL'
CREATE TABLE events(id int);
SELECT * FROM pg_create_logical_replication_slot('stale','pgoutput');
INSERT INTO events VALUES(1);
SELECT pg_switch_wal();
INSERT INTO events VALUES(2);
SELECT pg_switch_wal();
CHECKPOINT;
SELECT wal_status,invalidation_reason FROM pg_replication_slots WHERE slot_name='stale';
DO $$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_replication_slots WHERE slot_name='stale'
 AND wal_status='lost' AND invalidation_reason='wal_removed') THEN
  RAISE EXCEPTION 'slot still valid';
 END IF;
END $$;
SQL
