"""Run the Phase 4 validation with cached images on the disposable private network."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[3]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "tests/history/schema"))
from verify import accepted, inside, request, token  # noqa: E402

NET = "tg-phase2b-routed"
PROXY = "tg-phase4-history-tls"
AUTHORITY = "tg-phase4-knowledge-tls"
LOCK_VOLUME = "tg-phase4-history-fence"
BASE = "tgdev-graphrag"


def docker(*args, capture=False):
    try:
        return subprocess.run(["docker", *args], check=True, text=True,
                              stdout=subprocess.PIPE if capture else None).stdout
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Docker {args[0]} failed with exit code {exc.returncode}") from None


def mount(src, target):
    return ["--mount", f"type=bind,source={src},target={target},readonly"]


def certs(proxy, private):
    now = dt.datetime.now(dt.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Phase 4 synthetic CA")])
    leaf = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, PROXY)])

    def issued(subject, issuer, key, ca):
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - dt.timedelta(hours=1)).not_valid_after(now + dt.timedelta(days=2))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
        if not ca:
            builder = builder.add_extension(x509.SubjectAlternativeName([
                x509.DNSName(PROXY), x509.DNSName(AUTHORITY),
            ]), critical=False).add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        return builder.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    (private / "ca.pem").write_bytes(issued(ca_name, ca_name, ca_key, True))
    (proxy / "server.pem").write_bytes(issued(leaf, ca_name, leaf_key, False))
    (proxy / "server.key").write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def nginx_config(path):
    forwarding = """proxy_pass http://phase4_graph;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_read_timeout 16s;"""
    tls = """listen 8443 ssl;
    ssl_certificate /run/probe-tls/server.pem;
    ssl_certificate_key /run/probe-tls/server.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log off;"""
    path.write_text(f"""
upstream phase4_graph {{ server tg-phase2b-history:14240; keepalive 8; }}
server {{
    {tls}
    server_name {PROXY};
    location ~ ^/restpp/(graph/ChatHistory|query/ChatHistory/ch_[a-z_]+)$ {{
      limit_except POST {{ deny all; }}
      {forwarding}
    }}
    location / {{ return 404; }}
}}
server {{
    {tls}
    server_name {AUTHORITY};
    location ~ ^/gsql/v1/(statements|tokens|schema/graphs/[A-Za-z_][A-Za-z0-9_]*)$ {{
      {forwarding}
    }}
    location / {{ return 404; }}
}}
""", encoding="utf-8", newline="\n")


def provision_files(proxy, private):
    certs(proxy, private)
    nginx_config(proxy / "default.conf")
    logins = {
        name: inside(["cat", path]).strip() for name, path in (
            ("phase4_reader_a", "/tmp/phase4_reader_a-password"),
            ("phase4_reader_b", "/tmp/phase4_reader_b-password"),
            ("tigergraph", "/tmp/phase2b-test-admin"),
        )
    }
    password = inside(["cat", "/tmp/phase4_writer-password"]).strip()
    (private / "bearer").write_text(token("phase4_writer:" + password), encoding="ascii")
    (private / "digest").write_text(os.urandom(32).hex(), encoding="ascii")
    reader = "phase4_reader_a:" + logins["phase4_reader_a"]
    secret_path = "/gsql/v1/secrets"
    status, existing = request(secret_path + "/phase4_probe_identity", basic=reader)
    if status != 200 or existing.get("error") is not False:
        existing = accepted("Prepare synthetic identity secret", *request(
            secret_path + "?alias=phase4_probe_identity", basic=reader, payload={},
        ))
    (private / "test-users.json").write_text(
        json.dumps({**logins, "fixture_secret": existing["results"]["value"]}), encoding="utf-8",
    )
    registry = {
        "authority_origin": f"https://{AUTHORITY}:8443", "realm_id": str(uuid4()),
        "accounts": [{"username": name, "principal_key": str(uuid4()), "generation_id": str(uuid4()),
                      "active": True} for name in logins],
        "graphs": [{"name": name, "incarnation_id": str(uuid4()), "active": True}
                   for name in ("ChStageProbe", "ChWriteProbe")],
    }
    (private / "identity.json").write_text(json.dumps(registry), encoding="utf-8")


def main():
    instance = json.loads(docker("inspect", "tg-phase2b-history", capture=True))[0]
    assert instance["State"]["Running"] and not instance["HostConfig"]["PortBindings"]
    assert set(instance["NetworkSettings"]["Networks"]) == {NET}
    network = json.loads(docker("network", "inspect", NET, capture=True))[0]
    assert {record["Name"] for record in network["Containers"].values()} == {"tg-phase2b-history"}
    assert PROXY not in docker("ps", "-a", "--format", "{{.Names}}", capture=True).splitlines()
    image = docker("inspect", "-f", "{{.Config.Image}}", BASE, capture=True).strip()
    assert image.startswith("graphrag-fork/graphrag:dev-")
    docker("volume", "create", "--label", "graphrag.phase4=probe", LOCK_VOLUME, capture=True)
    labels = json.loads(docker("volume", "inspect", "-f", "{{json .Labels}}", LOCK_VOLUME, capture=True))
    assert labels.get("graphrag.phase4") == "probe"
    with tempfile.TemporaryDirectory(prefix="graphrag-phase4-") as folder:
        proxy, private = Path(folder) / "proxy", Path(folder) / "private"
        proxy.mkdir()
        private.mkdir()
        provision_files(proxy, private)
        docker("run", "--detach", "--rm", "--pull", "never", "--name", PROXY, "--network", NET,
               "--network-alias", AUTHORITY, *mount(proxy, "/run/probe-tls"),
               *mount(proxy / "default.conf", "/etc/nginx/conf.d/default.conf"), "nginx", capture=True)
        try:
            env = {
                "PYTHONPATH": "/phase4-app:/code", "PYTHONDONTWRITEBYTECODE": "1",
                "SERVER_CONFIG": "/run/phase4-config/server_config.json", "HISTORY_BACKEND": "tigergraph",
                "INIT_EMBED_STORE": "false",
                "HISTORY_TIGERGRAPH_URL": f"https://{PROXY}:8443",
                "HISTORY_KNOWLEDGE_URL": f"https://{AUTHORITY}:8443",
                "HISTORY_BEARER_FILE": "/run/phase4-private/bearer",
                "HISTORY_DIGEST_KEY_FILE": "/run/phase4-private/digest",
                "HISTORY_IDENTITY_FILE": "/run/phase4-private/identity.json",
                "HISTORY_STORAGE_CA_FILE": "/run/phase4-private/ca.pem",
                "HISTORY_KNOWLEDGE_CA_FILE": "/run/phase4-private/ca.pem",
                "HISTORY_WRITER_FENCE_FILE": "/run/history-fence/coordinator.lock",
            }
            flags = [part for key, value in env.items() for part in ("--env", f"{key}={value}")]
            out = docker("run", "--rm", "--pull", "never", "--name", "tg-phase4-backend-test",
                         "--network", NET, "--entrypoint", "python", *flags,
                         *mount(private, "/run/phase4-private"),
                         *mount(ROOT / "docs" / "tutorials" / "configs", "/run/phase4-config"),
                         *mount(ROOT / "graphrag" / "app", "/phase4-app"),
                         *mount(ROOT / "common", "/code/common"),
                         *mount(ROOT / "tests/history/service", "/phase4-probe"),
                         "--mount", f"type=volume,source={LOCK_VOLUME},target=/run/history-fence",
                         image, "-u", "/phase4-probe/validate_backend.py", capture=True)
            results = [line.removeprefix("PHASE4_RESULT ") for line in out.splitlines()
                       if line.startswith("PHASE4_RESULT ")]
            assert len(results) == 1
            evidence = json.loads(results[0])
            (ROOT / "tests/history/service" / "results.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(evidence, indent=2))
        finally:
            docker("stop", PROXY, capture=True)


if __name__ == "__main__":
    main()
