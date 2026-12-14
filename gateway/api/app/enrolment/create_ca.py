"""``python -m app.enrolment.create_ca``: make the client CA's certificate, once.

    python -m app.enrolment.create_ca > gateway-ca.crt.pem

For ``GATEWAY_KEY_STORE=transit``. The CA's private key already exists in the key service
(``GATEWAY_TRANSIT_CA_KEY``); this has it sign its own certificate and prints that. The
certificate is public. Give the same file to the gateway
(``GATEWAY_TRANSIT_CA_CERTIFICATE_FILE``) and to the proxy that checks client certificates.

It runs before the gateway moves to the key service, so it does not write to the audit log:
an entry signed with a key the running gateway does not know yet would read as tampering.
``python -m app.keys complete-move`` records the certificate after the move.
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta

from app.core.certs import certificate_thumbprint
from app.core.clock import SystemClock
from app.core.settings import get_settings
from app.enrolment.ca import CA_NAME, TransitCertificateAuthority, pem, self_signed_ca
from app.keys.custody import build_custody
from app.keys.provider import KeyConfigurationError


def main(argv: list[str]) -> int:
    argparse.ArgumentParser(
        prog="python -m app.enrolment.create_ca", description=__doc__
    ).parse_args(argv)
    settings = get_settings()
    if settings.key_store != "transit":
        print(
            "refusing: with key files the gateway makes its own CA on first use",
            file=sys.stderr,
        )
        return 2
    if settings.transit_ca_certificate_file and settings.transit_ca_certificate_file.exists():
        print(
            f"refusing: {settings.transit_ca_certificate_file} already holds the CA certificate",
            file=sys.stderr,
        )
        return 2
    try:
        clock = SystemClock()
        ca = build_custody(settings, clock).ca
        assert isinstance(ca, TransitCertificateAuthority)
        certificate = self_signed_ca(
            ca.private_key(), name=CA_NAME, not_before=clock.now() - timedelta(minutes=5)
        )
    except KeyConfigurationError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(pem(certificate))
    print(f"certificate {certificate_thumbprint(certificate)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
