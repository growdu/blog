#!/usr/bin/env bash
# Three disposable PG18 clusters. No external database connection is accepted.
set -euo pipefail
unset PGHOSTADDR PGOPTIONS PGDATA PGSERVICE
for tool in postgres pg_ctl psql initdb pg_basebackup; do
  [[ $("$tool" --version) == *" 18."* ]] || { echo "Need PG18 $tool"; exit 1; }
done
PGHOST=$(mktemp -d /tmp/lr-ha.XXXXXXXX)
export PGHOST PGUSER=lr_admin PGDATABASE=postgres PGCONNECT_TIMEOUT=5
cd "$PGHOST"
echo "Private clusters: $PGHOST"
finish_lab() {
  for node in report standby primary; do
    if [[ -f $node/postmaster.pid ]]; then pg_ctl -D "$node" -m fast stop || true; fi
  done
}
trap finish_lab EXIT
start_node() {
  pg_ctl -D "$1" -l "$1.log" -o "-c listen_addresses= -k $PGHOST -p $2 -c wal_level=logical -c wal_receiver_status_interval=1s" start
}
query_node() { psql -XAtq -h "$PGHOST" -p "$1" -v ON_ERROR_STOP=1 -c "$2"; }
await_true() {
  for i in {1..300}; do
    if [[ $(query_node "$1" "$2") == t ]]; then return; fi
    sleep 0.2
  done
  echo "Timeout on $1: $2" >&2
  tail -12 ./*.log >&2
  exit 1
}
p=55481 b=55482 s=55483
for node in primary report; do
  initdb -U lr_admin --auth-local=trust --auth-host=reject --no-locale -E UTF8 -D "$node" >/dev/null
done
start_node primary "$p"
start_node report "$s"
ddl='CREATE TABLE ha_order(id int PRIMARY KEY)'
query_node "$p" "$ddl; CREATE PUBLICATION ha_pub FOR TABLE ha_order"
query_node "$s" "$ddl"
pg_basebackup -h "$PGHOST" -p "$p" -D standby -X stream -C -S ha_physical -c fast
touch standby/standby.signal
cat >>standby/postgresql.auto.conf <<CONF
primary_conninfo = 'host=$PGHOST port=$p dbname=postgres user=lr_admin'
primary_slot_name = 'ha_physical'
hot_standby_feedback = on
sync_replication_slots = on
CONF
start_node standby "$b"
await_true "$p" "SELECT active FROM pg_replication_slots WHERE slot_name='ha_physical'"
query_node "$p" "ALTER SYSTEM SET synchronized_standby_slots='ha_physical'"
query_node "$p" "SELECT pg_reload_conf()"
await_true "$p" "SELECT current_setting('synchronized_standby_slots')='ha_physical'"
query_node "$s" "CREATE SUBSCRIPTION ha_sub CONNECTION 'host=$PGHOST port=$p user=lr_admin dbname=postgres' PUBLICATION ha_pub WITH (failover=true)"
await_true "$s" "SELECT srsubstate='r' FROM pg_subscription_rel WHERE srrelid='ha_order'::regclass"
query_node "$p" 'INSERT INTO ha_order VALUES (101)'
await_true "$s" 'SELECT EXISTS(SELECT FROM ha_order WHERE id=101)'
ready="SELECT EXISTS(SELECT FROM pg_replication_slots WHERE slot_name='ha_sub' AND database=current_database() AND plugin='pgoutput' AND failover AND synced AND NOT temporary AND invalidation_reason IS NULL)"
await_true "$b" "$ready"
query_node "$b" "SELECT slot_name,synced,temporary,failover,confirmed_flush_lsn FROM pg_replication_slots WHERE slot_name='ha_sub'"
query_node "$s" 'ALTER SUBSCRIPTION ha_sub DISABLE'
await_true "$p" "SELECT NOT active FROM pg_replication_slots WHERE slot_name='ha_sub'"
query_node "$p" 'INSERT INTO ha_order VALUES (102)'
fence=$(query_node "$p" 'SELECT pg_current_wal_flush_lsn()')
await_true "$b" "SELECT pg_last_wal_replay_lsn()>='$fence'::pg_lsn"
await_true "$b" "$ready"
rows='SELECT array_agg(id ORDER BY id) FROM ha_order'
echo "Before promotion: standby=$(query_node "$b" "$rows") subscriber=$(query_node "$s" "$rows") fence=$fence"
[[ $(query_node "$s" "$rows") == '{101}' ]]
case ${1:-planned} in
  planned) pg_ctl -D primary stop -m fast ;;
  crash) pg_ctl -D primary stop -m immediate ;;
  *) exit 2 ;;
esac
pg_ctl -D standby promote -w
await_true "$b" 'SELECT NOT pg_is_in_recovery()'
query_node "$s" "ALTER SUBSCRIPTION ha_sub CONNECTION 'host=$PGHOST port=$b user=lr_admin dbname=postgres'"
query_node "$s" 'ALTER SUBSCRIPTION ha_sub ENABLE'
await_true "$s" "SELECT ($rows) = ARRAY[101,102]"
echo "Caught up: $(query_node "$s" "$rows")"
query_node "$b" 'INSERT INTO ha_order VALUES (103)'
await_true "$s" "SELECT ($rows) = ARRAY[101,102,103]"
echo "New primary: $(query_node "$b" "$rows") subscriber=$(query_node "$s" "$rows")"
query_node "$s" 'DROP SUBSCRIPTION ha_sub'
await_true "$b" "SELECT NOT EXISTS(SELECT FROM pg_replication_slots WHERE slot_name='ha_sub')"
