"""Build fixed ARM64 sidecars without granting the builder access to runtime secrets."""

import hashlib
import json
from pathlib import Path

from identity import ACCOUNT, REGION, VERSION, statement
from sidecars import SOURCES
from stacks import BASE, REGISTRY, locked, session, stack

PROJECT = "academy-jsw-review-sidecars"
LOG = "/academy/jsw-review-build"
DOCKERFILE = Path(__file__).with_name("Dockerfile.sidecars")
CONNECTOR = REGISTRY + "/academy-jsw-review-cloudflared@" + SOURCES["cloudflared"][2]


def image_tag():
    return (
        "fixed-"
        + hashlib.sha256(
            DOCKERFILE.read_bytes().replace(b"\r\n", b"\n") + BASE.encode() + CONNECTOR.encode()
        ).hexdigest()[:18]
    )


def resources():
    arn = f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/"
    outputs = [arn + "academy-jsw-review-" + name for name in SOURCES]
    permissions = [
        statement(["ecr:GetAuthorizationToken"], "*"),
        statement(
            ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
            [*outputs, arn + "academy-base"],
        ),
        statement(
            ["ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage"], outputs
        ),
        statement(["logs:CreateLogStream", "logs:PutLogEvents"], f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{LOG}:*"),
    ]
    trust = {
        "Version": VERSION,
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "codebuild.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": ACCOUNT},
                    "ArnEquals": {"aws:SourceArn": f"arn:aws:codebuild:{REGION}:{ACCOUNT}:project/{PROJECT}"},
                },
            }
        ],
    }
    commands = [
        "set -eu",
        f"aws ecr get-login-password --region {REGION} | docker login --username AWS --password-stdin {REGISTRY}",
        "cat > Dockerfile <<'END_REVIEW_DOCKERFILE'\n" + DOCKERFILE.read_text().rstrip() + "\nEND_REVIEW_DOCKERFILE",
    ]
    for name in ("cloudflared", "pgbouncer"):
        target = REGISTRY + "/academy-jsw-review-" + name + ":" + image_tag()
        commands.append(
            f"if ! docker manifest inspect {target} >/dev/null 2>&1; then DOCKER_BUILDKIT=1 docker build --target {name} --build-arg BASE={BASE} --build-arg CONNECTOR={CONNECTOR} -t {target} . && docker push {target}; fi"
        )
    return {
        "Logs": {"Type": "AWS::Logs::LogGroup", "Properties": {"LogGroupName": LOG, "RetentionInDays": 7}},
        "Builder": {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "RoleName": PROJECT + "-build",
                "AssumeRolePolicyDocument": trust,
                "Policies": [
                    {
                        "PolicyName": "ReviewSidecarBuild",
                        "PolicyDocument": {"Version": VERSION, "Statement": permissions},
                    }
                ],
            },
        },
        "Build": {
            "Type": "AWS::CodeBuild::Project",
            "DependsOn": "Logs",
            "Properties": {
                "Name": PROJECT,
                "ServiceRole": {"Fn::GetAtt": ["Builder", "Arn"]},
                "TimeoutInMinutes": 25,
                "QueuedTimeoutInMinutes": 15,
                "ConcurrentBuildLimit": 1,
                "Source": {
                    "Type": "NO_SOURCE",
                    "BuildSpec": json.dumps({"version": 0.2, "phases": {"build": {"commands": commands}}}),
                },
                "Artifacts": {"Type": "NO_ARTIFACTS"},
                "Environment": {
                    "Type": "ARM_CONTAINER",
                    "ComputeType": "BUILD_GENERAL1_SMALL",
                    "Image": "aws/codebuild/amazonlinux-aarch64-standard:3.0",
                    "PrivilegedMode": True,
                },
                "LogsConfig": {"CloudWatchLogs": {"Status": "ENABLED", "GroupName": LOG}},
            },
        },
    }


if __name__ == "__main__":
    aws = session()
    with locked("sidecar-build") as guard:
        stack(aws, "academy-jsw-review-build", resources())
        guard()
        build = aws.client("codebuild").start_build(projectName=PROJECT)["build"]
        print("build", build["id"], "tag", image_tag(), flush=True)
