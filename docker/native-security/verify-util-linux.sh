#!/bin/sh
set -eu

version=2.41.6-0+deb13u1+academy2
test "$(dpkg-query -W -f='${source:Version}' util-linux)" = "${version}"
dpkg-query -W -f='${db:Status-Status}\t${source:Package}\t${source:Version}\t${Package}\n' | \
    awk -v fixed="${version}" '$1 == "installed" && $2 == "util-linux" && $3 != fixed { print "Unexpected version of " $4 > "/dev/stderr"; bad=1 } END { exit bad }'
test "$(findmnt --version)" = 'findmnt from util-linux 2.41.6'
test "$(findmnt --noheadings --output TARGET --target /)" = /
lock_file="$(mktemp)"
trap 'rm -f "${lock_file}"' EXIT
flock -n "${lock_file}" true
apt-get --simulate check
