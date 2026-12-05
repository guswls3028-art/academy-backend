"""Register, privately rehearse and promote one immutable review task. No production targets."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from build_sidecars import image_tag
from database import CA_URL
from foundation import CLUSTER, LOG, SUBNETS, VPC
from identity import ACCOUNT, REGION, ROLES, TAGS
from stacks import REGISTRY, locked, session

ROOT = Path(__file__).parent
REPO = "guswls3028-art/academy-backend"
TAG = [{"key": k, "value": v} for k, v in TAGS.items()]


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True, encoding="utf8")


def receipt(run):
    record = json.loads(gh("run", "view", str(run), "-R", REPO, "--json", "conclusion,workflowName,attempt,headSha"))
    if record["workflowName"] != "Candidate PR build only" or record["conclusion"] != "success":
        raise ValueError("Expected successful candidate-only workflow.")
    with tempfile.TemporaryDirectory() as temp:
        gh("run", "download", str(run), "-R", REPO, "-n", f"candidate-complete-{run}-{record['attempt']}", "-D", temp)
        artifact = json.loads((Path(temp) / "candidate-build-only.json").read_text(encoding="utf-8-sig"))
    quality = json.loads(
        gh("run", "view", str(artifact["qualityRunId"]), "-R", REPO, "--json", "conclusion,headSha,workflowName")
    )
    sha = artifact["sourceSha"]
    if not (
        artifact["complete"]
        and artifact["kind"] == "candidate-build-only-qa-images"
        and artifact["runId"] == run
        and record["headSha"] == artifact["controllerMainSha"]
        and quality == dict(conclusion="success", headSha=sha, workflowName="Backend Quality Gate")
        and re.fullmatch("[a-f0-9]{40}", sha)
    ):
        raise ValueError("Invalid release evidence.")
    pr = json.loads(
        gh("pr", "view", str(artifact["prNumber"]), "-R", REPO, "--json", "headRefName,baseRefName,headRefOid,state")
    )
    if not (pr["baseRefName"] == "main" and pr["state"] == "OPEN" and pr["headRefName"].startswith("codex/jsw-")):
        raise ValueError("Unexpected release PR.")
    return artifact, pr


def scan(ecr, repo, identity):
    record = ecr.describe_image_scan_findings(repositoryName=repo, imageId=identity)
    counts = record["imageScanFindings"].get("findingSeverityCounts", {})
    if record["imageScanStatus"]["status"] != "COMPLETE" or counts.get("HIGH", 0) or counts.get("CRITICAL", 0):
        raise ValueError("Image scan did not pass for " + repo)
    return REGISTRY + "/" + repo + "@" + record["imageId"]["imageDigest"]


def secret(env, suffix):
    return dict(name=env, valueFrom=f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/academy/jsw-review/{suffix}")


def container(name, image, memory):
    return dict(
        name=name,
        image=image,
        essential=True,
        memory=memory,
        readonlyRootFilesystem=True,
        linuxParameters=dict(capabilities=dict(drop=["ALL"])),
        logConfiguration=dict(
            logDriver="awslogs",
            options={"awslogs-group": LOG, "awslogs-region": REGION, "awslogs-stream-prefix": "review"},
        ),
    )


def mount(name, path, ro=True):
    return dict(sourceVolume=name, containerPath=path, readOnly=ro)


def task_definition(aws, artifact):
    ecr = aws.client("ecr")
    img = artifact["images"]["api"]
    if img["repository"] != "academy-api" or img["sourceSha"] != artifact["sourceSha"]:
        raise ValueError("Unexpected API source.")
    api_image = scan(ecr, "academy-api", {"imageDigest": img["digest"]})
    images = {
        name: scan(ecr, "academy-jsw-review-" + name, {"imageTag": image_tag()})
        for name in ("pgbouncer", "cloudflared")
    }
    db = aws.client("rds").describe_db_instances(DBInstanceIdentifier="academy-db")["DBInstances"][0]
    assert db["StorageEncrypted"] and not db["PubliclyAccessible"] and db["DBSubnetGroup"]["VpcId"] == VPC
    parameter = aws.client("ssm").get_parameter(Name="/academy/api/env", WithDecryption=True)["Parameter"]
    assert parameter["Type"] == "SecureString"
    production = json.loads(parameter["Value"])["DB_NAME"]
    del parameter
    assert re.fullmatch("[a-z][a-z0-9_]+", production) and "development" not in production
    with urllib.request.urlopen(CA_URL, timeout=20) as resp:
        bundle = resp.read().decode("ascii")
    assert bundle.count("-----BEGIN CERTIFICATE-----") >= 1
    init = container("configure-pool", api_image, 180)
    init.update(
        essential=False,
        user="0:0",
        entryPoint=["python", "-B", "-c"],
        command=[(ROOT / "pool_config.py").read_text()],
        linuxParameters=dict(capabilities=dict()),
        environment=[
            dict(name="PYTHONPATH", value="/home/appuser/.local/lib/python3.11/site-packages"),
            dict(name="RDS_ENDPOINT", value=db["Endpoint"]["Address"]),
            dict(name="RDS_TRUST_BUNDLE", value=bundle),
        ],
        secrets=[secret("JSW_PROXY_DATABASE", "db")],
        mountPoints=[
            mount("proxy", "/review-proxy", False),
            mount("client", "/review-client-tls", False),
            mount("tmp", "/runtime-tmp", False),
        ],
    )
    pool = container("db-proxy", images["pgbouncer"], 72)
    pool.update(
        user="10077:10077",
        command=["/review-proxy/pgbouncer.ini"],
        mountPoints=[mount("proxy", "/review-proxy")],
        dependsOn=[dict(containerName="configure-pool", condition="SUCCESS")],
    )
    api = container("api", api_image, 512)
    health = (
        "import os,urllib.request; req=urllib.request.Request('http://127.0.0.1:8080/healthz',headers="
        "{'Host':'origin-jsw-review.xn--oj4bo6fugp3an0c.com','X-Jsw-Review-Origin-Token':os.environ['JSW_ORIGIN_TOKEN']}); "
        "assert urllib.request.urlopen(req,timeout=4).status==200"
    )
    api.update(
        entryPoint=["python", "-B", "-c"],
        command=[(ROOT / "api_runtime.py").read_text()],
        secrets=[
            secret("JSW_ORIGIN_TOKEN", "origin"),
            secret("JSW_APP_KEYS", "app"),
            secret("JSW_R2_KEYS", "r2"),
            secret("DB_PASSWORD", "db-client"),
        ],
        environment=[dict(name="PYTHONUNBUFFERED", value="1"), dict(name="PRODUCTION_DB_NAME", value=production)],
        mountPoints=[mount("client", "/review-client-tls"), mount("tmp", "/tmp", False)],
        dependsOn=[dict(containerName="db-proxy", condition="START")],
        healthCheck=dict(command=["CMD", "python", "-c", health], interval=20, timeout=6, retries=3, startPeriod=90),
    )
    tunnel = container("connector", images["cloudflared"], 192)
    tunnel.update(
        command=["tunnel", "--no-autoupdate", "--protocol", "http2", "--metrics", "127.0.0.1:20241", "run"],
        environment=[dict(name="TUNNEL_LOGLEVEL", value="warn")],
        secrets=[secret("TUNNEL_TOKEN", "tunnel")],
        dependsOn=[dict(containerName="api", condition="HEALTHY")],
    )
    return dict(
        family=CLUSTER,
        networkMode="awsvpc",
        requiresCompatibilities=["FARGATE"],
        cpu="256",
        memory="1024",
        runtimePlatform=dict(cpuArchitecture="ARM64", operatingSystemFamily="LINUX"),
        executionRoleArn=f"arn:aws:iam::{ACCOUNT}:role/{ROLES['execution']}",
        taskRoleArn=f"arn:aws:iam::{ACCOUNT}:role/{ROLES['task']}",
        volumes=[{"name": n} for n in ("proxy", "client", "tmp")],
        containerDefinitions=[init, pool, api, tunnel],
        tags=[*TAG, dict(key="ApiSource", value=artifact["sourceSha"])],
    )


def network(aws):
    ec = aws.client("ec2")
    groups = ec.describe_security_groups(
        Filters=[{"Name": "group-name", "Values": [CLUSTER]}, {"Name": "vpc-id", "Values": [VPC]}]
    )["SecurityGroups"]
    assert len(groups) == 1 and not groups[0]["IpPermissions"]
    return {
        "awsvpcConfiguration": dict(subnets=SUBNETS, securityGroups=[groups[0]["GroupId"]], assignPublicIp="ENABLED")
    }


def main(args):
    aws = session()
    ecs = aws.client("ecs")
    art, pr = receipt(args.run)
    with locked("fargate-" + args.action) as guard:
        config = task_definition(aws, art)
        if args.video_definition:
            from video_jobs import QUEUE, QUEUE_ARN, matched
            from video_foundation import private_cache

            matched(aws, args.video_definition, art, args.video_product)
            job = aws.client("batch").describe_jobs(jobs=[args.video_canary])["jobs"][0]
            assert (
                job["status"] == "SUCCEEDED"
                and job["jobQueue"] == QUEUE_ARN
                and job["jobDefinition"] == args.video_definition
            )
            assert job["jobName"].startswith("qa-jsw-video-") and any(
                c["name"] == "encoder" and c["command"] == ["check"]
                for c in job["ecsProperties"]["taskProperties"][0]["containers"]
            )
            env, parameter = private_cache(aws)
            assert parameter == "/academy/jsw-review/redis-password"
            api = next(c for c in config["containerDefinitions"] if c["name"] == "api")
            api["secrets"].append(secret("REDIS_PASSWORD", "redis-password"))
            env.update(VIDEO_BATCH_JOB_QUEUE=QUEUE, VIDEO_BATCH_JOB_DEFINITION=args.video_definition)
            api["environment"].extend({"name": k, "value": v} for k, v in env.items())
        if args.mock_delivery:
            name = CLUSTER + "-messaging"
            service = ecs.describe_services(cluster=CLUSTER, services=[name], include=["TAGS"])["services"][0]
            assert all(dict((x["key"], x["value"]) for x in service["tags"]).get(k) == v for k, v in TAGS.items())
            assert service["status"] == "ACTIVE" and service["runningCount"] >= 1
            worker = ecs.describe_task_definition(taskDefinition=service["taskDefinition"], include=["TAGS"])
            assert dict((x["key"], x["value"]) for x in worker["tags"])["ApiSource"] == art["sourceSha"]
            api = next(c for c in config["containerDefinitions"] if c["name"] == "api")
            api["environment"].append({"name": "JSW_REVIEW_MOCK_DELIVERY", "value": "1"})
        stamp = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
        if args.action in ("rehearse", "migrate", "video-flow"):
            purpose = "jsw-review-rehearsal"
            if args.action == "video-flow":
                import base64
                from uuid import uuid4

                if not args.video_definition or pr["headRefOid"] != art["sourceSha"]:
                    raise ValueError("The private encode requires the current, rehearsed candidate.")
                config["family"] = CLUSTER + "-video-flow"
                config["containerDefinitions"] = [c for c in config["containerDefinitions"] if c["name"] != "connector"]
                api = next(c for c in config["containerDefinitions"] if c["name"] == "api")
                api.pop("healthCheck")
                api["secrets"] = [s for s in api["secrets"] if s["name"] != "JSW_ORIGIN_TOKEN"]
                api["environment"].append({"name": "JSW_VIDEO_CASE", "value": str(uuid4())})
                api["environment"].append({
                    "name": "JSW_VIDEO_SAMPLE",
                    "value": base64.b64encode((ROOT / "encoder-smoke.mp4").read_bytes()).decode("ascii"),
                })
                setup_source = (ROOT / "api_runtime.py").read_text(encoding="utf8")
                flow_source = (ROOT / "video_flow.py").read_text(encoding="utf8")
                api["command"] = [
                    f"m={{'__name__':'review_setup'}};exec(compile({setup_source!r},'api_runtime.py','exec'),m);m['configure']()\n"
                    + flow_source
                ]
                purpose = "jsw-review-video-flow"
            if args.action == "migrate":
                if pr["headRefOid"] != art["sourceSha"]:
                    raise RuntimeError("Only the current review PR candidate may migrate.")
                config["family"] = CLUSTER + "-migrate"
                config["containerDefinitions"] = [c for c in config["containerDefinitions"] if c["name"] != "connector"]
                migrator = next(c for c in config["containerDefinitions"] if c["name"] == "api")
                migrator.pop("healthCheck")
                migrator["environment"].append({"name": "JSW_REVIEW_ACTION", "value": "migrate"})
                if args.seed_exam:
                    migrator["command"][0] += "\n\n" + (ROOT / "seed_exam.py").read_text(encoding="utf-8")
                purpose = "jsw-review-migration"
            guard()
            response = ecs.register_task_definition(**config)
            td = response["taskDefinition"]["taskDefinitionArn"]
            result = ecs.run_task(
                cluster=CLUSTER,
                taskDefinition=td,
                launchType="FARGATE",
                platformVersion="1.4.0",
                count=1,
                networkConfiguration=network(aws),
                startedBy=purpose,
                tags=[*TAG, dict(key="DefinitionHash", value=stamp)],
            )
            if result["failures"] or len(result["tasks"]) != 1:
                raise RuntimeError("Could not place review rehearsal.")
            print("TASK", result["tasks"][0]["taskArn"], "DEFINITION", td, "SHA", art["sourceSha"], flush=True)
            return
        # Promote precisely the running, healthy, previously rehearsed task, including its images and role.
        if pr["headRefOid"] != art["sourceSha"]:
            raise RuntimeError("Review PR changed after this candidate build.")
        task = ecs.describe_tasks(cluster=CLUSTER, tasks=[args.rehearsal], include=["TAGS"])["tasks"][0]
        assert (
            task["startedBy"] == "jsw-review-rehearsal"
            and task["lastStatus"] == "RUNNING"
            and task["healthStatus"] == "HEALTHY"
        )
        assert dict((x["key"], x["value"]) for x in task["tags"])["DefinitionHash"] == stamp
        td = task["taskDefinitionArn"]
        records = ecs.describe_services(cluster=CLUSTER, services=[CLUSTER], include=["TAGS"])["services"]
        guard()
        if not records or records[0]["status"] == "INACTIVE":
            svc = ecs.create_service(
                cluster=CLUSTER,
                serviceName=CLUSTER,
                taskDefinition=td,
                desiredCount=1,
                launchType="FARGATE",
                platformVersion="1.4.0",
                networkConfiguration=network(aws),
                tags=TAG,
                enableExecuteCommand=False,
                deploymentConfiguration={
                    "deploymentCircuitBreaker": {"enable": True, "rollback": True},
                    "maximumPercent": 200,
                    "minimumHealthyPercent": 100,
                },
                propagateTags="SERVICE",
            )["service"]
        else:
            assert all(dict((x["key"], x["value"]) for x in records[0]["tags"]).get(k) == v for k, v in TAGS.items())
            svc = ecs.update_service(cluster=CLUSTER, service=CLUSTER, taskDefinition=td, desiredCount=1)["service"]
        print("SERVICE", svc["serviceArn"], "DEFINITION", td, "SHA", art["sourceSha"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["rehearse", "migrate", "promote", "video-flow"])
    parser.add_argument("--run", type=int, required=True)
    parser.add_argument("--rehearsal")
    parser.add_argument("--video-definition")
    parser.add_argument("--video-canary")
    parser.add_argument("--video-product")
    parser.add_argument("--mock-delivery", action="store_true")
    parser.add_argument(
        "--seed-exam", action="store_true", help="Provision the requested synthetic exam examples after migration."
    )
    args = parser.parse_args()
    if any([args.video_definition, args.video_canary, args.video_product]) and not all(
        [args.video_definition, args.video_canary, args.video_product]
    ):
        parser.error("Provide the matching definition, successful canary job ID and product checkout.")
    if args.action == "promote" and not args.rehearsal:
        parser.error("Provide the verified rehearsal task ARN.")
    if args.seed_exam and args.action != "migrate":
        parser.error("The example seed belongs to the dedicated migration task.")
    main(args)
