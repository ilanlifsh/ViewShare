"""
Create a local ViewShare Certificate Authority (CA) and a TLS server certificate.

Purpose:
    This script is used for private/local ViewShare deployments where the
    signaling server should run securely over wss:// instead of plain ws://.

What it creates:
    1. A local CA private key.
    2. A local CA certificate.
    3. A server private key.
    4. A server TLS certificate signed by the local CA.

Why a local CA is needed:
    Browsers/clients normally trust public certificate authorities. For a local
    development server, there is usually no public certificate, so ViewShare
    creates its own CA. Clients can then trust that CA certificate and verify
    that they are connecting to the real ViewShare signaling server.

Examples:
    python create_viewshare_ca.py
    python create_viewshare_ca.py --hostnames localhost 127.0.0.1 192.168.1.25 my-server.local
    python create_viewshare_ca.py --overwrite

Generated files:
    certs/viewshare_ca.key.pem   - CA private key. Keep private.
    certs/viewshare_ca.crt.pem   - CA certificate. Copy/trust this on clients.
    certs/server.key.pem         - Server private key. Keep on server only.
    certs/server.crt.pem         - Server TLS certificate.

Important:
    If clients connect using a LAN IP or domain, that IP/domain must appear in
    --hostnames so it is included in the certificate Subject Alternative Name.
"""


from __future__ import annotations

# Standard-library imports for CLI parsing, paths, IP validation, and certificate dates.
import argparse
import ipaddress
import pathlib
from datetime import datetime, timedelta, timezone

# cryptography is required for creating RSA keys and X.509 certificates.
try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: cryptography\n"
        "Install it with: pip install cryptography"
    ) from exc


def _write_private_key(path: pathlib.Path, key) -> None:
    """
    Write a private key to disk in PEM format.

    The key is written without a password because the server must be able to
    load it automatically at startup. The file should still be kept private and
    protected by normal OS file permissions.
    """
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )


def _write_cert(path: pathlib.Path, cert: x509.Certificate) -> None:
    """Write an X.509 certificate to disk in PEM format."""
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _san_entry(value: str):
    """
    Convert a hostname/IP string into a Subject Alternative Name entry.

    IP addresses must be encoded as x509.IPAddress, while DNS names such as
    localhost or my-server.local must be encoded as x509.DNSName.
    """
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        return x509.DNSName(value)


def generate(out_dir: pathlib.Path, hostnames: list[str], days: int, overwrite: bool) -> None:
    """
    Generate the local CA and server certificate files.

    Args:
        out_dir: Directory where cert/key files are written.
        hostnames: DNS names/IPs that clients may use to connect to the server.
        days: Validity duration for the server certificate.
        overwrite: Whether existing cert/key files may be replaced.
    """
    # Make sure the output directory exists before writing certificates.
    out_dir.mkdir(parents=True, exist_ok=True)

    # File paths for the generated CA and server materials.
    ca_key_path = out_dir / "viewshare_ca.key.pem"
    ca_cert_path = out_dir / "viewshare_ca.crt.pem"
    server_key_path = out_dir / "server.key.pem"
    server_cert_path = out_dir / "server.crt.pem"

    # Protect existing certificate files unless the user explicitly passes --overwrite.
    targets = [ca_key_path, ca_cert_path, server_key_path, server_cert_path]
    existing = [p for p in targets if p.exists()]
    if existing and not overwrite:
        names = "\n  ".join(str(p) for p in existing)
        raise SystemExit(
            "Certificate files already exist. Use --overwrite to replace them:\n  " + names
        )

    # Use timezone-aware UTC timestamps for certificate validity windows.
    now = datetime.now(timezone.utc)

    # Generate the CA private key. This key signs the ViewShare server certificate.
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    # CA identity shown inside the generated CA certificate.
    ca_subject = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "IL"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ViewShare Local CA"),
        x509.NameAttribute(NameOID.COMMON_NAME, "ViewShare Development CA"),
    ])
    # Build a self-signed CA certificate. BasicConstraints(ca=True) marks it as a CA.
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                content_commitment=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(private_key=ca_key, algorithm=hashes.SHA256())
    )

    # Generate the server private key used by the aiohttp TLS server.
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    # Server certificate identity. The CN uses the first hostname for readability.
    server_subject = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "IL"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ViewShare"),
        x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0]),
    ])
    # Subject Alternative Name is what modern TLS clients actually verify.
    # Every IP/domain clients use must be included here.
    san = x509.SubjectAlternativeName([_san_entry(h) for h in hostnames])
    # Build the server certificate and sign it with the local CA key.
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(server_subject)
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(san, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=True,
                key_cert_sign=False,
                crl_sign=False,
                data_encipherment=False,
                key_agreement=False,
                content_commitment=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(private_key=ca_key, algorithm=hashes.SHA256())
    )

    # Persist all generated files to disk.
    _write_private_key(ca_key_path, ca_key)
    _write_cert(ca_cert_path, ca_cert)
    _write_private_key(server_key_path, server_key)
    _write_cert(server_cert_path, server_cert)

    # Print the important file paths and example commands for the user.
    print("Created ViewShare CA and server certificate:")
    print(f"  CA certificate:     {ca_cert_path}")
    print(f"  Server certificate: {server_cert_path}")
    print(f"  Server private key: {server_key_path}")
    print()
    print("Run server with:")
    print(f"  python run_server.py --ssl --port 8443 --certfile {server_cert_path} --keyfile {server_key_path}")
    print()
    print("Run client and use signaling URL:")
    print("  wss://127.0.0.1:8443/ws")
    print()
    print("For another PC, copy certs/viewshare_ca.crt.pem to the client or set:")
    print("  VIEWSHARE_CA_CERT=/path/to/viewshare_ca.crt.pem")


def main() -> None:
    """Parse CLI arguments, normalize hostnames, and generate certificates."""
    # CLI wrapper around generate().
    parser = argparse.ArgumentParser(description="Create ViewShare local CA and server TLS certificate")
    parser.add_argument("--out", default="certs", help="Output directory")
    parser.add_argument(
        "--hostnames",
        nargs="+",
        default=["localhost", "127.0.0.1"],
        help="DNS names/IPs the server certificate should be valid for",
    )
    parser.add_argument("--days", type=int, default=825, help="Server certificate validity in days")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing cert/key files")
    args = parser.parse_args()

    # Normalize and de-duplicate hostname/IP entries while preserving order.
    hostnames = []
    for h in args.hostnames:
        h = h.strip()
        if h and h not in hostnames:
            hostnames.append(h)
    # At least one SAN value is required, otherwise clients cannot verify the server name.
    if not hostnames:
        raise SystemExit("At least one hostname/IP is required")

    generate(pathlib.Path(args.out), hostnames, args.days, args.overwrite)


# Allow direct execution: python create_viewshare_ca.py
if __name__ == "__main__":
    main()
