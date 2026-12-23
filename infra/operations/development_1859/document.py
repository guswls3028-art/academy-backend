"""Render the immutable development operator for frontend run 51312132544/1."""

from base64 import b64encode
import hashlib
import json
from pathlib import Path
import re
import zlib

from .admission import digest, require


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
NAME = "academy-development-1859-reviewed-recovery"
ACCOUNT = "809466760795"
REGION = "ap-northeast-2"
HOST = "i-0918b97d13c602c0e"
ORIGINAL_HOST = "i-03fc8ca7ff42385b6"
RELEASE_SOURCE = "f56062ff672c4556c7b54888587f1c9e75b9a646"
RELEASE_RUN = 51325964933
RELEASE = f"sha-{RELEASE_SOURCE}-run-{RELEASE_RUN}-1"
# Canonical map of the prior-success base and five newly built tagged images.
IMAGE_SET = "0992311c1cf1729d68ab34cdaca34bf6d3b2ef23bf5d4acbb5e8df0aef397af5"
CASE_DIGEST = "fb24a82f507c547f4b462fb68a1b3db729eba5a9061cd6090d23e82b1c745c48"
SERVICES = {
    "academy-api": "academy-api",
    "academy-messaging-development": "academy-messaging-worker",
    "academy-tools-development": "academy-tools-worker",
    "academy-ai-development": "academy-ai-worker-cpu",
}


def validate_manifest(manifest):
    require(
        manifest["schemaVersion"] == 1 and manifest["complete"] is True and manifest["status"] == "successful"
        and manifest["verifiedAt"] and manifest["gitSha"] == RELEASE_SOURCE
        and manifest["releaseImageTag"] == RELEASE and digest(manifest["images"]) == IMAGE_SET,
        "wrong_verified_release",
    )


def bundle(source, manifest):
    require(re.fullmatch("[0-9a-f]{40}", source), "invalid_controller_source")
    validate_manifest(manifest)
    images = {
        name: f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{repo}@{manifest['images'][repo]['digest']}"
        for name, repo in SERVICES.items()
    }
    files = {
        name: (HERE / name).read_text(encoding="utf8")
        for name in ("admission.py", "scope.py", "operation.py", "case.json")
    }
    files["census.py"] = (HERE.parent / "development_1628/census.py").read_text(encoding="utf8")
    require(hashlib.sha256(files["case.json"].encode()).hexdigest() == CASE_DIGEST, "wrong_incident_scope")
    binding = {
        "source": source, "controller_source": source, "product_source": RELEASE_SOURCE, "release": RELEASE,
        "case_program": digest(files), "host": HOST, "original_host": ORIGINAL_HOST, "images": images,
        "api_digest": manifest["images"]["academy-api"]["digest"],
    }
    files["binding.json"] = json.dumps(binding, sort_keys=True)
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return images, b64encode(zlib.compress(encoded, level=9)).decode("ascii")


# Only files packed from the reviewed checkout are materialized. No shell, path, host,
# tenant, database selector or program body is accepted from the command caller.
BOOTSTRAP = r"""import base64, json, os, pathlib, re, sys, tempfile, zlib
import django
django.setup()
with tempfile.TemporaryDirectory(prefix="academy-1859-") as root:
    pkg = pathlib.Path(root) / "reviewed1859"
    pkg.mkdir()
    (pkg / "__init__.py").touch()
    files = json.loads(zlib.decompress(base64.b64decode("@FILES@", validate=True)))
    for name, content in files.items():
        (pkg / name).write_text(content, encoding="utf8")
    sys.path.insert(0, root)
    from reviewed1859.admission import RecoveryError, validate_request, validate_result
    from reviewed1859.operation import execute
    try:
        stage, plan, document, review = [os.environ["OP_" + k] for k in ("STAGE","PLAN","DOCUMENT","REVIEW")]
        validate_request(stage, plan, document, review)
        binding = json.loads(files["binding.json"])
        case = json.loads(files["case.json"])
        result = execute(stage, binding, case, plan, document, review)
        print("OPERATOR_1859 " + json.dumps(validate_result(result, stage, plan), sort_keys=True))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, RecoveryError) else type(exc).__name__
        print("OPERATOR_1859_ERROR " + (reason if re.fullmatch("[A-Za-z0-9_]{1,90}", reason) else "check_failed"))
        raise SystemExit(1) from None
"""


def render(source, manifest):
    images, payload = bundle(source, manifest)
    lines = [
        "set -eu", "umask 077",
        f'test "$(cat /var/lib/cloud/data/instance-id)" = "{HOST}"',
        r"format=$(printf '\173\173.Id\175\175 \173\173.Config.Image\175\175 \173\173.State.Status\175\175')",
        "check_host() {",
    ]
    for name, uri in images.items():
        lines.extend([
            f'  info=$(docker inspect --format "$format" {name}) || exit 1',
            f'  id=$(docker inspect --format "$id_format" {name}) || exit 1',
            f'  test -n "$id" && test "$info" = "$id {uri} running" || exit 1',
            '  printf "%s\\n" "$info"',
        ])
    lines.extend([
        "  curl --noproxy '*' -fsS --max-time 8 http://127.0.0.1:8000/healthz >/dev/null || exit 1",
        "  curl --noproxy '*' -fsS --max-time 8 http://127.0.0.1:8000/health >/dev/null || exit 1",
        "}",
        r"id_format=$(printf '\173\173.Id\175\175')",
        "original=$(check_host)",
        "python3 - <<'NO_ACTIVE_1859'",
        "from pathlib import Path",
        "for path in ('/proc/net/tcp', '/proc/net/tcp6'):",
        "    for line in Path(path).read_text().splitlines()[1:]:",
        "        fields = line.split()",
        "        port = int(fields[1].rsplit(':', 1)[1], 16)",
        "        if (port == 8000 and fields[3] == '01') or (port == 18000 and fields[3] == '0A'):",
        "            raise SystemExit('active_development_api')",
        "NO_ACTIVE_1859",
        'docker exec -i -e OP_STAGE="$SSM_Stage" -e OP_REVIEW="$SSM_Review" -e OP_PLAN="$SSM_Plan" '
        '-e OP_DOCUMENT="$SSM_DocumentDigest" "${original%% *}" python - <<\'REVIEWED_1859\'',
        BOOTSTRAP.replace("@FILES@", payload).rstrip(),
        "REVIEWED_1859",
        'after=$(check_host)',
        'test "$original" = "$after"',
    ])
    script = "\n".join(lines)
    require("{{" not in script, "ssm_interpolation")

    def parameter(**kwargs):
        return {"type": "String", "interpolationType": "ENV_VAR", **kwargs}

    doc = {
        "schemaVersion": "2.2",
        "description": "Development 1859 and 1860 only, from interrupted frontend 51312132544/1.",
        "parameters": {
            "Stage": parameter(allowedValues=["Plan", "Apply", "Inspect"]),
            "Plan": parameter(allowedPattern="^(none|[a-f0-9]{64})$"),
            "DocumentDigest": parameter(allowedPattern="^[a-f0-9]{64}$"),
            "Review": parameter(allowedPattern="^(none|[1-9][0-9]{0,19})$"),
        },
        "mainSteps": [{
            "action": "aws:runShellScript", "name": "ReviewedDevelopment1859",
            "precondition": {"StringEquals": ["platformType", "Linux"]},
            "inputs": {"timeoutSeconds": "600", "runCommand": [script]},
        }],
    }
    raw = json.dumps(doc, sort_keys=True, ensure_ascii=True, indent=2).encode()
    require(len(raw) < 64 * 1024, "document_too_large")
    return raw
