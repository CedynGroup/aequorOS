"""Choose where the gateway's keys live and build everything that uses them.

``GATEWAY_KEY_STORE=file`` serves ``local``, ``test`` and ``sandbox``. Production accepts
only ``transit``. A wrong or incomplete configuration stops the service at start; a key
service that is down leaves it running, not ready, and unable to sign.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.core.clock import Clock
from app.core.settings import Settings
from app.enrolment.ca import (
    CA_NAME,
    DEVELOPMENT_CA_NAME,
    CertificateAuthority,
    LocalCertificateAuthority,
    TransitCertificateAuthority,
)
from app.keys.cipher import LocalFileCipher, SecretCipher
from app.keys.provider import (
    KeyConfigurationError,
    KeyProvider,
    KeyPurpose,
    load_retired_keys,
    local_key_provider,
)
from app.keys.transit import (
    KeyReference,
    TransitCipher,
    TransitKeyProvider,
    TransitKeyRing,
    parse_reference,
    transit_client,
)


@dataclass(frozen=True)
class KeyCustody:
    keys: KeyProvider
    cipher: SecretCipher
    ca: CertificateAuthority


def build_custody(
    settings: Settings, clock: Clock, *, transport: httpx.BaseTransport | None = None
) -> KeyCustody:
    if settings.key_store == "transit":
        return _transit(settings, transport)
    if not settings.uses_local_keys:
        raise KeyConfigurationError(
            "production keeps its keys in a key service: set GATEWAY_KEY_STORE=transit and the "
            "GATEWAY_TRANSIT_* settings (key files are refused in production)"
        )
    return KeyCustody(
        keys=local_key_provider(settings),
        cipher=LocalFileCipher(settings.keys_dir, settings.secrets_key_id),
        ca=LocalCertificateAuthority(
            settings.keys_dir / "ca",
            clock,
            name=DEVELOPMENT_CA_NAME if settings.is_dev else CA_NAME,
        ),
    )


def _transit(settings: Settings, transport: httpx.BaseTransport | None) -> KeyCustody:
    client = transit_client(settings, transport=transport)
    ring = TransitKeyRing(client)
    references: dict[KeyPurpose, KeyReference] = {
        "receipt": parse_reference(settings.transit_receipt_key, "GATEWAY_TRANSIT_RECEIPT_KEY"),
        "audit": parse_reference(settings.transit_audit_key, "GATEWAY_TRANSIT_AUDIT_KEY"),
    }
    if settings.uses_builtin_idp:
        references["devidp"] = parse_reference(settings.transit_idp_key, "GATEWAY_TRANSIT_IDP_KEY")
    ca_key = parse_reference(settings.transit_ca_key, "GATEWAY_TRANSIT_CA_KEY")
    names = [reference.name for reference in (*references.values(), ca_key)]
    if len(set(names)) != len(names):
        raise KeyConfigurationError("each purpose needs its own key in the key service")
    return KeyCustody(
        keys=TransitKeyProvider(
            ring, references, retired=load_retired_keys(settings.retired_keys_file)
        ),
        cipher=TransitCipher(client, settings.transit_secrets_key),
        ca=TransitCertificateAuthority(ring, ca_key, settings.transit_ca_certificate_file),
    )
