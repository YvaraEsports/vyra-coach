"""Verschlüsselung und Identität für das TeamSpeak-Protokoll.

Rechnet nur mit dem Paket „cryptography“ (AES, P-256). Für den Schlüsselaustausch braucht TeamSpeak rohe
Ed25519-Punkte, die „cryptography“ nicht anbietet – dafür die kurze Rechnung unten (ein paar Aufrufe pro Verbindung).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import cmac, hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAC_LEN = 8


class CryptoError(Exception):
    pass


# ---------------------------------------------------------------- EAX (AES-128) mit 8-Byte-Prüfsumme
def _omac(aes, tag: int, data: bytes) -> bytes:
    c = cmac.CMAC(aes)
    c.update(bytes(15) + bytes([tag]) + data)
    return c.finalize()


def _ctr(aes, iv: bytes, data: bytes) -> bytes:
    e = Cipher(aes, modes.CTR(iv)).encryptor()
    return e.update(data) + e.finalize()


def eax_encrypt(key: bytes, nonce: bytes, header: bytes, data: bytes) -> tuple[bytes, bytes]:
    aes = algorithms.AES(key)
    n = _omac(aes, 0, nonce)
    out = _ctr(aes, n, data)
    mac = bytes(a ^ b ^ c for a, b, c in zip(n, _omac(aes, 1, header), _omac(aes, 2, out)))
    return out, mac[:MAC_LEN]


def eax_decrypt(key: bytes, nonce: bytes, header: bytes, data: bytes, mac: bytes) -> bytes:
    aes = algorithms.AES(key)
    n = _omac(aes, 0, nonce)
    want = bytes(a ^ b ^ c for a, b, c in zip(n, _omac(aes, 1, header), _omac(aes, 2, data)))
    if not hmac.compare_digest(want[:MAC_LEN], mac):
        raise CryptoError("Prüfsumme stimmt nicht")
    return _ctr(aes, n, data)


# ---------------------------------------------------------------- Ed25519-Punkte
_P = 2**255 - 19
_D = -121665 * pow(121666, -1, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _add(p, q):
    a = (p[1] - p[0]) * (q[1] - q[0]) % _P
    b = (p[1] + p[0]) * (q[1] + q[0]) % _P
    c = 2 * p[3] * q[3] * _D % _P
    d = 2 * p[2] * q[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _mul(k: int, p):
    q = (0, 1, 1, 0)
    while k:
        if k & 1:
            q = _add(q, p)
        p = _add(p, p)
        k >>= 1
    return q


def _decode(b: bytes):
    y = int.from_bytes(b, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    if y >= _P:
        raise CryptoError("ungültiger Schlüssel")
    xx = (y * y - 1) * pow(_D * y * y + 1, -1, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P:
        x = x * _I % _P
    if (x * x - xx) % _P:
        raise CryptoError("ungültiger Schlüssel")
    if x & 1 != sign:
        x = _P - x
    return x, y, 1, x * y % _P


def _encode(p) -> bytes:
    z = pow(p[2], -1, _P)
    x, y = p[0] * z % _P, p[1] * z % _P
    return (y | (x & 1) << 255).to_bytes(32, "little")


_BASE = _decode((4 * pow(5, -1, _P) % _P).to_bytes(32, "little"))


def _clamp(b: bytes) -> int:
    a = bytearray(b[:32])
    a[0] &= 248
    a[31] = a[31] & 127 | 64
    return int.from_bytes(a, "little")


def temp_key() -> tuple[bytes, int]:
    """Einmal-Schlüsselpaar für diese Verbindung: (öffentlich, geheim)."""
    priv = _clamp(secrets.token_bytes(32))
    return _encode(_mul(priv, _BASE)), priv


# ---------------------------------------------------------------- Server-Lizenz (Kette von Schlüsseln)
_ROOT = bytes([205, 13, 226, 174, 212, 99, 69, 80, 154, 126, 60, 253, 143, 104, 179, 220, 117, 85, 178, 157, 204, 236,
               115, 205, 24, 117, 15, 153, 56, 18, 64, 138])


def _cstr(b: bytes, at: int) -> int:
    end = b.find(b"\0", at)
    if end < 0:
        raise CryptoError("Lizenz unvollständig")
    return end + 1


def _block_len(b: bytes) -> int:
    if len(b) < 42 or b[0] != 0:
        raise CryptoError("Lizenz ungültig")
    kind = b[33]
    if kind == 0:
        return _cstr(b, 46)
    if kind in (1, 3):
        return _cstr(b, 42)
    if kind == 2:
        return _cstr(b, 47)
    if kind == 8:
        if len(b) < 44:
            raise CryptoError("Lizenz unvollständig")
        at = 44
        for _ in range(b[43]):
            if at >= len(b):
                raise CryptoError("Lizenz unvollständig")
            at += 1 + b[at]
        if at > len(b):
            raise CryptoError("Lizenz unvollständig")
        return at
    if kind == 32:
        return 42
    raise CryptoError(f"unbekannter Lizenz-Block {kind}")


def license_key(raw: bytes):
    """Öffentlicher Schlüssel des Servers aus seiner Lizenz-Kette."""
    if not raw or raw[0] != 1:
        raise CryptoError("Lizenz-Version unbekannt")
    rest, key = raw[1:], _decode(_ROOT)
    while rest:
        n = _block_len(rest)
        key = _add(_mul(_clamp(hashlib.sha512(rest[1:n]).digest()), _decode(rest[1:33])), key)
        rest = rest[n:]
    return key


# ---------------------------------------------------------------- P-256: Identität und Server-Schlüssel
def _der_int(n: int) -> bytes:
    b = n.to_bytes(n.bit_length() // 8 + 1, "big")
    return b"\x02" + bytes([len(b)]) + b


def _public_der(x: int, y: int) -> bytes:
    body = b"\x03\x02\x07\x00" + _der_int(32) + _der_int(x) + _der_int(y)
    return b"\x30" + bytes([len(body)]) + body


def _read_public(der: bytes) -> ec.EllipticCurvePublicKey:
    ints, at = [], 2
    try:
        while at < len(der):
            tag, n = der[at], der[at + 1]
            if tag == 2:
                ints.append(int.from_bytes(der[at + 2:at + 2 + n], "big"))
            at += 2 + n
        return ec.EllipticCurvePublicNumbers(ints[-2], ints[-1], ec.SECP256R1()).public_key()
    except (IndexError, ValueError) as e:
        raise CryptoError("Server-Schlüssel unlesbar") from e


def _level(digest: bytes) -> int:
    n = int.from_bytes(digest, "little")
    return (n & -n).bit_length() - 1 if n else len(digest) * 8


class Identity:
    """Yvaras Ausweis auf TeamSpeak-Servern. Bleibt gleich, damit ihr der Bot-Identität Rechte geben könnt."""

    def __init__(self, scalar: int, offset: int = 0) -> None:
        self.scalar, self.offset = scalar, offset
        self.key = ec.derive_private_key(scalar, ec.SECP256R1())
        n = self.key.public_key().public_numbers()
        self.public = base64.b64encode(_public_der(n.x, n.y)).decode()

    @classmethod
    def create(cls, level: int = 8) -> "Identity":
        me = cls(ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value)
        me.improve(level)
        return me

    @classmethod
    def load(cls, text: str) -> "Identity":
        key, _, offset = text.strip().rpartition(":")
        return cls(int.from_bytes(base64.b64decode(key), "big"), int(offset))

    def dump(self) -> str:
        return f"{base64.b64encode(self.scalar.to_bytes(32, 'big')).decode()}:{self.offset}"

    @property
    def level(self) -> int:
        return _level(hashlib.sha1(f"{self.public}{self.offset}".encode()).digest())

    def improve(self, level: int) -> None:
        """Sicherheitsstufe erhöhen (Rechenrätsel). Manche Server verlangen mehr als die üblichen 8."""
        base = hashlib.sha1(self.public.encode())
        n = self.offset
        while True:
            h = base.copy()
            h.update(b"%d" % n)
            if _level(h.digest()) >= level:
                self.offset = n
                return
            n += 1

    def uid(self, algorithm: str = "sha1") -> str:
        return base64.b64encode(hashlib.new(algorithm, self.public.encode()).digest()).decode()

    def sign(self, data: bytes) -> bytes:
        return self.key.sign(data, ec.ECDSA(hashes.SHA256()))


def solve_puzzle(x: bytes, n: bytes, level: int) -> bytes:
    """Rechenrätsel des Servers beim Verbinden: x^(2^level) mod n."""
    if not 0 <= level <= 1_000_000:
        raise CryptoError("Rätsel des Servers ist zu schwer")
    mod = int.from_bytes(n, "big")
    if mod < 2:
        raise CryptoError("Rätsel des Servers ist ungültig")
    return pow(int.from_bytes(x, "big"), 1 << level, mod).to_bytes(64, "big")


_DUMMY_KEY, _DUMMY_NONCE = b"c:\\windows\\syste", b"m\\firewall32.cpl"


class Session:
    """Schlüssel einer Verbindung. Vor dem Schlüsselaustausch gilt der feste Platzhalter-Schlüssel des Protokolls."""

    def __init__(self) -> None:
        self.iv = b""
        self.plain_mac = bytes(MAC_LEN)
        self._cache: dict[tuple, tuple[bytes, bytes]] = {}

    @property
    def ready(self) -> bool:
        return bool(self.iv)

    def agree(self, alpha: bytes, beta: bytes, lic: bytes, proof: bytes, omega: bytes, priv: int) -> None:
        """Gemeinsames Geheimnis aus initivexpand2 berechnen (TeamSpeak ab 3.1 und 6)."""
        try:
            _read_public(omega).verify(proof, lic, ec.ECDSA(hashes.SHA256()))
        except InvalidSignature as e:
            raise CryptoError("Unterschrift des Servers ist falsch") from e
        if len(beta) != 54:
            raise CryptoError("Schlüsselaustausch ungültig")
        shared = hashlib.sha512(_encode(_mul(priv, license_key(lic)))).digest()
        self.iv = bytes(a ^ b for a, b in zip(shared, alpha + beta))
        self.plain_mac = hashlib.sha1(self.iv).digest()[:MAC_LEN]

    def key(self, from_server: bool, kind: int, pid: int, gen: int, dummy: bool = False) -> tuple[bytes, bytes]:
        if dummy or not self.iv:
            return _DUMMY_KEY, _DUMMY_NONCE
        k = (from_server, kind, gen)
        got = self._cache.get(k)
        if got is None:
            d = hashlib.sha256((b"\x30" if from_server else b"\x31") + bytes([kind]) + gen.to_bytes(4, "big") + self.iv).digest()
            if len(self._cache) > 64:
                self._cache.clear()
            got = self._cache[k] = (d[:16], d[16:])
        key = bytes([got[0][0] ^ pid >> 8, got[0][1] ^ pid & 255]) + got[0][2:]
        return key, got[1]
