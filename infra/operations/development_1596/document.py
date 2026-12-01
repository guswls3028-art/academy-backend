"""Render a fixed Command document using the reviewed controller and complete QA image receipt."""

import argparse
import hashlib
import json
from pathlib import Path
import re

from .admission import digest, require


HERE = Path(__file__).resolve().parent
SOURCE = "92f48faf556ed2366d4d110830eac4a8b8cacf87"
REGISTRY = "809466760795.dkr.ecr.ap-northeast-2.amazonaws.com"
SERVICES = {
    "api": ("academy-api", "academy-api"),
    "messaging": ("academy-messaging-development", "academy-messaging-worker"),
    "ai": ("academy-ai-development", "academy-ai-worker-cpu"),
    "tools": ("academy-tools-development", "academy-tools-worker"),
}


def render(controller, receipt):
    require(re.fullmatch("[a-f0-9]{40}", controller), "invalid_controller")
    require(
        receipt["kind"] == "candidate-build-only-qa-images"
        and receipt["complete"] is True
        and receipt["schemaVersion"] == 1
        and receipt["qualityRunAttempt"] == 1
        and receipt["prNumber"] == 897
        and receipt["sourceSha"] == SOURCE
        and receipt["qualityRunId"] == 46755440035
        and receipt["runAttempt"] == 1
        and set(receipt["images"]) == {"api", "messaging", "ai", "tools", "base"},
        "unrecognized_candidate",
    )
    images = {}
    for svc, (container, repo) in SERVICES.items():
        image = receipt["images"][svc]
        require(
            image["repository"] == repo
            and image["sourceSha"] == SOURCE
            and re.fullmatch("sha256:[0-9a-f]{64}", image["digest"])
            and image["tag"] == f"qa-pr-897-{SOURCE}-run-{receipt['runId']}-1"
            and not image["reused"],
            "unproven_runtime_image",
        )
        images[container] = f"{REGISTRY}/{repo}@{image['digest']}"
    files = {
        name: (HERE / name).read_text(encoding="utf8")
        for name in ("case.json", "scope.py", "census.py", "admission.py", "operation.py")
    }
    binding = {
        "controller_source": controller,
        "product_source": SOURCE,
        "case_program": digest(files),
        "candidate_run": receipt["runId"],
        "images": images,
        "api_digest": receipt["images"]["api"]["digest"],
    }
    files["binding.json"] = json.dumps(binding, sort_keys=True)
    # Plain embedded source makes the installed document reviewable without downloading code on the host.
    bootstrap = f"""import json, pathlib, runpy, sys, tempfile
import django
django.setup()
with tempfile.TemporaryDirectory(prefix="academy-operator-1596-") as root:
    pkg = pathlib.Path(root)/"academy_recovery_1596"
    pkg.mkdir()
    (pkg/"__init__.py").touch()
    for name, content in {files!r}.items():
        (pkg/name).write_text(content, encoding="utf8")
    sys.path.insert(0, root)
    runpy.run_module("academy_recovery_1596.operation",run_name="__main__")
"""
    shell = [
        "set -eu",
        "umask 077",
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
        "-e OP_DOCUMENT=\"$SSM_DocumentDigest\" academy-api python - <<'ACADEMY_1596'\n" + bootstrap + "ACADEMY_1596"
    )

    def arg(pattern, default=None):
        result = {"type": "String", "allowedPattern": pattern, "interpolationType": "ENV_VAR"}
        if default is not None:
            result["default"] = default
        return result

    doc = {
        "schemaVersion": "2.2",
        "description": "One-time separately reviewed development academy 1596 recovery for run 46600732594/1.",
        "parameters": {
            "Stage": {**arg("^(Plan|Apply|Inspect)$"), "allowedValues": ["Plan", "Apply", "Inspect"]},
            "Plan": arg("^([0-9a-f]{64}|none)$", "none"),
            "DocumentDigest": arg("^([0-9a-f]{64}|none)$", "none"),
            "Review": arg("^([1-9][0-9]{0,19}|none)$", "none"),
        },
        "mainSteps": [
            {
                "action": "aws:runShellScript",
                "name": "reviewedDev1596",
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
    parser.add_argument("--candidate-receipt", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    document = render(args.controller, json.loads(args.candidate_receipt.read_text(encoding="utf8")))
    args.output.write_bytes(document)
    print(hashlib.sha256(document).hexdigest())
