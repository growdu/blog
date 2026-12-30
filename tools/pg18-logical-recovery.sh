#!/usr/bin/env bash
# PG18 only. Never accepts an existing cluster or a connection string.
set -euo pipefail
[[ $(postgres --version) == *" 18."* ]] || { echo 'Put PostgreSQL 18 bin first on PATH'; exit 1; }
unset PGSERVICE PGHOSTADDR PGOPTIONS PGDATA
PGHOST=$(mktemp -d /tmp/lr-crash.XXXXXXXX)
export PGHOST PGDATABASE=postgres PGUSER=lr_admin
cd "$PGHOST"
echo "Private clusters and logs: $PGHOST"
finish() {
  for d in sub pub; do
    if [[ -f $d/postmaster.pid ]]; then pg_ctl -D "$d" -m fast stop; fi
  done
}
trap finish EXIT
start_cluster() {
  local port=55487
  if [[ $1 == sub ]]; then port=55488; fi
  pg_ctl -D "$1" -l "$1.log" -o "-c listen_addresses= -k $PGHOST -p $port -c wal_level=logical -c checkpoint_timeout=30min" start
}
for d in pub sub; do
  initdb -U lr_admin --auth-local=trust --auth-host=reject --no-locale -E UTF8 -D "$d" >/dev/null
  start_cluster "$d"
done
pub() { psql -XAtq -h "$PGHOST" -p 55487 -v ON_ERROR_STOP=1 -c "$1"; }
sub() { psql -XAtq -h "$PGHOST" -p 55488 -v ON_ERROR_STOP=1 -c "$1"; }
await_sub() {
  for i in {1..200}; do
    if [[ $(sub "$1") == t ]]; then return; fi
    sleep 0.1
  done
  echo "Timeout: $1" >&2
  tail -15 sub.log >&2
  exit 1
}
ddl='CREATE TABLE sale(id int PRIMARY KEY); CREATE TABLE receipt(id int PRIMARY KEY)'
pub "$ddl; CREATE PUBLICATION crash_pub FOR TABLE sale, receipt"
sub "$ddl"
sub "CREATE SUBSCRIPTION crash_sub CONNECTION 'host=$PGHOST port=55487 user=lr_admin dbname=postgres' PUBLICATION crash_pub WITH (streaming=off, synchronous_commit=on)"
await_sub "SELECT count(*)=2 AND bool_and(srsubstate='r') FROM pg_subscription_rel"
counts='SELECT (SELECT count(*) FROM sale),(SELECT count(*) FROM receipt)'
progress="SELECT remote_lsn FROM pg_replication_origin_status WHERE external_id='pg_'||(SELECT oid::text FROM pg_subscription WHERE subname='crash_sub')"
sub "BEGIN; LOCK receipt IN SHARE MODE; SELECT pg_sleep(60)" >blocker.log 2>&1 &
blocker=$!
await_sub "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation='receipt'::regclass AND mode='ShareLock' AND granted)"
pub "BEGIN; INSERT INTO sale VALUES(41); INSERT INTO receipt VALUES(41); COMMIT"
await_sub "SELECT EXISTS(SELECT 1 FROM pg_locks l JOIN pg_stat_subscription s USING(pid) WHERE l.relation='receipt'::regclass AND NOT granted AND s.subname='crash_sub')"
echo "Blocked: $(sub "$counts")"
[[ $(sub "$counts") == '0|0' ]]
pg_ctl -D sub stop -m immediate
wait "$blocker" || true
start_cluster sub
await_sub 'SELECT EXISTS(SELECT 1 FROM sale JOIN receipt USING(id) WHERE id=41)'
await_sub "SELECT local_lsn <= pg_current_wal_flush_lsn() FROM pg_replication_origin_status WHERE external_id='pg_'||(SELECT oid::text FROM pg_subscription WHERE subname='crash_sub')"
before=$(sub "$progress")
echo "Recovered: $(sub "$counts") origin=$before"
pg_ctl -D sub stop -m immediate
start_cluster sub
echo "After durable restart: $(sub "$counts") origin=$(sub "$progress")"
[[ $(sub "$counts") == '1|1' && $(sub "$progress") == "$before" ]]
pub 'INSERT INTO sale VALUES(42)'
await_sub 'SELECT EXISTS(SELECT FROM sale WHERE id=42)'
sub 'DROP SUBSCRIPTION crash_sub'

# A separate SQL consumer has no built-in subscription origin.
pub "SELECT * FROM pg_create_logical_replication_slot('crash_sql','pgoutput')"
pub 'CHECKPOINT'
read_rows="SELECT xid,lsn,encode(data,'hex') FROM pg_logical_slot_get_binary_changes('crash_sql',NULL,NULL,'proto_version','1','publication_names','crash_pub') WHERE get_byte(data,0)=73"
slot="SELECT confirmed_flush_lsn FROM pg_replication_slots WHERE slot_name='crash_sql'"
# Consume the running-xacts record first so its restart candidate can be saved.
pub "$read_rows" >/dev/null
echo "Baseline: $(pub "$slot")"
pub 'INSERT INTO sale VALUES(43)'
first=$(pub "$read_rows")
[[ -n $first ]]
echo "First: $first confirmed=$(pub "$slot")"
pg_ctl -D pub stop -m immediate
start_cluster pub
echo "After publisher restart: $(pub "$slot")"
second=$(pub "$read_rows")
echo "Second: $second"
if [[ $first != "$second" ]]; then echo 'Replay window not observed. Check slot saves and checkpoints.' >&2; exit 1; fi
pub "SELECT pg_drop_replication_slot('crash_sql')"
