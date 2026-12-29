"""
Reversible, authenticated encryption for stored Earnon passwords.

Uses only Python's standard library (no external packages required):
- Key file with mode 0600 (auto-generated, 32 random bytes hex-encoded)
- PBKDF2-HMAC-SHA256 key derivation (separate encryption and MAC keys)
- Random 16-byte nonce + HMAC-SHA256 counter keystream XOR
- Encrypt-then-MAC authentication (HMAC-SHA256) with constant-time verify

Plaintext passwords are only ever held in memory, never written to disk or logs.
"""

import base64
import functools
import hashlib
import hmac
import os
import threading
from pathlib import Path

DEFAULT_KEY_FILE = Path(__file__).resolve().parent / ".earnon_secret"
_PBKDF2_ITERATIONS = 200_000

_key_cache = {}
_key_cache_lock = threading.Lock()


def _key_file_path() -> Path:
    custom = os.getenv("EARNON_SECRET_KEY_FILE", "").strip()
    return Path(custom) if custom else DEFAULT_KEY_FILE


def _read_secret_hex(path: Path):
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw or None


def _load_master_secret(path: Path) -> bytes:
    cache_key = str(path.resolve())
    with _key_cache_lock:
        cached = _key_cache.get(cache_key)
        if cached is not None:
            return cached

        raw = _read_secret_hex(path) if path.exists() else None

        if raw is None:
            secret_hex = os.urandom(32).hex()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.parent / f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(secret_hex + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    # Atomic create-if-absent: never overwrites a key another writer just made.
                    os.link(str(tmp_path), str(path))
                except FileExistsError:
                    raw = _read_secret_hex(path) or secret_hex
                else:
                    raw = secret_hex
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

        try:
            secret = bytes.fromhex(raw[:64])
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid Earnon secret key file format at {path}."
            ) from exc

        if len(secret) != 32:
            raise RuntimeError(f"Earnon secret key file at {path} must hold 32 bytes.")

        _key_cache[cache_key] = secret
        return secret


@functools.lru_cache(maxsize=4)
def _derived_keys(secret: bytes):
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        secret,
        b"autopost-earnon-password-v1",
        _PBKDF2_ITERATIONS,
        dklen=64,
    )
    return dk[:32], dk[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(
            enc_key,
            nonce + counter.to_bytes(4, "big"),
            hashlib.sha256,
        ).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_password(plaintext: str) -> str:
    if plaintext is None or plaintext == "":
        raise ValueError("Password cannot be empty.")

    enc_key, mac_key = _derived_keys(_load_master_secret(_key_file_path()))
    data = str(plaintext).encode("utf-8")
    nonce = os.urandom(16)
    stream = _keystream(enc_key, nonce, len(data))
    ciphertext = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + ciphertext + tag).decode("ascii")


def decrypt_password(encoded: str) -> str:
    if not encoded:
        raise ValueError("No stored password.")

    raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
    if len(raw) < 16 + 32 + 1:
        raise ValueError("Corrupt encrypted credential.")

    nonce = raw[:16]
    ciphertext = raw[16:-32]
    tag = raw[-32:]

    enc_key, mac_key = _derived_keys(_load_master_secret(_key_file_path()))
    expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError(
            "Stored Earnon password could not be decrypted (secret key changed?). "
            "Please re-save the password in the portal."
        )

    stream = _keystream(enc_key, nonce, len(ciphertext))
    data = bytes(a ^ b for a, b in zip(ciphertext, stream))
    return data.decode("utf-8")
