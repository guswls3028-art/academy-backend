#!/bin/sh
set -eu

# DSA-6607-1: the pinned Python image still has APT 3.0.3. Disable download
# retries until the official stable fix is installed and verified.
apt-get -o Acquire::Retries=0 update
apt-get -o Acquire::Retries=0 install -y --no-install-recommends \
    apt=3.0.4 libapt-pkg7.0=3.0.4 passwd login.defs
for package in apt libapt-pkg7.0; do
    test "$(dpkg-query -W -f='${Version}' "$package")" = '3.0.4'
    test "$(dpkg-query -W -f='${source:Package}' "$package")" = 'apt'
done
# DSA-6714-1: refresh both shadow packages before any stage creates users.
shadow_version="$(dpkg-query -W -f='${source:Version}' passwd)"
dpkg --compare-versions "$shadow_version" ge '1:4.17.5-0+deb13u1'
test "$(dpkg-query -W -f='${source:Version}' login.defs)" = "$shadow_version"
apt-get check
