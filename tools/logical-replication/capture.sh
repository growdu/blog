#!/usr/bin/env bash
# Raw pgoutput records, one hexadecimal payload per line.
set -euo pipefail
unset PGHOSTADDR PGSERVICE PGDATA PGOPTIONS
[[ $(postgres --version) == *" 18."* ]]
PGHOST=$(mktemp -d /tmp/lr-wire.XXXXXXXX)
export PGHOST PGUSER=lr_admin PGDATABASE=postgres PGPORT=55494
cd "$PGHOST"
initdb -U lr_admin --auth-host=reject --auth-local=trust --no-locale -E UTF8 -D db >/dev/null
pg_ctl -D db -l log -o "-c listen_addresses= -k $PGHOST -p $PGPORT -c wal_level=logical" start >&2
trap 'pg_ctl -D db stop -m fast >&2' EXIT
psql -XAtq -v ON_ERROR_STOP=1 <<'SQL'
CREATE TABLE ticket(id int PRIMARY KEY, note text);
ALTER TABLE ticket ALTER note SET STORAGE EXTERNAL;
CREATE PUBLICATION lab FOR TABLE ticket;
SELECT * FROM pg_create_logical_replication_slot('lab','pgoutput',true) \g /dev/null
BEGIN;
INSERT INTO ticket VALUES(1,'海');
UPDATE ticket SET note=NULL WHERE id=1;
DELETE FROM ticket WHERE id=1;
TRUNCATE ticket;
COMMIT;
INSERT INTO ticket VALUES(2,repeat('x',6000));
UPDATE ticket SET id=3 WHERE id=2;
SELECT encode(data,'hex') FROM pg_logical_slot_get_binary_changes('lab',NULL,NULL,
 'proto_version','1','publication_names','lab');
SQL
