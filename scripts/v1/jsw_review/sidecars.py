"""Mirror the two exact upstream ARM64 manifests into review-only, scanned ECR repositories."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import boto3
import requests

from identity import ACCOUNT, REGION, TAGS

SOURCES = {
    "pgbouncer": (
        "ghcr.io",
        "cloudnative-pg/pgbouncer",
        "sha256:a27b752fa71bbbd60ca32207e239463f18ed7b7abc8d8e75db62b6b1096c0a81",
    ),
    "cloudflared": (
        "registry-1.docker.io",
        "cloudflare/cloudflared",
        "sha256:9279d09c5f587cdbab2ae8caceb5ea6a9b887e003973d8af2056177e51ff5640",
    ),
}
LOCK = Path(__file__).resolve().parents[1] / "deployment_lock.py"


def mirror(ecr, name, source):
    registry, repository, digest = source
    target = "academy-jsw-review-" + name
    try:
        record = ecr.describe_repositories(repositoryNames=[target])["repositories"][0]
    except ecr.exceptions.RepositoryNotFoundException:
        record = ecr.create_repository(
            repositoryName=target,
            imageTagMutability="IMMUTABLE",
            imageScanningConfiguration={"scanOnPush": True},
            tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["repository"]
    tags = ecr.list_tags_for_resource(resourceArn=record["repositoryArn"])["tags"]
    if (
        {t["Key"]: t["Value"] for t in tags} != TAGS
        or record["registryId"] != ACCOUNT
        or record["imageTagMutability"] != "IMMUTABLE"
        or not record["imageScanningConfiguration"]["scanOnPush"]
    ):
        raise ValueError("Unexpected mirror ownership or settings.")
    found = ecr.batch_get_image(repositoryName=target, imageIds=[{"imageDigest": digest}])
    if not found["images"]:
        ghcr = registry == "ghcr.io"
        token = requests.get(
            "https://ghcr.io/token" if ghcr else "https://auth.docker.io/token",
            timeout=20,
            params={"service": registry if ghcr else "registry.docker.io", "scope": f"repository:{repository}:pull"},
        )
        token.raise_for_status()
        headers = {
            "Authorization": "Bearer " + token.json()["token"],
            "Accept": "application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json",
        }
        base = f"https://{registry}/v2/{repository}/"

        def fetch(path, expected):
            resp = requests.get(base + path, headers=headers, timeout=60)
            resp.raise_for_status()
            if "sha256:" + hashlib.sha256(resp.content).hexdigest() != expected:
                raise ValueError("Upstream digest mismatch.")
            return resp.content

        raw = fetch("manifests/" + digest, digest)
        manifest = json.loads(raw)
        for item in [manifest["config"], *manifest["layers"]]:
            blob = item["digest"]
            existing = ecr.batch_check_layer_availability(repositoryName=target, layerDigests=[blob])
            if any(layer.get("layerAvailability") == "AVAILABLE" for layer in existing["layers"]):
                continue
            data = fetch("blobs/" + blob, blob)
            if len(data) != item["size"]:
                raise ValueError("Upstream size mismatch.")
            upload = ecr.initiate_layer_upload(repositoryName=target)["uploadId"]
            for start in range(0, len(data), 8 * 1024 * 1024):
                chunk = data[start : start + 8 * 1024 * 1024]
                ecr.upload_layer_part(
                    repositoryName=target,
                    uploadId=upload,
                    partFirstByte=start,
                    partLastByte=start + len(chunk) - 1,
                    layerPartBlob=chunk,
                )
            ecr.complete_layer_upload(repositoryName=target, uploadId=upload, layerDigests=[blob])
        ecr.put_image(
            repositoryName=target, imageManifest=raw.decode(), imageDigest=digest, imageTag="review-" + digest[7:23]
        )
    actual = ecr.describe_images(repositoryName=target, imageIds=[{"imageDigest": digest}])["imageDetails"][0]
    assert actual["imageDigest"] == digest
    print(name, record["repositoryUri"] + "@" + digest, flush=True)


if __name__ == "__main__":
    session = boto3.Session(region_name=REGION)
    assert session.client("sts").get_caller_identity()["Account"] == ACCOUNT
    import uuid

    owner = "jsw-review-sidecars-" + uuid.uuid4().hex[:10]

    def lock(action):
        subprocess.run([sys.executable, str(LOCK), action, "--owner", owner, "--ttl-seconds", "900"], check=True)

    lock("acquire")
    try:
        for name, source in SOURCES.items():
            lock("assert-owned")
            mirror(session.client("ecr"), name, source)
    finally:
        lock("release")
