"""Minimal GGUF header reader: just enough metadata to size --n-gpu-layers.

It reads the key/value section at the start of a .gguf file (never the weights)
and stops as soon as it has what it needs.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

GGUF_MAGIC = b"GGUF"

_SCALARS = {
    0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d",
}
_STRING, _ARRAY = 8, 9
_WANTED_SUFFIXES = (".block_count", ".context_length")


class GgufError(ValueError):
    pass


@dataclass(frozen=True)
class GgufInfo:
    version: int
    architecture: str | None
    block_count: int | None
    context_length: int | None
    name: str | None


def _read(f: BinaryIO, size: int) -> bytes:
    data = f.read(size)
    if len(data) != size:
        raise GgufError("Unexpected end of file in GGUF header")
    return data


def _u32(f: BinaryIO) -> int:
    return struct.unpack("<I", _read(f, 4))[0]


def _u64(f: BinaryIO) -> int:
    return struct.unpack("<Q", _read(f, 8))[0]


def _string(f: BinaryIO, wide: bool) -> str:
    length = _u64(f) if wide else _u32(f)
    if length > 64 * 1024 * 1024:
        raise GgufError("Implausible string length in GGUF header")
    return _read(f, length).decode("utf-8", errors="replace")


def _value(f: BinaryIO, vtype: int, wide: bool, keep: bool):
    if vtype in _SCALARS:
        fmt = _SCALARS[vtype]
        return struct.unpack(fmt, _read(f, struct.calcsize(fmt)))[0]
    if vtype == _STRING:
        return _string(f, wide)
    if vtype == _ARRAY:
        item_type = _u32(f)
        count = _u64(f) if wide else _u32(f)
        if item_type in _SCALARS:
            # Skip fixed-size arrays without decoding them.
            f.seek(struct.calcsize(_SCALARS[item_type]) * count, 1)
            return None
        for _ in range(count):
            _value(f, item_type, wide, keep=False)
        return None
    raise GgufError(f"Unknown GGUF value type {vtype}")


def read_info(path: Path) -> GgufInfo:
    with open(path, "rb") as f:
        if _read(f, 4) != GGUF_MAGIC:
            raise GgufError(f"{path.name} is not a GGUF model file")
        version = _u32(f)
        if version not in (1, 2, 3):
            raise GgufError(f"Unsupported GGUF version {version}")
        wide = version >= 2
        _tensor_count = _u64(f) if wide else _u32(f)
        kv_count = _u64(f) if wide else _u32(f)
        found: dict[str, object] = {}
        for _ in range(kv_count):
            key = _string(f, wide)
            vtype = _u32(f)
            keep = key in ("general.architecture", "general.name") or key.endswith(_WANTED_SUFFIXES)
            value = _value(f, vtype, wide, keep)
            if keep:
                found[key] = value
            arch = found.get("general.architecture")
            if arch and f"{arch}.block_count" in found and f"{arch}.context_length" in found and "general.name" in found:
                break
    arch = found.get("general.architecture")
    block = found.get(f"{arch}.block_count") if arch else None
    ctx = found.get(f"{arch}.context_length") if arch else None
    return GgufInfo(
        version=version,
        architecture=str(arch) if arch else None,
        block_count=int(block) if isinstance(block, int) else None,
        context_length=int(ctx) if isinstance(ctx, int) else None,
        name=str(found["general.name"]) if "general.name" in found else None,
    )


def write_minimal(path: Path, *, arch: str = "llama", block_count: int = 28, context_length: int = 32768,
                  name: str = "test-model", padding: int = 0) -> None:
    """Write a tiny valid GGUF header (used by tests and the setup self-check)."""
    def s(text: str) -> bytes:
        raw = text.encode()
        return struct.pack("<Q", len(raw)) + raw

    kvs = [
        s("general.architecture") + struct.pack("<I", _STRING) + s(arch),
        s("general.name") + struct.pack("<I", _STRING) + s(name),
        s("tokenizer.ggml.tokens") + struct.pack("<I", _ARRAY) + struct.pack("<I", _STRING)
        + struct.pack("<Q", 3) + s("a") + s("b") + s("c"),
        s(f"{arch}.context_length") + struct.pack("<I", 4) + struct.pack("<I", context_length),
        s(f"{arch}.block_count") + struct.pack("<I", 4) + struct.pack("<I", block_count),
    ]
    with open(path, "wb") as f:
        f.write(GGUF_MAGIC + struct.pack("<I", 3) + struct.pack("<Q", 0) + struct.pack("<Q", len(kvs)))
        for kv in kvs:
            f.write(kv)
        if padding:
            f.write(b"\0" * padding)
