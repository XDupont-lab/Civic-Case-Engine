#!/usr/bin/env python3
"""
sign_guard.py — Verplicht herkomst- en verzendslot voor handtekening en uitgaande PDF's.

Harde regels:
1. Enige geautoriseerde bron is CivicVault (of een expliciet geconfigureerd extern bronpad
   via CIVIC_SIGNATURE_SOURCE / Dossier/vault/policy.json met exacte hashverificatie).
2. Bij ontbreken of hash-afwijking: direct afbreken (SignatureGuardError), nooit elders zoeken of knippen.
3. Elke uitgaande PDF wordt gescand op alle ingebedde afbeeldingen:
   - Geblokkeerde PDF-hashes en geblokkeerde beeldhashes (zoals remote actor credentials) falen altijd.
   - Onbekende ingebedde afbeeldingen falen tenzij hun RGB-pixelhash expliciet vooraf is vrijgegeven.
   - Een PDF met 'ondertekend' in de naam moet verplicht de ongewijzigde geautoriseerde handtekening bevatten.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import io
import json
import os
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import pymupdf
from PIL import Image as PILImage, ImageDraw, ImageFont

_ENGINE_DIR = Path(__file__).resolve().parent
if str(_ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(_ENGINE_DIR))

ROOT_DIR = _ENGINE_DIR.parent

import civic_vault
import human_handshake_protocol

_VAULT = civic_vault.CivicVault()
_POLICY = human_handshake_protocol.load_vault_policy()


def _resolve_optional_path(env_key: str, policy_key: str) -> Optional[Path]:
    raw = os.getenv(env_key) or _POLICY.get(policy_key) or ""
    return Path(str(raw)) if str(raw).strip() else None


AUTHORIZED_SIGNATURE_PATH = _resolve_optional_path("CIVIC_SIGNATURE_SOURCE", "authorized_signature_path")
AUTHORIZED_ID_FRONT_PATH = _resolve_optional_path("CIVIC_ID_FRONT_SOURCE", "authorized_id_front_path")
AUTHORIZED_ID_BACK_PATH = _resolve_optional_path("CIVIC_ID_BACK_SOURCE", "authorized_id_back_path")

BLOCKED_IMAGE_HASHES: Dict[str, str] = {}
try:
    BLOCKED_IMAGE_HASHES.update(human_handshake_protocol.index_incoming_remote_actor_credentials(force_refresh=False))
except Exception:
    pass

BLOCKED_PDF_FILE_HASHES: Dict[str, str] = {
    str(k).lower().strip(): str(v)
    for k, v in (_POLICY.get("blocked_pdf_file_hashes") or {}).items()
}


class SignatureGuardError(RuntimeError):
    """Wordt opgeworpen zodra een handtekeningbron of uitgaande PDF niet aan de herkomsteisen voldoet."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _get_signature_spec() -> Tuple[str, str, Optional[Tuple[int, int]]]:
    """
    Geeft (file_sha256, rgb_sha256, (width, height)) voor de geautoriseerde handtekening.
    Gebruikt eerst policy.json en valt zo nodig terug op de actieve CivicVault-entry 'signature'.
    """
    file_hash = human_handshake_protocol.LOCAL_ACTOR_SIGNATURE_FILE_SHA256
    rgb_hash = human_handshake_protocol.LOCAL_ACTOR_SIGNATURE_RGB_SHA256
    sig_size = human_handshake_protocol.LOCAL_ACTOR_SIGNATURE_SIZE

    if file_hash and rgb_hash and sig_size:
        return file_hash, rgb_hash, sig_size

    if "signature" in (_VAULT.manifest.get("items") or {}):
        raw_bytes = _VAULT.get_unsealed_data("signature")
        im = PILImage.open(io.BytesIO(raw_bytes))
        computed_file = hashlib.sha256(raw_bytes).hexdigest()
        computed_rgb = hashlib.sha256(im.convert("RGB").tobytes()).hexdigest()
        computed_size = im.size
        return (
            file_hash or computed_file,
            rgb_hash or computed_rgb,
            sig_size or computed_size,
        )

    return file_hash, rgb_hash, sig_size


def get_authorized_signature_path() -> Path:
    """
    Geeft het expliciet geconfigureerde externe handtekeningpad terug na strikte hashverificatie.
    Zoekt nooit op andere locaties.
    """
    if AUTHORIZED_SIGNATURE_PATH is None:
        raise SignatureGuardError(
            "STOP: Geen extern handtekeningbronpad geconfigureerd (CIVIC_SIGNATURE_SOURCE / policy.json). "
            "Gebruik CivicVault als enige bron en zoek nooit zelf in scratch, outbox of PDF's."
        )
    if not AUTHORIZED_SIGNATURE_PATH.exists():
        raise SignatureGuardError(
            f"STOP: Geautoriseerd handtekeningbestand ontbreekt op {AUTHORIZED_SIGNATURE_PATH}. "
            "Zoek nooit in scratch, outbox of PDF's; stop en raadpleeg de afzender."
        )

    expected_file_hash, expected_rgb_hash, expected_size = _get_signature_spec()
    file_hash = sha256_file(AUTHORIZED_SIGNATURE_PATH)
    if expected_file_hash and file_hash != expected_file_hash:
        raise SignatureGuardError(
            f"STOP: Bestands-SHA-256 van {AUTHORIZED_SIGNATURE_PATH} wijkt af "
            f"(gevonden: {file_hash}, verwacht: {expected_file_hash})."
        )

    im = PILImage.open(AUTHORIZED_SIGNATURE_PATH)
    if expected_size and im.size != expected_size:
        raise SignatureGuardError(
            f"STOP: Afmeting van {AUTHORIZED_SIGNATURE_PATH} wijkt af "
            f"(gevonden: {im.size}, verwacht: {expected_size})."
        )

    rgb_hash = hashlib.sha256(im.convert("RGB").tobytes()).hexdigest()
    if expected_rgb_hash and rgb_hash != expected_rgb_hash:
        raise SignatureGuardError(
            f"STOP: RGB-pixelhash van {AUTHORIZED_SIGNATURE_PATH} wijkt af "
            f"(gevonden: {rgb_hash}, verwacht: {expected_rgb_hash})."
        )

    return AUTHORIZED_SIGNATURE_PATH


def scan_workspace_for_rogue_signatures() -> List[str]:
    """
    Scant scratch- en outbox-mappen op losse, niet-geautoriseerde handtekeningafbeeldingen.
    Faalt direct met SignatureGuardError zodra een los knipsel wordt aangetroffen.
    """
    search_dirs: List[Path] = [
        ROOT_DIR / "outbox",
        ROOT_DIR / "scratch",
        ROOT_DIR / "Outgoing_Drafts",
    ]
    for extra in (_POLICY.get("extra_sweep_dirs") or []):
        if extra:
            search_dirs.append(Path(str(extra)))

    expected_file_hash, _, _ = _get_signature_spec()
    rogue_found: List[str] = []
    img_exts = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
    sig_tokens = [
        "handtekening",
        "signature",
        "sig_",
        "_sig",
        "kopieid",
        "id_card",
        "id_kaart",
    ]
    sig_tokens.extend(str(t).lower() for t in (_POLICY.get("extra_rogue_filename_tokens") or []) if t)

    for sdir in search_dirs:
        if not sdir.exists():
            continue
        for p in sdir.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in img_exts:
                continue
            if "pdf_review" in [part.lower() for part in p.parts]:
                continue
            fhash = sha256_file(p)
            if fhash in BLOCKED_IMAGE_HASHES:
                rogue_found.append(f"{p} [BLOCKED_HASH: {BLOCKED_IMAGE_HASHES[fhash]}]")
                continue
            name_low = p.name.lower()
            if any(tok in name_low for tok in sig_tokens) and fhash != expected_file_hash:
                rogue_found.append(f"{p} [ONGEAUTORISEERD_HANDTEKENINGBESTAND sha256={fhash}]")

    if rogue_found:
        joined = "\n  - ".join(rogue_found)
        raise SignatureGuardError(
            f"STOP: Ongeautoriseerde handtekeningknipsels in werkmap aangetroffen:\n  - {joined}\n"
            "Verwijder of plaats deze in quarantaine; gebruik uitsluitend CivicVault."
        )
    return rogue_found


def verify_pdf_for_dispatch(
    pdf_path: Path | str,
    allow_extra_image_rgb_hashes: Optional[Iterable[str]] = None,
    require_authorized_signature: Optional[bool] = None,
) -> Dict:
    """
    Controleert een PDF vóór verzending (e-mail of postdienst).
    Faalt met SignatureGuardError bij elke geblokkeerde PDF, elk geblokkeerd beeld of elk ongeautoriseerd beeld.
    """
    scan_workspace_for_rogue_signatures()
    p = Path(pdf_path)
    if not p.exists():
        raise SignatureGuardError(f"STOP: Te controleren PDF bestaat niet: {p}")
    if p.suffix.lower() != ".pdf":
        raise SignatureGuardError(f"STOP: Geen PDF-bestand: {p}")

    pdf_hash = sha256_file(p)
    if pdf_hash in BLOCKED_PDF_FILE_HASHES:
        raise SignatureGuardError(
            f"STOP: Geblokkeerd PDF-bestand geweigerd ({BLOCKED_PDF_FILE_HASHES[pdf_hash]}): {p} [sha256={pdf_hash}]"
        )

    allowed_extra = {h.lower().strip() for h in (allow_extra_image_rgb_hashes or [])}
    if BLOCKED_IMAGE_HASHES.keys() & allowed_extra:
        raise SignatureGuardError("STOP: Een geblokkeerde beeldhash kan nooit worden vrijgegeven.")

    must_have_sig = (
        require_authorized_signature
        if require_authorized_signature is not None
        else ("ondertekend" in p.name.lower())
    )

    _, expected_rgb_hash, expected_size = _get_signature_spec()

    doc = pymupdf.open(p)
    try:
        page_count = len(doc)
        found_images: List[Dict] = []
        has_authorized_sig = False

        for page_idx, page in enumerate(doc):
            for img in page.get_images(full=True):
                xref = img[0]
                raw_info = doc.extract_image(xref)
                raw_hash = hashlib.sha256(raw_info["image"]).hexdigest() if raw_info and "image" in raw_info else ""

                pix = pymupdf.Pixmap(doc, xref)
                pix_rgb = pymupdf.Pixmap(pymupdf.csRGB, pix) if (pix.alpha or pix.n != 3) else pix
                rgb_hash = hashlib.sha256(pix_rgb.samples).hexdigest()
                dims = (pix_rgb.width, pix_rgb.height)

                if rgb_hash in BLOCKED_IMAGE_HASHES:
                    raise SignatureGuardError(
                        f"STOP: Verboden afbeelding aangetroffen in {p.name} op pagina {page_idx + 1} "
                        f"(xref {xref}, {dims[0]}x{dims[1]}): {BLOCKED_IMAGE_HASHES[rgb_hash]}"
                    )
                if raw_hash and raw_hash in BLOCKED_IMAGE_HASHES:
                    raise SignatureGuardError(
                        f"STOP: Verboden raw-afbeelding aangetroffen in {p.name} op pagina {page_idx + 1} "
                        f"(xref {xref}): {BLOCKED_IMAGE_HASHES[raw_hash]}"
                    )

                if expected_rgb_hash and rgb_hash == expected_rgb_hash and (expected_size is None or dims == expected_size):
                    status = "AUTHORIZED_SIGNATURE"
                    has_authorized_sig = True
                elif rgb_hash in allowed_extra:
                    status = "EXPLICITLY_ALLOWED_EXTRA_IMAGE"
                else:
                    raise SignatureGuardError(
                        f"STOP: Ongeautoriseerde ingebedde afbeelding in {p.name} op pagina {page_idx + 1} "
                        f"(xref {xref}, {dims[0]}x{dims[1]}, rgb_sha256={rgb_hash}). "
                        "Alleen de ongewijzigde handtekening uit CivicVault is toegestaan "
                        "(of een vooraf expliciet per RGB-hash vrijgegeven bijlagebeeld zoals KopieID)."
                    )

                found_images.append(
                    {
                        "page": page_idx + 1,
                        "xref": xref,
                        "width": dims[0],
                        "height": dims[1],
                        "rgb_sha256": rgb_hash,
                        "status": status,
                    }
                )

        if must_have_sig and not has_authorized_sig:
            raise SignatureGuardError(
                f"STOP: Bestand {p.name} vereist de ongewijzigde geautoriseerde handtekening uit CivicVault, "
                "maar die is niet in het PDF-bestand aangetroffen."
            )

        return {
            "ok": True,
            "pdf_path": str(p.resolve()),
            "pdf_name": p.name,
            "pdf_sha256": pdf_hash,
            "pages": page_count,
            "has_authorized_signature": has_authorized_sig,
            "images": found_images,
        }
    finally:
        doc.close()


def prepare_pdf_review(
    pdf_path: Path | str,
    out_dir: Optional[Path | str] = None,
    dpi: int = 150,
    allow_extra_image_rgb_hashes: Optional[Iterable[str]] = None,
    require_authorized_signature: Optional[bool] = None,
) -> Dict:
    """
    Controleert het PDF-bestand via verify_pdf_for_dispatch en rendert alle pagina's naar PNG
    zodat de gebruiker het exacte eindbestand vóór verzending visueel en op SHA-256 kan goedkeuren.
    """
    report = verify_pdf_for_dispatch(
        pdf_path=pdf_path,
        allow_extra_image_rgb_hashes=allow_extra_image_rgb_hashes,
        require_authorized_signature=require_authorized_signature,
    )
    p = Path(pdf_path)
    render_dir = Path(out_dir) if out_dir else (ROOT_DIR / "outbox" / "pdf_review" / p.stem)
    render_dir.mkdir(parents=True, exist_ok=True)

    rendered_pages: List[str] = []
    doc = pymupdf.open(p)
    try:
        for idx, page in enumerate(doc):
            out_png = render_dir / f"pagina_{idx + 1}.png"
            page.get_pixmap(dpi=dpi).save(str(out_png))
            rendered_pages.append(str(out_png))
    finally:
        doc.close()

    report["rendered_pages"] = rendered_pages
    return report


def _apply_kopieid_watermark(img: PILImage.Image, watermark_text: str) -> PILImage.Image:
    w, h = img.size
    try:
        font = ImageFont.truetype("arialbd.ttf", max(24, int(85 * (w / 4032.0))))
    except Exception:
        font = ImageFont.load_default()
    txt_img = PILImage.new("RGBA", (int(w * 1.6), int(h * 1.6)), (255, 255, 255, 0))
    t_draw = ImageDraw.Draw(txt_img)
    y_step = max(120, int(340 * (h / 3024.0)))
    x_step = max(800, int(3200 * (w / 4032.0)))
    for y_offset in range(0, int(h * 1.6), y_step):
        for x_offset in range(0, int(w * 1.6), x_step):
            t_draw.text((x_offset, y_offset), watermark_text, fill=(210, 0, 0, 155), font=font)
    rotated_txt = txt_img.rotate(25, resample=PILImage.BICUBIC, expand=False)
    crop_x = (rotated_txt.width - w) // 2
    crop_y = (rotated_txt.height - h) // 2
    cropped_txt = rotated_txt.crop((crop_x, crop_y, crop_x + w, crop_y + h))
    return PILImage.alpha_composite(img, cropped_txt).convert("RGB")


def _scale_box(box: Tuple[int, int, int, int], size: Tuple[int, int]) -> List[int]:
    if size == (4032, 3024):
        return list(box)
    sx = size[0] / 4032.0
    sy = size[1] / 3024.0
    return [int(box[0] * sx), int(box[1] * sy), int(box[2] * sx), int(box[3] * sy)]


def build_verified_kopieid(
    purpose_label: str,
    out_pdf_path: Path | str,
    show_docnr: bool = False,
    out_dir: Optional[Path | str] = None,
    dpi: int = 120,
) -> Dict:
    """
    Enige toegestane bouwer voor een gewatermerkte KopieID-PDF vanuit de Civic Vault.
    Rendert altijd voorpagina en achterpagina naar PNG ter verplichte goedkeuring vóór verzending.
    """
    clean_purpose = purpose_label.strip().upper()
    if not clean_purpose:
        raise SignatureGuardError("STOP: Doelomschrijving (purpose_label) voor watermerk is verplicht.")
    today_str = datetime.date.today().strftime("%d-%m-%Y")
    wm_text = f"KOPIE — UITSLUITEND VOOR {clean_purpose} — {today_str}"

    try:
        font_lbl = ImageFont.truetype("arialbd.ttf", 55)
        font_mrz = ImageFont.truetype("arialbd.ttf", 65)
    except Exception:
        font_lbl = ImageFont.load_default()
        font_mrz = ImageFont.load_default()

    # Voorzijde: afscherming op 4032x3024 referentieraster (geschaald indien afwijkend)
    f_img = PILImage.open(_VAULT.get_io_stream("id_front")).convert("RGBA")
    f_draw = ImageDraw.Draw(f_img)
    f_draw.rectangle(_scale_box((180, 680, 1380, 2480), f_img.size), fill=(0, 0, 0, 255))
    f_draw.text(
        (int(310 * f_img.size[0] / 4032.0), int(1550 * f_img.size[1] / 3024.0)),
        "[ PASFOTO AFGESCHERMD ]",
        fill=(255, 255, 255, 255),
        font=font_lbl,
    )
    if not show_docnr:
        f_draw.rectangle(_scale_box((2650, 1080, 3550, 1340), f_img.size), fill=(0, 0, 0, 255))
    f_draw.rectangle(_scale_box((2700, 1460, 3360, 2360), f_img.size), fill=(0, 0, 0, 255))
    f_draw.rectangle(_scale_box((2680, 2400, 3650, 2760), f_img.size), fill=(0, 0, 0, 255))
    f_final = _apply_kopieid_watermark(f_img, wm_text)

    # Achterzijde: afscherming BSN / MRZ / chip
    b_img = PILImage.open(_VAULT.get_io_stream("id_back")).convert("RGBA")
    b_draw = ImageDraw.Draw(b_img)
    b_draw.rectangle(_scale_box((2700, 810, 3600, 1040), b_img.size), fill=(0, 0, 0, 255))
    b_draw.text(
        (int(2730 * b_img.size[0] / 4032.0), int(895 * b_img.size[1] / 3024.0)),
        "[ BSN AFGESCHERMD ]",
        fill=(255, 255, 255, 255),
        font=font_lbl,
    )
    b_draw.rectangle(_scale_box((150, 1900, 3750, 2740), b_img.size), fill=(0, 0, 0, 255))
    b_draw.text(
        (int(300 * b_img.size[0] / 4032.0), int(2250 * b_img.size[1] / 3024.0)),
        "[ BSN / MACHINE READABLE ZONE AFGESCHERMD CONFORM AVG ]",
        fill=(255, 255, 255, 255),
        font=font_mrz,
    )
    b_draw.rectangle(_scale_box((160, 1220, 1180, 1870), b_img.size), fill=(0, 0, 0, 255))
    b_draw.text(
        (int(250 * b_img.size[0] / 4032.0), int(1500 * b_img.size[1] / 3024.0)),
        "[ CHIP / QR AFGEDEKT ]",
        fill=(255, 255, 255, 255),
        font=font_mrz,
    )
    b_final = _apply_kopieid_watermark(b_img, wm_text)

    out_p = Path(out_pdf_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    f_final.save(out_p, "PDF", resolution=150.0, save_all=True, append_images=[b_final])

    doc = pymupdf.open(out_p)
    extra_rgb_hashes: List[str] = []
    try:
        for pg in doc:
            for im in pg.get_images(full=True):
                pix = pymupdf.Pixmap(doc, im[0])
                pix_rgb = pymupdf.Pixmap(pymupdf.csRGB, pix) if (pix.alpha or pix.n != 3) else pix
                extra_rgb_hashes.append(hashlib.sha256(pix_rgb.samples).hexdigest())
    finally:
        doc.close()

    review = prepare_pdf_review(
        pdf_path=out_p,
        out_dir=out_dir,
        dpi=dpi,
        allow_extra_image_rgb_hashes=extra_rgb_hashes,
        require_authorized_signature=False,
    )
    review["allowed_extra_image_rgb_hashes"] = extra_rgb_hashes
    review["watermark_text"] = wm_text
    review["show_docnr"] = show_docnr
    return review


def get_reportlab_signature_flowable(width_mm: float = 42.0, h_align: str = "LEFT"):
    """
    Enige toegestane ReportLab-flowable voor de geautoriseerde handtekening.
    Haalt het beeld rechtstreeks uit CivicVault (in-memory).
    """
    from reportlab.lib.units import mm
    from reportlab.platypus import Image as RLImage

    scan_workspace_for_rogue_signatures()
    sig_stream = _VAULT.get_io_stream("signature")
    _, _, sig_size = _get_signature_spec()
    if not sig_size or sig_size[0] == 0:
        im = PILImage.open(sig_stream)
        sig_size = im.size
        sig_stream.seek(0)
    aspect = sig_size[1] / float(sig_size[0])
    w_pt = width_mm * mm
    h_pt = w_pt * aspect
    img_flowable = RLImage(sig_stream, width=w_pt, height=h_pt)
    img_flowable.hAlign = h_align
    return img_flowable


def inject_signature_to_pdf(
    pdf_path: Path | str,
    out_pdf_path: Optional[Path | str] = None,
    page_number: int = -1,
    rect_coords: Optional[tuple[float, float, float, float]] = None,
    width_pt: float = 118.0,
) -> Dict:
    """
    Enige toegestane PyMuPDF-ondertekenfunctie.
    Injecteert de geverifieerde handtekening rechtstreeks vanuit CivicVault (in-memory).
    """
    scan_workspace_for_rogue_signatures()
    sig_bytes = _VAULT.get_unsealed_data("signature")
    _, expected_rgb_hash, sig_size = _get_signature_spec()
    if not sig_size or sig_size[0] == 0:
        sig_size = PILImage.open(io.BytesIO(sig_bytes)).size

    src = Path(pdf_path)
    if not src.exists():
        raise SignatureGuardError(f"STOP: Bron-PDF bestaat niet: {src}")

    dst = Path(out_pdf_path) if out_pdf_path else src
    aspect = sig_size[1] / float(sig_size[0])
    height_pt = width_pt * aspect

    doc = pymupdf.open(src)
    try:
        if len(doc) == 0:
            raise SignatureGuardError(f"STOP: PDF bevat geen pagina's: {src}")
        target_idx = (len(doc) - 1) if page_number < 0 else page_number
        if target_idx < 0 or target_idx >= len(doc):
            raise SignatureGuardError(f"STOP: Ongeldige pagina-index {page_number} voor PDF met {len(doc)} pagina's.")
        page = doc[target_idx]

        for pg_i, pg in enumerate(doc):
            for img in pg.get_images(full=True):
                xref = img[0]
                pix = pymupdf.Pixmap(doc, xref)
                pix_rgb = pymupdf.Pixmap(pymupdf.csRGB, pix) if (pix.alpha or pix.n != 3) else pix
                rgb_h = hashlib.sha256(pix_rgb.samples).hexdigest()
                if not expected_rgb_hash or rgb_h != expected_rgb_hash:
                    raise SignatureGuardError(
                        f"STOP: Bron-PDF {src.name} bevat al een ongeautoriseerde afbeelding op pagina {pg_i + 1} "
                        f"(rgb_sha256={rgb_h}). Injectie geweigerd."
                    )

        if rect_coords is not None:
            rect = pymupdf.Rect(*rect_coords)
        else:
            hits = page.search_for("Hoogachtend") or page.search_for("Met vriendelijke groet")
            if hits:
                anchor = hits[-1]
                x0 = anchor.x0
                y0 = anchor.y1 + 4.0
                rect = pymupdf.Rect(x0, y0, x0 + width_pt, y0 + height_pt)
            else:
                x0 = 56.0
                y0 = max(60.0, page.rect.height - 170.0)
                rect = pymupdf.Rect(x0, y0, x0 + width_pt, y0 + height_pt)

        page.insert_image(rect, stream=sig_bytes, keep_proportion=True)

        if dst.resolve() == src.resolve():
            tmp_path = src.with_suffix(".tmp_signed.pdf")
            doc.save(str(tmp_path), garbage=3, deflate=True)
            doc.close()
            tmp_path.replace(src)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            doc.save(str(dst), garbage=3, deflate=True)
            doc.close()
    finally:
        if not doc.is_closed:
            doc.close()

    return prepare_pdf_review(dst, require_authorized_signature=True)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Herkomst- en verzendslot voor handtekening en uitgaande PDF's")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("source", help="Controleer de geautoriseerde handtekeningbron")
    sub.add_parser("sweep", help="Scan alle scratch/ en outbox/ mappen op ongeautoriseerde handtekeningknipsels")

    p_inj = sub.add_parser("inject", help="Injecteer de geautoriseerde handtekening uit CivicVault in een PDF")
    p_inj.add_argument("pdf", help="Pad naar de bron-PDF")
    p_inj.add_argument("--out-pdf", help="Optioneel uitvoerpad (standaard overschrijft bron-PDF)")
    p_inj.add_argument("--page", type=int, default=-1, help="Doelpagina (0-indexed, standaard -1 = laatste pagina)")
    p_inj.add_argument("--rect", nargs=4, type=float, metavar=("X0", "Y0", "X1", "Y1"), help="Optionele bounding box in punten")

    p_check = sub.add_parser("check", help="Controleer een uitgaande PDF vóór verzending of post-upload")
    p_check.add_argument("pdf", help="Pad naar het PDF-bestand")
    p_check.add_argument("--allow-rgb", action="append", default=[], help="Expliciet toegestane extra RGB-pixelhash")
    p_check.add_argument("--require-sig", action="store_true", help="Eis aanwezigheid van de geautoriseerde handtekening")

    p_rev = sub.add_parser("review", help="Controleer PDF en render alle pagina's ter goedkeuring")
    p_rev.add_argument("pdf", help="Pad naar het PDF-bestand")
    p_rev.add_argument("--out-dir", help="Uitvoermap voor gerenderde pagina-PNG's")
    p_rev.add_argument("--allow-rgb", action="append", default=[], help="Expliciet toegestane extra RGB-pixelhash")
    p_rev.add_argument("--require-sig", action="store_true", help="Eis aanwezigheid van de geautoriseerde handtekening")

    p_kid = sub.add_parser("kopieid", help="Bouw een veilige gewatermerkte KopieID-PDF en render beide zijden ter keuring")
    p_kid.add_argument("purpose", help="Doel voor in het watermerk, bijv. 'GEMEENTE AVG-INZAGE'")
    p_kid.add_argument("out_pdf", help="Uitvoerpad van de KopieID-PDF")
    p_kid.add_argument("--show-docnr", action="store_true", help="Laat documentnummer zichtbaar indien wettelijk/formeel vereist")
    p_kid.add_argument("--out-dir", help="Uitvoermap voor gerenderde pagina-PNG's")

    args = parser.parse_args()
    try:
        if args.cmd == "source":
            sp = get_authorized_signature_path()
            file_h, rgb_h, sig_sz = _get_signature_spec()
            print(
                json.dumps(
                    {
                        "ok": True,
                        "authorized_signature_path": str(sp),
                        "file_sha256": file_h,
                        "rgb_sha256": rgb_h,
                        "size": list(sig_sz) if sig_sz else None,
                        "id_front_exists": bool(AUTHORIZED_ID_FRONT_PATH and AUTHORIZED_ID_FRONT_PATH.exists()),
                        "id_back_exists": bool(AUTHORIZED_ID_BACK_PATH and AUTHORIZED_ID_BACK_PATH.exists()),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        elif args.cmd == "sweep":
            scan_workspace_for_rogue_signatures()
            print(json.dumps({"ok": True, "rogue_signatures_found": 0}, indent=2, ensure_ascii=False))
        elif args.cmd == "inject":
            rect_tuple = tuple(args.rect) if args.rect else None
            res = inject_signature_to_pdf(
                pdf_path=args.pdf,
                out_pdf_path=args.out_pdf,
                page_number=args.page,
                rect_coords=rect_tuple,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "check":
            res = verify_pdf_for_dispatch(
                args.pdf,
                allow_extra_image_rgb_hashes=args.allow_rgb,
                require_authorized_signature=True if args.require_sig else None,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "review":
            res = prepare_pdf_review(
                args.pdf,
                out_dir=args.out_dir,
                allow_extra_image_rgb_hashes=args.allow_rgb,
                require_authorized_signature=True if args.require_sig else None,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "kopieid":
            res = build_verified_kopieid(
                purpose_label=args.purpose,
                out_pdf_path=args.out_pdf,
                show_docnr=args.show_docnr,
                out_dir=args.out_dir,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    except SignatureGuardError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
