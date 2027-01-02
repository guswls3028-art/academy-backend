"""Assemble reproducible Python 3.12 Lambda bytes from the checked sources and prebuilt wheels."""
import hashlib
import io
import json
import urllib.request
from pathlib import Path
from zipfile import ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent
WHEELS = {
    "cryptography-50.0.0-cp311-abi3-manylinux_2_28_x86_64.whl":
        "b42a28c1844fd9de8f3f7d540e36b66f3a9c83fceac7170ebc7a6a19edd9dcae",
    "cffi-2.0.0-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl":
        "3e17ed538242334bf70832644a32a7aae3d83b57567f9fd60a26257e992b79ba",
    "pycparser-3.0-py3-none-any.whl":
        "b727414169a36b7d524c1c3e31839a521725078d7b2ff038656844266160a992",
}


def wheel(name, expected):
    package, version, _ = name.split("-", 2)
    with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/{version}/json", timeout=20) as response:
        candidates = json.load(response)["urls"]
    url = next(f["url"] for f in candidates if f["filename"] == name)
    if not url.startswith("https://files.pythonhosted.org/"):
        raise ValueError("Unknown package source")
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Package checksum mismatch")
    return ZipFile(io.BytesIO(data))


def member(name):
    # Keep the exact Linux bytes when verified from an operator workstation.
    info = ZipInfo(name)
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    return info


def bundle():
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        for path in (HERE / "clock_state.py", HERE / "runner.py", HERE.parent / "send_developer_mail.py"):
            archive.writestr(member(path.name), path.read_text(encoding="utf-8").encode())
        for name, digest in WHEELS.items():
            with wheel(name, digest) as source:
                for entry in sorted(source.namelist()):
                    if entry.startswith("/") or ".." in Path(entry).parts or entry in archive.namelist():
                        raise ValueError("Unsafe wheel member")
                    if not entry.endswith("/"):
                        archive.writestr(member(entry), source.read(entry))
    return stream.getvalue()


if __name__ == "__main__":
    import sys
    package = bundle()
    print(hashlib.sha256(package).hexdigest())
    if len(sys.argv) == 2:
        Path(sys.argv[1]).write_bytes(package)
