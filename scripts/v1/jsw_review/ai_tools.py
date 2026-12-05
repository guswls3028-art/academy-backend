"""Provision and stage only isolated queue consumers for the Jeongseongwon review service."""

import argparse
import hashlib
import json
from pathlib import Path

from deploy import TAG, container, mount, network, receipt, scan, secret, task_definition
from foundation import CLUSTER, LOG
from identity import ACCOUNT, PREFIX, REGION, TAGS, VERSION, role_specs, statement
from stacks import TAGS_LIST, locked, session, stack
from video_foundation import private_cache

ROOT = Path(__file__).resolve().parent
REPOSITORIES = {"ai": "academy-ai-worker-cpu", "tools": "academy-tools-worker", "messaging": "academy-messaging-worker"}
ENTRY = {"ai": "apps.worker.ai_worker.sqs_main_cpu", "tools": "apps.worker.tools_worker.sqs_main"}
MODEL = "amazon.nova-2-lite-v1:0"
PROFILE = f"global.{MODEL}"
PROFILE_ARN = f"arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/{PROFILE}"
FOUNDATION_ARNS = [f"arn:aws:bedrock:{region}::foundation-model/{MODEL}" for region in (REGION, "")]
CONSUME = ["sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:ReceiveMessage", "sqs:ChangeMessageVisibility", "sqs:DeleteMessage"]


def worker_roles(kind):
    repo = REPOSITORIES[kind]
    service = f"{CLUSTER}-{kind}"
    log = f"{LOG}/{kind}"
    queue = f"arn:aws:sqs:{REGION}:{ACCOUNT}:{PREFIX}{kind}"
    actions = [*CONSUME, "sqs:SendMessage"] if kind == "messaging" else CONSUME
    task = [statement(actions, queue)]
    if kind == "ai":
        task += [
            statement("bedrock:InvokeModel", PROFILE_ARN),
            {**statement("bedrock:InvokeModel", FOUNDATION_ARNS),
             "Condition": {"StringEquals": {"bedrock:InferenceProfileArn": PROFILE_ARN}}},
        ]
    execution = [
        statement("ssm:GetParameters", [secret("x", key)["valueFrom"] for key in ("db", "db-client", "app", "r2", "redis-password")]),
        statement("ecr:GetAuthorizationToken", "*"),
        statement(["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"],
                  [f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/{name}" for name in ("academy-api", "academy-jsw-review-pgbouncer", repo)]),
        statement(["logs:CreateLogStream", "logs:PutLogEvents"], f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{log}:log-stream:*"),
    ]
    resources = {"Logs": {"Type": "AWS::Logs::LogGroup", "Properties": {
        "LogGroupName": log, "RetentionInDays": 14, "Tags": TAGS_LIST,
    }}}
    for name, policy in (("task", task), ("execution", execution)):
        resources[name.title()] = {"Type": "AWS::IAM::Role", "Properties": {
            "RoleName": f"{service}-{name}", "AssumeRolePolicyDocument": role_specs()["trust"], "Tags": TAGS_LIST,
            "Policies": [{"PolicyName": "ReviewOnly", "PolicyDocument": {"Version": VERSION, "Statement": policy}}],
        }}
    if kind in ENTRY:
        metric = kind + "JobFailures"
        resources["JobFailures"] = {"Type": "AWS::Logs::MetricFilter", "Properties": {
            "LogGroupName": {"Ref": "Logs"}, "FilterPattern": '"SQS_JOB_FAILED"',
            "MetricTransformations": [{"MetricName": metric, "MetricNamespace": "Academy/JSWReview",
                                       "MetricValue": "1", "DefaultValue": 0}],
        }}
        resources["RepeatedFailures"] = {"Type": "AWS::CloudWatch::Alarm", "Properties": {
            "AlarmName": service + "-job-failures", "AlarmDescription": "Two or more failed review jobs in 15 minutes.",
            "Namespace": "Academy/JSWReview", "MetricName": metric, "Statistic": "Sum",
            "Period": 900, "EvaluationPeriods": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "Threshold": 2, "TreatMissingData": "notBreaching", "Tags": TAGS_LIST,
        }}
    resources["OverdueWork"] = {"Type": "AWS::CloudWatch::Alarm", "Properties": {
        "AlarmName": service + "-overdue-work", "AlarmDescription": "Dedicated work has waited at least 20 minutes.",
        "Namespace": "AWS/SQS", "MetricName": "ApproximateAgeOfOldestMessage", "Statistic": "Maximum",
        "Dimensions": [{"Name": "QueueName", "Value": PREFIX + kind}],
        "Period": 300, "EvaluationPeriods": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold",
        "Threshold": 1200, "TreatMissingData": "notBreaching", "Tags": TAGS_LIST,
    }}
    return resources


def worker_definition(aws, artifact, kind):
    repo = REPOSITORIES[kind]
    worker_image = artifact["images"][kind]
    if (worker_image["sourceSha"], worker_image["repository"]) != (artifact["sourceSha"], repo):
        raise ValueError("Candidate worker provenance mismatch.")
    image = scan(aws.client("ecr"), repo, {"imageDigest": worker_image["digest"]})
    # Reuse the exact task-local, authenticated database proxy from the reviewed API recipe.
    config = task_definition(aws, artifact)
    containers = {item["name"]: item for item in config["containerDefinitions"]}
    init, pool, api = (containers[name] for name in ("configure-pool", "db-proxy", "api"))
    family = f"{CLUSTER}-{kind}"
    cpu, memory = {"ai": (1024, 4096), "tools": (1024, 3072), "messaging": (256, 1024)}[kind]
    program = (ROOT / "ai_tools_runtime.py").read_text(encoding="utf-8") + "\nstart_worker()\n"
    if kind == "messaging":
        messaging = (ROOT / "messaging_worker_runtime.py").read_text(encoding="utf-8")
        program += f"exec(compile({messaging!r}, 'messaging_worker_runtime.py', 'exec'))\n"
    else:
        program += f"import runpy\nrunpy.run_module({ENTRY[kind]!r}, run_name='__main__')\n"
    worker = container(kind, image, memory - 256)
    cache_env, cache_parameter = private_cache(aws)
    if cache_parameter != "/academy/jsw-review/redis-password":
        raise RuntimeError("Unexpected review cache credential scope.")
    production = next(item for item in api["environment"] if item["name"] == "PRODUCTION_DB_NAME")
    worker.update(
        entryPoint=["python", "-B", "-c"], command=[program],
        secrets=[secret("JSW_APP_KEYS", "app"), secret("JSW_R2_KEYS", "r2"), secret("DB_PASSWORD", "db-client"),
                 secret("REDIS_PASSWORD", "redis-password")],
        environment=[production, {"name": "PYTHONUNBUFFERED", "value": "1"},
                     *({"name": key, "value": value} for key, value in cache_env.items()),
                     {"name": "JSW_WORKER_KIND", "value": kind},
                     {"name": "WORKER_TYPE", "value": {"ai": "CPU", "tools": "TOOLS", "messaging": "MESSAGING"}[kind]}],
        mountPoints=[mount("client", "/review-client-tls"), mount("tmp", "/tmp", False)],
        dependsOn=[{"containerName": "db-proxy", "condition": "START"}],
        stopTimeout=120,
        healthCheck={"command": ["CMD", "python", "-c", "from pathlib import Path; import sys; sys.exit(not Path('/tmp/jsw-worker-ready').is_file())"],
                     "interval": 30, "timeout": 6, "retries": 3, "startPeriod": 120},
    )
    if kind == "ai":
        worker["environment"].extend([
            {"name": "PROBLEM_TRANSCRIPTION_BEDROCK_MODEL", "value": PROFILE},
            {"name": "BEDROCK_REGION", "value": REGION},
        ])
    for item in (init, pool, worker):
        item["logConfiguration"]["options"]["awslogs-group"] = f"{LOG}/{kind}"
    config.update(family=family, cpu=str(cpu), memory=str(memory), containerDefinitions=[init, pool, worker],
                  executionRoleArn=f"arn:aws:iam::{ACCOUNT}:role/{family}-execution",
                  taskRoleArn=f"arn:aws:iam::{ACCOUNT}:role/{family}-task")
    if kind == "ai":
        config["ephemeralStorage"] = {"sizeInGiB": 40}
    return config


def verify_permissions(aws, kind):
    iam = aws.client("iam")
    prefix = f"arn:aws:iam::{ACCOUNT}:role/{CLUSTER}-{kind}-"
    queue_prefix = f"arn:aws:sqs:{REGION}:{ACCOUNT}:"
    queue = queue_prefix + PREFIX + kind
    others = [queue_prefix + PREFIX + name for name in REPOSITORIES if name != kind]
    outside = queue_prefix + "academy-v1-ai-queue"
    checks = [
        ("task", CONSUME, [queue], "allowed"),
        ("task", ["sqs:PurgeQueue", "sqs:SetQueueAttributes"], [queue], "implicitDeny"),
        ("task", ["sqs:SendMessage"], [queue], "allowed" if kind=="messaging" else "implicitDeny"),
        ("task", ["sqs:SendMessage"], [*others, outside], "implicitDeny"),
        ("task", CONSUME, [*others, outside], "implicitDeny"),
        ("task", ["ssm:GetParameters"], [secret("x", "app")["valueFrom"]], "implicitDeny"),
        ("execution", ["ssm:GetParameters"], [secret("x", name)["valueFrom"] for name in ("db", "db-client", "r2", "app", "redis-password")], "allowed"),
        ("execution", ["ssm:GetParameters"], [secret("x", name)["valueFrom"] for name in ("origin", "tunnel", "demo-accounts")], "implicitDeny"),
        ("execution", CONSUME, [queue, outside], "implicitDeny"),
        ("task", ["bedrock:InvokeModel"], [PROFILE_ARN], "allowed" if kind == "ai" else "implicitDeny"),
        ("task", ["bedrock:InvokeModel"], FOUNDATION_ARNS, "implicitDeny"),
    ]
    for role, actions, arns, expected in checks:
        result = iam.simulate_principal_policy(PolicySourceArn=prefix + role, ActionNames=actions, ResourceArns=arns)
        rows = result["EvaluationResults"]
        decisions = {(row["EvalActionName"], entry["EvalResourceName"]): entry["EvalResourceDecision"]
                     for row in rows for entry in row["ResourceSpecificResults"]}
        if result.get("IsTruncated") or decisions != {(a, resource): expected for a in actions for resource in arns}:
            raise RuntimeError(f"Unexpected {kind} {role} role decisions for {actions}.")
    if kind == "ai":
        result = iam.simulate_principal_policy(
            PolicySourceArn=prefix + "task", ActionNames=["bedrock:InvokeModel"], ResourceArns=FOUNDATION_ARNS,
            ContextEntries=[{"ContextKeyName": "bedrock:InferenceProfileArn", "ContextKeyValues": [PROFILE_ARN],
                             "ContextKeyType": "string"}],
        )
        decisions = result["EvaluationResults"][0]["ResourceSpecificResults"]
        if {r["EvalResourceName"]: r["EvalResourceDecision"] for r in decisions} != {r: "allowed" for r in FOUNDATION_ARNS}:
            raise RuntimeError("Worker inference profile conditions failed their IAM simulation.")
    if kind in ENTRY:
        logs = aws.client("logs")
        metric_filter = logs.describe_metric_filters(logGroupName=f"{LOG}/{kind}")["metricFilters"]
        metric = kind + "JobFailures"
        matching = [f for f in metric_filter if any(t["metricName"] == metric for t in f["metricTransformations"])]
        if len(matching) != 1:
            raise RuntimeError("Expected exactly one dedicated job failure metric.")
        test = logs.test_metric_filter(filterPattern=matching[0]["filterPattern"], logEventMessages=[
            "SQS_JOB_FAILED | job_id=qa-1", "SQS_JOB_COMPLETED | job_id=qa-2", "SQS_JOB_FAILED | job_id=qa-3",
        ])
        alarm = aws.client("cloudwatch").describe_alarms(AlarmNames=[f"{CLUSTER}-{kind}-job-failures"])["MetricAlarms"]
        if ([item["eventNumber"] for item in test["matches"]] != [1, 3] or len(alarm) != 1
                or (alarm[0]["MetricName"], alarm[0]["Period"], alarm[0]["Threshold"]) != (metric, 900, 2)):
            raise RuntimeError("Dedicated job failures did not match their operator alarm.")


def main(args):
    aws = session()
    family = f"{CLUSTER}-{args.kind}"
    if args.action == "roles":
        resources = worker_roles(args.kind)
        if args.kind == "ai":
            profile = aws.client("bedrock").get_inference_profile(inferenceProfileIdentifier=PROFILE)
            if (profile["status"] != "ACTIVE" or profile["inferenceProfileArn"] != PROFILE_ARN
                    or {m["modelArn"] for m in profile["models"]} != set(FOUNDATION_ARNS)):
                raise ValueError("Unexpected regional inference profile contract.")
        with locked("roles-" + args.kind) as guard:
            guard()
            stack(aws, family, resources)
            verify_permissions(aws, args.kind)
        print("Verified dedicated role stack:", family)
        return
    artifact, pr = receipt(args.run)
    if pr["headRefOid"] != artifact["sourceSha"]:
        raise RuntimeError("Use the current successful review PR candidate.")
    config = worker_definition(aws, artifact, args.kind)
    stamp = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    ecs = aws.client("ecs")
    with locked("worker-" + args.kind) as guard:
        if args.action == "rehearse":
            guard()
            td = ecs.register_task_definition(**config)["taskDefinition"]["taskDefinitionArn"]
            guard()
            record = ecs.run_task(
                cluster=CLUSTER, taskDefinition=td, launchType="FARGATE", platformVersion="1.4.0",
                count=1, networkConfiguration=network(aws), startedBy=family,
                tags=[*TAG, {"key": "DefinitionHash", "value": stamp}],
            )
            if record["failures"] or len(record["tasks"]) != 1:
                raise RuntimeError("Dedicated worker rehearsal placement failed.")
            print("TASK", record["tasks"][0]["taskArn"], "DEFINITION", td, "SHA", artifact["sourceSha"])
            return
        rehearsal = ecs.describe_tasks(cluster=CLUSTER, tasks=[args.rehearsal], include=["TAGS"])["tasks"][0]
        tags = {t["key"]: t["value"] for t in rehearsal["tags"]}
        if (rehearsal["startedBy"] != family or rehearsal["lastStatus"] != "RUNNING"
                or rehearsal["healthStatus"] != "HEALTHY" or tags.get("DefinitionHash") != stamp
                or not all(tags.get(k) == v for k, v in TAGS.items())):
            raise RuntimeError("Worker promotion requires the matching healthy rehearsal.")
        td = rehearsal["taskDefinitionArn"]
        records = ecs.describe_services(cluster=CLUSTER, services=[family], include=["TAGS"])["services"]
        guard()
        if not records or records[0]["status"] == "INACTIVE":
            ecs.create_service(cluster=CLUSTER, serviceName=family, taskDefinition=td, desiredCount=1,
                               launchType="FARGATE", platformVersion="1.4.0", networkConfiguration=network(aws),
                               tags=TAG, propagateTags="SERVICE", enableExecuteCommand=False,
                               deploymentConfiguration={"deploymentCircuitBreaker": {"enable": True, "rollback": True},
                                                        "maximumPercent": 200, "minimumHealthyPercent": 100})
        else:
            actual = {t["key"]: t["value"] for t in records[0]["tags"]}
            if not all(actual.get(k) == v for k, v in TAGS.items()):
                raise RuntimeError("Worker service ownership mismatch.")
            ecs.update_service(cluster=CLUSTER, service=family, taskDefinition=td, desiredCount=1)
        print("SERVICE", family, "DEFINITION", td, "SHA", artifact["sourceSha"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["roles", "rehearse", "promote"])
    parser.add_argument("--kind", choices=REPOSITORIES, required=True)
    parser.add_argument("--run", type=int)
    parser.add_argument("--rehearsal")
    args = parser.parse_args()
    if (args.action != "roles" and not args.run) or (args.action == "promote" and not args.rehearsal):
        parser.error("Worker rehearsal and promotion require a candidate run; promotion also requires its rehearsal ARN.")
    main(args)
