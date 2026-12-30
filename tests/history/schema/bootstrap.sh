#!/usr/bin/env bash
# Run inside the fresh private Phase 2B container as the tigergraph OS user.
set +x
set -eu
umask 077
password_file=/tmp/phase2b-test-admin
test ! -e "$password_file"
password="LocalAa9$(tr -d '-' </proc/sys/kernel/random/uuid)Z"
printf '%s\n' "$password" > "$password_file"
if ! gsql -u tigergraph -p tigergraph "alter password -u tigergraph -p $password" >/dev/null 2>&1; then
  printf '%s\n' 'Factory password rotation failed' >&2
  exit 1
fi
gsql -u tigergraph -p "$password" ls 2>&1 | grep -q 'Global vertices'
if gsql -u tigergraph -p tigergraph ls 2>&1 | grep -q 'Global vertices'; then
  printf '%s\n' 'Factory password unexpectedly accepted' >&2
  exit 1
fi
printf '%s\n' 'GSQL accepted the new password and denied the factory password'
gadmin config set RESTPP.Factory.EnableAuth true
gadmin config apply -y
gadmin restart restpp nginx gui gsql -y
test "$(gadmin config get RESTPP.Factory.EnableAuth)" = true
printf '%s\n' 'RESTPP authentication enabled'

restricted_file=/tmp/phase2b-test-restricted
test ! -e "$restricted_file"
restricted="LocalAa9$(tr -d '-' </proc/sys/kernel/random/uuid)Z"
printf '%s\n' "$restricted" > "$restricted_file"
if ! gsql -u tigergraph -p "$password" "create user -u phase2b_no_access -p $restricted" \
    >/dev/null 2>&1; then
  printf '%s\n' 'Test login creation failed' >&2
  exit 1
fi
printf '%s\n' 'Created a database test login with no graph grants'
