"""3-stage Smart OCR and Searchable PDF pipeline.

Stage 1 (deterministic, always local, no model):
    * PDF pages that already carry a real text layer are read with PyMuPDF.
    * Scanned pages and images (.png .jpg .jpeg .webp .bmp .tif) are read by a light
      local OCR engine: Windows OCR (WinRT, built into Windows 10/11) or RapidOCR on
      ONNX Runtime. Both return text with bounding boxes. No PyTorch, TensorFlow,
      EasyOCR or PaddlePaddle is ever imported.
    * Each OCR page is graded. Pages OCR cannot read well (low confidence, likely
      handwriting, charts, diagrams, screenshots) are flagged for Stage 3.

Stage 2 (on demand, local): the local Qwen3-4B in Mode A structures the text into
    Markdown, JSON, CSV or Excel, or repairs noisy OCR text. The model is acquired for
    the job and released afterwards, so it unloads after the idle cooldown.

Stage 3 (only flagged pages): a vision model transcribes what OCR could not read.
    Cloud vision gets the page image with every line that holds a secret or PII
    blacked out, and an OCR hint with those values replaced by [REDACTED_SECRET_n].
    With offline mode on, an optional local vision model (llama-server --mmproj) is
    used instead, and nothing leaves the machine.

Extras: `make_searchable_pdf` adds an invisible text layer to scanned pages, and
`batch` turns a folder of documents into one .xlsx or .csv file.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import importlib.util
import io
import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from core.watchdog import Redactor

log = logging.getLogger("engine.ocr")

PDF_EXTS = {".pdf"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_EXTS = PDF_EXTS | IMAGE_EXTS
FORMATS = ("markdown", "json", "csv", "xlsx", "repair")

MIN_TEXT_CHARS = 25          # a text layer shorter than this is treated as "no text layer"
EMPTY_INK = 0.004            # share of dark pixels below which a page is blank
FIGURE_INK = 0.06            # a page this inked but with little text is a chart, diagram or screenshot
FIGURE_TEXT_COVER = 0.12
WEAK_LINE = 0.6              # a line below this confidence counts as unreadable
WEAK_SHARE = 0.35            # this share of weak lines suggests handwriting
MAX_BATCH_FILES = 500
MAX_PAGES = 400
MAX_CELL = 32000             # Excel cells hold at most 32,767 characters
LINE_RISK = re.compile(r"\d[\d\s-]{8,}\d|pass(?:word)?|pwd|\bpin\b|\bcvv\b|\botp\b|secret|token|api[\s_-]?key",
                       re.IGNORECASE)


class OcrError(RuntimeError):
    pass


class OcrUnavailable(OcrError):
    pass


# --- results --------------------------------------------------------------------
@dataclass
class OcrLine:
    text: str
    bbox: tuple[float, float, float, float]   # x0, y0, x1, y1 in the page's own units
    confidence: float | None = None


@dataclass
class PageResult:
    index: int
    width: float
    height: float
    source: str                     # text_layer | ocr | vision | empty
    text: str
    lines: list[OcrLine] = field(default_factory=list)
    confidence: float | None = None
    needs_vision: bool = False
    reason: str = ""                # low_confidence | handwriting | figure | unreadable
    vision_text: str | None = None
    vision_by: str | None = None

    @property
    def final_text(self) -> str:
        return self.vision_text if self.vision_text else self.text

    def to_dict(self, *, lines: bool = False) -> dict[str, Any]:
        out = {k: v for k, v in asdict(self).items() if k != "lines"}
        out["final_text"] = self.final_text
        out["line_count"] = len(self.lines)
        if lines:
            out["lines"] = [asdict(line) for line in self.lines]
        return out


@dataclass
class DocumentResult:
    path: str
    kind: str                       # pdf | image
    backend: str | None
    pages: list[PageResult]
    elapsed_ms: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n\n".join(p.final_text for p in self.pages if p.final_text.strip())

    @property
    def flagged(self) -> list[PageResult]:
        return [p for p in self.pages if p.needs_vision and not p.vision_text]

    def summary(self) -> dict[str, Any]:
        scores = [p.confidence for p in self.pages if p.confidence is not None]
        return {
            "pages": len(self.pages),
            "text_layer": sum(p.source == "text_layer" for p in self.pages),
            "ocr": sum(p.source == "ocr" for p in self.pages),
            "vision": sum(p.source == "vision" for p in self.pages),
            "empty": sum(p.source == "empty" for p in self.pages),
            "needs_review": len(self.flagged),
            "confidence": round(sum(scores) / len(scores), 3) if scores else None,
            "chars": len(self.text),
        }

    def to_dict(self, *, lines: bool = False) -> dict[str, Any]:
        return {"path": self.path, "kind": self.kind, "backend": self.backend, "elapsed_ms": self.elapsed_ms,
                "notes": self.notes, "summary": self.summary(), "text": self.text,
                "pages": [p.to_dict(lines=lines) for p in self.pages]}


# --- OCR backends ---------------------------------------------------------------
class OcrBackend(Protocol):
    name: str

    def recognize(self, image: bytes) -> list[OcrLine]:
        """OCR one encoded image (PNG/JPEG/...). Boxes are in the image's pixels."""


def _box(points: Any) -> tuple[float, float, float, float]:
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


RAPIDOCR_STAGES = ("ch_ppocr_v3_det", "ch_ppocr_v2_cls", "ch_ppocr_v3_rec")


def _package_rapidocr_stages(rapidocr_cls: Any) -> None:
    """rapidocr-onnxruntime 1.x loads its stages by bare name ("ch_ppocr_v3_det") after putting its
    own folder on sys.path. A compiled engine.exe has no such folder, so load the packaged copies
    ("rapidocr_onnxruntime.ch_ppocr_v3_det") instead, and register them under the bare names too.
    Harmless when running from source: the packaged copy is the same code."""
    import sys

    def init_module(module_name: str, class_name: str) -> Any:
        if module_name in RAPIDOCR_STAGES:
            module = importlib.import_module(f"rapidocr_onnxruntime.{module_name}")
            sys.modules.setdefault(module_name, module)
        else:
            module = importlib.import_module(module_name)
        return getattr(module, class_name)

    if hasattr(rapidocr_cls, "init_module"):
        rapidocr_cls.init_module = staticmethod(init_module)


class RapidOcrBackend:
    """RapidOCR on ONNX Runtime (CPU, ~15 MB of models, no deep-learning framework)."""

    name = "rapidocr"

    def __init__(self) -> None:
        self._engine: Any = None
        self._lock = threading.Lock()

    @staticmethod
    def available() -> bool:
        return bool(importlib.util.find_spec("rapidocr_onnxruntime") or importlib.util.find_spec("rapidocr"))

    def _load(self) -> Any:
        if self._engine is None:
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
                _package_rapidocr_stages(RapidOCR)
            except ImportError:
                try:
                    from rapidocr import RapidOCR  # type: ignore[import-not-found,no-redef]
                except ImportError as exc:
                    raise OcrUnavailable("RapidOCR is not installed (pip install rapidocr-onnxruntime)") from exc
            self._engine = RapidOCR()
        return self._engine

    def recognize(self, image: bytes) -> list[OcrLine]:
        with self._lock:
            result = self._load()(image)
        lines: list[OcrLine] = []
        if isinstance(result, tuple):                       # rapidocr-onnxruntime 1.x: (rows, timings)
            for row in result[0] or []:
                points, text, score = row[0], row[1], row[2]
                if str(text).strip():
                    lines.append(OcrLine(str(text), _box(points), float(score)))
        else:                                               # rapidocr 2.x/3.x: an output object
            boxes = getattr(result, "boxes", None)
            texts = getattr(result, "txts", None) or ()
            scores = getattr(result, "scores", None) or ()
            for i, text in enumerate(texts):
                if str(text).strip() and boxes is not None:
                    lines.append(OcrLine(str(text), _box(boxes[i]), float(scores[i]) if i < len(scores) else None))
        return lines


class WinRtOcrBackend:
    """Windows.Media.Ocr, built into Windows 10/11 (uses the installed language packs).
    WinRT gives no confidence score, so Stage 3 relies on the ink and coverage checks."""

    name = "winrt"

    @staticmethod
    def available() -> bool:
        return os.name == "nt" and bool(importlib.util.find_spec("winrt.windows.media.ocr"))

    def recognize(self, image: bytes) -> list[OcrLine]:
        return asyncio.run(self._recognize(image))

    @staticmethod
    async def _recognize(image: bytes) -> list[OcrLine]:
        from winrt.windows.graphics.imaging import BitmapDecoder  # type: ignore[import-not-found]
        from winrt.windows.media.ocr import OcrEngine  # type: ignore[import-not-found]
        from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream  # type: ignore

        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(image)
        await writer.store_async()
        writer.detach_stream()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            raise OcrUnavailable("Windows OCR has no language pack. Add one in Settings > Time & language.")
        result = await engine.recognize_async(bitmap)
        lines: list[OcrLine] = []
        for line in result.lines:
            rects = [w.bounding_rect for w in line.words]
            if not rects or not line.text.strip():
                continue
            lines.append(OcrLine(line.text, (min(r.x for r in rects), min(r.y for r in rects),
                                             max(r.x + r.width for r in rects), max(r.y + r.height for r in rects)),
                                 None))
        return lines


def detect_backend(prefer: str = "auto") -> OcrBackend:
    """auto prefers RapidOCR (it reports confidence, which drives Stage 3), then Windows OCR."""
    order = {"rapidocr": [RapidOcrBackend], "winrt": [WinRtOcrBackend]}.get(prefer, [RapidOcrBackend, WinRtOcrBackend])
    for cls in order:
        if cls.available():
            return cls()
    raise OcrUnavailable("No OCR engine is installed. Install rapidocr-onnxruntime, or on Windows the "
                         "winrt-Windows.Media.Ocr packages (see BUILD_WINDOWS.md).")


def backends_status() -> dict[str, bool]:
    return {"rapidocr": RapidOcrBackend.available(), "winrt": WinRtOcrBackend.available()}


# --- page grading ---------------------------------------------------------------
_DARK = bytes(1 if i < 200 else 0 for i in range(256))


def ink_ratio(gray: bytes) -> float:
    """Share of dark pixels in 8-bit grayscale samples."""
    if not gray:
        return 0.0
    return gray.translate(_DARK).count(1) / len(gray)


def _usable_text_layer(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < MIN_TEXT_CHARS:
        return False
    bad = stripped.count("�") + sum(1 for ch in stripped if ord(ch) < 32 and ch not in "\n\r\t")
    return bad / len(stripped) < 0.05


def grade(lines: list[OcrLine], *, ink: float, area: float, low_confidence: float) -> tuple[float | None, bool, str]:
    """(confidence, needs_vision, reason) for one OCR'd page."""
    if not lines:
        return None, ink > EMPTY_INK * 3, "unreadable" if ink > EMPTY_INK * 3 else ""
    scored = [(ln.confidence, max(1, len(ln.text))) for ln in lines if ln.confidence is not None]
    confidence = None
    if scored:
        confidence = round(sum(c * w for c, w in scored) / sum(w for _, w in scored), 3)
        weak = sum(1 for c, _ in scored if c < WEAK_LINE) / len(scored)
        if weak > WEAK_SHARE:
            return confidence, True, "handwriting"
        if confidence < low_confidence:
            return confidence, True, "low_confidence"
    cover = sum(max(0.0, (b[2] - b[0]) * (b[3] - b[1])) for b in (ln.bbox for ln in lines)) / max(area, 1.0)
    if ink > FIGURE_INK and cover < FIGURE_TEXT_COVER:
        return confidence, True, "figure"
    return confidence, False, ""


def _join(lines: list[OcrLine]) -> str:
    """Lines in reading order: top to bottom, left to right within a row."""
    if not lines:
        return ""
    ordered = sorted(lines, key=lambda ln: ((ln.bbox[1] + ln.bbox[3]) / 2, ln.bbox[0]))
    rows: list[list[OcrLine]] = []
    for ln in ordered:
        mid = (ln.bbox[1] + ln.bbox[3]) / 2
        height = max(1.0, ln.bbox[3] - ln.bbox[1])
        if rows:
            last = rows[-1][-1]
            if abs(mid - (last.bbox[1] + last.bbox[3]) / 2) < height * 0.5:
                rows[-1].append(ln)
                continue
        rows.append([ln])
    return "\n".join("  ".join(x.text for x in sorted(row, key=lambda ln: ln.bbox[0])) for row in rows)


def _scale(lines: list[OcrLine], factor: float) -> list[OcrLine]:
    return [OcrLine(ln.text, tuple(v * factor for v in ln.bbox), ln.confidence) for ln in lines]  # type: ignore[arg-type]


def _pymupdf():
    try:
        import pymupdf  # type: ignore[import-not-found]
    except ImportError:
        try:
            import fitz as pymupdf  # type: ignore[import-not-found,no-redef]
        except ImportError as exc:
            raise OcrUnavailable("PyMuPDF is not installed (pip install pymupdf)") from exc
    return pymupdf


def _png_from_image(data: bytes) -> bytes:
    """Re-encode an image that MuPDF cannot read (e.g. some WebP files) as PNG through Pillow."""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError as exc:
        raise OcrError("This image format needs Pillow (pip install pillow)") from exc
    with Image.open(io.BytesIO(data)) as img:
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()


# --- the pipeline ---------------------------------------------------------------
Vision = Callable[[bytes, str], Awaitable[str]]
Approve = Callable[[str, dict[str, Any]], Awaitable[bool]]
Emit = Callable[[dict[str, Any]], Awaitable[None]]

STRUCTURE_PROMPTS = {
    "markdown": "Rewrite the OCR text below as clean Markdown. Keep headings, lists and tables (as Markdown tables).",
    "json": "Turn the OCR text below into one JSON object or array that captures its fields, line items and "
            "totals. Use clear snake_case keys.",
    "csv": "Turn the tabular data in the OCR text below into CSV with a header row. One record per row.",
    "repair": "Fix OCR mistakes in the text below (broken words, wrong characters, joined lines) without "
              "changing its meaning or layout.",
}
STRUCTURE_RULES = ("Rules: copy every number, date, name and amount exactly as written; never invent values; write "
                   "[?] where text is unreadable; keep [REDACTED_SECRET_n] marks as they are. After your thinking, "
                   "reply with only the result, no commentary and no code fence.")
VISION_PROMPT = ("Transcribe every piece of text in this page image, in reading order, as Markdown. For handwriting "
                 "give your best reading and write [?] for words you cannot read. Describe charts and diagrams with "
                 "a short title and their data as a Markdown table or bullet list. Black boxes are hidden on purpose: "
                 "write [REDACTED_SECRET] for them. Reply with the Markdown only.")


class OcrPipeline:
    def __init__(
        self,
        *,
        settings: Callable[[], dict[str, Any]],
        llm: Any = None,                       # LlmLifecycle (Stage 2)
        vision_cloud: Vision | None = None,     # Stage 3 through a cloud vision worker
        vision_local: Vision | None = None,     # Stage 3 through a local --mmproj model
        approve: Approve | None = None,         # asks the user before page images go to the cloud
        emit: Emit | None = None,
        backend_factory: Callable[[str], OcrBackend] = detect_backend,
        redactor: Redactor | None = None,
    ):
        self._settings = settings
        self.llm = llm
        self.vision_cloud = vision_cloud
        self.vision_local = vision_local
        self.approve = approve
        self.emit = emit
        self._backend_factory = backend_factory
        self._backend: OcrBackend | None = None
        self._backend_pref: str | None = None
        self.redactor = redactor or Redactor()

    # --- settings & backend ---------------------------------------------------
    def _cfg(self) -> dict[str, Any]:
        s = self._settings() or {}
        return {
            "backend": s.get("ocr_backend", "auto"),
            "dpi": int(s.get("ocr_dpi", 200)),
            "low_confidence": float(s.get("ocr_low_confidence", 0.75)),
            "cloud_vision": s.get("ocr_cloud_vision", "ask"),
            "max_vision_pages": int(s.get("ocr_max_vision_pages", 8)),
            "offline_only": bool(s.get("ocr_offline_only", False)),
            "ctx": int(s.get("llm_ctx_size") or 2048),
        }

    def backend(self) -> OcrBackend:
        pref = self._cfg()["backend"]
        if self._backend is None or self._backend_pref != pref:
            self._backend, self._backend_pref = self._backend_factory(pref), pref
        return self._backend

    def status(self) -> dict[str, Any]:
        cfg = self._cfg()
        llm_ok = self.llm.available()[0] if self.llm is not None else False
        local_vlm = self.vision_local is not None and getattr(self.vision_local, "available", lambda: True)()
        return {"backends": backends_status(), "pymupdf": bool(importlib.util.find_spec("pymupdf") or
                                                                 importlib.util.find_spec("fitz")),
                "openpyxl": bool(importlib.util.find_spec("openpyxl")), "structure_ready": llm_ok,
                "cloud_vision": cfg["cloud_vision"] if self.vision_cloud is not None and getattr(
                    self.vision_cloud, "available", lambda: True)() else "unavailable",
                "local_vision": bool(local_vlm), "offline_only": cfg["offline_only"], "formats": list(FORMATS)}

    async def _progress(self, **event: Any) -> None:
        if self.emit:
            await self.emit({"type": "ocr.progress", **event})

    # --- Stage 1 --------------------------------------------------------------
    def extract(self, path: str | Path, *, ocr_all: bool = False) -> DocumentResult:
        """Stage 1 for one file. `ocr_all` OCRs PDF pages even when they have a text layer."""
        path = Path(path)
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise OcrError(f"{path.name}: unsupported file type (PDF or image only)")
        if not path.is_file():
            raise OcrError(f"{path} does not exist")
        started = time.monotonic()
        result = self._extract_pdf(path, ocr_all) if ext in PDF_EXTS else self._extract_image(path)
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result

    def _ocr_page_image(self, png: bytes, gray_small: bytes, width: float, height: float, factor: float,
                        index: int, cfg: dict[str, Any]) -> PageResult:
        ink = ink_ratio(gray_small)
        if ink < EMPTY_INK:
            return PageResult(index, width, height, "empty", "", confidence=None)
        lines = _scale(self.backend().recognize(png), factor)
        confidence, needs, reason = grade(lines, ink=ink, area=width * height, low_confidence=cfg["low_confidence"])
        return PageResult(index, width, height, "ocr", _join(lines), lines, confidence, needs, reason)

    def _extract_pdf(self, path: Path, ocr_all: bool) -> DocumentResult:
        pymupdf = _pymupdf()
        cfg = self._cfg()
        pages: list[PageResult] = []
        backend_name: str | None = None
        notes: list[str] = []
        with pymupdf.open(path) as doc:
            if doc.needs_pass:
                raise OcrError(f"{path.name} is password protected")
            if doc.page_count > MAX_PAGES:
                notes.append(f"Only the first {MAX_PAGES} of {doc.page_count} pages were read.")
            for page in doc.pages(0, min(doc.page_count, MAX_PAGES)):
                rect = page.rect
                text = page.get_text("text")
                if not ocr_all and _usable_text_layer(text):
                    pages.append(PageResult(page.number, rect.width, rect.height, "text_layer", text.strip(),
                                            confidence=1.0))
                    continue
                pix = page.get_pixmap(dpi=cfg["dpi"])
                small = page.get_pixmap(dpi=36, colorspace=pymupdf.csGRAY)
                backend = self.backend()
                backend_name = backend.name
                result = self._ocr_page_image(pix.tobytes("png"), small.samples, rect.width, rect.height,
                                              72.0 / cfg["dpi"], page.number, cfg)
                # Boxes are in the rendered (rotated) page; store them in unrotated page space.
                if page.rotation:
                    m = page.derotation_matrix
                    for ln in result.lines:
                        r = pymupdf.Rect(ln.bbox) * m
                        ln.bbox = (r.x0, r.y0, r.x1, r.y1)
                pages.append(result)
        return DocumentResult(str(path), "pdf", backend_name, pages, notes=notes)

    def _extract_image(self, path: Path) -> DocumentResult:
        pymupdf = _pymupdf()
        cfg = self._cfg()
        data = path.read_bytes()
        try:
            pix = pymupdf.Pixmap(data)
        except Exception:  # noqa: BLE001 - MuPDF raises its own error types for unreadable images
            data = _png_from_image(data)
            pix = pymupdf.Pixmap(data)
        if pix.alpha:
            pix = pymupdf.Pixmap(pix, 0)
        if pix.colorspace is not None and pix.colorspace.n not in (1, 3):
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)       # CMYK and friends
        gray = pymupdf.Pixmap(pymupdf.csGRAY, pix)
        step = max(1, int(max(gray.width, gray.height) / 400))
        if step > 1:
            gray.shrink(int(step).bit_length() - 1)
        backend = self.backend()
        page = self._ocr_page_image(pix.tobytes("png"), gray.samples, float(pix.width), float(pix.height), 1.0, 0, cfg)
        return DocumentResult(str(path), "image", backend.name, [page])

    # --- Stage 2 --------------------------------------------------------------
    def _chunks(self, text: str) -> list[str]:
        ctx = self._cfg()["ctx"]
        size = max(1200, (ctx - 450 - ctx // 3) * 3)
        parts: list[str] = []
        buf = ""
        for block in re.split(r"\n{2,}", text):
            while len(block) > size:
                cut = block.rfind("\n", 0, size)
                cut = cut if cut > size // 2 else size
                if buf:
                    parts.append(buf)
                    buf = ""
                parts.append(block[:cut])
                block = block[cut:].lstrip("\n")
            if len(buf) + len(block) + 2 > size and buf:
                parts.append(buf)
                buf = ""
            buf = f"{buf}\n\n{block}" if buf else block
        if buf.strip():
            parts.append(buf)
        return parts

    async def structure(self, text: str, fmt: str, *, instructions: str = "") -> dict[str, Any]:
        """Stage 2: structure or repair text with the local model (Mode A). Local only."""
        if fmt not in FORMATS:
            raise OcrError(f"format must be one of {', '.join(FORMATS)}")
        if not text.strip():
            raise OcrError("There is no text to structure")
        if self.llm is None or not self.llm.available()[0]:
            raise OcrUnavailable("Structuring needs the local model. Download it in Setup, then try again.")
        task = STRUCTURE_PROMPTS["csv" if fmt == "xlsx" else fmt]
        extra = f"\nExtra instructions from the user: {instructions.strip()[:500]}" if instructions.strip() else ""
        chunks = self._chunks(text)
        outputs: list[str] = []
        thinking: list[dict] = []
        usage = {"input_tokens": 0, "output_tokens": 0}
        max_tokens = max(512, self._cfg()["ctx"] // 3)
        await self.llm.acquire()            # keep one model load for every chunk
        try:
            for i, chunk in enumerate(chunks):
                await self._progress(stage="structure", part=i + 1, parts=len(chunks))
                part = f" (part {i + 1} of {len(chunks)})" if len(chunks) > 1 else ""
                reply = await self.llm.reason(f"{task}{extra}\n{STRUCTURE_RULES}\n\nOCR text{part}:\n{chunk}",
                                              max_tokens=max_tokens)
                outputs.append(_strip_fence(reply["answer"]))
                thinking.append(reply.get("sections") or {})
                for key in usage:
                    usage[key] += int((reply.get("usage") or {}).get(key, 0))
        finally:
            await self.llm.release()
        content = _merge(outputs, "csv" if fmt == "xlsx" else fmt)
        return {"format": fmt, "content": content, "parts": len(chunks), "thinking": thinking, "usage": usage}

    # --- Stage 3 --------------------------------------------------------------
    def _page_image(self, path: Path, page: PageResult) -> bytes:
        pymupdf = _pymupdf()
        if path.suffix.lower() in IMAGE_EXTS:
            data = path.read_bytes()
            try:
                pix = pymupdf.Pixmap(data)
            except Exception:  # noqa: BLE001
                pix = pymupdf.Pixmap(_png_from_image(data))
            if pix.alpha:
                pix = pymupdf.Pixmap(pix, 0)
            doc = pymupdf.open()
            pg = doc.new_page(width=pix.width, height=pix.height)
            pg.insert_image(pg.rect, pixmap=pix)
        else:
            doc = pymupdf.open(path)
            pg = doc[page.index]
        try:
            mask_rects = self._sensitive_rects(page)
            for r in mask_rects:          # boxes are already in unrotated page space
                pg.draw_rect(pymupdf.Rect(r), color=(0, 0, 0), fill=(0, 0, 0), overlay=True)
            long_side = max(pg.rect.width, pg.rect.height)
            zoom = min(2.0, 1600.0 / max(long_side, 1.0))
            return pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")
        finally:
            doc.close()

    def _sensitive_rects(self, page: PageResult) -> list[tuple[float, float, float, float]]:
        """Boxes of OCR lines that hold a secret, PII or a long number, padded a little."""
        rects = []
        for ln in page.lines:
            red = self.redactor.redact(ln.text)
            if red.mapping or LINE_RISK.search(ln.text):
                x0, y0, x1, y1 = ln.bbox
                pad = max(1.0, (y1 - y0) * 0.15)
                rects.append((x0 - pad, y0 - pad, x1 + pad, y1 + pad))
        return rects

    def _vision_route(self, cfg: dict[str, Any], *, offline: bool) -> tuple[str, Vision] | None:
        local_ok = self.vision_local is not None and getattr(self.vision_local, "available", lambda: True)()
        if offline or cfg["offline_only"]:
            return ("local", self.vision_local) if local_ok else None  # type: ignore[return-value]
        cloud_ok = self.vision_cloud is not None and getattr(self.vision_cloud, "available", lambda: True)()
        if cloud_ok and cfg["cloud_vision"] != "never":
            return "cloud", self.vision_cloud  # type: ignore[return-value]
        return ("local", self.vision_local) if local_ok else None  # type: ignore[return-value]

    async def escalate(self, path: str | Path, result: DocumentResult, *, offline: bool = False,
                       interactive: bool = True) -> DocumentResult:
        """Stage 3: send flagged pages to a vision model. Non-interactive callers (background
        indexing) never ask, so pages are only sent when cloud vision is set to "always"."""
        path = Path(path)
        flagged = result.flagged
        if not flagged:
            return result
        cfg = self._cfg()
        route = self._vision_route(cfg, offline=offline)
        if route is None:
            result.notes.append(f"{len(flagged)} page(s) need a closer look, but no vision model is available"
                                + (" offline." if offline or cfg["offline_only"] else "."))
            return result
        where, vision = route
        limit = cfg["max_vision_pages"]
        if len(flagged) > limit:
            result.notes.append(f"Only the first {limit} of {len(flagged)} flagged pages were sent for a closer look.")
            flagged = flagged[:limit]
        if not flagged:
            return result
        if where == "cloud" and cfg["cloud_vision"] == "ask":
            if not interactive or self.approve is None:
                result.notes.append(f"{len(flagged)} page(s) need a closer look. Run OCR from the app to send them "
                                    "to a vision model, or set cloud vision to Always.")
                return result
            detail = {"file": path.name, "pages": [p.index + 1 for p in flagged],
                      "reasons": sorted({p.reason for p in flagged}),
                      "masked": "Lines with secrets, ID numbers or long numbers are blacked out first."}
            if not await self.approve(f"Send {len(flagged)} page image(s) of {path.name} to the cloud vision model?",
                                      detail):
                result.notes.append("Cloud vision was declined, so the OCR text is kept as is.")
                return result
        for n, page in enumerate(flagged, 1):
            await self._progress(stage="vision", file=path.name, page=page.index + 1, done=n - 1, total=len(flagged))
            image = await asyncio.to_thread(self._page_image, path, page)
            hint = self.redactor.redact(page.text[:4000]) if page.text else None
            prompt = VISION_PROMPT
            if hint and hint.text.strip():
                prompt += f"\n\nLocal OCR read this, which may be wrong:\n{hint.text}"
            try:
                answer = await vision(image, prompt)
            except Exception as exc:  # noqa: BLE001 - a failed page keeps its OCR text
                log.warning("vision failed on %s page %s: %s", path.name, page.index + 1, exc)
                result.notes.append(f"Page {page.index + 1}: the vision model failed ({exc}).")
                continue
            answer = _strip_fence(answer)
            if hint and hint.mapping:
                answer = Redactor.unredact(answer, hint.mapping)   # put locally known values back
            if answer.strip():
                page.vision_text, page.vision_by, page.source = answer.strip(), where, "vision"
        await self._progress(stage="vision", file=path.name, done=len(flagged), total=len(flagged))
        return result

    # --- the whole run ----------------------------------------------------------
    async def run(self, path: str | Path, *, fmt: str | None = None, escalate: bool = True, offline: bool = False,
                  instructions: str = "", interactive: bool = True, ocr_all: bool = False) -> dict[str, Any]:
        path = Path(path)
        await self._progress(stage="extract", file=path.name)
        result = await asyncio.to_thread(self.extract, path, ocr_all=ocr_all)
        if escalate:
            result = await self.escalate(path, result, offline=offline, interactive=interactive)
        out = result.to_dict()
        if fmt:
            structured = await self.structure(result.text, fmt, instructions=instructions)
            if fmt == "xlsx":
                target = _unique(path.with_suffix(".xlsx"))
                await asyncio.to_thread(write_csv_as_xlsx, structured["content"], target, sheet=path.stem)
                structured["file"] = str(target)
            out["structured"] = structured
        await self._progress(stage="done", file=path.name)
        return out

    # --- searchable PDF -------------------------------------------------------
    def make_searchable_pdf(self, path: str | Path, result: DocumentResult | None = None,
                            out: str | Path | None = None) -> dict[str, Any]:
        """Write `<name>.searchable.pdf` next to the original (never over it), with an invisible
        text layer on every page that had none. Pages with a text layer are copied unchanged."""
        pymupdf = _pymupdf()
        path = Path(path)
        result = result or self.extract(path)
        target = Path(out) if out else _unique(path.with_name(f"{path.stem}.searchable.pdf"))
        if target.resolve() == path.resolve():
            raise OcrError("The searchable copy cannot replace the original file")
        if path.suffix.lower() in PDF_EXTS:
            doc = pymupdf.open(path)
        else:
            data = path.read_bytes()
            try:
                pix = pymupdf.Pixmap(data)
            except Exception:  # noqa: BLE001
                pix = pymupdf.Pixmap(_png_from_image(data))
            if pix.alpha:
                pix = pymupdf.Pixmap(pix, 0)
            doc = pymupdf.open()
            page = doc.new_page(width=pix.width * 0.75, height=pix.height * 0.75)   # 96 dpi image -> points
            page.insert_image(page.rect, pixmap=pix)
            result = DocumentResult(result.path, result.kind, result.backend,
                                    [_rescaled(p, 0.75) for p in result.pages], result.elapsed_ms, result.notes)
        added = 0
        try:
            for pr in result.pages:
                if pr.source not in ("ocr", "vision") or not pr.lines:
                    continue
                page = doc[pr.index]
                added += _write_invisible(pymupdf, page, pr.lines)
            doc.save(target, garbage=3, deflate=True)
        finally:
            doc.close()
        return {"file": str(target), "pages": len(result.pages), "pages_with_new_text": sum(
            1 for p in result.pages if p.source in ("ocr", "vision") and p.lines), "lines": added}

    # --- batch ----------------------------------------------------------------
    async def batch(self, folder: str | Path, *, out_format: str = "xlsx", recursive: bool = False,
                    escalate: bool = False, searchable: bool = False) -> dict[str, Any]:
        folder = Path(folder)
        if not folder.is_dir():
            raise OcrError(f"{folder} is not a folder")
        if out_format not in ("xlsx", "csv"):
            raise OcrError("out_format must be xlsx or csv")
        pattern = folder.rglob("*") if recursive else folder.glob("*")
        files = sorted(p for p in pattern if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS
                       and not p.name.endswith(".searchable.pdf"))[:MAX_BATCH_FILES]
        docs: list[dict[str, Any]] = []
        pages: list[dict[str, Any]] = []
        for i, file in enumerate(files):
            await self._progress(stage="batch", file=file.name, done=i, total=len(files))
            try:
                result = await asyncio.to_thread(self.extract, file)
                if escalate:
                    result = await self.escalate(file, result, interactive=False)
                if searchable and any(p.source in ("ocr", "vision") for p in result.pages):
                    await asyncio.to_thread(self.make_searchable_pdf, file, result)
            except OcrError as exc:
                docs.append({"file": str(file.relative_to(folder)), "status": "error", "error": str(exc)})
                continue
            s = result.summary()
            docs.append({"file": str(file.relative_to(folder)), "status": "ok", **s,
                         "notes": " ".join(result.notes), "text": result.text})
            for p in result.pages:
                pages.append({"file": str(file.relative_to(folder)), "page": p.index + 1, "source": p.source,
                              "confidence": p.confidence, "needs_review": p.needs_vision and not p.vision_text,
                              "reason": p.reason, "text": p.final_text})
        await self._progress(stage="batch", done=len(files), total=len(files))
        name = f"sutra-ocr-{time.strftime('%Y%m%d-%H%M%S')}"
        target = _unique(folder / f"{name}.{out_format}")
        if out_format == "xlsx":
            await asyncio.to_thread(write_tables_xlsx, target, {
                "Documents": (["file", "status", "pages", "text_layer", "ocr", "vision", "needs_review",
                               "confidence", "chars", "notes", "error", "text"], docs),
                "Pages": (["file", "page", "source", "confidence", "needs_review", "reason", "text"], pages)})
        else:
            await asyncio.to_thread(write_csv_file, target, ["file", "page", "source", "confidence", "needs_review",
                                                             "reason", "text"], pages)
        return {"file": str(target), "files": len(files), "errors": sum(d["status"] == "error" for d in docs),
                "pages": len(pages), "needs_review": sum(1 for p in pages if p["needs_review"])}


# --- helpers ----------------------------------------------------------------------
def _strip_fence(text: str) -> str:
    text = text.strip()
    m = re.match(r"^```[\w-]*\n(.*?)\n?```$", text, re.DOTALL)
    return m.group(1).strip() if m else text


def _merge(outputs: list[str], fmt: str) -> str:
    outputs = [o for o in outputs if o.strip()]
    if not outputs:
        return ""
    if fmt == "csv":
        header = outputs[0].splitlines()[0]
        rows = [outputs[0].strip()]
        for o in outputs[1:]:
            lines = o.strip().splitlines()
            rows.append("\n".join(lines[1:] if lines and lines[0].strip() == header.strip() else lines))
        return "\n".join(r for r in rows if r)
    if fmt == "json":
        parsed = []
        for o in outputs:
            try:
                parsed.append(json.loads(o))
            except ValueError:
                from core.llm_lifecycle import extract_json
                try:
                    parsed.append(extract_json(o))
                except ValueError:
                    parsed.append({"unparsed": o})
        merged: Any = parsed[0] if len(parsed) == 1 else parsed
        return json.dumps(merged, indent=2, ensure_ascii=False)
    return "\n\n".join(outputs)


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for n in range(2, 1000):
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise OcrError(f"Too many files named like {path.name}")


def _rescaled(page: PageResult, f: float) -> PageResult:
    return PageResult(page.index, page.width * f, page.height * f, page.source, page.text, _scale(page.lines, f),
                      page.confidence, page.needs_vision, page.reason, page.vision_text, page.vision_by)


def _write_invisible(pymupdf: Any, page: Any, lines: list[OcrLine]) -> int:
    """Invisible (render mode 3) text placed over each OCR line, sized to its box, so the
    page can be searched, selected and copied while it looks exactly the same."""
    latin = pymupdf.Font("helv")
    wide: Any = None
    writer = pymupdf.TextWriter(page.rect)
    count = 0
    for ln in lines:
        text = ln.text.strip()
        if not text:
            continue
        x0, y0, x1, y1 = ln.bbox
        height, width = max(1.0, y1 - y0), max(1.0, x1 - x0)
        try:
            text.encode("latin-1")
            font = latin
        except UnicodeEncodeError:
            wide = wide or pymupdf.Font("cjk")
            font = wide
        size = height * 0.8
        natural = font.text_length(text, fontsize=size)
        if natural > 0:
            size = max(1.0, min(size, size * width / natural))
        writer.append((x0, y1 - height * 0.2), text, font=font, fontsize=size)
        count += 1
    if count:
        writer.write_text(page, render_mode=3, morph=None)
    return count


def _cell(value: Any) -> Any:
    if isinstance(value, str):
        return value[:MAX_CELL]
    return value


def write_tables_xlsx(target: Path, sheets: dict[str, tuple[list[str], list[dict[str, Any]]]]) -> None:
    try:
        from openpyxl import Workbook  # type: ignore[import-not-found]
        from openpyxl.styles import Font  # type: ignore[import-not-found]
    except ImportError as exc:
        raise OcrUnavailable("Excel output needs openpyxl (pip install openpyxl)") from exc
    wb = Workbook()
    wb.remove(wb.active)
    for title, (columns, rows) in sheets.items():
        ws = wb.create_sheet(title[:31])
        ws.append(columns)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r, row in enumerate(rows, start=2):
            for col, key in enumerate(columns, start=1):
                cell = ws.cell(row=r, column=col)
                cell.value = _cell(row.get(key))
                if isinstance(cell.value, str):
                    cell.data_type = "s"     # never let OCR text become a formula
        ws.freeze_panes = "A2"
        for col, key in enumerate(columns, start=1):
            ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = 60 if key == "text" else 16
    wb.save(target)


def write_csv_as_xlsx(content: str, target: Path, *, sheet: str = "Data") -> None:
    rows = list(csv.reader(io.StringIO(content)))
    if not rows:
        raise OcrError("The model returned no CSV rows")
    header, body = rows[0], rows[1:]
    keys = [h or f"column_{i + 1}" for i, h in enumerate(header)]
    write_tables_xlsx(target, {sheet or "Data": (keys, [dict(zip(keys, r)) for r in body])})


def _csv_safe(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value          # stop spreadsheet formula injection
    return value


def write_csv_file(target: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    with open(target, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([_csv_safe(row.get(c, "")) for c in columns])


def image_part(png: bytes) -> dict[str, str]:
    return {"type": "image", "mime": "image/png", "data": base64.b64encode(png).decode()}
