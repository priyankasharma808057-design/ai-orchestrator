"""Resumable HTTP downloads with live progress and SHA-256 verification.

A download streams into `<name>.part`. If it stops (Wi-Fi drop, app closed), the
next attempt sends `Range: bytes=<size>-` and appends. The finished file is only
renamed into place after its hash checks out, so a half-written model never loads.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import unquote, urlparse

import httpx

from core.fsio import move_with_retry

CHUNK = 1024 * 1024
PROGRESS_INTERVAL = 0.25  # seconds between progress events


class DownloadError(RuntimeError):
    pass


class DownloadCancelled(DownloadError):
    pass


@dataclass
class Progress:
    id: str
    url: str
    dest: str
    downloaded: int = 0
    total: int | None = None
    speed_bps: float = 0.0
    status: str = "starting"          # starting | downloading | verifying | done | failed | cancelled
    resumed_from: int = 0
    sha256: str | None = None
    error: str | None = None
    started_at: float = field(default_factory=time.time)

    @property
    def percent(self) -> float | None:
        if not self.total:
            return None
        return round(100.0 * self.downloaded / self.total, 1)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "url": self.url, "dest": self.dest, "downloaded": self.downloaded,
            "total": self.total, "percent": self.percent, "speed_mbps": round(self.speed_bps / 1_000_000, 2),
            "status": self.status, "resumed_from": self.resumed_from, "sha256": self.sha256, "error": self.error,
        }


ProgressCallback = Callable[[Progress], Awaitable[None]]


def filename_from_url(url: str, fallback: str = "download.bin") -> str:
    name = unquote(Path(urlparse(url).path).name)
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "._-+")
    return safe or fallback


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _total_from_headers(resp: httpx.Response, offset: int) -> int | None:
    content_range = resp.headers.get("content-range")  # bytes 100-999/1000
    if content_range and "/" in content_range:
        tail = content_range.rsplit("/", 1)[1].strip()
        if tail.isdigit():
            return int(tail)
    length = resp.headers.get("content-length")
    if length and length.isdigit():
        return int(length) + (offset if resp.status_code == 206 else 0)
    return None


async def download(
    url: str,
    dest: Path,
    *,
    download_id: str,
    expected_sha256: str | None = None,
    on_progress: ProgressCallback | None = None,
    cancel: asyncio.Event | None = None,
    client: httpx.AsyncClient | None = None,
    max_retries: int = 5,
) -> Progress:
    """Download url to dest, resuming from dest.part. Raises DownloadError on failure."""
    if urlparse(url).scheme not in ("http", "https"):
        raise DownloadError("Only http and https links can be downloaded")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    progress = Progress(id=download_id, url=url, dest=str(dest))
    expected = expected_sha256.lower().strip() if expected_sha256 else None

    async def emit() -> None:
        if on_progress:
            await on_progress(progress)

    own_client = client is None
    client = client or httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=60.0))
    try:
        attempt = 0
        while True:
            if cancel and cancel.is_set():
                progress.status = "cancelled"
                await emit()
                raise DownloadCancelled("Download cancelled")
            offset = part.stat().st_size if part.exists() else 0
            progress.resumed_from = offset
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            try:
                async with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code == 416 and offset:
                        # Server says our .part already covers the file.
                        progress.total = offset
                        progress.downloaded = offset
                        break
                    if resp.status_code not in (200, 206):
                        raise DownloadError(f"Server answered HTTP {resp.status_code}")
                    if resp.status_code == 200 and offset:
                        offset = 0  # server ignored Range: start over
                    progress.total = _total_from_headers(resp, offset)
                    progress.downloaded = offset
                    progress.status = "downloading"
                    await emit()
                    mode = "ab" if offset else "wb"
                    window_start, window_bytes, last_emit = time.monotonic(), 0, 0.0
                    with open(part, mode) as out:
                        async for chunk in resp.aiter_bytes():  # yield as received so a drop loses nothing
                            if cancel and cancel.is_set():
                                out.flush()
                                progress.status = "cancelled"
                                await emit()
                                raise DownloadCancelled("Download cancelled")
                            out.write(chunk)
                            progress.downloaded += len(chunk)
                            window_bytes += len(chunk)
                            now = time.monotonic()
                            if now - window_start >= 1.0:
                                progress.speed_bps = window_bytes / (now - window_start)
                                window_start, window_bytes = now, 0
                            if now - last_emit >= PROGRESS_INTERVAL:
                                last_emit = now
                                await emit()
                        out.flush()
                        os.fsync(out.fileno())
                if progress.total is not None and progress.downloaded < progress.total:
                    raise httpx.ReadError("Connection closed before the download finished")
                break
            except DownloadError:
                raise
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                attempt += 1
                if attempt > max_retries:
                    raise DownloadError(f"Download kept failing: {exc}") from exc
                progress.status = "downloading"
                progress.error = f"Connection problem, retrying ({attempt}/{max_retries})"
                await emit()
                await asyncio.sleep(min(30.0, 1.5 ** attempt))
                progress.error = None

        progress.status = "verifying"
        await emit()
        digest = await asyncio.to_thread(sha256_file, part)
        progress.sha256 = digest
        if expected and digest != expected:
            part.unlink(missing_ok=True)
            raise DownloadError(
                f"Checksum mismatch: expected {expected[:12]}…, got {digest[:12]}…. The file was removed; try again."
            )
        await asyncio.to_thread(move_with_retry, part, dest)
        progress.status = "done"
        progress.speed_bps = 0.0
        await emit()
        return progress
    except DownloadError as exc:
        if progress.status not in ("cancelled",):
            progress.status = "failed"
            progress.error = str(exc)
            await emit()
        raise
    finally:
        if own_client:
            await client.aclose()
