"""Asymmetric streaming backup encryption (X25519 + HKDF-SHA256 + AES-256-GCM).

Wire format (version 1):
    - 8 bytes : Magic ``b"AGHBENC1"``
    - 32 bytes: Ephemeral X25519 public key (raw bytes)
    - 32 bytes: Random HKDF-SHA256 salt
    - 4 bytes : Chunk plaintext size (big-endian uint32)
    - Repeated framed chunks until EOF:
        - 4 bytes : Ciphertext frame length (big-endian uint32)
        - N bytes : AES-256-GCM ciphertext + 16-byte authentication tag

Each chunk uses a fresh deterministic 12-byte nonce ``(chunk_index: uint64,
is_final: uint32)`` under the per-file ephemeral shared key, with the full
76-byte header plus ``(chunk_index, is_final)`` authenticated as AAD. This
prevents chunk reordering, truncation, and trailing-byte injection while
keeping peak memory usage O(chunk_size).
"""

from __future__ import annotations

import base64
import os
import secrets
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PUBLIC_KEY_PREFIX: Final[str] = "aghub-bk-pub1:"
PRIVATE_KEY_PREFIX: Final[str] = "aghub-bk-sec1:"

_MAGIC: Final[bytes] = b"AGHBENC1"
_KEY_BYTES: Final[int] = 32
_SALT_BYTES: Final[int] = 32
_TAG_BYTES: Final[int] = 16
_HEADER_STRUCT: Final[struct.Struct] = struct.Struct(">8s32s32sI")
_FRAME_LEN_STRUCT: Final[struct.Struct] = struct.Struct(">I")
_NONCE_STRUCT: Final[struct.Struct] = struct.Struct(">QI")
_CHUNK_AAD_STRUCT: Final[struct.Struct] = struct.Struct(">QB")
_HKDF_INFO_PREFIX: Final[bytes] = b"agenthub-backup-v1|"

DEFAULT_CHUNK_SIZE: Final[int] = 64 * 1024
MIN_CHUNK_SIZE: Final[int] = 1024
MAX_CHUNK_SIZE: Final[int] = 16 * 1024 * 1024


class CryptoError(RuntimeError):
    """Raised on invalid backup keys, malformed ciphertext, or auth failure."""


@dataclass(frozen=True)
class BackupKeyPair:
    """Encoded X25519 keypair for asymmetric backup encryption."""

    public_key: str
    private_key: str


def _b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64_decode(encoded: str, label: str) -> bytes:
    padding = "=" * ((4 - len(encoded) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(encoded + padding)
    except ValueError as exc:
        raise CryptoError(f"Malformed base64 in {label}.") from exc
    if len(raw) != _KEY_BYTES:
        raise CryptoError(
            f"Invalid {label} length: expected {_KEY_BYTES} bytes, "
            f"got {len(raw)}."
        )
    return raw


def generate_keypair() -> BackupKeyPair:
    """Generate a new X25519 keypair for AgentHub backup encryption.

    Returns:
        ``BackupKeyPair`` with prefixed public and private key strings.
    """
    priv = X25519PrivateKey.generate()
    pub = priv.public_key()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return BackupKeyPair(
        public_key=f"{PUBLIC_KEY_PREFIX}{_b64_encode(pub_raw)}",
        private_key=f"{PRIVATE_KEY_PREFIX}{_b64_encode(priv_raw)}",
    )


def parse_public_key(encoded: str) -> X25519PublicKey:
    """Parse an ``aghub-bk-pub1:...`` string into an X25519 public key.

    Args:
        encoded: Encoded public key string.

    Returns:
        ``X25519PublicKey`` object.

    Raises:
        CryptoError: If the key prefix or byte length is invalid.
    """
    cleaned = encoded.strip()
    if not cleaned.startswith(PUBLIC_KEY_PREFIX):
        raise CryptoError(
            f"Invalid backup public key format. Expected prefix "
            f"{PUBLIC_KEY_PREFIX!r} (generate one with `aghub backup keygen`)."
        )
    raw = _b64_decode(cleaned[len(PUBLIC_KEY_PREFIX) :], "public key")
    return X25519PublicKey.from_public_bytes(raw)


def parse_private_key(encoded: str) -> X25519PrivateKey:
    """Parse an ``aghub-bk-sec1:...`` string into an X25519 private key.

    Args:
        encoded: Encoded private key string.

    Returns:
        ``X25519PrivateKey`` object.

    Raises:
        CryptoError: If the key prefix or byte length is invalid.
    """
    cleaned = encoded.strip()
    if not cleaned.startswith(PRIVATE_KEY_PREFIX):
        raise CryptoError(
            f"Invalid backup private key format. Expected prefix "
            f"{PRIVATE_KEY_PREFIX!r}."
        )
    raw = _b64_decode(cleaned[len(PRIVATE_KEY_PREFIX) :], "private key")
    return X25519PrivateKey.from_private_bytes(raw)


def write_private_key_file(
    path: Path,
    keypair: BackupKeyPair,
    *,
    force: bool = False,
) -> Path:
    """Write a private key file atomically with ``0600`` permissions.

    Args:
        path: Target file path.
        keypair: Keypair whose private key will be written (with public
            key recorded as a comment line).
        force: Allow overwriting an existing key file.

    Returns:
        Resolved path to the written key file.

    Raises:
        FileExistsError: If ``path`` exists and ``force`` is False.
    """
    target = path.expanduser().resolve()
    if target.exists() and not force:
        raise FileExistsError(
            f"Private key file already exists: {target}. "
            "Pass --force to overwrite."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "# AgentHub backup decryption key — KEEP OFFLINE, NEVER COMMIT\n"
        f"# public key: {keypair.public_key}\n"
        f"{keypair.private_key}\n"
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=".aghub-key.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def read_private_key_file(path: Path) -> str:
    """Read a private key string from a key file, ignoring comments.

    Args:
        path: Path to the key file created by ``write_private_key_file``.

    Returns:
        Private key string starting with ``aghub-bk-sec1:``.

    Raises:
        FileNotFoundError: If the key file does not exist.
        CryptoError: If no valid private key line is found.
    """
    target = path.expanduser()
    if not target.is_file():
        raise FileNotFoundError(f"Backup private key file not found: {target}")
    for line in target.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parse_private_key(stripped)
        return stripped
    raise CryptoError(f"No private key entry found in {target}.")


def _derive_file_key(
    shared_secret: bytes,
    salt: bytes,
    ephemeral_pub_bytes: bytes,
    recipient_pub_bytes: bytes,
) -> bytes:
    info = _HKDF_INFO_PREFIX + ephemeral_pub_bytes + recipient_pub_bytes
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=salt,
        info=info,
    )
    return hkdf.derive(shared_secret)


def encrypt_file(
    source: Path,
    dest: Path,
    public_key: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> int:
    """Encrypt ``source`` to ``dest`` using recipient's X25519 public key.

    Args:
        source: Plaintext input file path.
        dest: Encrypted output file path.
        public_key: Recipient ``aghub-bk-pub1:...`` public key.
        chunk_size: Plaintext bytes per AES-GCM chunk.

    Returns:
        Size of the encrypted output file in bytes.

    Raises:
        FileNotFoundError: If ``source`` does not exist.
        CryptoError: If ``public_key`` or ``chunk_size`` is invalid.
    """
    if not source.is_file():
        raise FileNotFoundError(f"Encryption source not found: {source}")
    if not (MIN_CHUNK_SIZE <= chunk_size <= MAX_CHUNK_SIZE):
        raise CryptoError(
            f"chunk_size must be between {MIN_CHUNK_SIZE} and "
            f"{MAX_CHUNK_SIZE}, got {chunk_size}."
        )

    recipient_pub = parse_public_key(public_key)
    recipient_pub_bytes = recipient_pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    ephemeral_priv = X25519PrivateKey.generate()
    ephemeral_pub_bytes = ephemeral_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    salt = secrets.token_bytes(_SALT_BYTES)
    shared_secret = ephemeral_priv.exchange(recipient_pub)
    file_key = _derive_file_key(
        shared_secret,
        salt,
        ephemeral_pub_bytes,
        recipient_pub_bytes,
    )
    aead = AESGCM(file_key)
    header = _HEADER_STRUCT.pack(_MAGIC, ephemeral_pub_bytes, salt, chunk_size)

    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=str(dest.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with source.open("rb") as in_fh, tmp_path.open("wb") as out_fh:
            out_fh.write(header)
            chunk_index = 0
            current = in_fh.read(chunk_size)
            while True:
                next_chunk = in_fh.read(chunk_size) if current else b""
                is_final = 1 if not next_chunk else 0
                nonce = _NONCE_STRUCT.pack(chunk_index, is_final)
                aad = header + _CHUNK_AAD_STRUCT.pack(chunk_index, is_final)
                ciphertext = aead.encrypt(nonce, current, aad)
                out_fh.write(_FRAME_LEN_STRUCT.pack(len(ciphertext)))
                out_fh.write(ciphertext)
                if is_final:
                    break
                current = next_chunk
                chunk_index += 1
        os.replace(tmp_path, dest)
        return dest.stat().st_size
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def decrypt_file(
    source: Path,
    dest: Path,
    private_key: str,
) -> int:
    """Decrypt an ``AGHBENC1`` file using the recipient's X25519 private key.

    Args:
        source: Encrypted input file path.
        dest: Plaintext output file path.
        private_key: Recipient ``aghub-bk-sec1:...`` private key.

    Returns:
        Size of the decrypted output file in bytes.

    Raises:
        FileNotFoundError: If ``source`` does not exist.
        CryptoError: If key is wrong or ciphertext is truncated/tampered.
    """
    if not source.is_file():
        raise FileNotFoundError(f"Decryption source not found: {source}")

    recipient_priv = parse_private_key(private_key)
    recipient_pub_bytes = recipient_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=str(dest.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with source.open("rb") as in_fh, tmp_path.open("wb") as out_fh:
            header = in_fh.read(_HEADER_STRUCT.size)
            if len(header) != _HEADER_STRUCT.size:
                raise CryptoError("Encrypted file is truncated (header).")
            magic, ephemeral_pub_bytes, salt, chunk_size = (
                _HEADER_STRUCT.unpack(header)
            )
            if magic != _MAGIC:
                raise CryptoError(
                    "Unrecognized encrypted backup header (expected AGHBENC1)."
                )
            if not (MIN_CHUNK_SIZE <= chunk_size <= MAX_CHUNK_SIZE):
                raise CryptoError(
                    f"Encrypted file specifies invalid chunk_size={chunk_size}."
                )

            ephemeral_pub = X25519PublicKey.from_public_bytes(
                ephemeral_pub_bytes
            )
            shared_secret = recipient_priv.exchange(ephemeral_pub)
            file_key = _derive_file_key(
                shared_secret,
                salt,
                ephemeral_pub_bytes,
                recipient_pub_bytes,
            )
            aead = AESGCM(file_key)

            max_frame_len = chunk_size + _TAG_BYTES
            chunk_index = 0
            while True:
                len_bytes = in_fh.read(_FRAME_LEN_STRUCT.size)
                if not len_bytes:
                    raise CryptoError(
                        "Encrypted file ended unexpectedly before final chunk."
                    )
                if len(len_bytes) != _FRAME_LEN_STRUCT.size:
                    raise CryptoError("Truncated chunk length prefix.")
                (frame_len,) = _FRAME_LEN_STRUCT.unpack(len_bytes)
                if frame_len < _TAG_BYTES or frame_len > max_frame_len:
                    raise CryptoError(
                        f"Invalid encrypted frame size: {frame_len}."
                    )
                ciphertext = in_fh.read(frame_len)
                if len(ciphertext) != frame_len:
                    raise CryptoError("Encrypted file is truncated in body.")

                # Peek 1 byte to know whether this frame is the final chunk.
                peek = in_fh.read(1)
                is_final = 1 if not peek else 0
                if peek:
                    in_fh.seek(-1, os.SEEK_CUR)

                nonce = _NONCE_STRUCT.pack(chunk_index, is_final)
                aad = header + _CHUNK_AAD_STRUCT.pack(chunk_index, is_final)
                try:
                    plaintext = aead.decrypt(nonce, ciphertext, aad)
                except InvalidTag as exc:
                    raise CryptoError(
                        "Decryption failed: wrong private key or corrupted "
                        "backup ciphertext."
                    ) from exc
                out_fh.write(plaintext)
                if is_final:
                    break
                chunk_index += 1

        os.replace(tmp_path, dest)
        return dest.stat().st_size
    except CryptoError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise CryptoError(f"Decryption failed for {source}: {exc}") from exc
