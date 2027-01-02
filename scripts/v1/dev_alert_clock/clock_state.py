"""Operations clock state. Only the verified main release may write the image reference."""
import json
import os
import re
import subprocess
import sys
import time

TABLE = "academy-v1-video-job-lock"
LEASE = "__dev_alerts_lease_v1__"
RELEASE = "__dev_alerts_release_v1__"
REGION = "ap-northeast-2"


def release_item(manifest):
    digest = manifest["images"]["academy-api"]["digest"]
    sha = manifest["gitSha"]
    if not (manifest.get("schemaVersion") == 1 and manifest.get("complete") is True
            and manifest.get("status") == "successful" and re.fullmatch(r"[0-9a-f]{40}", sha)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
        raise ValueError("A complete successful release is required")
    return {"videoId": {"S": RELEASE}, "sha": {"S": sha}, "digest": {"S": digest}}


def lease_request(owner, now, slot=None):
    # Keep the high-water mark after release. A duplicate EventBridge event must not
    # dispatch pushes or claim mail a second time, even after the first run finished.
    values = {":now": {"N": str(now)}, ":owner": {"S": owner}, ":end": {"N": str(now + 600)}}
    condition = "(attribute_not_exists(leaseUntil) OR leaseUntil < :now)"
    update = "SET leaseOwner=:owner, leaseUntil=:end"
    if slot is not None:
        values[":slot"] = {"N": str(slot)}
        condition += " AND (attribute_not_exists(lastSlot) OR lastSlot < :slot)"
        update += ", lastSlot=:slot"
    return dict(TableName=TABLE, Key={"videoId": {"S": LEASE}}, ConditionExpression=condition,
                UpdateExpression=update, ExpressionAttributeValues=values)


def release_request(owner):
    return dict(TableName=TABLE, Key={"videoId": {"S": LEASE}},
                ConditionExpression="leaseOwner=:owner",
                UpdateExpression="REMOVE leaseUntil, leaseOwner",
                ExpressionAttributeValues={":owner": {"S": owner}})


def main():
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise SystemExit("Manual dispatch requires main")
    owner = "manual:" + os.environ["GITHUB_RUN_ID"] + ":" + os.environ["GITHUB_RUN_ATTEMPT"]
    request = {"acquire": lease_request(owner, int(time.time())),
               "release": release_request(owner)}[sys.argv[1]]
    subprocess.run(["aws", "dynamodb", "update-item", "--region", REGION,
                    "--cli-input-json", json.dumps(request)], check=True)


if __name__ == "__main__":
    main()
