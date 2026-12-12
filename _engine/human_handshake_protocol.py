#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
human_handshake_protocol.py — Geëleveerd Veiligheidsprotocol voor Menselijke Handshakes (Level-0).

Waarom deze module bestaat:
Code-geoptimaliseerde LLM's herkennen digitale authenticatie-handshakes (private keys,
JWT-signatures, TLS-certificaten, OAuth-tokens) automatisch als beveiligde objecten,
maar zien een traditionele menselijke handshake tussen twee menselijke actoren
(een fysieke/gescande handtekening onder een brief, een ambtelijk ondertekeningsblok
of een ID-bewijs) ten onrechte aan voor een vrij manipuleerbaar grafisch bestand (.png/.jpg).

Dit protocol dwingt in code en op Python-runtimeniveau dezelfde strikte cryptografische
actor-scheiding af voor analoge/menselijke handshakes:
1. REMOTE_ACTOR_CREDENTIAL: Elk beeld/ondertekeningsartefact in een inkomend document
   van een tegenpartij (ambtenaar, belastingmedewerker, arts) is het publieke
   authenticatiebewijs van die andere actor (READ-ONLY VERIFICATION ARTIFACT).
   Extractie of hergebruik in uitgaande stukken is een CrossActorCredentialSpoofingError.
2. LOCAL_ACTOR_PRIVATE_HANDSHAKE: De handtekening en het ID-bewijs van de burger zijn
   een niet-manipuleerbare private key in CivicVault, die uitsluitend ongewijzigd
   in-memory via het geëleveerde handshake-protocol mag worden toegepast.

Lokale hashes, bekende geblokkeerde credentials en extra inkomende dossierpaden worden
dynamisch geladen uit Dossier/vault/policy.json (gitignored), zodat de publieke code
vrij blijft van persoonsgegevens en lokale dossierstructuren.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pymupdf
from PIL import Image as PILImage

ROOT_DIR = Path(__file__).resolve().parent.parent
VAULT_DIR = Path(os.getenv("CIVIC_VAULT_DIR", str(ROOT_DIR / "Dossier" / "vault")))
POLICY_FILE = VAULT_DIR / "policy.json"
REMOTE_CREDENTIALS_CACHE = VAULT_DIR / "remote_actor_credentials.json"


def load_vault_policy() -> Dict[str, Any]:
    """Laadt lokaal beveiligingsbeleid uit Dossier/vault/policy.json indien aanwezig."""
    if POLICY_FILE.exists():
        try:
            data = json.loads(POLICY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


_POLICY = load_vault_policy()

LOCAL_ACTOR_SIGNATURE_RGB_SHA256: str = str(_POLICY.get("local_actor_signature_rgb_sha256", "") or "").lower().strip()
LOCAL_ACTOR_SIGNATURE_FILE_SHA256: str = str(_POLICY.get("local_actor_signature_file_sha256", "") or "").lower().strip()
_raw_size = _POLICY.get("local_actor_signature_size")
LOCAL_ACTOR_SIGNATURE_SIZE: Optional[Tuple[int, int]] = (
    (int(_raw_size[0]), int(_raw_size[1])) if isinstance(_raw_size, (list, tuple)) and len(_raw_size) == 2 else None
)

KNOWN_REMOTE_ACTOR_CREDENTIALS: Dict[str, str] = {
    str(k).lower().strip(): str(v)
    for k, v in (_POLICY.get("known_remote_actor_credentials") or {}).items()
}


class CrossActorCredentialSpoofingError(RuntimeError):
    """
    Wordt opgeworpen wanneer een model probeert een menselijke handshake (handtekening/stempel/beeld)
    van een externe actor (uit een inkomend document) te extraheren of in een uitgaand stuk te plaatsen.
    """


class UnauthorizedHumanHandshakeError(RuntimeError):
    """
    Wordt opgeworpen wanneer een uitgaand document een ongetypeerde of gemanipuleerde afbeelding
    op het menselijke handshake-vlak probeert te plaatsen buiten CivicVault om.
    """


def _get_incoming_dirs() -> List[Path]:
    dirs: List[Path] = [
        ROOT_DIR / "Incoming_Letters",
        ROOT_DIR / "Dossier",
    ]
    for extra in (_POLICY.get("extra_incoming_dirs") or []):
        if extra:
            dirs.append(Path(str(extra)))
    return dirs


def index_incoming_remote_actor_credentials(force_refresh: bool = False) -> Dict[str, str]:
    """
    Indexeert alle ingebedde afbeeldingen (handtekeningen, stempels, logo's) in inkomende PDF-brieven
    als REMOTE_ACTOR_CREDENTIAL zodat ze op runtimeniveau nooit in uitgaande stukken kunnen belanden.
    """
    VAULT_DIR.mkdir(parents=True, exist_ok=True)
    registry: Dict[str, str] = dict(KNOWN_REMOTE_ACTOR_CREDENTIALS)

    if REMOTE_CREDENTIALS_CACHE.exists() and not force_refresh:
        try:
            cached = json.loads(REMOTE_CREDENTIALS_CACHE.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                registry.update(cached)
            return registry
        except Exception:
            pass

    for idir in _get_incoming_dirs():
        if not idir.exists():
            continue
        for pdf_p in idir.rglob("*.pdf"):
            try:
                doc = pymupdf.open(pdf_p)
                for page_idx, page in enumerate(doc):
                    for img in page.get_images(full=True):
                        xref = img[0]
                        pix = pymupdf.Pixmap(doc, xref)
                        pix_rgb = pymupdf.Pixmap(pymupdf.csRGB, pix) if (pix.alpha or pix.n != 3) else pix
                        rgb_h = hashlib.sha256(pix_rgb.samples).hexdigest()
                        if rgb_h != LOCAL_ACTOR_SIGNATURE_RGB_SHA256 and rgb_h not in registry:
                            registry[rgb_h] = (
                                f"REMOTE_ACTOR_CREDENTIAL [Inkomend dossier {pdf_p.name} p. {page_idx + 1}]"
                            )
                doc.close()
            except Exception:
                continue

    try:
        REMOTE_CREDENTIALS_CACHE.write_text(json.dumps(registry, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return registry


def compute_rgb_hash_and_size_from_any(image_source) -> Tuple[str, Tuple[int, int], str]:
    """Berekent (rgb_sha256, (width, height), raw_sha256) vanuit pad, bytes of BytesIO."""
    raw_bytes: bytes = b""
    if isinstance(image_source, (str, Path)):
        p = Path(image_source)
        raw_bytes = p.read_bytes()
        im = PILImage.open(io.BytesIO(raw_bytes))
    elif isinstance(image_source, (bytes, bytearray)):
        raw_bytes = bytes(image_source)
        im = PILImage.open(io.BytesIO(raw_bytes))
    elif hasattr(image_source, "read"):
        pos = image_source.tell() if hasattr(image_source, "tell") else 0
        raw_bytes = image_source.read()
        if hasattr(image_source, "seek"):
            image_source.seek(pos)
        im = PILImage.open(io.BytesIO(raw_bytes))
    elif isinstance(image_source, PILImage.Image):
        im = image_source
    else:
        raise UnauthorizedHumanHandshakeError(f"STOP: Onbekend beeldtype voor handshake-verificatie: {type(image_source)}")

    raw_hash = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else ""
    rgb_im = im.convert("RGB")
    rgb_hash = hashlib.sha256(rgb_im.tobytes()).hexdigest()
    return rgb_hash, im.size, raw_hash


def verify_outbound_handshake_image(
    rgb_hash: str,
    dims: Tuple[int, int],
    raw_hash: str = "",
    allowed_extra_rgb_hashes: Optional[Iterable[str]] = None,
    context_label: str = "PDF",
) -> str:
    """
    Harde Level-0 Handshake-poort:
    - Weigert elk REMOTE_ACTOR_CREDENTIAL met CrossActorCredentialSpoofingError.
    - Laat uitsluitend de ongewijzigde LOCAL_ACTOR_PRIVATE_HANDSHAKE uit CivicVault door
      (of een expliciet door build_verified_kopieid vrijgegeven KopieID-hash).
    """
    remote_reg = index_incoming_remote_actor_credentials(force_refresh=False)
    allowed_extra = {h.lower().strip() for h in (allowed_extra_rgb_hashes or [])}

    if rgb_hash in remote_reg:
        raise CrossActorCredentialSpoofingError(
            f"STOP [CRITICAL - CrossActorCredentialSpoofingError in {context_label}]: "
            f"Poging om een menselijke handshake/afbeelding van een andere actor of verboden bron in te voegen "
            f"({remote_reg[rgb_hash]}, rgb_sha256={rgb_hash}). "
            "Een menselijke handtekening of ID-kaart is een geëleveerde cryptografisch-juridische handshake "
            "tussen menselijke actoren, GEEN vrij manipuleerbaar beeldbestand! "
            "Gebruik uitsluitend sign_guard.py (inject_signature_to_pdf / get_reportlab_signature_flowable)."
        )
    if raw_hash and raw_hash in remote_reg:
        raise CrossActorCredentialSpoofingError(
            f"STOP [CRITICAL - CrossActorCredentialSpoofingError in {context_label}]: "
            f"Verboden bronbestand aangetroffen ({remote_reg[raw_hash]}, raw_sha256={raw_hash})."
        )

    if (
        LOCAL_ACTOR_SIGNATURE_RGB_SHA256
        and rgb_hash == LOCAL_ACTOR_SIGNATURE_RGB_SHA256
        and (LOCAL_ACTOR_SIGNATURE_SIZE is None or tuple(dims) == LOCAL_ACTOR_SIGNATURE_SIZE)
    ):
        return "LOCAL_ACTOR_AUTHORIZED_SIGNATURE"

    if rgb_hash in allowed_extra:
        return "LOCAL_ACTOR_AUTHORIZED_KOPIEID"

    raise UnauthorizedHumanHandshakeError(
        f"STOP [ELEVATED HUMAN HANDSHAKE PROTOCOL in {context_label}]: "
        f"Ongeautoriseerd beeld ({dims[0]}x{dims[1]}, rgb_sha256={rgb_hash}) geweigerd. "
        "Op het menselijke handshake-vlak mogen modellen nooit zelf afbeeldingen knippen, schalen of tekenen. "
        "Roep voor ondertekening uitsluitend sign_guard.inject_signature_to_pdf() of "
        "sign_guard.get_reportlab_signature_flowable() aan (gevoed vanuit CivicVault)."
    )


if __name__ == "__main__":
    reg = index_incoming_remote_actor_credentials(force_refresh=True)
    print(f"[OK] Elevated Human Handshake Protocol actief. Geregistreerde Remote Actor Credentials: {len(reg)}")
