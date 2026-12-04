"""One-shot Fargate init. Write credentials solely into the proxy's task volume."""

import datetime
import ipaddress
import json
import os
import re
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

DATABASE = "academy_api_development_jsw_review"
ROLE = DATABASE + "_app"
PG = Path("/review-proxy")
CLIENT = Path("/review-client-tls")


def main():
    creds = json.loads(os.environ.pop("JSW_PROXY_DATABASE"))
    if (creds["db"], creds["role"], creds["owner"]) != (DATABASE, ROLE, "academy/jsw-review/database/v1"):
        raise ValueError("Unexpected dedicated database identity.")
    upstream = creds["upstream_password"]
    client = creds["client_password"]
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{48,}", p) for p in (upstream, client)) or upstream == client:
        raise ValueError("Invalid dedicated database credentials.")
    endpoint = os.environ["RDS_ENDPOINT"]
    if not re.fullmatch(r"academy-db\.[a-z0-9]+\.ap-northeast-2\.rds\.amazonaws\.com", endpoint):
        raise ValueError("Unexpected RDS endpoint.")
    os.umask(0o077)
    Path("/runtime-tmp").chmod(0o1777)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Review task loopback")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )
    (PG / "loopback.key").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    (PG / "loopback.crt").write_bytes(cert)
    (CLIENT / "root.crt").write_bytes(cert)
    (CLIENT / "root.crt").chmod(0o444)
    CLIENT.chmod(0o755)
    (PG / "rds.pem").write_text(os.environ["RDS_TRUST_BUNDLE"])
    (PG / "users.txt").write_text(f'"{ROLE}" "{client}"\n')
    (PG / "pgbouncer.ini").write_text(f"""[databases]
{DATABASE} = host={endpoint} port=5432 dbname={DATABASE} user={ROLE} password={upstream}
[pgbouncer]
listen_addr = 127.0.0.1
listen_port = 6432
unix_socket_dir =
auth_type = scram-sha-256
auth_file = /review-proxy/users.txt
pool_mode = session
max_client_conn = 24
default_pool_size = 5
reserve_pool_size = 1
server_tls_sslmode = verify-full
server_tls_ca_file = /review-proxy/rds.pem
client_tls_sslmode = require
client_tls_key_file = /review-proxy/loopback.key
client_tls_cert_file = /review-proxy/loopback.crt
log_connections = 0
log_disconnections = 0
""")
    for path in [*PG.iterdir(), PG]:
        os.chown(path, 10077, 10077)
    PG.chmod(0o700)


if __name__ == "__main__":
    main()
