"""Only the JSW development queue, scale-to-zero Batch compute and dedicated state."""

import secrets

from foundation import CLUSTER, SUBNETS, VPC, dedicated_value
from identity import PREFIX, TAGS
from stacks import TAGS_LIST, locked, session, stack

STACK = CLUSTER + "-video"
QUEUE = PREFIX + "video"
CACHE = "academy-jsw-review"
REDIS_PARAMETER = "/academy/jsw-review/redis-password"
LOCK_TABLE = PREFIX + "video-job-lock"
UPLOAD_TABLE = PREFIX + "video-upload-checkpoints"


def table(name, keys, attrs, ttl=None):
    properties = dict(
        TableName=name,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=keys,
        AttributeDefinitions=attrs,
        SSESpecification={"SSEEnabled": True},
        Tags=TAGS_LIST,
    )
    if ttl:
        properties["TimeToLiveSpecification"] = {"AttributeName": ttl, "Enabled": True}
    return {"Type": "AWS::DynamoDB::Table", "Properties": properties}


def resources(group):
    return {
        "Compute": {
            "Type": "AWS::Batch::ComputeEnvironment",
            "Properties": {
                "ComputeEnvironmentName": QUEUE + "-ce",
                "Type": "MANAGED",
                "State": "ENABLED",
                "ComputeResources": {"Type": "FARGATE", "MaxvCpus": 4, "Subnets": SUBNETS, "SecurityGroupIds": [group]},
                "Tags": TAGS,
            },
        },
        "Queue": {
            "Type": "AWS::Batch::JobQueue",
            "Properties": {
                "JobQueueName": QUEUE,
                "Priority": 1,
                "State": "ENABLED",
                "ComputeEnvironmentOrder": [{"Order": 1, "ComputeEnvironment": {"Ref": "Compute"}}],
                "Tags": TAGS,
            },
        },
        "CacheGroup": {
            "Type": "AWS::EC2::SecurityGroup",
            "Properties": {
                "GroupDescription": "TLS Valkey for dedicated JSW development workers",
                "VpcId": VPC,
                "SecurityGroupIngress": [
                    {"IpProtocol": "tcp", "FromPort": 6379, "ToPort": 6379, "SourceSecurityGroupId": group}
                ],
                "Tags": TAGS_LIST,
            },
        },
        "CacheClientEgress": {
            "Type": "AWS::EC2::SecurityGroupEgress",
            "Properties": {
                "GroupId": group,
                "IpProtocol": "tcp",
                "FromPort": 6379,
                "ToPort": 6379,
                "DestinationSecurityGroupId": {"Ref": "CacheGroup"},
            },
        },
        "CacheSubnets": {
            "Type": "AWS::ElastiCache::SubnetGroup",
            "Properties": {"Description": "Private JSW cache placement", "SubnetIds": SUBNETS, "Tags": TAGS_LIST},
        },
        "Cache": {
            "Type": "AWS::ElastiCache::ReplicationGroup",
            "Properties": {
                "ReplicationGroupId": CACHE,
                "ReplicationGroupDescription": "Dedicated JSW development cache",
                "CacheNodeType": "cache.t4g.micro",
                "NumCacheClusters": 1,
                "AutomaticFailoverEnabled": False,
                "MultiAZEnabled": False,
                "Engine": "valkey",
                "EngineVersion": "8.2",
                "TransitEncryptionEnabled": True,
                "TransitEncryptionMode": "required",
                "AtRestEncryptionEnabled": True,
                "AuthToken": "{{resolve:ssm-secure:" + REDIS_PARAMETER + ":1}}",
                "CacheSubnetGroupName": {"Ref": "CacheSubnets"},
                "SecurityGroupIds": [{"Ref": "CacheGroup"}],
                "Tags": TAGS_LIST,
            },
        },
        "Locks": table(
            LOCK_TABLE,
            [{"AttributeName": "videoId", "KeyType": "HASH"}],
            [{"AttributeName": "videoId", "AttributeType": "S"}],
            "ttl",
        ),
        "Uploads": table(
            UPLOAD_TABLE,
            [{"AttributeName": "uploadId", "KeyType": "HASH"}, {"AttributeName": "partNumber", "KeyType": "RANGE"}],
            [
                {"AttributeName": "uploadId", "AttributeType": "S"},
                {"AttributeName": "partNumber", "AttributeType": "N"},
            ],
        ),
    }


def private_cache(aws):
    ec = aws.client("elasticache")
    cache = ec.describe_replication_groups(ReplicationGroupId=CACHE)["ReplicationGroups"][0]
    assert cache["Status"] == "available" and cache["TransitEncryptionMode"] == "required" and cache["AuthTokenEnabled"]
    tags = {t["Key"]: t["Value"] for t in ec.list_tags_for_resource(ResourceName=cache["ARN"])["TagList"]}
    assert all(tags.get(key) == value for key, value in TAGS.items())
    node = cache["NodeGroups"][0]["PrimaryEndpoint"]
    assert node["Port"] == 6379
    return {"REDIS_HOST": node["Address"], "REDIS_TLS": "true", "REDIS_PORT": "6379", "REDIS_DB": "0"}, REDIS_PARAMETER


if __name__ == "__main__":
    aws = session()
    groups = aws.client("ec2").describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [VPC]}, {"Name": "group-name", "Values": [CLUSTER]}]
    )["SecurityGroups"]
    assert len(groups) == 1 and not groups[0]["IpPermissions"]
    tags = {v["Key"]: v["Value"] for v in groups[0]["Tags"]}
    assert all(tags.get(k) == v for k, v in TAGS.items())
    with locked("video-foundation") as guard:
        ssm = aws.client("ssm")
        dedicated_value(ssm, "redis-password", lambda: secrets.token_hex(32))
        assert ssm.get_parameter(Name=REDIS_PARAMETER)["Parameter"]["Version"] == 1
        guard()
        stack(aws, STACK, resources(groups[0]["GroupId"]), wait_checks=400)
    cache = aws.client("elasticache").describe_replication_groups(ReplicationGroupId=CACHE)["ReplicationGroups"][0]
    queue = aws.client("batch").describe_job_queues(jobQueues=[QUEUE])["jobQueues"][0]
    assert (
        cache["Status"] == "available"
        and cache["TransitEncryptionEnabled"]
        and cache["AtRestEncryptionEnabled"]
        and cache["AuthTokenEnabled"]
    )
    assert queue["status"] == "VALID" and len(queue["computeEnvironmentOrder"]) == 1
    print("Dedicated Batch queue, Valkey TLS and two tables ready.")
