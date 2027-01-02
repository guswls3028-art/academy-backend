"""CloudFormation for the Seoul dev alert clock. No API-host publish permission."""
from pathlib import Path

NAME = "academy-v1-dev-alerts"
REGION = "ap-northeast-2"
TABLE = "academy-v1-video-job-lock"
ROOT = Path(__file__).resolve().parents[3]
CRON = ROOT / "scripts/v1/inline/run-dev-alerts-cron.sh"
SCHEDULES = {"fast": "cron(0/5 * * * ? *)", "full": "cron(2 * * * ? *)"}


def command_document(account):
    # No free-form shell, route, ARN, recipient, or environment from the caller.
    script = """set -eu
op='{{ Operation }}'
key='{{ PublicKey }}'
image='ACCOUNT.dkr.ecr.ap-northeast-2.amazonaws.com/academy-api@{{ ImageDigest }}'
case "$op" in
    fast) set -- ap-northeast-2 "$image" false false ;;
    full) set -- ap-northeast-2 "$image" false true ;;
    dry) set -- ap-northeast-2 "$image" true true ;;
    --claim|--probe|--ack\\ *)
        case "$op" in
            --ack\\ *) set -- --ack "${op#--ack }" ;;
            *) test "$key" != none; set -- "$op" ;;
        esac
        exec docker run --rm --env-file /opt/api.env --network container:academy-api \\
            -e "ACADEMY_MAIL_PUBLIC_KEY=$key" "$image" python manage.py developer_mail "$@"
        ;;
    *) exit 2 ;;
esac
""".replace("ACCOUNT", account)
    return {
        "schemaVersion": "2.2",
        "description": "Run checks or sealed operator mail on one verified API image",
        "parameters": {
            "ImageDigest": {"type": "String", "allowedPattern": "^sha256:[a-f0-9]{64}$"},
            "Operation": {"type": "String", "allowedPattern": "^(fast|full|dry|--claim|--probe|--ack [a-f0-9]{32})$"},
            "PublicKey": {"type": "String", "allowedPattern": "^(none|[A-Za-z0-9+/]{380,420}={0,2})$"},
        },
        "mainSteps": [{"action": "aws:runShellScript", "name": "CheckOrMail",
                       "inputs": {"timeoutSeconds": "120", "runCommand": [script + CRON.read_text(encoding="utf-8")]}}],
    }


def resource(kind, **props):
    return {"Type": "AWS::" + kind, "Properties": props}


def allow(action, arn, **conditions):
    return {"Effect": "Allow", "Action": action, "Resource": arn, **conditions}


def template(account, bucket, key, pin, mail, mode):
    enabled = mode != "paused"
    active = mode == "monitored"
    topic = f"arn:aws:sns:{REGION}:{account}:academy-ops-alerts"
    table = f"arn:aws:dynamodb:{REGION}:{account}:table/{TABLE}"
    log = "/aws/lambda/" + NAME
    policy = [
        allow(["logs:CreateLogStream", "logs:PutLogEvents"],
              f"arn:aws:logs:{REGION}:{account}:log-group:{log}:*"),
        allow("autoscaling:DescribeAutoScalingGroups", "*"),
        allow("ecr:DescribeImages", f"arn:aws:ecr:{REGION}:{account}:repository/academy-api"),
        allow("ssm:SendCommand", f"arn:aws:ssm:{REGION}:{account}:document/{NAME}"),
        allow("ssm:SendCommand", f"arn:aws:ec2:{REGION}:{account}:instance/*",
              Condition={"StringEquals": {"ssm:resourceTag/Name": "academy-v1-api"}}),
        allow("ssm:GetCommandInvocation", "*"),
        allow("dynamodb:GetItem", table, Condition={"ForAllValues:StringEquals": {
            "dynamodb:LeadingKeys": ["__dev_alerts_release_v1__", "__dev_alerts_lease_v1__"]}}),
        allow("dynamodb:UpdateItem", table, Condition={"ForAllValues:StringEquals": {
            "dynamodb:LeadingKeys": ["__dev_alerts_lease_v1__"]}}),
        allow(["sns:ListSubscriptionsByTopic", "sns:Publish"], topic),
    ]
    resources = {
        "Logs": resource("Logs::LogGroup", LogGroupName=log, RetentionInDays=30),
        "ClockRole": resource("IAM::Role", AssumeRolePolicyDocument={
            "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                  "Principal": {"Service": "lambda.amazonaws.com"}}]},
            Policies=[{"PolicyName": "RunChecks", "PolicyDocument": {"Version": "2012-10-17", "Statement": policy}}]),
        "Document": resource("SSM::Document", Name=NAME, DocumentType="Command", UpdateMethod="NewVersion",
                             Content=command_document(account)),
        "Runner": resource("Lambda::Function", FunctionName=NAME, Handler="runner.handler",
                           Runtime="python3.12", Timeout=420, MemorySize=256,
                           Code={"S3Bucket": bucket, "S3Key": key},
                           Role={"Fn::GetAtt": ["ClockRole", "Arn"]},
                           Environment={"Variables": {
                               "CLOCK_DOCUMENT": {"Ref": "Document"},
                               "ACADEMY_DEVELOPER_MAIL": mail, "ACADEMY_MAIL_SUBSCRIPTION_SHA256": pin,
                           }}),
        "Expiry": resource("Lambda::EventInvokeConfig", FunctionName={"Ref": "Runner"},
                           Qualifier="$LATEST", MaximumEventAgeInSeconds=90, MaximumRetryAttempts=0),
    }
    resources["Runner"]["DependsOn"] = "Logs"
    for kind, expression in SCHEDULES.items():
        label = kind.capitalize()
        rule = NAME + "-" + kind
        # EventBridge rule invocations do not supply SourceAccount. The exact
        # SourceArn already scopes account, region and rule, including on updates.
        resources[label + "Permission"] = resource(
            "Lambda::Permission", Action="lambda:InvokeFunction", Principal="events.amazonaws.com",
            FunctionName={"Ref": "Runner"},
            SourceArn=f"arn:aws:events:{REGION}:{account}:rule/{rule}")
        resources[label + "Rule"] = resource(
            "Events::Rule", Name=rule, ScheduleExpression=expression,
            State="ENABLED" if enabled else "DISABLED",
            Targets=[{"Arn": {"Fn::GetAtt": ["Runner", "Arn"]}, "Id": "Checks",
                      "RetryPolicy": {"MaximumEventAgeInSeconds": 90, "MaximumRetryAttempts": 1}}])
        resources[label + "Rule"]["DependsOn"] = ["Expiry", label + "Permission"]
        # Missing data must alarm even if no Lambda invocation was recorded.
        resources[label + "Silence"] = resource(
            "CloudWatch::Alarm", AlarmName=rule+"-missing", ActionsEnabled=active,
            AlarmDescription="No successful Academy scheduled checks. Review clock and production audit.",
            AlarmActions=[topic], Namespace="Academy/DevAlerts", MetricName=label+"Success",
            Statistic="Sum", Period=300 if kind == "fast" else 3600, EvaluationPeriods=2,
            ComparisonOperator="LessThanThreshold", Threshold=1, TreatMissingData="breaching")
    return {"AWSTemplateFormatVersion": "2010-09-09", "Resources": resources}
