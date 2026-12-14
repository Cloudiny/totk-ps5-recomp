"""PEP 784 ``compression.zstd`` compatibility shim for Python < 3.14 backed by ``zstandard``.

Installed into ``site-packages/compression/zstd.py`` inside the standalone Python 3.13 AppImage
so upstream TOTK scripts (``make_romfs_patches.py``, ``shader_census.py``, ``ncz.py``) run
100% self-contained without requiring a host Python 3.14 installation.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
from pathlib import Path
from typing import Any

import zstandard

ZstdError = zstandard.ZstdError


@dataclass(frozen=True)
class FrameInfo:
    decompressed_size: int | None
    dictionary_id: int


class ZstdDict:
    """Minimal PEP 784 ZstdDict wrapper around zstandard.ZstdCompressionDict."""

    def __init__(self, dict_content: bytes | bytearray | memoryview, *, is_raw: bool = False) -> None:
        raw = bytes(dict_content)
        self.dict_content = raw
        dict_type = zstandard.DICT_TYPE_RAWCONTENT if is_raw else zstandard.DICT_TYPE_AUTO
        self._cdict = zstandard.ZstdCompressionDict(raw, dict_type=dict_type)

    @property
    def dict_id(self) -> int:
        return int(self._cdict.dict_id())


def _unwrap_dict(zstd_dict: Any) -> Any:
    if zstd_dict is None:
        return None
    if isinstance(zstd_dict, ZstdDict):
        return zstd_dict._cdict
    if isinstance(zstd_dict, (bytes, bytearray, memoryview)):
        return zstandard.ZstdCompressionDict(bytes(zstd_dict))
    return zstd_dict


def get_frame_info(frame_buffer: bytes | bytearray | memoryview) -> FrameInfo:
    params = zstandard.get_frame_parameters(bytes(frame_buffer))
    csize = int(params.content_size)
    unknown = getattr(zstandard, "CONTENTSIZE_UNKNOWN", -1)
    err = getattr(zstandard, "CONTENTSIZE_ERROR", -2)
    decompressed_size = None if csize in (unknown, err) or csize < 0 else csize
    return FrameInfo(decompressed_size=decompressed_size, dictionary_id=int(params.dict_id))


def decompress(data: bytes | bytearray | memoryview, zstd_dict: Any = None) -> bytes:
    buf = bytes(data)
    dctx = zstandard.ZstdDecompressor(dict_data=_unwrap_dict(zstd_dict))
    try:
        return dctx.decompress(buf)
    except zstandard.ZstdError:
        # Frames without an explicit content size in the header require streaming decompression
        with dctx.stream_reader(io.BytesIO(buf)) as reader:
            return reader.read()


def compress(data: bytes | bytearray | memoryview, level: int | None = None, zstd_dict: Any = None) -> bytes:
    buf = bytes(data)
    lvl = 3 if level is None else int(level)
    cctx = zstandard.ZstdCompressor(level=lvl, dict_data=_unwrap_dict(zstd_dict))
    return cctx.compress(buf)


class ZstdFile:
    """Minimal read-only PEP 784 ZstdFile context manager for streaming .nsz/.xcz/.zs frames."""

    def __init__(self, filename: Any, mode: str = "rb", *, zstd_dict: Any = None) -> None:
        if "r" not in mode:
            raise NotImplementedError("ZstdFile compat shim only implements read modes")
        self._owns_fp = isinstance(filename, (str, bytes, Path))
        self._fp = open(filename, "rb") if self._owns_fp else filename
        self._dctx = zstandard.ZstdDecompressor(dict_data=_unwrap_dict(zstd_dict))
        self._stream = self._dctx.stream_reader(self._fp, closefd=False)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def close(self) -> None:
        try:
            self._stream.close()
        finally:
            if self._owns_fp:
                self._fp.close()

    def __enter__(self) -> "ZstdFile":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class ZstdDecompressor:
    """PEP 784 streaming ZstdDecompressor backed by zstandard.ZstdDecompressionObj."""

    def __init__(self, zstd_dict: Any = None, options: Any = None) -> None:
        self._dctx = zstandard.ZstdDecompressor(dict_data=_unwrap_dict(zstd_dict))
        self._obj = self._dctx.decompressobj()
        self.eof = False
        self.needs_input = True
        self.unused_data = b""

    def decompress(self, data: bytes | bytearray | memoryview, max_length: int = -1) -> bytes:
        if self.eof:
            raise EOFError("Already at the end of a zstd frame")
        raw = bytes(data)
        out = self._obj.decompress(raw)
        if getattr(self._obj, "eof", False):
            self.eof = True
            self.needs_input = False
            self.unused_data = getattr(self._obj, "unused_data", b"")
        else:
            self.needs_input = True
        if max_length is not None and max_length >= 0 and len(out) > max_length:
            return out[:max_length]
        return out


class ZstdCompressor:
    """PEP 784 streaming ZstdCompressor backed by zstandard.ZstdCompressionObj."""

    def __init__(self, level: int | None = None, zstd_dict: Any = None, options: Any = None) -> None:
        lvl = 3 if level is None else int(level)
        self._cctx = zstandard.ZstdCompressor(level=lvl, dict_data=_unwrap_dict(zstd_dict))
        self._obj = self._cctx.compressobj()

    def compress(self, data: bytes | bytearray | memoryview) -> bytes:
        return self._obj.compress(bytes(data))

    def flush(self) -> bytes:
        return self._obj.flush()


__all__ = [
    "FrameInfo",
    "ZstdCompressor",
    "ZstdDecompressor",
    "ZstdDict",
    "ZstdError",
    "ZstdFile",
    "compress",
    "decompress",
    "get_frame_info",
]
