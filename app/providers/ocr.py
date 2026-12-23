"""OCR / vision providers for scanned pages and phone photographs."""
from __future__ import annotations

import io
import logging
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from ..config import get_settings
from .llm import ProviderError, build_provider

log = logging.getLogger(__name__)


@dataclass
class OCRResult:
    text: str
    confidence: float = 0.0
    method: str = "none"
    languages: str = ""


class OCRProvider(ABC):
    name: str = "none"

    @abstractmethod
    def extract_text(self, image_bytes: bytes, hint: str = "") -> OCRResult:
        ...

    @property
    def available(self) -> bool:
        return True


class NoOCRProvider(OCRProvider):
    name = "none"

    def extract_text(self, image_bytes: bytes, hint: str = "") -> OCRResult:
        return OCRResult(text="", confidence=0.0, method="none")


class TesseractOCRProvider(OCRProvider):
    name = "tesseract"

    def __init__(self, cmd: str = "tesseract"):
        self.cmd = cmd
        self.binary = shutil.which(cmd) or (cmd if shutil.which(cmd) else None)

    @property
    def available(self) -> bool:
        return bool(self.binary)

    def _run(self, image_bytes: bytes, lang: str) -> OCRResult | None:
        try:
            proc = subprocess.run(
                [self.binary, "stdin", "stdout", "-l", lang, "--psm", "6"],
                input=image_bytes,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if proc.returncode == 0:
                text = proc.stdout.decode("utf-8", errors="replace")
                return OCRResult(
                    text=text,
                    confidence=0.75 if text.strip() else 0.0,
                    method=f"tesseract:{lang}",
                    languages=lang,
                )
        except Exception as exc:  # pragma: no cover
            log.warning("Tesseract failed (%s): %s", lang, exc)
        return None

    @staticmethod
    def _has_devanagari(text: str) -> bool:
        return any("\u0900" <= ch <= "\u097F" for ch in text)

    def extract_text(self, image_bytes: bytes, hint: str = "") -> OCRResult:
        if not self.binary:
            return OCRResult(text="", method="unavailable")
        # Hindi+English is tried first so Devanagari pages are captured; however
        # the combined model occasionally misreads English names on phone
        # photos, so for non-Devanagari text we prefer the dedicated English
        # model result (higher accuracy on the English claim pack).
        combined = self._run(image_bytes, "eng+hin")
        if combined and combined.text.strip() and self._has_devanagari(combined.text):
            return combined
        english = self._run(image_bytes, "eng")
        if english and english.text.strip():
            return english
        if combined and combined.text.strip():
            return combined
        return OCRResult(text="", method="tesseract:failed")


class LocalVisionOCRProvider(OCRProvider):
    """Transcribes images using a locally hosted vision-language model (e.g. Ollama qwen2.5vl)."""

    name = "local_vision"

    def __init__(self, vision_model: str):
        settings = get_settings()
        self.vision_model = vision_model or settings.vision_model
        self.base_provider = build_provider(settings)
        self.enabled = settings.llm_provider in ("local", "openai_compatible")

    @property
    def available(self) -> bool:
        return self.enabled and self.base_provider.available

    def extract_text(self, image_bytes: bytes, hint: str = "") -> OCRResult:
        if not self.available:
            return OCRResult(text="", method="local_vision:unavailable")
        prompt = (
            "You are an OCR engine for Indian health insurance claim documents. "
            "Transcribe ALL text visible in the image exactly, preserving line breaks, numbers, "
            "dates, tables and labels. Include Hindi text if present. Do not summarise or invent. "
            "Output plain text only."
        )
        if hint:
            prompt += f"\nDocument hint: {hint}"
        try:
            resp = self.base_provider.generate(
                prompt,
                images=[image_bytes],
                model=self.vision_model,
                temperature=0.0,
                max_tokens=3000,
            )
            text = resp.text.strip()
            return OCRResult(
                text=text,
                confidence=0.8 if text else 0.0,
                method=f"local_vision:{resp.model}",
                languages="auto",
            )
        except ProviderError as exc:
            log.warning("Local vision OCR failed: %s", exc)
            return OCRResult(text="", method="local_vision:failed")


def build_ocr_provider(settings=None) -> OCRProvider:
    settings = settings or get_settings()
    choice = settings.ocr_provider
    if choice == "none":
        return NoOCRProvider()
    if choice == "tesseract":
        return TesseractOCRProvider(settings.tesseract_cmd)
    if choice == "local_vision":
        return LocalVisionOCRProvider(settings.vision_model)
    # auto
    tesseract = TesseractOCRProvider(settings.tesseract_cmd)
    if tesseract.available:
        return tesseract
    vision = LocalVisionOCRProvider(settings.vision_model)
    if vision.available:
        return vision
    return NoOCRProvider()


def preprocess_image(image: Image.Image, *, deskew: bool = True) -> Image.Image:
    """Apply rotation correction, deskewing, denoising and contrast enhancement.

    Deliberately dependency-light (Pillow + NumPy optional) so it runs in slim containers.
    """
    img = ImageOps.exif_transpose(image)
    if img.mode != "RGB":
        img = img.convert("RGB")
    gray = ImageOps.grayscale(img)

    # Automatic rotation detection using a small set of candidate angles and variance of
    # horizontal projection (deskew). Coarse search is fast and robust for phone photos.
    if deskew:
        try:
            gray = _deskew(gray)
        except Exception:  # pragma: no cover - best effort
            pass

    # Noise removal + contrast enhancement
    gray = gray.filter(ImageFilter.MedianFilter(size=3))
    gray = ImageEnhance.Contrast(gray).enhance(1.8)
    gray = ImageOps.autocontrast(gray, cutoff=1)

    # Upscale small phone captures to improve OCR of 10-40 page documents
    if min(gray.size) < 1200:
        scale = 1200 / max(min(gray.size), 1)
        gray = gray.resize((int(gray.width * scale), int(gray.height * scale)), Image.LANCZOS)
    return gray


def _deskew(gray: Image.Image) -> Image.Image:
    import numpy as np

    small = gray.copy()
    small.thumbnail((800, 800))
    arr = np.asarray(small, dtype=np.float32)
    binary = arr < 160
    if binary.mean() < 0.005 or binary.mean() > 0.95:
        return gray
    best_angle, best_score = 0.0, -1.0
    for angle in (-12, -9, -6, -4, -2, 0, 2, 4, 6, 9, 12):
        rotated = small.rotate(angle, resample=Image.BILINEAR, expand=False, fillcolor=255)
        profile = (np.asarray(rotated, dtype=np.float32) < 160).sum(axis=1)
        score = float(np.var(profile))
        if score > best_score:
            best_score, best_angle = score, angle
    if abs(best_angle) >= 1:
        return gray.rotate(best_angle, resample=Image.BICUBIC, expand=False, fillcolor=255)
    return gray


def image_to_png_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
