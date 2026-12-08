import hashlib
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

RSA_KEY_BITS: int = 2048
RSA_PUBLIC_EXPONENT: int = 65537
PRIVATE_FINGERPRINT_CACHE_SIZE: int = 128


class _LruCache:
    """A bounded least-recently-used map that threads may share."""

    def __init__(self, max_size: int) -> None:
        self._max_size = max_size
        self._items: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> str | None:
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: str, value: str) -> None:
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            while len(self._items) > self._max_size:
                self._items.popitem(last=False)


# Keyed by the SHA-256 of the PEM, so the private key text is never kept.
_private_fingerprints = _LruCache(PRIVATE_FINGERPRINT_CACHE_SIZE)


@dataclass(frozen=True)
class KeyPair:
    """An RSA key pair as PEM text, and the SHA-256 (hex) of the public key's DER that names it."""

    private_pem: str
    public_pem: str
    fingerprint: str

    @staticmethod
    def generate() -> "KeyPair":
        """Blocking: finding the primes takes a moment."""
        private = rsa.generate_private_key(RSA_PUBLIC_EXPONENT, RSA_KEY_BITS)
        public_key = private.public_key()
        private_pem = private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        fingerprint = KeyPair._fingerprint(public_key)
        _private_fingerprints.put(KeyPair._pem_digest(private_pem), fingerprint)
        return KeyPair(
            private_pem=private_pem,
            public_pem=public_key.public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            ).decode(),
            fingerprint=fingerprint,
        )

    @staticmethod
    def fingerprint_of_private(private_pem: str) -> str:
        """The fingerprint of the key pair a private key belongs to. Parsing a private key takes
        ~30ms (RSA consistency check), so a key that parsed once is answered from a cache."""
        pem_digest = KeyPair._pem_digest(private_pem)
        cached = _private_fingerprints.get(pem_digest)
        if cached is not None:
            return cached
        private = serialization.load_pem_private_key(private_pem.encode(), password=None)
        if not isinstance(private, rsa.RSAPrivateKey):
            raise ValueError("an agent key is an RSA key")
        fingerprint = KeyPair._fingerprint(private.public_key())
        _private_fingerprints.put(pem_digest, fingerprint)
        return fingerprint

    @staticmethod
    def fingerprint_of_public(public_pem: str) -> str:
        """The fingerprint of a public key."""
        public = serialization.load_pem_public_key(public_pem.encode())
        if not isinstance(public, rsa.RSAPublicKey):
            raise ValueError("an agent key is an RSA key")
        return KeyPair._fingerprint(public)

    @staticmethod
    def _pem_digest(private_pem: str) -> str:
        return hashlib.sha256(private_pem.encode()).hexdigest()

    @staticmethod
    def _fingerprint(public_key: rsa.RSAPublicKey) -> str:
        return hashlib.sha256(
            public_key.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        ).hexdigest()


def stage_pem_0600(path: Path, content: str) -> Path:
    """Write content to a temp file beside path with 0600 permissions, and return the temp file:
    `os.replace(staged, path)` commits it, `staged.unlink()` drops it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(f".tmp.{os.getpid()}")
    fd = os.open(staged, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with open(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(staged, 0o600)
    except Exception:
        staged.unlink(missing_ok=True)
        raise
    return staged


def write_pem_atomic_0600(path: Path, content: str) -> None:
    """Atomically write text content to path with 0600 permissions."""
    staged = stage_pem_0600(path, content)
    os.replace(staged, path)
