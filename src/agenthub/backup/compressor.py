"""Streaming zstd compression supporting Python 3.14 stdlib and zstandard."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Final

COMPRESSION_CHUNK_BYTES: Final[int] = 1024 * 1024
DEFAULT_ZSTD_LEVEL: Final[int] = 3


class CompressionError(RuntimeError):
    """Raised when zstd compression or decompression fails."""


def compress_file(
    source: Path,
    dest: Path,
    *,
    level: int = DEFAULT_ZSTD_LEVEL,
) -> int:
    """Compress ``source`` into ``dest`` using streaming zstd.

    Args:
        source: Path to the input file.
        dest: Path to the output ``.zst`` file.
        level: zstd compression level (default 3).

    Returns:
        Size of the compressed file in bytes.

    Raises:
        FileNotFoundError: If ``source`` does not exist.
        CompressionError: If zstd is unavailable or compression fails.
    """
    if not source.is_file():
        raise FileNotFoundError(f"Compression source not found: {source}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=str(dest.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _stream_compress(source, tmp_path, level=level)
        os.replace(tmp_path, dest)
        return dest.stat().st_size
    except CompressionError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise CompressionError(
            f"Failed to zstd-compress {source} -> {dest}: {exc}"
        ) from exc


def decompress_file(source: Path, dest: Path) -> int:
    """Decompress a zstd-compressed ``source`` file into ``dest``.

    Args:
        source: Path to the compressed ``.zst`` file.
        dest: Path to the decompressed output file.

    Returns:
        Size of the decompressed file in bytes.

    Raises:
        FileNotFoundError: If ``source`` does not exist.
        CompressionError: If zstd is unavailable or input is corrupt.
    """
    if not source.is_file():
        raise FileNotFoundError(f"Decompression source not found: {source}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=str(dest.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _stream_decompress(source, tmp_path)
        os.replace(tmp_path, dest)
        return dest.stat().st_size
    except CompressionError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise CompressionError(
            f"Failed to zstd-decompress {source} -> {dest}: {exc}"
        ) from exc


def _stream_compress(source: Path, dest: Path, *, level: int) -> None:
    try:
        from compression import zstd as stdlib_zstd  # type: ignore[import-not-found]
    except ImportError:
        stdlib_zstd = None

    if stdlib_zstd is not None:
        with (
            source.open("rb") as in_fh,
            stdlib_zstd.open(dest, mode="wb", level=level) as out_fh,
        ):
            shutil.copyfileobj(in_fh, out_fh, length=COMPRESSION_CHUNK_BYTES)
            # Ensure even 0-byte inputs emit a valid empty zstd frame.
            out_fh.write(b"")
        return

    try:
        import zstandard  # type: ignore[import-not-found]
    except ImportError as exc:
        raise CompressionError(
            "No zstd backend available. Install `zstandard` "
            "(or use Python 3.14+ with built-in `compression.zstd`)."
        ) from exc

    compressor = zstandard.ZstdCompressor(level=level)
    with (
        source.open("rb") as in_fh,
        dest.open("wb") as raw_out,
        compressor.stream_writer(raw_out, closefd=False) as out_fh,
    ):
        shutil.copyfileobj(in_fh, out_fh, length=COMPRESSION_CHUNK_BYTES)
        out_fh.write(b"")


def _stream_decompress(source: Path, dest: Path) -> None:
    try:
        from compression import zstd as stdlib_zstd  # type: ignore[import-not-found]
    except ImportError:
        stdlib_zstd = None

    if stdlib_zstd is not None:
        with (
            stdlib_zstd.open(source, mode="rb") as in_fh,
            dest.open("wb") as out_fh,
        ):
            shutil.copyfileobj(in_fh, out_fh, length=COMPRESSION_CHUNK_BYTES)
        return

    try:
        import zstandard  # type: ignore[import-not-found]
    except ImportError as exc:
        raise CompressionError(
            "No zstd backend available. Install `zstandard` "
            "(or use Python 3.14+ with built-in `compression.zstd`)."
        ) from exc

    decompressor = zstandard.ZstdDecompressor()
    with (
        source.open("rb") as raw_in,
        decompressor.stream_reader(raw_in, closefd=False) as in_fh,
        dest.open("wb") as out_fh,
    ):
        shutil.copyfileobj(in_fh, out_fh, length=COMPRESSION_CHUNK_BYTES)
