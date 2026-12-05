"""Register, test and admit the isolated review Batch encoder."""

import argparse
import hashlib
import json
import re
import time
from uuid import uuid4

from build_video import REPO, inputs
from deploy import container, mount, receipt, scan, secret, task_definition
from identity import ACCOUNT, REGION, ROLES, TAGS, VERSION, role_specs, statement
from stacks import TAGS_LIST, locked, session, stack
from video_foundation import QUEUE, UPLOAD_TABLE, LOCK_TABLE, private_cache

SERVICE = "academy-jsw-review-video"
LOG = "/academy/jsw-review/video"
BATCH = f"arn:aws:batch:{REGION}:{ACCOUNT}:"
QUEUE_ARN = BATCH + "job-queue/" + QUEUE
FAMILY = BATCH + "job-definition/" + QUEUE
JOB = BATCH + "job/*"
JOB_TAGS = {"ManagedBy": TAGS["ManagedBy"], "Tenant": TAGS["Tenant"]}


def tables():
    return statement(
        [
            "dynamodb:GetItem",
            "dynamodb:PutItem",
            "dynamodb:UpdateItem",
            "dynamodb:DeleteItem",
            "dynamodb:Query",
            "dynamodb:BatchWriteItem",
        ],
        [f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{name}" for name in (LOCK_TABLE, UPLOAD_TABLE)],
    )


def roles():
    role = SERVICE + "-"
    logstream = f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{LOG}:log-stream:*"
    params = [secret("x", key)["valueFrom"] for key in ("db", "db-client", "app", "r2", "redis-password")]
    images = [
        f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/{name}"
        for name in [REPO, "academy-api", "academy-jsw-review-pgbouncer"]
    ]
    resources = {
        "Logs": {
            "Type": "AWS::Logs::LogGroup",
            "Properties": {"LogGroupName": LOG, "RetentionInDays": 14, "Tags": TAGS_LIST},
        }
    }
    for name, statements in [
        ("task", [tables()]),
        (
            "execution",
            [
                statement("ssm:GetParameters", params),
                statement("ecr:GetAuthorizationToken", "*"),
                statement(
                    ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"], images
                ),
                statement(["logs:CreateLogStream", "logs:PutLogEvents"], logstream),
            ],
        ),
    ]:
        resources[name.title()] = {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "RoleName": role + name,
                "Tags": TAGS_LIST,
                "AssumeRolePolicyDocument": role_specs()["trust"],
                "Policies": [
                    {"PolicyName": "ReviewVideo", "PolicyDocument": {"Version": VERSION, "Statement": statements}}
                ],
            },
        }
    resources["Failures"] = {
        "Type": "AWS::Logs::MetricFilter",
        "Properties": {
            "LogGroupName": {"Ref": "Logs"},
            "FilterPattern": '"BATCH_JOB_FAILED"',
            "MetricTransformations": [
                {
                    "MetricName": "VideoJobFailures",
                    "MetricNamespace": "Academy/JSWReview",
                    "MetricValue": "1",
                    "DefaultValue": 0,
                }
            ],
        },
    }
    resources["Alarm"] = {
        "Type": "AWS::CloudWatch::Alarm",
        "Properties": {
            "AlarmName": SERVICE + "-failures",
            "Namespace": "Academy/JSWReview",
            "MetricName": "VideoJobFailures",
            "Statistic": "Sum",
            "Period": 900,
            "EvaluationPeriods": 1,
            "Threshold": 2,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "TreatMissingData": "notBreaching",
            "Tags": TAGS_LIST,
        },
    }
    return resources


def permission(name, role_names, statements):
    return {
        "Type": "AWS::IAM::Policy",
        "Properties": {
            "PolicyName": name,
            "Roles": role_names,
            "PolicyDocument": {"Version": VERSION, "Statement": statements},
        },
    }


def parameter_name(sha):
    assert re.fullmatch("[a-f0-9]{40}", sha)
    return "/academy/jsw-review/video-env-" + sha


def seal_settings(aws, sha):
    name = parameter_name(sha)
    config = {
        "release": sha,
        "queue": QUEUE,
        "bucket": "academy-development-jsw-review",
        "db": "academy_api_development_jsw_review",
        "user": "academy_api_development_jsw_review_app",
    }
    ssm = aws.client("ssm")
    try:
        ssm.get_parameter(Name=name)
    except ssm.exceptions.ParameterNotFound:
        ssm.put_parameter(Name=name, Value=json.dumps(config), Type="String", Tags=TAGS_LIST, Overwrite=False)
    value = ssm.get_parameter(Name=name + ":1")["Parameter"]
    assert value["Version"] == 1 and json.loads(value["Value"]) == config


def bind(definition, sha):
    assert re.fullmatch(re.escape(FAMILY) + r":[1-9][0-9]*", definition)
    submit = {
        **statement("batch:SubmitJob", [QUEUE_ARN, definition, JOB]),
        "Condition": {"StringEquals": {"aws:RequestTag/" + key: value for key, value in JOB_TAGS.items()}},
    }
    terminate = {
        **statement("batch:TerminateJob", JOB),
        "Condition": {"StringEquals": {"aws:ResourceTag/" + key: value for key, value in JOB_TAGS.items()}},
    }
    tag_at_submit = {
        **statement("batch:TagResource", [QUEUE_ARN, definition]),
        "Condition": {
            "StringEquals": {"aws:RequestTag/" + key: value for key, value in JOB_TAGS.items()},
            "ForAllValues:StringEquals": {"aws:TagKeys": list(JOB_TAGS)},
        },
    }
    return {
        "WorkerConfiguration": permission(
            "ReviewEncoderConfiguration",
            [SERVICE + "-task"],
            [statement("ssm:GetParameter", f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter" + parameter_name(sha))],
        ),
        "ApiCache": permission(
            "ReviewCacheClient",
            [ROLES["execution"]],
            [statement("ssm:GetParameters", secret("x", "redis-password")["valueFrom"])],
        ),
        "ApiLedger": permission("ReviewVideoLedger", [ROLES["task"]], [tables()]),
        "Admission": permission("ReviewVideoAdmission", [ROLES["task"], SERVICE + "-task"], [submit, terminate, tag_at_submit]),
    }


def job_spec(aws, artifact, product):
    _, _, _, tag = inputs(aws, artifact, product)
    image = scan(aws.client("ecr"), REPO, {"imageTag": tag})
    config = task_definition(aws, artifact)
    init, pool, api, _ = config["containerDefinitions"]
    init.pop("entryPoint")
    init["image"] = image
    init["command"] = ["configure-pool"]
    init["environment"] = [setting for setting in init["environment"] if setting["name"] != "RDS_TRUST_BUNDLE"]
    init.pop("linuxParameters")
    pool["essential"] = False
    encoder = container("encoder", image, 3072)
    env, parameter = private_cache(aws)
    env["JSW_VIDEO_RELEASE"] = artifact["sourceSha"]
    env["JSW_VIDEO_ENV"] = parameter_name(artifact["sourceSha"]) + ":1"
    assert parameter == "/academy/jsw-review/redis-password"
    encoder.update(
        command=["Ref::job_id"],
        environment=[d for d in api["environment"] if d["name"] in ("PRODUCTION_DB_NAME", "PYTHONUNBUFFERED")]
        + [{"name": k, "value": v} for k, v in env.items()],
        secrets=[
            secret("JSW_APP_KEYS", "app"),
            secret("JSW_R2_KEYS", "r2"),
            secret("DB_PASSWORD", "db-client"),
            secret("REDIS_PASSWORD", "redis-password"),
        ],
        mountPoints=[mount("client", "/review-client-tls"), mount("tmp", "/tmp", False)],
        dependsOn=[{"containerName": "db-proxy", "condition": "START"}],
    )
    for c, cpu, mem in [(init, "0.25", 256), (pool, "0.25", 256), (encoder, "1.5", 3584)]:
        c.pop("memory")
        c.pop("linuxParameters", None)
        c["resourceRequirements"] = [{"type": "VCPU", "value": cpu}, {"type": "MEMORY", "value": str(mem)}]
        c["logConfiguration"]["options"]["awslogs-group"] = LOG
    props = dict(
        containers=[init, pool, encoder],
        volumes=config["volumes"],
        networkConfiguration={"assignPublicIp": "ENABLED"},
        runtimePlatform=config["runtimePlatform"],
        platformVersion="1.4.0",
        ephemeralStorage={"sizeInGiB": 40},
        taskRoleArn=f"arn:aws:iam::{ACCOUNT}:role/{SERVICE}-task",
        executionRoleArn=f"arn:aws:iam::{ACCOUNT}:role/{SERVICE}-execution",
    )
    return dict(
        jobDefinitionName=QUEUE,
        type="container",
        platformCapabilities=["FARGATE"],
        ecsProperties={"taskProperties": [props]},
        tags={**TAGS, "ApiSource": artifact["sourceSha"]},
        timeout={"attemptDurationSeconds": 7200},
        retryStrategy={"attempts": 1},
    )


def check_admission(aws, definition, sha):
    policy = bind(definition, sha)["Admission"]["Properties"]["PolicyDocument"]
    job = JOB[:-1] + "00000000-0000-0000-0000-000000000001"
    tests = [
        ("batch:SubmitJob", [QUEUE_ARN, definition, job], "aws:RequestTag/", "allowed"),
        (
            "batch:SubmitJob",
            [
                BATCH + "job-queue/academy-v1-video-batch-queue",
                BATCH + "job-definition/academy-v1-video-batch-jobdef:1",
            ],
            "aws:RequestTag/",
            "implicitDeny",
        ),
        ("batch:TerminateJob", [job], "", "implicitDeny"),
        ("batch:TerminateJob", [job], "aws:ResourceTag/", "allowed"),
        ("batch:TagResource", [QUEUE_ARN, definition], "aws:RequestTag/", "allowed"),
        ("batch:TagResource", [job, BATCH + "job-queue/academy-v1-video-batch-queue"], "aws:RequestTag/", "implicitDeny"),
    ]
    iam = aws.client("iam")
    for action, resources, tag_prefix, expected in tests:
        arguments = dict(PolicyInputList=[json.dumps(policy)], ActionNames=[action], ResourceArns=resources)
        if tag_prefix:
            arguments["ContextEntries"] = [
                dict(ContextKeyName=tag_prefix + k, ContextKeyType="string", ContextKeyValues=[v])
                for k, v in JOB_TAGS.items()
            ]
            if action == "batch:TagResource":
                arguments["ContextEntries"].append(
                    dict(ContextKeyName="aws:TagKeys", ContextKeyType="stringList", ContextKeyValues=list(JOB_TAGS))
                )
        result = iam.simulate_custom_policy(**arguments)["EvaluationResults"][0]
        values = {
            row["EvalResourceName"]: row["EvalResourceDecision"] for row in result.get("ResourceSpecificResults", [])
        }
        if not values:
            values = {result["EvalResourceName"]: result["EvalDecision"]}
        assert values == {arn: expected for arn in resources}, (action, values)


def matched(aws, definition, artifact, product):
    spec = job_spec(aws, artifact, product)
    stamp = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    assert re.fullmatch(re.escape(FAMILY) + r":[1-9][0-9]*", definition)
    v = aws.client("batch").describe_job_definitions(jobDefinitions=[definition])["jobDefinitions"][0]
    assert v["status"] == "ACTIVE" and v["tags"] == {**spec["tags"], "Recipe": stamp}
    return stamp


def wait_job(client, job, definition, timeout=720):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        rec = client.describe_jobs(jobs=[job])["jobs"][0]
        assert rec["jobQueue"] == QUEUE_ARN and rec["jobDefinition"] == definition
        if rec["status"] in ("SUCCEEDED", "FAILED"):
            return rec
        time.sleep(6)
    client.terminate_job(jobId=job, reason="Timed out in isolated review verification")
    for _ in range(60):
        rec = client.describe_jobs(jobs=[job])["jobs"][0]
        if rec["status"] in ("SUCCEEDED", "FAILED"):
            break
        time.sleep(5)
    assert rec["status"] in ("SUCCEEDED", "FAILED")
    raise TimeoutError("Video canary timed out and reached a terminal state.")


def main(args):
    aws = session()
    if args.action == "roles":
        with locked("video-roles"):
            stack(aws, SERVICE + "-roles", roles())
        return
    artifact, pr = receipt(args.run)
    assert artifact["sourceSha"] == pr["headRefOid"]
    batch = aws.client("batch")
    if args.action == "register":
        spec = job_spec(aws, artifact, args.product)
        stamp = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        spec["tags"]["Recipe"] = stamp
        with locked("video-register") as guard:
            guard()
            seal_settings(aws, artifact["sourceSha"])
            matches = batch.describe_job_definitions(jobDefinitionName=QUEUE, status="ACTIVE")["jobDefinitions"]
            found = next((v for v in matches if v["tags"] == spec["tags"]), None)
            guard()
            definition = (found or batch.register_job_definition(**spec))["jobDefinitionArn"]
            matched(aws, definition, artifact, args.product)
            guard()
            check_admission(aws, definition, artifact["sourceSha"])
            stack(aws, SERVICE + "-access", bind(definition, artifact["sourceSha"]))
        print("DEFINITION", definition, flush=True)
        return
    definition = args.definition
    matched(aws, definition, artifact, args.product)
    with locked("video-canary") as guard:
        guard()
        job = batch.submit_job(
            jobName="qa-jsw-video-" + uuid4().hex[:12],
            jobQueue=QUEUE_ARN,
            jobDefinition=definition,
            parameters={"job_id": "check"},
            ecsPropertiesOverride={
                "taskProperties": [
                    {
                        "containers": [
                            {
                                "name": "encoder",
                                "command": ["check"],
                                "environment": [
                                    {"name": "VIDEO_BATCH_JOB_QUEUE", "value": QUEUE},
                                    {"name": "VIDEO_BATCH_JOB_DEFINITION", "value": definition},
                                ],
                            }
                        ]
                    }
                ]
            },
            timeout={"attemptDurationSeconds": 360},
            tags=JOB_TAGS,
        )["jobId"]
    print("CANARY", job, flush=True)
    rec = wait_job(batch, job, definition)
    print(
        rec["status"], [(c["name"], c.get("exitCode")) for c in rec["ecsProperties"]["taskProperties"][0]["containers"]]
    )
    if rec["status"] != "SUCCEEDED":
        raise RuntimeError(rec.get("statusReason", "Batch failed"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["roles", "register", "canary"])
    parser.add_argument("--run", type=int)
    parser.add_argument("--product")
    parser.add_argument("--definition")
    main(parser.parse_args())
