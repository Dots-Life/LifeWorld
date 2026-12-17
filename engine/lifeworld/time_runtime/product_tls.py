"""Run-scoped product certificates; private keys never enter the guest.

Both the actual host date and the World epoch are covered. Trust is installed
only in this run's guest, and leaf identities are limited to declared products.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import ssl
import subprocess


DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\Z")


def validate_domains(domains):
    if (
        type(domains) is not list
        or not domains
        or len(domains) > 256
        or any(
            type(name) is not str
            or len(name) > 253
            or not DOMAIN.fullmatch(name)
            or "." not in name
            or ".." in name
            for name in domains
        )
        or len(set(domains)) != len(domains)
    ):
        raise ValueError("TLS requires unique declared product domains")
    return tuple(domains)


def prepare(directory, domains, epoch_ns):
    domains = validate_domains(list(domains))
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    now = datetime.now(timezone.utc)
    epoch = datetime.fromtimestamp(epoch_ns / 1_000_000_000, timezone.utc)
    start = (min(now, epoch) - timedelta(days=1)).strftime("%Y%m%d%H%M%SZ")
    end = (max(now, epoch) + timedelta(days=366)).strftime("%Y%m%d%H%M%SZ")

    def run(*args):
        subprocess.run(
            ["openssl", *args], cwd=directory, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )

    (directory / "index").touch()
    (directory / "serial").write_text("01\n")
    configuration = (
        "[ca]\ndefault_ca=local\n[local]\n"
        "database=index\nserial=serial\nnew_certs_dir=.\n"
        "certificate=root.pem\nprivate_key=root.key\ndefault_md=sha256\n"
        "policy=names\nunique_subject=no\n[names]\ncommonName=supplied\n"
        "[root]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n"
        "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"
    )
    names = {domain: "site-" + str(index) for index, domain in enumerate(domains)}
    for domain, name in names.items():
        configuration += (
            "[" + name + "]\nbasicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
            "subjectAltName=DNS:" + domain + "\n"
        )
    (directory / "ca.cnf").write_text(configuration)
    for name, subject in [("root", "Workstation Network Trust"), *[(name, domain) for domain, name in names.items()]]:
        run("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-subj", "/CN=" + subject, "-keyout", name + ".key",
            "-out", name + ".csr")
        (directory / (name + ".key")).chmod(0o600)
    # Issue all certificates at the explicit desktop date, under the locally
    # installed trust root. Each product receives only its own DNS identity.
    run("x509", "-req", "-in", "root.csr", "-signkey", "root.key",
        "-days", "366", "-out", "root.pem")
    for name in ["root", *names.values()]:
        run("ca", "-batch", "-notext", "-config", "ca.cnf",
            *(["-selfsign"] if name == "root" else []), "-in", name + ".csr",
            "-out", name + ".pem", "-extensions", name,
            "-startdate", start, "-enddate", end)
    contexts = {}
    for domain, name in names.items():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(directory / (name + ".pem"), directory / (name + ".key"))
        contexts[domain] = context
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2

    def server_name(socket, name, _context):
        if name not in contexts:
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        socket.context = contexts[name]

    context.set_servername_callback(server_name)
    (directory / "root.key").unlink()
    return context, (directory / "root.pem").read_text()
