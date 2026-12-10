"""Fixed original-host maintenance window. Only the existing operator invokes this document."""

import json
import os
from pathlib import Path
import subprocess
import time

from .admission import HOST, PLAN, RecoveryError, authorize, require


WRITERS = ("academy-api", "academy-ai-development", "academy-tools-development")


def docker(*args, timeout=15):
    return subprocess.run(["docker", *args], capture_output=True, timeout=timeout, check=True, text=True).stdout.strip()


def container(name):
    # Read only identity and state, never the container environment.
    fields = " ".join("{" * 2 + field + "}" * 2 for field in (".Id", ".Config.Image", ".State.Status", ".State.ExitCode"))
    return docker("inspect", "--format", fields, name).split()


def verify_services(images):
    current = {}
    for name, expected in images.items():
        identity, image, state, _ = container(name)
        require(image == expected and state == "running", "unexpected_development_container")
        current[name] = identity
    return current


def ready():
    for route in ("healthz", "health", "readyz"):
        response = subprocess.run(
            ["curl", "--noproxy", "*", "--max-time", "4", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "http://127.0.0.1:8000/" + route], capture_output=True, text=True,
        )
        if response.returncode or response.stdout != "200":
            return False
    return True


def idle():
    for filename in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in Path(filename).read_text().splitlines()[1:]:
            fields = line.split()
            port = int(fields[1].rsplit(":", 1)[1], 16)
            require(not (port == 8000 and fields[3] == "01") and not (port == 18000 and fields[3] == "0A"),
                    "active_api_or_qa_listener")


def restore(images, original):
    for _ in range(12):
        try:
            for name in WRITERS:
                identity, image, state, _ = container(name)
                require(identity == original[name] and image == images[name], "container_replaced")
                if state == "exited":
                    docker("start", identity, timeout=30)
            if verify_services(images) == original and ready():
                return
        except (RecoveryError, subprocess.SubprocessError):
            pass
        time.sleep(2)
    raise RecoveryError("development_restore_failed")


def execute(stage, images, program, review, document):
    # The isolated maintenance container has the same image, host network and development
    # environment file as the migration step of this verified release.
    args = ["docker", "run", "--rm", "-i", "--pull=never", "--network", "host", "--env-file", "/opt/api.env",
            "-e", "OP_STAGE=" + stage, "-e", "OP_REVIEW=" + review, "-e", "OP_DOCUMENT=" + document,
            images["academy-api"], "python", "-"]
    result = subprocess.run(args, input=program, capture_output=True, text=True, timeout=210)
    lines = result.stdout.splitlines()
    if result.returncode:
        errors = [line.split(" ", 1)[1] for line in lines if line.startswith("RECOVERY_1662_ERROR ")]
        if len(errors) == 1 and errors[0].replace("_", "").isalnum() and len(errors[0]) < 75:
            raise RecoveryError(errors[0])
        raise RecoveryError("isolated_check_failed")
    rows = [json.loads(line.split(" ", 1)[1]) for line in lines if line.startswith("RECOVERY_1662 ")]
    require(len(rows) == 1 and rows[0]["stage"] == stage and rows[0]["plan"] == PLAN, "invalid_stage_result")
    return rows[0]


def run(images, source, program):
    stage = os.environ["SSM_Stage"]
    review = os.environ["SSM_Review"]
    document = os.environ["SSM_DocumentDigest"]
    require(stage in ("Plan", "Apply", "Inspect"), "bad_stage")
    require(Path("/var/lib/cloud/data/instance-id").read_text().strip() == HOST, "wrong_development_host")
    original = verify_services(images)
    require(ready(), "original_health_failed")
    if stage != "Apply":
        return execute(stage, images, program, review, document)
    # Review is checked before any service interruption, and again inside the DB client.
    authorize(review, source, document)
    preflight = execute("Plan", images, program, review, document)
    if preflight.get("deleted") == 805:
        return execute("Inspect", images, program, review, document)
    require(preflight.get("delete_rows") == 805, "plan_incomplete")
    idle()
    try:
        for name in WRITERS:
            docker("stop", "--time", "65", original[name], timeout=80)
            identity, image, state, code = container(name)
            require(identity == original[name] and image == images[name] and state == "exited"
                    and code in ("0", "143"), "writer_not_drained")
        idle()
        result = execute("Apply", images, program, review, document)
        independent = execute("Inspect", images, program, review, document)
        require(independent["primary"] == independent["cross"] == 0 and independent["retained"] == 58,
                "independent_readback_failed")
    finally:
        restore(images, original)
    return result
