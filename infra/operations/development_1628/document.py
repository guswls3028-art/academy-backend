"""Render a fixed Command document using the reviewed controller and verified release manifest."""

import argparse
import hashlib
import json
from pathlib import Path
import re

from .admission import digest, require


HERE = Path(__file__).resolve().parent
RELEASE_PR = 916
HOST = "i-04c7fdf1b65483a23"
RELEASE = "sha-d2e551238847517abc79170cf75df919abc27322-run-48491741495-1"
IMAGE_SET = "acfc2e80ca67473c891b44d0de89b440655c82b1da50cd624e4be6942eed7757"
REGISTRY = "809466760795.dkr.ecr.ap-northeast-2.amazonaws.com"
SERVICES = {
    "api": ("academy-api", "academy-api"),
    "messaging": ("academy-messaging-development", "academy-messaging-worker"),
    "ai": ("academy-ai-development", "academy-ai-worker-cpu"),
    "tools": ("academy-tools-development", "academy-tools-worker"),
}


def validate_manifest(manifest):
    source = manifest["gitSha"]
    tag = manifest["releaseImageTag"]
    require(
        manifest["status"] == "successful"
        and manifest["complete"] is True
        and manifest["schemaVersion"] == 1
        and manifest["verifiedAt"]
        and tag == RELEASE
        and digest({repo: row["digest"] for repo, row in manifest["images"].items()}) == IMAGE_SET
        and re.fullmatch("[a-f0-9]{40}", source)
        and re.fullmatch(rf"sha-{source}-run-[1-9][0-9]*-[1-9][0-9]*", tag)
        and set(manifest["images"])
        == {repo for _, repo in SERVICES.values()} | {"academy-base", "academy-video-worker"},
        "unrecognized_release",
    )
    for image in manifest["images"].values():
        require(
            re.fullmatch("sha256:[0-9a-f]{64}", image["digest"]) and image["tag"] == tag and image["source"] == "built",
            "unproven_runtime_image",
        )


def render(controller, manifest):
    require(re.fullmatch("[a-f0-9]{40}", controller), "invalid_controller")
    validate_manifest(manifest)
    images = {
        container: f"{REGISTRY}/{repo}@{manifest['images'][repo]['digest']}" for container, repo in SERVICES.values()
    }
    files = {
        name: (HERE / name).read_text(encoding="utf8")
        for name in ("case.json", "scope.py", "weekly.py", "census.py", "admission.py", "operation.py")
    }
    binding = {
        "controller_source": controller,
        "host": HOST,
        "product_source": manifest["gitSha"],
        "case_program": digest(files),
        "release": manifest["releaseImageTag"],
        "images": images,
        "api_digest": manifest["images"]["academy-api"]["digest"],
    }
    require(digest(json.loads(files["case.json"])) == "a6270539c3bd7d923305faa46fe63a0d56db11d06b8eedbf0e1e62d7ac11d7af",
            "reviewed_case_changed")
    files["binding.json"] = json.dumps(binding, sort_keys=True)
    # Plain embedded source makes the installed document reviewable without downloading code on the host.
    bootstrap = f"""import json, pathlib, runpy, sys, tempfile
import django
django.setup()
with tempfile.TemporaryDirectory(prefix="academy-operator-1628-") as root:
    pkg = pathlib.Path(root)/"academy_recovery_1628"
    pkg.mkdir()
    (pkg/"__init__.py").touch()
    for name, content in {files!r}.items():
        (pkg/name).write_text(content, encoding="utf8")
    sys.path.insert(0, root)
    runpy.run_module("academy_recovery_1628.operation",run_name="__main__")
"""
    shell = [
        "set -eu",
        "umask 077",
        f'test "$(cat /var/lib/cloud/data/instance-id)" = "{HOST}"',
        'test -n "$SSM_Stage"',
        "curl -fsS --max-time 8 http://127.0.0.1:8000/healthz >/dev/null",
    ]
    shell.extend(
        [
            r"running_format=$(printf '\173\173.State.Running\175\175')",
            r"image_format=$(printf '\173\173.Config.Image\175\175')",
        ]
    )
    for name, uri in images.items():
        shell.extend(
            [
                f'test "$(docker inspect --format "$running_format" {name})" = true',
                f'test "$(docker inspect --format "$image_format" {name})" = \'{uri}\'',
            ]
        )
    shell.append(
        'docker exec -i -e OP_STAGE="$SSM_Stage" -e OP_PLAN="$SSM_Plan" -e OP_REVIEW="$SSM_Review" '
        "-e OP_DOCUMENT=\"$SSM_DocumentDigest\" academy-api python - <<'ACADEMY_1628'\n" + bootstrap + "ACADEMY_1628"
    )

    def arg(pattern, default=None):
        result = {"type": "String", "allowedPattern": pattern, "interpolationType": "ENV_VAR"}
        if default is not None:
            result["default"] = default
        return result

    doc = {
        "schemaVersion": "2.2",
        "description": "One-time separately reviewed development academy 1628 recovery for run 47231040503/1.",
        "parameters": {
            "Stage": {**arg("^(Plan|Apply|Inspect)$"), "allowedValues": ["Plan", "Apply", "Inspect"]},
            "Plan": arg("^([0-9a-f]{64}|none)$", "none"),
            "DocumentDigest": arg("^([0-9a-f]{64}|none)$", "none"),
            "Review": arg("^([1-9][0-9]{0,19}|none)$", "none"),
        },
        "mainSteps": [
            {
                "action": "aws:runShellScript",
                "name": "reviewedDev1628",
                "precondition": {"StringEquals": ["platformType", "Linux"]},
                "inputs": {"timeoutSeconds": "240", "runCommand": ["\n".join(shell)]},
            }
        ],
    }
    raw = json.dumps(doc, ensure_ascii=True, indent=2).encode()
    require(len(raw) <= 64 * 1024, "operator_document_too_large")
    return raw


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--controller", required=True)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    document = render(args.controller, json.loads(args.manifest.read_text(encoding="utf8")))
    args.output.write_bytes(document)
    print(hashlib.sha256(document).hexdigest())
