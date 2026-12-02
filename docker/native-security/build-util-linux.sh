#!/bin/sh
set -eu

output_root="${1:?output directory required}"
work_root="$(mktemp -d)"
trap 'rm -rf "${work_root}"' EXIT
upstream_version=2.41.6
packaging_version=2.41.5-0+deb13u1
package_version=2.41.6-0+deb13u1+academy1
source_root="${work_root}/util-linux-${upstream_version}"
archive="util-linux-${upstream_version}.tar"
mirror="https://www.kernel.org/pub/linux/utils/util-linux/v2.41"

mkdir -p "${output_root}" "${source_root}"
cd "${work_root}"
curl -fsSL --retry 2 "${mirror}/${archive}.xz" -o upstream.tar.xz
curl -fsSL --retry 2 "${mirror}/${archive}.sign" -o upstream.tar.sign
curl -fsSL --retry 2 \
    "https://deb.debian.org/debian/pool/main/u/util-linux/util-linux_${packaging_version}.debian.tar.xz" \
    -o debian.tar.xz
sha256sum --check <<'CHECKSUMS'
e596083744e746be7d2823b62b43f4418dd7bf56303b4dc09e6fe8112fe3d7ed  upstream.tar.xz
5b327ccd22f0f4ed28a389870aa51d04ecedb8693e52a1d122850f2b3188cbf6  debian.tar.xz
CHECKSUMS
tar -xJf debian.tar.xz -C "${source_root}"
gpg --batch --dearmor -o vendor.gpg "${source_root}/debian/upstream/signing-key.asc"
xz -dc upstream.tar.xz > upstream.tar
gpgv --keyring "${work_root}/vendor.gpg" upstream.tar.sign upstream.tar
tar -xf upstream.tar --strip-components=1 -C "${source_root}"
rm upstream.tar upstream.tar.xz

cd "${source_root}"
test "$(dpkg-parsechangelog --show-field Source)" = util-linux
test "$(dpkg-parsechangelog --show-field Version)" = "${packaging_version}"
# The stable Debian revision backported two changes that shipped in 2.41.6.
# Drop each entry only if its complete patch is already present, with no fuzz.
series=debian/patches/series
while IFS= read -r entry; do
    case "${entry}" in
        upstream/*)
            patch --reverse --force --dry-run --fuzz=0 -p1 < "debian/patches/${entry}" >&2
            ;;
        *) printf '%s\n' "${entry}" ;;
    esac
done < "${series}" > "${series}.next"
mv "${series}.next" "${series}"
{
    printf 'util-linux (%s) trixie; urgency=high\n\n' "${package_version}"
    printf '  * Package the signed 2.41.6 maintenance release for Debian trixie.\n\n'
    printf ' -- Academy Platform <platform@academy.invalid>  Wed, 02 Dec 2026 00:00:00 +0000\n\n'
    cat debian/changelog
} > debian/changelog.new
mv debian/changelog.new debian/changelog

apt-get build-dep -y --no-install-recommends --no-remove "${source_root}"
chown -R nobody:nogroup "${work_root}"
# Build and run the distribution tests as an unprivileged user.
setpriv --reuid=nobody --regid=nogroup --clear-groups --no-new-privs \
    env HOME="${work_root}" DEB_BUILD_OPTIONS=noautodbgsym dpkg-buildpackage -b -us -uc -jauto
for deb in "${work_root}"/*.deb; do
    package="$(dpkg-deb -f "${deb}" Package)"
    install -m 0644 "${deb}" "${output_root}/${package}.deb"
done
