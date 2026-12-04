"""Create only the review database/role on the existing encrypted Academy RDS instance."""

import argparse
from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import boto3
import psycopg2
from psycopg2 import extensions, sql

REGION = "ap-northeast-2"
ACCOUNT = "809466760795"
DATABASE = "academy_api_development_jsw_review"
ROLE = DATABASE + "_app"
PARAMETER = "/academy/jsw-review/db"
SEAL = "academy/jsw-review/database/v1"
LOCK = Path(__file__).resolve().parents[1] / "deployment_lock.py"
CA_URL = "https://truststore.pki.rds.amazonaws.com/ap-northeast-2/ap-northeast-2-bundle.pem"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


@contextmanager
def forwarding(session, instance, endpoint):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    params = dict(host=[endpoint], portNumber=["5432"], localPortNumber=[str(port)])
    proc = subprocess.Popen(
        [
            "aws",
            "ssm",
            "start-session",
            "--target",
            instance,
            "--document-name",
            "AWS-StartPortForwardingSessionToRemoteHost",
            "--region",
            REGION,
            "--parameters",
            json.dumps(params),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    session_ids = []

    def capture():
        for line in proc.stdout:
            found = re.search(r"Starting session with SessionId:\s*([\w+=,.@-]+)", line)
            if found:
                session_ids.append(found.group(1))

    reader = threading.Thread(target=capture, daemon=True)
    reader.start()
    try:
        for _ in range(80):
            if proc.poll() is not None:
                raise RuntimeError("Private SSM port forwarding ended before readiness.")
            with socket.socket() as probe:
                if session_ids and probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.25)
        else:
            raise RuntimeError("Private SSM port forwarding did not become ready.")
        yield port
    finally:
        try:
            if session_ids:
                session.client("ssm").terminate_session(SessionId=session_ids[0])
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=15)
            reader.join(timeout=3)


def parameter(ssm, exists):
    if exists:
        item = ssm.get_parameter(Name=PARAMETER, WithDecryption=True)["Parameter"]
        value = json.loads(item["Value"])
        require(
            item["Type"] == "SecureString"
            and value.get("owner") == SEAL
            and value.get("db") == DATABASE
            and value.get("role") == ROLE,
            "Parameter ownership mismatch.",
        )
        passwords = [value.get(key) for key in ("upstream_password", "client_password")]
        require(
            all(isinstance(password, str) and re.fullmatch(r"[A-Za-z0-9_-]{48,}", password) for password in passwords)
            and passwords[0] != passwords[1],
            "Review upstream and client credentials must be distinct and strong.",
        )
        return value
    value = dict(
        owner=SEAL,
        db=DATABASE,
        role=ROLE,
        upstream_password=secrets.token_urlsafe(48),
        client_password=secrets.token_urlsafe(48),
    )
    ssm.put_parameter(
        Name=PARAMETER,
        Value=json.dumps(value),
        Type="SecureString",
        Overwrite=False,
        Tags=[{"Key": "Application", "Value": "jsw-review"}],
    )
    return value


def run(apply, assert_lock):
    session = boto3.Session(region_name=REGION)
    require(session.client("sts").get_caller_identity()["Account"] == ACCOUNT, "AWS account mismatch.")
    ssm = session.client("ssm")
    rows = session.client("ec2").describe_instances(
        Filters=[
            {"Name": "tag:Name", "Values": ["academy-v1-api-development"]},
            {"Name": "tag:Lifecycle", "Values": ["active"]},
            {"Name": "instance-state-name", "Values": ["running"]},
        ]
    )["Reservations"]
    instances = [i["InstanceId"] for r in rows for i in r["Instances"]]
    require(len(instances) == 1, "Expected one active shared QA instance.")
    rds = session.client("rds").describe_db_instances(DBInstanceIdentifier="academy-db")["DBInstances"][0]
    require(
        rds["StorageEncrypted"]
        and not rds["PubliclyAccessible"]
        and rds["Engine"] == "postgres"
        and rds["DBInstanceStatus"] == "available",
        "Unexpected RDS boundary.",
    )
    host = rds["Endpoint"]["Address"]
    require(host.endswith(".ap-northeast-2.rds.amazonaws.com"), "Unexpected RDS endpoint.")
    exists = any(
        i["Name"] == PARAMETER
        for i in ssm.describe_parameters(ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [PARAMETER]}])[
            "Parameters"
        ]
    )
    master = ssm.get_parameter(Name="/academy/rds/master_password", WithDecryption=True)["Parameter"]
    require(master["Type"] == "SecureString", "Master password store mismatch.")
    with tempfile.TemporaryDirectory() as temp, forwarding(session, instances[0], host) as port:
        ca = Path(temp) / "rds-bundle.pem"
        with urllib.request.urlopen(CA_URL, timeout=15) as response:
            ca.write_bytes(response.read())
        require("BEGIN CERTIFICATE" in ca.read_text(encoding="ascii"), "RDS CA bundle unavailable.")
        base = dict(
            host=host,
            hostaddr="127.0.0.1",
            port=port,
            sslmode="verify-full",
            sslrootcert=str(ca),
            user=rds["MasterUsername"],
            password=master["Value"],
            connect_timeout=8,
            application_name="jsw-review-isolated-provision",
        )
        with closing(psycopg2.connect(dbname="template1", **base)) as admin, admin.cursor() as cur:
            admin.autocommit = True
            cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (SEAL,))
            require(cur.fetchone()[0], "Review provisioning already active.")
            cur.execute("SELECT shobj_description(oid,'pg_authid') FROM pg_roles WHERE rolname=%s", (ROLE,))
            role = cur.fetchone()
            cur.execute(
                "SELECT pg_get_userbyid(datdba), shobj_description(oid,'pg_database'), datallowconn FROM pg_database WHERE datname=%s",
                (DATABASE,),
            )
            db = cur.fetchone()
            require(role is None or role == (SEAL,), "Existing role has no matching ownership seal.")
            unfinished = db == (ROLE, None, False) and role == (SEAL,) and exists
            require(db is None or db[:2] == (ROLE, SEAL) or unfinished, "Existing DB has no matching ownership seal.")
            require(exists or (db is None and role is None), "Pre-existing resources lack their credential record.")
            print(
                f"plan active={instances[0]} target={DATABASE} create_role={not role} create_db={not db} create_parameter={not exists}",
                flush=True,
            )
            if not apply:
                return
            assert_lock()
            creds = parameter(ssm, exists)
            if not role:
                verifier = extensions.encrypt_password(creds["upstream_password"], ROLE, admin, "scram-sha-256")
                with admin:
                    cur.execute(
                        sql.SQL(
                            "CREATE ROLE {} LOGIN NOINHERIT NOCREATEDB NOCREATEROLE CONNECTION LIMIT 14 PASSWORD %s"
                        ).format(sql.Identifier(ROLE)),
                        (verifier,),
                    )
                    cur.execute(sql.SQL("COMMENT ON ROLE {} IS %s").format(sql.Identifier(ROLE)), (SEAL,))
            cur.execute(
                "SELECT has_database_privilege(%s, 'academy_api_development', 'CONNECT'), "
                "rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls OR rolinherit, "
                "EXISTS(SELECT 1 FROM pg_auth_members WHERE member=r.oid) FROM pg_roles r WHERE rolname=%s",
                (ROLE, ROLE),
            )
            require(cur.fetchone() == (False, False, False), "Review database role has unintended privileges.")
            if not db:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0 ALLOW_CONNECTIONS false").format(
                        sql.Identifier(DATABASE), sql.Identifier(ROLE)
                    )
                )
            master_role = sql.Identifier(rds["MasterUsername"])
            cur.execute("SELECT pg_has_role(current_user,%s,'MEMBER')", (ROLE,))
            require(not cur.fetchone()[0], "Existing bootstrap membership requires review.")
            # RDS administrators can provision roles but are not PostgreSQL superusers.
            # Borrow ownership only inside one transaction, then revoke before commit.
            with admin:
                cur.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(ROLE), master_role))
                cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(ROLE)))
                cur.execute(sql.SQL("COMMENT ON DATABASE {} IS %s").format(sql.Identifier(DATABASE)), (SEAL,))
                cur.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(DATABASE)))
                cur.execute(
                    sql.SQL("GRANT CONNECT, CREATE ON DATABASE {} TO {}").format(sql.Identifier(DATABASE), master_role)
                )
                cur.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(sql.Identifier(DATABASE)))
                cur.execute("RESET ROLE")
                cur.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(ROLE), master_role))
            own = {**base, "user": ROLE, "password": creds["upstream_password"], "dbname": DATABASE}
            with closing(psycopg2.connect(**own)) as verified, verified.cursor() as check:
                try:
                    with verified:
                        check.execute("SET LOCAL ROLE pg_database_owner")
                        check.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
                        check.execute(
                            sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(ROLE))
                        )
                        check.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(master_role))
                    with closing(psycopg2.connect(dbname=DATABASE, **base)) as newdb, newdb, newdb.cursor() as target:
                        target.execute("CREATE EXTENSION IF NOT EXISTS vector")
                finally:
                    with verified:
                        check.execute("SET LOCAL ROLE pg_database_owner")
                        check.execute(sql.SQL("REVOKE USAGE, CREATE ON SCHEMA public FROM {}").format(master_role))
                        check.execute("RESET ROLE")
                        check.execute(
                            sql.SQL("REVOKE CONNECT, CREATE ON DATABASE {} FROM {}").format(
                                sql.Identifier(DATABASE), master_role
                            )
                        )
                check.execute(
                    "SELECT has_schema_privilege(current_user,'public','CREATE'), has_schema_privilege(current_user,'public','USAGE')"
                )
                require(check.fetchone() == (True, True), "Review schema is unavailable to the application role.")
                check.execute("SELECT current_database(),current_user,ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
                require(check.fetchone() == (DATABASE, ROLE, True), "Review role TLS login failed.")
            print("dedicated_db_verified=true pgvector=true prior_database_acls_edited=0")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    apply = parser.parse_args().apply
    owner = "jsw-review-database-" + secrets.token_hex(6)

    def lock(action):
        subprocess.run([sys.executable, str(LOCK), action, "--owner", owner, "--ttl-seconds", "600"], check=True)

    if apply:
        lock("acquire")
    try:
        try:
            run(apply, lambda: lock("assert-owned"))
        except psycopg2.Error as err:
            primary = err.diag.message_primary if err.pgcode == "42501" else ""
            raise SystemExit(f"Database operation failed (SQLSTATE {err.pgcode or 'connection'}). {primary or ''}")
    finally:
        if apply:
            lock("release")
