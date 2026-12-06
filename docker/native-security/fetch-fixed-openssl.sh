#!/bin/sh
set -eu

output_root="${1:?output directory is required}"
work_root="$(mktemp -d)"
trap 'rm -rf "${work_root}"' EXIT INT TERM
version='3.5.10-1~deb13u1'
architecture="$(dpkg --print-architecture)"
snapshot='https://snapshot.debian.org/archive/debian-security/20261205T000000Z/'
index_sha='72363c6a6bb429734f3cd48f24b1574cf2375a8ae0467a2141867af1d0e0803f'

mkdir -p "${work_root}/lists/partial" "${output_root}/runtime" "${output_root}/build"
printf 'deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s trixie-security main\n' \
    "${snapshot}" >"${work_root}/sources.list"
apt_fixed() {
    apt-get -o "Dir::Etc::sourcelist=${work_root}/sources.list" \
        -o 'Dir::Etc::sourceparts=-' -o "Dir::State::lists=${work_root}/lists" \
        -o 'Acquire::Languages=none' "$@"
}
apt_fixed update
# APT verifies the signature, Packages index and each .deb. Pin the signed
# index as well so every architecture resolves the same reviewed release.
printf '%s  %s\n' "${index_sha}" "${work_root}"/lists/*_InRelease | sha256sum --check
(
    cd "${work_root}"
    apt_fixed download "openssl=${version}" "libssl3t64=${version}" \
        "openssl-provider-legacy=${version}" "libssl-dev=${version}"
)

for package in openssl libssl3t64 openssl-provider-legacy libssl-dev; do
    archive="${work_root}/${package}_${version}_${architecture}.deb"
    test "$(dpkg-deb -f "${archive}" Package)" = "${package}"
    test "$(dpkg-deb -f "${archive}" Version)" = "${version}"
    test "$(dpkg-deb -f "${archive}" Architecture)" = "${architecture}"
    destination=runtime
    if [ "${package}" = libssl-dev ]; then destination=build; fi
    install -m 0644 "${archive}" "${output_root}/${destination}/${package}.deb"
done
printf '%s\n' "${version}" >"${output_root}/runtime/package-version"
printf '{"snapshot":"%s","inrelease_sha256":"%s","architecture":"%s","version":"%s"}\n' \
    "${snapshot}" "${index_sha}" "${architecture}" "${version}" >"${output_root}/runtime/build.json"
