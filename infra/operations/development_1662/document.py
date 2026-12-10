"""Build the single fixed command from reviewed source and the original private inventories."""

import hashlib
import json
from pathlib import Path
import re

from . import review_evidence
from .admission import PLAN, digest, require
from .retention import RELEASE
from .storage_comparison import compare


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
NAME = "academy-development-1662-reviewed-recovery"
MANIFEST = ROOT / "docs/reports/release-manifest.latest.json"
MANIFEST_HASH = "76509a1144952328f04401c4913ce44416e78e1f655e712a80ba8125a46ae9cb"
REGISTRY = "809466760795.dkr.ecr.ap-northeast-2.amazonaws.com"
SERVICES = {
    "academy-api": "academy-api", "academy-ai-development": "academy-ai-worker-cpu",
    "academy-tools-development": "academy-tools-worker", "academy-messaging-development": "academy-messaging-worker",
}


def original_manifest():
    raw = MANIFEST.read_bytes().replace(b"\r\n", b"\n")
    require(hashlib.sha256(raw).hexdigest() == MANIFEST_HASH, "release_manifest_changed")
    manifest = json.loads(raw)
    require(manifest["status"] == "successful" and manifest["complete"] and manifest["releaseImageTag"] == RELEASE
            and manifest["images"]["academy-api"]["digest"] == review_evidence.CASE["backend_api_digest"],
            "wrong_release")
    return manifest


def render(source, plan_bytes, census_bytes, inventory):
    require(re.fullmatch("[a-f0-9]{40}", source), "invalid_main")
    evidence = review_evidence.verify(plan_bytes, census_bytes)
    require(evidence["plan_sha256"] == PLAN, "unrecognized_plan")
    plan = review_evidence.load_plan(plan_bytes)
    compare(plan["r2"], inventory, inventory)
    case = {key: plan[key] for key in ("account_ids_sha256", "database", "per_model_counts", "fk_impact_by_model", "keep")}
    case.update(source=source, objects=sorted(digest(row) for row in inventory),
                job_ids_sha256=plan["external_work"]["job_ids_sha256"])
    manifest = original_manifest()
    images = {name: f"{REGISTRY}/{repo}@{manifest['images'][repo]['digest']}" for name, repo in SERVICES.items()}
    # Reuse the read-only collector used by the original census. No other case's
    # controller, admission, data, document, or authorization is part of this command.
    files = {name: (HERE / name).read_text(encoding="utf8")
             for name in ("admission.py", "review_evidence.py", "retention.py", "recovery.py")}
    files["census.py"] = (HERE.parent / "development_1596/census.py").read_text(encoding="utf8")
    files["case.json"] = json.dumps(case, sort_keys=True, separators=(",", ":"))
    program = f"""import pathlib, sys, tempfile
import django
django.setup()
with tempfile.TemporaryDirectory(prefix="academy-1662-") as root:
    pkg = pathlib.Path(root) / "reviewed1662"
    pkg.mkdir()
    (pkg / "__init__.py").touch()
    for name, content in {files!r}.items():
        (pkg / name).write_text(content, encoding="utf8")
    sys.path.insert(0, root)
    from reviewed1662.recovery import run
    run()
"""
    admission = files["admission.py"]
    host = (HERE / "host.py").read_text(encoding="utf8")
    host = host.replace("from .admission import HOST, PLAN, RecoveryError, authorize, require", admission)
    script = f"""set -eu
umask 077
python3 - <<'FIXED_1662'
{host}
try:
    result = run({images!r}, {source!r}, {program!r})
    print("RECOVERY_1662 " + json.dumps(result, sort_keys=True))
except Exception as exc:
    print("RECOVERY_1662_ERROR " + (str(exc) if isinstance(exc, RecoveryError) else type(exc).__name__))
    raise SystemExit(1) from None
FIXED_1662"""
    require("{{" not in script, "unexpected_ssm_interpolation")
    doc = {
        "schemaVersion": "2.2",
        "description": "Isolated development 48111009694/1 only. Protected review required before maintenance and retirement.",
        "parameters": {
            "Stage": {"type": "String", "interpolationType": "ENV_VAR", "allowedValues": ["Plan", "Apply", "Inspect"]},
            "Review": {"type": "String", "interpolationType": "ENV_VAR", "allowedPattern": "^(none|[1-9][0-9]{0,19})$"},
            "DocumentDigest": {"type": "String", "interpolationType": "ENV_VAR", "allowedPattern": "^[0-9a-f]{64}$"},
        },
        "mainSteps": [{
            "action": "aws:runShellScript", "name": "ReviewedDevelopment1662",
            "precondition": {"StringEquals": ["platformType", "Linux"]},
            "inputs": {"timeoutSeconds": "1200", "runCommand": [script]},
        }],
    }
    raw = json.dumps(doc, sort_keys=True, ensure_ascii=True, indent=2).encode()
    require(len(raw) < 64 * 1024, "document_too_large")
    return raw
