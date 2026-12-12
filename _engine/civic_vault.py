#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
civic_vault.py — DPAPI-verzegelde kluis voor handtekening en ID-bronnen.

Dit is de enige toegestane bewaarplaats voor de ruwe bronbeelden van de lokale actor.
De beelden worden versleuteld opgeslagen via Windows DPAPI (gebonden aan de
Windows-gebruiker) en uitsluitend in-memory ontsleuteld voor injectie in PDF's.
Geen enkel model kan de ruwe beelden als PNG/JPG op schijf vinden of openen.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Dict, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
VAULT_DIR = Path(os.getenv("CIVIC_VAULT_DIR", str(ROOT_DIR / "Dossier" / "vault")))
VAULT_MANIFEST = VAULT_DIR / "manifest.json"


# ---------------------------------------------------------------------------
# Windows DPAPI (Data Protection API) Wrapper
# ---------------------------------------------------------------------------
if os.name == "nt" and hasattr(ctypes, "windll"):
    import ctypes.wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_seal(data: bytes, entropy: bytes = b"CIVIC_VAULT_V1_ENTROPY") -> bytes:
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        raise RuntimeError("CivicVault DPAPI-verzegeling vereist Windows (crypt32.CryptProtectData).")
    buf_in = ctypes.create_string_buffer(data, len(data))
    buf_ent = ctypes.create_string_buffer(entropy, len(entropy))
    blob_in = DATA_BLOB(len(data), buf_in)
    blob_ent = DATA_BLOB(len(entropy), buf_ent)
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), "CivicVault", ctypes.byref(blob_ent), None, None, 0, ctypes.byref(blob_out)
    ):
        raise RuntimeError("CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_unseal(cipher: bytes, entropy: bytes = b"CIVIC_VAULT_V1_ENTROPY") -> bytes:
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        raise RuntimeError("CivicVault DPAPI-ontsleuteling vereist Windows (crypt32.CryptUnprotectData).")
    buf_in = ctypes.create_string_buffer(cipher, len(cipher))
    buf_ent = ctypes.create_string_buffer(entropy, len(entropy))
    blob_in = DATA_BLOB(len(cipher), buf_in)
    blob_ent = DATA_BLOB(len(entropy), buf_ent)
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, ctypes.byref(blob_ent), None, None, 0, ctypes.byref(blob_out)
    ):
        raise RuntimeError(
            "CryptUnprotectData failed (is de kluis op een andere machine of door een andere gebruiker aangemaakt?)"
        )
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


# ---------------------------------------------------------------------------
# Civic Vault Manager
# ---------------------------------------------------------------------------
class CivicVault:
    def __init__(self, vault_dir: Optional[Path | str] = None):
        self.vault_dir = Path(vault_dir) if vault_dir else VAULT_DIR
        self.manifest_path = self.vault_dir / "manifest.json"
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.manifest = self._load_manifest()

    def _load_manifest(self) -> Dict:
        if self.manifest_path.exists():
            try:
                return json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"items": {}}

    def _save_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest, indent=2), encoding="utf-8")

    def seal_source_file(self, source_path: Path | str, item_key: str):
        """Versleutelt een bronbestand en slaat het op in de kluis."""
        p = Path(source_path)
        if not p.exists():
            raise FileNotFoundError(f"Bronbestand niet gevonden: {p}")

        raw_data = p.read_bytes()
        file_sha256 = hashlib.sha256(raw_data).hexdigest()
        sealed_data = _dpapi_seal(raw_data)

        vault_file = self.vault_dir / f"{item_key}.vault"
        vault_file.write_bytes(sealed_data)

        self.manifest["items"][item_key] = {
            "vault_file": vault_file.name,
            "original_name": p.name,
            "sha256": file_sha256,
            "size": len(raw_data),
        }
        self._save_manifest()
        print(f"[VAULT] {item_key} verzegeld in {vault_file.name} (sha256={file_sha256[:16]}...)")

    def get_unsealed_data(self, item_key: str) -> bytes:
        """Ontsleutelt een item uit de kluis uitsluitend in het geheugen."""
        if item_key not in self.manifest["items"]:
            raise KeyError(f"Item '{item_key}' niet gevonden in de kluis.")

        info = self.manifest["items"][item_key]
        vault_file = self.vault_dir / info["vault_file"]
        if not vault_file.exists():
            raise FileNotFoundError(f"Kluisbestand ontbreekt: {vault_file}")

        sealed_data = vault_file.read_bytes()
        raw_data = _dpapi_unseal(sealed_data)

        # Integriteitscontrole
        actual_sha = hashlib.sha256(raw_data).hexdigest()
        if actual_sha != info["sha256"]:
            raise RuntimeError(f"Kluis-integriteitsfout voor {item_key}: hash wijkt af!")

        return raw_data

    def get_io_stream(self, item_key: str) -> io.BytesIO:
        """Geeft een in-memory stream terug voor gebruik in PyMuPDF of ReportLab."""
        return io.BytesIO(self.get_unsealed_data(item_key))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Initialiseer of vul de DPAPI-verzegelde Civic Vault.")
    parser.add_argument("--vault-dir", default=os.getenv("CIVIC_VAULT_DIR", ""), help="Optioneel pad naar de kluismap")
    parser.add_argument("--signature", default=os.getenv("CIVIC_SIGNATURE_SOURCE", ""), help="Bronpad handtekeningbeeld")
    parser.add_argument("--id-front", default=os.getenv("CIVIC_ID_FRONT_SOURCE", ""), help="Bronpad ID-voorzijde")
    parser.add_argument("--id-back", default=os.getenv("CIVIC_ID_BACK_SOURCE", ""), help="Bronpad ID-achterzijde")
    args = parser.parse_args()

    vault = CivicVault(vault_dir=args.vault_dir or None)
    sources = {
        "signature": args.signature,
        "id_front": args.id_front,
        "id_back": args.id_back,
    }
    sealed_count = 0
    for key, src_str in sources.items():
        if src_str:
            src_path = Path(src_str)
            if src_path.exists():
                vault.seal_source_file(src_path, key)
                sealed_count += 1
            else:
                print(f"[WAARSCHUWING] Bronpad voor {key} bestaat niet: {src_path}")

    print(f"\n[OK] Civic Vault actief in {vault.vault_dir} (items in manifest: {len(vault.manifest.get('items', {}))}, nieuw verzegeld: {sealed_count}).")
