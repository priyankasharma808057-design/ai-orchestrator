"""RAG Vault: a local, offline search index over the user's documents.

* Sources are folders (or single files) the user adds. Indexing reads text files,
  Office .docx, HTML, PDFs and images; scanned PDFs and images go through Smart OCR
  Stage 1 first (and Stage 3 only if cloud vision is set to "always" or a local
  vision model is configured), so scans become searchable before chunking.
* Chunks live in SQLite next to everything else. Search is hybrid and fully local:
  BM25 keyword ranking (SQLite FTS5, or a built-in BM25 when FTS5 is missing) fused
  with a character-trigram vector similarity that tolerates OCR typos. No embedding
  model or vector database is needed.
* `ask()` answers a question from the top passages with the local model (Mode A),
  citing passages as [1], [2]...; without a local model it returns the passages.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import math
import os
import re
import time
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable

from db.database import Database
from tools.ocr_pipeline import SUPPORTED_EXTS as OCR_EXTS, OcrError, OcrPipeline

log = logging.getLogger("engine.rag")

TEXT_EXTS = {".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml", ".ini", ".log",
             ".py", ".js", ".jsx", ".ts", ".tsx", ".rs", ".go", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs",
             ".rb", ".php", ".sql", ".sh", ".ps1", ".xml"}
HTML_EXTS = {".html", ".htm"}
DOCX_EXTS = {".docx"}
INDEXABLE = TEXT_EXTS | HTML_EXTS | DOCX_EXTS | OCR_EXTS
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".next", ".cache"}
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES_PER_SOURCE = 20_000
OVERLAP = 150
RRF_K = 60
WORD = re.compile(r"\w+", re.UNICODE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rag_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    recursive INTEGER NOT NULL DEFAULT 1,
    watch INTEGER NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rag_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER REFERENCES rag_sources(id),
    path TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    sha1 TEXT NOT NULL,
    method TEXT NOT NULL,           -- text | text_layer | ocr | vision | mixed
    pages INTEGER NOT NULL DEFAULT 1,
    needs_review INTEGER NOT NULL DEFAULT 0,
    chunks INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    indexed_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rag_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES rag_documents(id),
    page INTEGER,
    ord INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_doc ON rag_chunks(doc_id);
"""

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class VaultIndexError(RuntimeError):
    pass


# --- text extraction ------------------------------------------------------------
def read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(enc)
            if "\x00" not in text:
                return text
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def html_to_text(text: str) -> str:
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr|section|article)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def docx_to_text(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise VaultIndexError(f"{path.name} is not a readable .docx file") from exc
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml)).strip()


# --- chunking & scoring ---------------------------------------------------------
def chunk_text(text: str, size: int) -> list[str]:
    """Split on paragraph boundaries into pieces of about `size` characters, overlapping a little."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    buf = ""
    for para in paragraphs:
        while len(para) > size:
            cut = para.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(para[:cut].strip())
            para = para[cut - min(OVERLAP, cut // 3):].strip()   # always moves forward
        if buf and len(buf) + len(para) + 2 > size:
            chunks.append(buf)
            tail = buf[-OVERLAP:]
            tail = tail[tail.find(" ") + 1:] if " " in tail else tail
            buf = f"{tail}\n\n{para}"
        else:
            buf = f"{buf}\n\n{para}" if buf else para
    if buf:
        chunks.append(buf)
    return chunks


def tokens(text: str) -> list[str]:
    return [t.lower() for t in WORD.findall(text) if len(t) > 1 or t.isdigit()]


def trigram_vector(text: str) -> Counter:
    norm = " " + re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip() + " "
    return Counter(norm[i:i + 3] for i in range(len(norm) - 2))


def cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    small, large = (a, b) if len(a) < len(b) else (b, a)
    dot = sum(v * large.get(k, 0) for k, v in small.items())
    if not dot:
        return 0.0
    return dot / (math.sqrt(sum(v * v for v in a.values())) * math.sqrt(sum(v * v for v in b.values())))


def bm25_rank(query: list[str], docs: list[tuple[int, str]], k1: float = 1.4, b: float = 0.75) -> list[tuple[int, float]]:
    """Plain BM25 for when SQLite has no FTS5."""
    tokenized = [(cid, tokens(text)) for cid, text in docs]
    n = len(tokenized) or 1
    avg = sum(len(t) for _, t in tokenized) / n or 1.0
    df: Counter = Counter()
    for _, toks in tokenized:
        df.update(set(toks))
    out = []
    terms = set(query)
    for cid, toks in tokenized:
        tf = Counter(toks)
        score = 0.0
        for term in terms:
            if term not in tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * tf[term] * (k1 + 1) / (tf[term] + k1 * (1 - b + b * len(toks) / avg))
        if score > 0:
            out.append((cid, score))
    return sorted(out, key=lambda x: -x[1])


def fts_query(text: str) -> str:
    terms = [t.replace('"', "") for t in tokens(text)][:24]
    return " OR ".join(f'"{t}"' for t in terms)


def snippet(text: str, query: list[str], width: int = 240) -> str:
    low = text.lower()
    hits = [low.find(t) for t in query if low.find(t) >= 0]
    start = max(0, min(hits) - width // 3) if hits else 0
    piece = text[start:start + width].strip()
    return ("..." if start else "") + re.sub(r"\s+", " ", piece) + ("..." if start + width < len(text) else "")


ANSWER_PROMPT = ("Answer the question using only the numbered passages below. Cite the passages you used like [1] "
                 "or [2][3]. If the passages do not contain the answer, say that plainly. Keep the answer short.")


class RagVault:
    def __init__(self, db: Database, ocr: OcrPipeline | None, *, settings: Callable[[], dict[str, Any]],
                 llm: Any = None, emit: Emit | None = None, protected: tuple[Path, ...] = ()):
        self.db, self.ocr, self.llm, self.emit = db, ocr, llm, emit
        self.protected = tuple(Path(p).resolve() for p in protected)
        self._settings = settings
        db.executescript(SCHEMA)
        try:
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts USING fts5(text, content='rag_chunks', "
                       "content_rowid='id', tokenize='unicode61 remove_diacritics 2')")
            self.fts = True
        except Exception:  # noqa: BLE001 - sqlite3.OperationalError when FTS5 is not compiled in
            self.fts = False
        self._lock = asyncio.Lock()
        self.indexing: dict[str, Any] | None = None

    # --- sources ----------------------------------------------------------------
    def sources(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT s.*, COUNT(d.id) AS documents, COALESCE(SUM(d.chunks), 0) AS chunks, "
                             "COALESCE(SUM(d.needs_review), 0) AS needs_review FROM rag_sources s "
                             "LEFT JOIN rag_documents d ON d.source_id = s.id GROUP BY s.id ORDER BY s.id")
        for r in rows:
            r["recursive"], r["watch"] = bool(r["recursive"]), bool(r["watch"])
            r["exists"] = Path(r["path"]).exists()
        return rows

    def add_source(self, path: str, *, recursive: bool = True, watch: bool = False) -> dict[str, Any]:
        p = Path(path).expanduser()
        if not p.is_absolute():
            raise VaultIndexError("Use a full folder or file path")
        if not p.exists():
            raise VaultIndexError(f"{p} does not exist")
        p = p.resolve()
        for guarded in self.protected:
            if p == guarded or guarded in p.parents:
                raise VaultIndexError("Sutra's own data folder cannot be indexed")
        self.db.execute("INSERT OR IGNORE INTO rag_sources(path, recursive, watch) VALUES(?, ?, ?)",
                        (str(p), int(recursive), int(watch)))
        self.db.execute("UPDATE rag_sources SET recursive = ?, watch = ? WHERE path = ?",
                        (int(recursive), int(watch), str(p)))
        row = self.db.query_one("SELECT * FROM rag_sources WHERE path = ?", (str(p),))
        assert row is not None
        return row

    def remove_source(self, source_id: int) -> None:
        for doc in self.db.query("SELECT id FROM rag_documents WHERE source_id = ?", (source_id,)):
            self._drop_doc(doc["id"])
        self.db.execute("DELETE FROM rag_sources WHERE id = ?", (source_id,))

    def documents(self, source_id: int | None = None, limit: int = 500) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rag_documents"
        params: tuple = ()
        if source_id is not None:
            sql += " WHERE source_id = ?"
            params = (source_id,)
        return self.db.query(sql + " ORDER BY indexed_at DESC LIMIT ?", params + (limit,))

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one("SELECT COUNT(*) AS docs, COALESCE(SUM(chunks), 0) AS chunks, "
                                "COALESCE(SUM(needs_review), 0) AS needs_review FROM rag_documents") or {}
        return {**row, "fts5": self.fts, "indexing": self.indexing}

    # --- indexing ---------------------------------------------------------------
    def _files(self, root: Path, recursive: bool) -> list[Path]:
        if root.is_file():
            return [root] if root.suffix.lower() in INDEXABLE else []
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
                           and Path(dirpath, d).resolve() not in self.protected]   # never Sutra's own data
            for name in filenames:
                p = Path(dirpath) / name
                if p.suffix.lower() in INDEXABLE and not name.endswith(".searchable.pdf"):
                    found.append(p)
                    if len(found) >= MAX_FILES_PER_SOURCE:
                        return found
            if not recursive:
                break
        return sorted(found)

    async def _extract(self, path: Path) -> tuple[list[tuple[int | None, str]], str, int, int, str]:
        """(pages as (page_no, text), method, page_count, needs_review, notes)."""
        ext = path.suffix.lower()
        if ext in OCR_EXTS:
            if self.ocr is None:
                raise VaultIndexError("OCR is not available")
            result = await asyncio.to_thread(self.ocr.extract, path)
            result = await self.ocr.escalate(path, result, interactive=False)
            methods = {p.source for p in result.pages if p.source != "empty"}
            method = methods.pop() if len(methods) == 1 else ("mixed" if methods else "empty")
            pages = [(p.index + 1, p.final_text) for p in result.pages if p.final_text.strip()]
            return pages, method, len(result.pages), len(result.flagged), " ".join(result.notes)
        if ext in DOCX_EXTS:
            return [(None, await asyncio.to_thread(docx_to_text, path))], "text", 1, 0, ""
        text = await asyncio.to_thread(read_text_file, path)
        if ext in HTML_EXTS:
            text = html_to_text(text)
        return [(None, text)], "text", 1, 0, ""

    def _drop_doc(self, doc_id: int) -> None:
        with self.db.transaction() as conn:
            if self.fts:
                for row in conn.execute("SELECT id, text FROM rag_chunks WHERE doc_id = ?", (doc_id,)).fetchall():
                    conn.execute("INSERT INTO rag_fts(rag_fts, rowid, text) VALUES('delete', ?, ?)", (row[0], row[1]))
            conn.execute("DELETE FROM rag_chunks WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM rag_documents WHERE id = ?", (doc_id,))

    async def index_file(self, path: Path, source_id: int | None, *, force: bool = False) -> str:
        """Index one file. Returns indexed | unchanged | skipped | error."""
        try:
            st = path.stat()
        except OSError:
            return "error"
        if st.st_size > MAX_FILE_BYTES:
            return "skipped"
        existing = self.db.query_one("SELECT id, size, mtime FROM rag_documents WHERE path = ?", (str(path),))
        if existing and not force and existing["size"] == st.st_size and abs(existing["mtime"] - st.st_mtime) < 1e-3:
            return "unchanged"
        sha1 = await asyncio.to_thread(lambda: hashlib.sha1(path.read_bytes()).hexdigest())
        try:
            pages, method, page_count, review, notes = await self._extract(path)
        except (OcrError, VaultIndexError, OSError, UnicodeError) as exc:
            log.info("cannot index %s: %s", path, exc)
            return "error"
        size = int(self._settings().get("rag_chunk_chars") or 1200)
        if existing:
            self._drop_doc(existing["id"])
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO rag_documents(source_id, path, size, mtime, sha1, method, pages, needs_review, notes) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (source_id, str(path), st.st_size, st.st_mtime, sha1, method, page_count, review, notes or None))
            doc_id = cur.lastrowid
            n = 0
            for page, text in pages:
                for piece in chunk_text(text, size):
                    c = conn.execute("INSERT INTO rag_chunks(doc_id, page, ord, text) VALUES(?, ?, ?, ?)",
                                     (doc_id, page, n, piece))
                    if self.fts:
                        conn.execute("INSERT INTO rag_fts(rowid, text) VALUES(?, ?)", (c.lastrowid, piece))
                    n += 1
            conn.execute("UPDATE rag_documents SET chunks = ? WHERE id = ?", (n, doc_id))
        return "indexed"

    async def index_source(self, source_id: int, *, force: bool = False) -> dict[str, int]:
        src = self.db.query_one("SELECT * FROM rag_sources WHERE id = ?", (source_id,))
        if src is None:
            raise VaultIndexError("No such source")
        root = Path(src["path"])
        async with self._lock:
            files = await asyncio.to_thread(self._files, root, bool(src["recursive"]))
            counts = Counter()
            self.indexing = {"source_id": source_id, "done": 0, "total": len(files)}
            try:
                for i, f in enumerate(files):
                    counts[await self.index_file(f, source_id, force=force)] += 1
                    self.indexing["done"] = i + 1
                    if self.emit and (i % 5 == 0 or i + 1 == len(files)):
                        await self.emit({"type": "rag.progress", "source_id": source_id, "done": i + 1,
                                         "total": len(files), "file": f.name})
                # Files that vanished since the last run leave the index.
                present = {str(f) for f in files}
                for doc in self.db.query("SELECT id, path FROM rag_documents WHERE source_id = ?", (source_id,)):
                    if doc["path"] not in present:
                        self._drop_doc(doc["id"])
                        counts["removed"] += 1
            finally:
                self.indexing = None
        if self.emit:
            await self.emit({"type": "rag.indexed", "source_id": source_id, **counts})
        return dict(counts)

    async def file_changed(self, path: Path) -> None:
        """Called by folder watchers: re-index one file, or drop it if it was deleted."""
        path = path.resolve()
        if path.exists():
            src = next((s for s in self.sources() if Path(s["path"]) == path or Path(s["path"]) in path.parents), None)
            if src and path.suffix.lower() in INDEXABLE:
                async with self._lock:
                    await self.index_file(path, src["id"])
        else:
            doc = self.db.query_one("SELECT id FROM rag_documents WHERE path = ?", (str(path),))
            if doc:
                self._drop_doc(doc["id"])

    # --- search -----------------------------------------------------------------
    def search(self, query: str, k: int = 8) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return []
        k = max(1, min(k, 50))
        terms = tokens(q)
        keyword: list[tuple[int, float]] = []
        if terms and self.fts:
            rows = self.db.query("SELECT rowid AS id, bm25(rag_fts) AS score FROM rag_fts WHERE rag_fts MATCH ? "
                                 "ORDER BY score LIMIT 200", (fts_query(q),))
            keyword = [(r["id"], -r["score"]) for r in rows]
        elif terms:
            rows = self.db.query("SELECT id, text FROM rag_chunks")
            keyword = bm25_rank(terms, [(r["id"], r["text"]) for r in rows])[:200]
        # Fuzzy pass: trigram vectors over the keyword hits plus, when they are few, a wider scan.
        candidates = {cid for cid, _ in keyword}
        if len(candidates) < k * 3:
            rows = self.db.query("SELECT id FROM rag_chunks ORDER BY id DESC LIMIT 5000")
            candidates |= {r["id"] for r in rows}
        texts = {}
        if candidates:
            ids = list(candidates)
            for i in range(0, len(ids), 900):
                part = ids[i:i + 900]
                for r in self.db.query(f"SELECT id, text FROM rag_chunks WHERE id IN ({','.join('?' * len(part))})",
                                       tuple(part)):
                    texts[r["id"]] = r["text"]
        qv = trigram_vector(q)
        fuzzy = sorted(((cid, cosine(qv, trigram_vector(t))) for cid, t in texts.items()), key=lambda x: -x[1])
        fuzzy = [(cid, s) for cid, s in fuzzy if s >= 0.12][:200]
        fused: dict[int, float] = {}
        for rank, (cid, _) in enumerate(keyword):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
        for rank, (cid, _) in enumerate(fuzzy):
            fused[cid] = fused.get(cid, 0.0) + 0.8 / (RRF_K + rank + 1)
        best = sorted(fused.items(), key=lambda x: -x[1])[:k]
        out = []
        for cid, score in best:
            row = self.db.query_one("SELECT c.id, c.page, c.text, d.path, d.method FROM rag_chunks c "
                                    "JOIN rag_documents d ON d.id = c.doc_id WHERE c.id = ?", (cid,))
            if row:
                out.append({**row, "score": round(score * 1000, 3), "snippet": snippet(row["text"], terms),
                            "name": Path(row["path"]).name})
        return out

    async def ask(self, question: str, k: int = 6) -> dict[str, Any]:
        hits = self.search(question, k)
        if not hits:
            return {"answer": None, "passages": [], "note": "Nothing in the vault matches that question."}
        if self.llm is None or not self.llm.available()[0]:
            return {"answer": None, "passages": hits, "note": "The local model is not installed, so here are the "
                                                             "best matching passages."}
        budget = max(1500, (int(self._settings().get("llm_ctx_size") or 2048) - 900) * 3)
        parts, used = [], 0
        for i, h in enumerate(hits, 1):
            piece = f"[{i}] {h['name']}" + (f" p.{h['page']}" if h.get("page") else "") + f"\n{h['text']}"
            if used + len(piece) > budget:
                break
            parts.append(piece)
            used += len(piece)
        started = time.monotonic()
        reply = await self.llm.reason(f"{ANSWER_PROMPT}\n\nQuestion: {question}\n\nPassages:\n\n" + "\n\n".join(parts),
                                      max_tokens=700)
        return {"answer": reply["answer"].strip(), "passages": hits[:len(parts)], "usage": reply.get("usage"),
                "elapsed_ms": int((time.monotonic() - started) * 1000)}
