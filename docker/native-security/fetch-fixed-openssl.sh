#!/bin/sh
set -eu

output_root="${1:?output directory is required}"
work_root="$(mktemp -d)"
trap 'rm -rf "${work_root}"' EXIT INT TERM
version='3.5.10-1~deb13u1'
snapshot='https://snapshot.debian.org/archive/debian-security/20261204T112439Z/'
architecture="$(dpkg --print-architecture)"
case "${architecture}" in
    arm64)
        cat >"${work_root}/SHA256SUMS" <<'EOF'
d7ea0b39752015615fe84e30db6dd724da8d0a27a506b75f3aa83814d84cf6d4  openssl.deb
4b4eaf64e5c5eccbbd561f30620f4e37e66b32de0cde5f90c7c44f5c2a42fc56  libssl3t64.deb
2ed2256deb20080a662c1e503c2b6000f21b11d9930c59dc93ce9b379fc76e2f  openssl-provider-legacy.deb
78094590274cd032ec94fd46946ef69d4945bc43b7a001f5e22ae9ee67f3c4fc  libssl-dev.deb
EOF
        ;;
    amd64)
        cat >"${work_root}/SHA256SUMS" <<'EOF'
e525d011b6f9911b831260b9204e421c0fc1c3bf007b0070d4928ee7f7f4b890  openssl.deb
0637cf06d62cb22ef7b285b2e9b43a2ad6c27efcd6cc477e4b17115ded573031  libssl3t64.deb
15c713d20c7a6793d71cd1fc701410d4dd263ca4dd993361387dce1d48bb0bda  openssl-provider-legacy.deb
52ffcd5422192b8b351012cda12825e64eac316041cae498a3f7ece5687ef557  libssl-dev.deb
EOF
        ;;
    *) echo "Unsupported OpenSSL package architecture: ${architecture}" >&2; exit 1 ;;
esac

mkdir -p "${work_root}/lists/partial" "${output_root}/runtime" "${output_root}/build"
printf 'deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s trixie-security main\n' "${snapshot}" >"${work_root}/sources.list"
apt_fixed() {
    apt-get -o "Dir::Etc::sourcelist=${work_root}/sources.list" \
        -o 'Dir::Etc::sourceparts=-' -o "Dir::State::lists=${work_root}/lists" "$@"
}
apt_fixed update
(
    cd "${work_root}"
    apt_fixed download "openssl=${version}" "libssl3t64=${version}" \
        "openssl-provider-legacy=${version}" "libssl-dev=${version}"
    for package in openssl libssl3t64 openssl-provider-legacy libssl-dev; do
        mv "${package}_${version}_${architecture}.deb" "${package}.deb"
    done
    sha256sum --check --strict SHA256SUMS
)

for package in openssl libssl3t64 openssl-provider-legacy libssl-dev; do
    archive="${work_root}/${package}.deb"
    test "$(dpkg-deb -f "${archive}" Package)" = "${package}"
    source="$(dpkg-deb -f "${archive}" Source)"
    test "${source:-${package}}" = openssl
    test "$(dpkg-deb -f "${archive}" Version)" = "${version}"
    test "$(dpkg-deb -f "${archive}" Architecture)" = "${architecture}"
    destination=runtime
    if [ "${package}" = libssl-dev ]; then destination=build; fi
    install -m 0644 "${archive}" "${output_root}/${destination}/${package}.deb"
done

printf '%s\n' "${version}" >"${output_root}/runtime/package-version"
python3 - "${work_root}/SHA256SUMS" "${snapshot}" "${version}" "${architecture}" >"${output_root}/runtime/build.json" <<'PY'
import json
import sys
from pathlib import Path

checksums, snapshot, version, architecture = sys.argv[1:]
hashes = {}
for line in Path(checksums).read_text().splitlines():
    digest, filename = line.split()
    hashes[filename.removesuffix(".deb")] = digest
json.dump(dict(snapshot=snapshot, version=version, architecture=architecture, sha256=hashes), sys.stdout)
PY
