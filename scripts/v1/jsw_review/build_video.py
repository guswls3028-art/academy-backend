"""Build the review encoder from verified API and codec digests. No runtime access."""

import argparse
import hashlib
import json
import urllib.request
from pathlib import Path

from database import CA_URL
from deploy import receipt, scan
from identity import ACCOUNT, REGION, TAGS, VERSION, statement
from stacks import REGISTRY, TAGS_LIST, locked, session, stack

PROJECT = "academy-jsw-review-video-build"
REPO = "academy-jsw-review-video"
CODEC_DIGEST = "sha256:4e3e1a568deda6d2a731b494c2003c9124c8b25b5bf62c6ffbeac4924ea3e62b"
SEOUL_RDS_BUNDLE_SHA256 = "913fb5b814f17af79d4c1622584a8d0ceddf5b0d76fe353d0c7d1186cdd6b229"
LOG = "/academy/jsw-review-video-build"
ROOT = Path(__file__).parent


def inputs(aws, artifact, product):
    product = Path(product)
    import subprocess

    sha = artifact["sourceSha"]
    assert subprocess.check_output(["git", "-C", str(product), "rev-parse", "HEAD"], text=True).strip() == sha
    assert not subprocess.check_output(["git", "-C", str(product), "status", "--porcelain"], text=True).strip()
    ecr = aws.client("ecr")
    api = artifact["images"]["api"]
    assert api["repository"] == "academy-api" and api["sourceSha"] == sha
    image = scan(ecr, api["repository"], {"imageDigest": api["digest"]})
    codec = scan(ecr, "academy-video-worker", {"imageDigest": CODEC_DIGEST})
    with urllib.request.urlopen(CA_URL, timeout=20) as response:
        bundle = response.read()
    if hashlib.sha256(bundle).hexdigest() != SEOUL_RDS_BUNDLE_SHA256:
        raise ValueError("The Seoul RDS trust bundle changed. Review its new fingerprint before building.")
    files = {
        "Dockerfile": (ROOT / "Dockerfile.video").read_text(),
        "video_runtime.py": (ROOT / "video_runtime.py").read_text(encoding="utf8"),
        "pool_config.py": (ROOT / "pool_config.py").read_text(encoding="utf8"),
        "seoul-rds.pem": bundle.decode("ascii"),
        "lecture-transcoder-smoke.py": (product / "docker/video-worker/lecture-transcoder-smoke.py").read_text(
            encoding="utf8"
        ),
    }
    stamp = hashlib.sha256(json.dumps([image, codec, files], sort_keys=True).encode()).hexdigest()
    return image, codec, files, "qa-" + stamp[:40]


def resources(image, codec, files, tag):
    root = f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/"
    target = REGISTRY + "/" + REPO + ":" + tag
    permissions = [
        statement("ecr:GetAuthorizationToken", "*"),
        statement(
            ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
            [root + name for name in ["academy-api", "academy-video-worker", REPO]],
        ),
        statement(
            ["ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage"], root + REPO
        ),
        statement(["logs:CreateLogStream", "logs:PutLogEvents"], f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{LOG}:*"),
    ]
    cmds = [
        "set -eu",
        f"aws ecr get-login-password --region {REGION} | docker login --username AWS --password-stdin {REGISTRY}",
    ]
    for name, data in files.items():
        assert "\nJSW_BUILD_FILE\n" not in data
        cmds.append(f"cat > {name} <<'JSW_BUILD_FILE'\n" + data.rstrip() + "\nJSW_BUILD_FILE")
    cmds += [
        f"DOCKER_BUILDKIT=1 docker build --build-arg API={image} --build-arg VIDEO={codec} -t {target} .",
        f"docker push {target}",
    ]
    return {
        "Images": {
            "Type": "AWS::ECR::Repository",
            "Properties": {
                "RepositoryName": REPO,
                "ImageTagMutability": "IMMUTABLE",
                "ImageScanningConfiguration": {"ScanOnPush": True},
                "EncryptionConfiguration": {"EncryptionType": "AES256"},
                "Tags": TAGS_LIST,
            },
        },
        "Logs": {
            "Type": "AWS::Logs::LogGroup",
            "Properties": {"LogGroupName": LOG, "RetentionInDays": 14, "Tags": TAGS_LIST},
        },
        "Builder": {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "RoleName": PROJECT,
                "Tags": TAGS_LIST,
                "AssumeRolePolicyDocument": {
                    "Version": VERSION,
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {"Service": "codebuild.amazonaws.com"},
                            "Action": "sts:AssumeRole",
                            "Condition": {
                                "StringEquals": {"aws:SourceAccount": ACCOUNT},
                                "ArnEquals": {
                                    "aws:SourceArn": f"arn:aws:codebuild:{REGION}:{ACCOUNT}:project/{PROJECT}"
                                },
                            },
                        }
                    ],
                },
                "Policies": [
                    {"PolicyName": "BuildReviewVideo", "PolicyDocument": {"Version": VERSION, "Statement": permissions}}
                ],
            },
        },
        "Build": {
            "Type": "AWS::CodeBuild::Project",
            "DependsOn": ["Logs", "Images"],
            "Properties": {
                "Name": PROJECT,
                "ServiceRole": {"Fn::GetAtt": ["Builder", "Arn"]},
                "TimeoutInMinutes": 25,
                "QueuedTimeoutInMinutes": 15,
                "ConcurrentBuildLimit": 1,
                "Source": {
                    "Type": "NO_SOURCE",
                    "BuildSpec": json.dumps({"version": 0.2, "phases": {"build": {"commands": cmds}}}),
                },
                "Artifacts": {"Type": "NO_ARTIFACTS"},
                "Environment": {
                    "Type": "ARM_CONTAINER",
                    "ComputeType": "BUILD_GENERAL1_SMALL",
                    "Image": "aws/codebuild/amazonlinux-aarch64-standard:3.0",
                    "PrivilegedMode": True,
                },
                "LogsConfig": {"CloudWatchLogs": {"Status": "ENABLED", "GroupName": LOG}},
                "Tags": TAGS_LIST,
            },
        },
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--run", type=int, required=True)
    p.add_argument("--product", required=True)
    args = p.parse_args()
    artifact, pr = receipt(args.run)
    assert artifact["sourceSha"] == pr["headRefOid"]
    aws = session()
    image, codec, files, tag = inputs(aws, artifact, args.product)
    with locked("build-video") as guard:
        stack(aws, PROJECT, resources(image, codec, files, tag))
        ecr = aws.client("ecr")
        try:
            out = ecr.describe_images(repositoryName=REPO, imageIds=[{"imageTag": tag}])["imageDetails"][0]
            print("Already built", scan(ecr, REPO, {"imageDigest": out["imageDigest"]}))
        except ecr.exceptions.ImageNotFoundException:
            guard()
            record = aws.client("codebuild").start_build(projectName=PROJECT)["build"]
            print("Build", record["id"], "tag", tag, flush=True)
