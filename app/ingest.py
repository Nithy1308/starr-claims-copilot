"""M2 document ingestion: page splitting, preprocessing, OCR/vision and extraction."""
from __future__ import annotations

import io
import logging
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import ValidationError

from .config import get_settings
from .db import Document
from .extraction import (
    aggregate_extraction,
    classify_text,
    extract_fields_from_page,
    normalize_text,
)
from .providers.ocr import OCRProvider, build_ocr_provider, image_to_png_bytes, preprocess_image
from .schemas import DocType, PageResult
from .storage import read_document, save_page_image

log = logging.getLogger(__name__)

Image.MAX_IMAGE_PIXELS = 200_000_000


def _decode_pdf_pages(claim_id: str, document: Document, ocr: OCRProvider) -> list[PageResult]:
    import pypdfium2 as pdfium

    settings = get_settings()
    raw = read_document(document.storage_path)
    pages: list[PageResult] = []
    try:
        pdf = pdfium.PdfDocument(raw)
    except Exception as exc:
        raise ValueError(f"Malformed or unreadable PDF: {exc}") from exc
    try:
        total_pages = len(pdf)
        if total_pages == 0:
            raise ValueError("PDF contains no pages")
        if total_pages > settings.max_pages_per_claim:
            raise ValueError(f"PDF has {total_pages} pages, exceeds limit of {settings.max_pages_per_claim}")
        for index in range(total_pages):
            page_no = index + 1
            page = pdf[index]
            text = ""
            width = height = None
            try:
                textpage = page.get_textpage()
                text = normalize_text(textpage.get_text_range() or "")
                width, height = page.get_size()
            except Exception:
                text = ""
            image_bytes: bytes | None = None
            image_path: str | None = None
            try:
                bitmap = page.render(scale=2.0)
                pil = bitmap.to_pil().convert("RGB")
                original_size = pil.size
                if width is None or height is None:
                    width, height = original_size
                image_bytes = image_to_png_bytes(pil)
                image_path = save_page_image(claim_id, document.id, page_no, image_bytes)
            except Exception as exc:  # pragma: no cover
                log.warning("Page render failed for doc %s page %s: %s", document.id, page_no, exc)

            warnings: list[str] = []
            text_source = "none"
            if len(text) >= 25:
                text_source = "text"
            else:
                # Scanned page: OCR the rendered image. Try the clean render
                # first; aggressive denoising/contrast can hurt clean scans, so
                # only preprocess as a fallback when raw OCR returns nothing.
                if image_path is not None:
                    raw_bytes = read_bytes(image_path)
                    try:
                        ocr_result = ocr.extract_text(raw_bytes, hint=f"page {page_no} of {document.filename}")
                    except Exception as exc:  # pragma: no cover
                        log.warning("OCR failed on doc %s page %s: %s", document.id, page_no, exc)
                        ocr_result = None
                    if not (ocr_result and len(ocr_result.text.strip()) >= 20):
                        try:
                            processed = preprocess_image(Image.open(io.BytesIO(raw_bytes)))
                            pre_result = ocr.extract_text(
                                image_to_png_bytes(processed), hint=f"page {page_no} of {document.filename}"
                            )
                            if pre_result and len(pre_result.text.strip()) > len((ocr_result.text if ocr_result else "").strip()):
                                ocr_result = pre_result
                        except Exception as exc:  # pragma: no cover
                            log.warning("Preprocessed OCR fallback failed on doc %s page %s: %s", document.id, page_no, exc)
                    if ocr_result and ocr_result.text.strip():
                        text = normalize_text(ocr_result.text)
                        text_source = f"ocr:{ocr_result.method}"
                    else:
                        warnings.append(
                            "No text layer found and no OCR/vision provider is configured; page could not be read"
                        )
                        text_source = "unreadable"
                else:
                    warnings.append("Page could not be rendered for OCR")
            classification = classify_text(text)
            fields, line_items = extract_fields_from_page(
                text, DocType(classification.document_type), document.filename, page_no, text_source
            )
            pages.append(
                PageResult(
                    document_id=document.id,
                    document_name=document.filename,
                    page_number=page_no,
                    width=int(width) if width else None,
                    height=int(height) if height else None,
                    text=text,
                    text_source=text_source,
                    classification=classification,
                    fields=fields,
                    line_items=line_items,
                    image_path=image_path,
                    warnings=warnings,
                )
            )
    finally:
        pdf.close()
    return pages


def read_bytes(path: str) -> bytes:
    from .security import read_encrypted

    return read_encrypted(Path(path))


def _decode_image(claim_id: str, document: Document, ocr: OCRProvider) -> list[PageResult]:
    raw = read_document(document.storage_path)
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
        image = ImageOps.exif_transpose(image)
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"Malformed or unreadable image: {exc}") from exc

    width, height = image.size
    image_path = save_page_image(claim_id, document.id, 1, image_to_png_bytes(image.convert("RGB")))
    raw_ocr_bytes = image_to_png_bytes(image.convert("RGB"))
    ocr_bytes = raw_ocr_bytes
    warnings: list[str] = []
    text = ""
    text_source = "none"
    try:
        result = ocr.extract_text(raw_ocr_bytes, hint=document.filename)
    except Exception as exc:  # pragma: no cover
        log.warning("OCR failed for image doc %s: %s", document.id, exc)
        result = None
    if not (result and len(result.text.strip()) >= 20):
        processed = preprocess_image(image)
        ocr_bytes = image_to_png_bytes(processed)
        try:
            pre_result = ocr.extract_text(ocr_bytes, hint=document.filename)
            if pre_result and len(pre_result.text.strip()) > len((result.text if result else "").strip()):
                result = pre_result
        except Exception as exc:  # pragma: no cover
            log.warning("Preprocessed OCR fallback failed for image doc %s: %s", document.id, exc)
    if result and result.text.strip():
        text = normalize_text(result.text)
        text_source = f"ocr:{result.method}"
    else:
        warnings.append("No OCR/vision provider is configured or the image contained no readable text")
        # Allow a vision-capable LLM provider to act as OCR even if OCR_PROVIDER=auto chose none
        try:
            from .providers.ocr import LocalVisionOCRProvider

            fallback = LocalVisionOCRProvider("")
            if fallback.available:
                res = fallback.extract_text(image_to_png_bytes(processed), hint=document.filename)
                if res.text.strip():
                    text = normalize_text(res.text)
                    text_source = f"ocr:{res.method}"
                    warnings = []
        except Exception:
            pass

    classification = classify_text(text)
    fields, line_items = extract_fields_from_page(
        text, DocType(classification.document_type), document.filename, 1, text_source
    )
    return [
        PageResult(
            document_id=document.id,
            document_name=document.filename,
            page_number=1,
            width=width,
            height=height,
            text=text,
            text_source=text_source,
            classification=classification,
            fields=fields,
            line_items=line_items,
            image_path=image_path,
            warnings=warnings,
        )
    ]


def process_document(claim_id: str, document: Document, ocr: OCRProvider | None = None) -> list[PageResult]:
    """Decode one uploaded document into classified, extracted pages."""
    ocr = ocr or build_ocr_provider()
    path = (document.filename or "").lower()
    ctype = (document.content_type or "").lower()
    is_pdf = path.endswith(".pdf") or "pdf" in ctype
    try:
        if is_pdf:
            return _decode_pdf_pages(claim_id, document, ocr)
        return _decode_image(claim_id, document, ocr)
    except (ValueError, ValidationError) as exc:
        log.warning("Document %s failed: %s", document.id, exc)
        document.status = "failed"
        document.error = str(exc)[:1000]
        return []
    except Exception as exc:  # pragma: no cover
        log.exception("Unexpected ingestion failure for document %s", document.id)
        document.status = "failed"
        document.error = str(exc)[:1000]
        return []


def pages_from_hashes(page_hashes: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for h in page_hashes:
        counts[h] = counts.get(h, 0) + 1
    return counts
