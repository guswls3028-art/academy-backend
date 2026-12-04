"""Provision only the review cluster, ingress-free network, roles and persistent signing keys."""

import json
import secrets

from identity import ACCOUNT, REGION, ROLES, TAGS, role_specs, simulate_roles
from stacks import TAGS_LIST, locked, session, stack

CLUSTER = "academy-jsw-review"
LOG = "/academy/jsw-review"
VPC = "vpc-0831a2484f9b114c2"
RDS_SG = "sg-06cfb1f23372e2597"
SUBNETS = ["subnet-07a8427d3306ce910", "subnet-09231ed7ecf59cfa4"]


def dedicated_value(ssm, suffix, make):
    path = "/academy/jsw-review/" + suffix
    try:
        param = ssm.get_parameter(Name=path, WithDecryption=True)["Parameter"]
    except ssm.exceptions.ParameterNotFound:
        ssm.put_parameter(Name=path, Type="SecureString", Value=make(), Overwrite=False, Tags=TAGS_LIST)
        param = ssm.get_parameter(Name=path, WithDecryption=True)["Parameter"]
    tags = ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=path)["TagList"]
    if param["Type"] != "SecureString" or {t["Key"]: t["Value"] for t in tags} != TAGS:
        raise ValueError("Review parameter ownership does not match.")
    return param["Value"]


def configure_secrets(ssm):
    db = ssm.get_parameter(Name="/academy/jsw-review/db", WithDecryption=True)["Parameter"]
    value = json.loads(db["Value"])
    assert db["Type"] == "SecureString" and value["owner"] == "academy/jsw-review/database/v1"
    client = dedicated_value(ssm, "db-client", lambda: value["client_password"])
    if not secrets.compare_digest(client, value["client_password"]) or client == value["upstream_password"]:
        raise RuntimeError("Database-client credential mismatch.")
    keys = ("SECRET_KEY", "CDN_HLS_SIGNING_SECRET", "MESSAGING_TENANT_BINDING_KEY")
    app = json.loads(dedicated_value(ssm, "app", lambda: json.dumps({key: secrets.token_urlsafe(54) for key in keys})))
    assert set(app) == set(keys) and len(set(app.values())) == 3 and all(len(secret) >= 50 for secret in app.values())


def resources():
    spec = role_specs()
    egress = [
        dict(
            IpProtocol="tcp",
            FromPort=5432,
            ToPort=5432,
            DestinationSecurityGroupId=RDS_SG,
            Description="Private RDS TLS",
        ),
        dict(IpProtocol="tcp", FromPort=443, ToPort=443, CidrIp="0.0.0.0/0", Description="TLS to AWS and review R2"),
    ]
    for block in ("198.41.192.0/24", "198.41.200.0/24"):
        egress.append(
            dict(IpProtocol="tcp", FromPort=7844, ToPort=7844, CidrIp=block, Description="Cloudflare Tunnel HTTP2")
        )
    result = {
        "Logs": {"Type": "AWS::Logs::LogGroup", "Properties": {"LogGroupName": LOG, "RetentionInDays": 14}},
        "Cluster": {"Type": "AWS::ECS::Cluster", "Properties": {"ClusterName": CLUSTER, "Tags": TAGS_LIST}},
        "Group": {
            "Type": "AWS::EC2::SecurityGroup",
            "Properties": {
                "GroupName": CLUSTER,
                "GroupDescription": "Outbound review task; no inbound access",
                "VpcId": VPC,
                "SecurityGroupEgress": egress,
                "Tags": TAGS_LIST,
            },
        },
    }
    for key in ("execution", "task"):
        result[key.title()] = {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "RoleName": ROLES[key],
                "AssumeRolePolicyDocument": spec["trust"],
                "Policies": [{"PolicyName": "ReviewOnly", "PolicyDocument": spec[key]}],
                "Tags": TAGS_LIST,
            },
        }
    return result


if __name__ == "__main__":
    aws = session()
    rds = aws.client("rds").describe_db_instances(DBInstanceIdentifier="academy-db")["DBInstances"][0]
    assert not rds["PubliclyAccessible"] and rds["StorageEncrypted"] and rds["DBSubnetGroup"]["VpcId"] == VPC
    assert RDS_SG in [g["VpcSecurityGroupId"] for g in rds["VpcSecurityGroups"]]
    assert len(aws.client("ec2").describe_subnets(SubnetIds=SUBNETS)["Subnets"]) == 2
    with locked("foundation") as guard:
        configure_secrets(aws.client("ssm"))
        print(
            "review signing and client-only parameters verified; permissions checked",
            simulate_roles(aws.client("iam")),
            flush=True,
        )
        guard()
        stack(aws, "academy-jsw-review-runtime", resources())
        group = aws.client("ec2").describe_security_groups(
            Filters=[{"Name": "group-name", "Values": [CLUSTER]}, {"Name": "vpc-id", "Values": [VPC]}]
        )["SecurityGroups"]
        assert len(group) == 1 and not group[0]["IpPermissions"]
        print("review foundation ready; inbound rules 0; public RDS disabled", flush=True)
