#!/usr/bin/env bash
set -euo pipefail
unset PGHOSTADDR PGDATA PGSERVICE PGOPTIONS
[[ $(pg_config --version) == *" 18."* ]]
PGHOST=$(mktemp -d /tmp/lr-count.XXXXXXXX)
export PGHOST PGUSER=lr_admin PGDATABASE=postgres PGPORT=55494
cp "$(dirname "$0")"/{Makefile,lr_count.c,count.t} "$PGHOST/"
cd "$PGHOST"
make -s
initdb -U lr_admin --auth-host=reject --auth-local=trust --no-locale -E UTF8 -D db >/dev/null
pg_ctl -D db -l log -o "-c listen_addresses= -k $PGHOST -p $PGPORT -c wal_level=logical -c output_plugin_libraries=lr_count -c dynamic_library_path=$PGHOST -c log_min_messages=debug1" start
trap 'pg_ctl -D db stop -m fast' EXIT
prove -v count.t
if [[ ${TRACE:-0} == 1 ]]; then grep 'lr_lab payload_bytes=' log; fi
