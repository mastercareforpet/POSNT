"""Ma hoa Web Push (RFC 8291, aes128gcm) + chu ky VAPID (RFC 8292, ES256) - khong can thu vien ngoai.

Hai cach chay:
- Cloudflare Python Workers (Pyodide): dung WebCrypto cua trinh chay (js.crypto.subtle) -> nhanh,
  gan nhu khong ton CPU (goi Workers Free chi co 10 ms CPU/luot).
- May tiem (CPython): toan bo bang Python thuan (P-256, AES-128-GCM). Cham hon (~vai chuc ms/lan gui)
  nhung chay trong luong nen, khong lam cham viec tao don.
Thu vien `cryptography`/`pywebpush` khong dung duoc: goi Workers Free gioi han code 3 MB.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import time

IS_PYODIDE = sys.platform == "emscripten"


# ---------------------------------------------------------------- base64url
def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    text = (text or "").strip().replace("+", "-").replace("/", "_")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---------------------------------------------------------------- P-256 (Python thuan)
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _jac_double(X, Y, Z):
    if not Y:
        return 0, 1, 0
    YY = Y * Y % _P
    S = 4 * X * YY % _P
    ZZ = Z * Z % _P
    M = 3 * (X - ZZ) * (X + ZZ) % _P  # a = -3
    X3 = (M * M - 2 * S) % _P
    Y3 = (M * (S - X3) - 8 * YY * YY) % _P
    Z3 = 2 * Y * Z % _P
    return X3, Y3, Z3


def _jac_add(X1, Y1, Z1, X2, Y2, Z2):
    if not Z1:
        return X2, Y2, Z2
    if not Z2:
        return X1, Y1, Z1
    Z1Z1 = Z1 * Z1 % _P
    Z2Z2 = Z2 * Z2 % _P
    U1 = X1 * Z2Z2 % _P
    U2 = X2 * Z1Z1 % _P
    S1 = Y1 * Z2 * Z2Z2 % _P
    S2 = Y2 * Z1 * Z1Z1 % _P
    if U1 == U2:
        if S1 != S2:
            return 0, 1, 0
        return _jac_double(X1, Y1, Z1)
    H = (U2 - U1) % _P
    R = (S2 - S1) % _P
    HH = H * H % _P
    HHH = H * HH % _P
    V = U1 * HH % _P
    X3 = (R * R - HHH - 2 * V) % _P
    Y3 = (R * (V - X3) - S1 * HHH) % _P
    Z3 = H * Z1 * Z2 % _P
    return X3, Y3, Z3


def _scalar_mult(k: int, point):
    k %= _N
    if not k:
        raise ValueError("scalar = 0")
    X, Y, Z = 0, 1, 0
    PX, PY, PZ = point[0], point[1], 1
    for bit in bin(k)[2:]:
        X, Y, Z = _jac_double(X, Y, Z)
        if bit == "1":
            X, Y, Z = _jac_add(X, Y, Z, PX, PY, PZ)
    if not Z:
        raise ValueError("point at infinity")
    zinv = pow(Z, -1, _P)
    zz = zinv * zinv % _P
    return X * zz % _P, Y * zz * zinv % _P


def _on_curve(x: int, y: int) -> bool:
    return 0 <= x < _P and 0 <= y < _P and (y * y - (x * x * x + _A * x + _B)) % _P == 0


def point_from_bytes(raw: bytes):
    if len(raw) != 65 or raw[0] != 4:
        raise ValueError("khoa P-256 phai la 65 byte dang khong nen (0x04...)")
    x = int.from_bytes(raw[1:33], "big")
    y = int.from_bytes(raw[33:], "big")
    if not _on_curve(x, y):
        raise ValueError("diem khong nam tren duong cong P-256")
    return x, y


def point_to_bytes(pt) -> bytes:
    return b"\x04" + pt[0].to_bytes(32, "big") + pt[1].to_bytes(32, "big")


def public_from_private(d: bytes) -> bytes:
    return point_to_bytes(_scalar_mult(int.from_bytes(d, "big"), _G))


def generate_private_key() -> bytes:
    while True:
        k = secrets.randbelow(_N)
        if k:
            return k.to_bytes(32, "big")


def generate_vapid_keys() -> tuple[str, str]:
    """(private_b64url 32 byte, public_b64url 65 byte)."""
    d = generate_private_key()
    return b64u_encode(d), b64u_encode(public_from_private(d))


def ecdh(private_d: bytes, peer_public: bytes) -> bytes:
    pt = _scalar_mult(int.from_bytes(private_d, "big"), point_from_bytes(peer_public))
    return pt[0].to_bytes(32, "big")


def ecdsa_sign(private_d: bytes, msg: bytes) -> bytes:
    """ES256: chu ky raw r||s (64 byte)."""
    d = int.from_bytes(private_d, "big")
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    while True:
        k = secrets.randbelow(_N - 1) + 1
        r = _scalar_mult(k, _G)[0] % _N
        if not r:
            continue
        s = pow(k, -1, _N) * (z + r * d) % _N
        if s:
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def ecdsa_verify(public: bytes, msg: bytes, sig: bytes) -> bool:
    if len(sig) != 64:
        return False
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    if not (0 < r < _N and 0 < s < _N):
        return False
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    w = pow(s, -1, _N)
    q = point_from_bytes(public)
    a = _scalar_mult(z * w % _N, _G) if z * w % _N else None
    b = _scalar_mult(r * w % _N, q)
    if a is None:
        x = b[0]
    else:
        X, Y, Z = _jac_add(a[0], a[1], 1, b[0], b[1], 1)
        if not Z:
            return False
        zinv = pow(Z, -1, _P)
        x = X * zinv * zinv % _P
    return x % _N == r


# ---------------------------------------------------------------- AES-128-GCM (Python thuan)
def _make_sbox():
    sbox = [0] * 256
    p = q = 1
    while True:
        p = (p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)) & 0xFF
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        sbox[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _make_sbox()


def _xt(b):
    return ((b << 1) ^ 0x1B) & 0xFF if b & 0x80 else b << 1


def _expand_key(key: bytes):
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [_SBOX[b] for b in t[1:] + t[:1]]
            t[0] ^= rcon
            rcon = _xt(rcon)
        w.append([a ^ b for a, b in zip(w[i - 4], t)])
    return [sum(w[r * 4:r * 4 + 4], []) for r in range(11)]


def _aes_block(rk, block: bytes) -> bytes:
    s = [b ^ k for b, k in zip(block, rk[0])]
    for rnd in range(1, 11):
        s = [_SBOX[b] for b in s]
        # ShiftRows (trang thai theo cot: s[c*4 + r])
        s = [s[((c + r) % 4) * 4 + r] for c in range(4) for r in range(4)]
        if rnd != 10:
            out = []
            for c in range(4):
                a0, a1, a2, a3 = s[c * 4:c * 4 + 4]
                t = a0 ^ a1 ^ a2 ^ a3
                out += [a0 ^ t ^ _xt(a0 ^ a1), a1 ^ t ^ _xt(a1 ^ a2), a2 ^ t ^ _xt(a2 ^ a3), a3 ^ t ^ _xt(a3 ^ a0)]
            s = out
        s = [b ^ k for b, k in zip(s, rk[rnd])]
    return bytes(s)


_R = 0xE1 << 120


def _gf_mult(x: int, y: int) -> int:
    z = 0
    v = y
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= v
        v = (v >> 1) ^ _R if v & 1 else v >> 1
    return z


def aes128gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes) -> bytes:
    """Tra ve ciphertext || tag(16). Khong co AAD (dung cho Web Push)."""
    if len(key) != 16 or len(nonce) != 12:
        raise ValueError("AES-128-GCM can key 16 byte, nonce 12 byte")
    rk = _expand_key(key)
    h = int.from_bytes(_aes_block(rk, b"\x00" * 16), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    out = bytearray()
    for i in range(0, len(plaintext), 16):
        ctr = nonce + struct.pack(">I", 2 + i // 16)
        ks = _aes_block(rk, ctr)
        chunk = plaintext[i:i + 16]
        out += bytes(a ^ b for a, b in zip(chunk, ks))
    ct = bytes(out)
    g = 0
    padded = ct + b"\x00" * (-len(ct) % 16)
    for i in range(0, len(padded), 16):
        g = _gf_mult(g ^ int.from_bytes(padded[i:i + 16], "big"), h)
    g = _gf_mult(g ^ ((0 << 64) | (len(ct) * 8)), h)
    tag = int.from_bytes(_aes_block(rk, j0), "big") ^ g
    return ct + tag.to_bytes(16, "big")


# ---------------------------------------------------------------- HKDF (1 khoi, <= 32 byte)
def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:length]


def _build_body(shared: bytes, ua_public: bytes, as_public: bytes, auth: bytes, salt: bytes):
    ikm = _hkdf(auth, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    header = salt + struct.pack(">I", 4096) + bytes([len(as_public)]) + as_public
    return header, cek, nonce


def encrypt_payload_py(plaintext: bytes, ua_public: bytes, auth: bytes,
                       as_private: bytes | None = None, salt: bytes | None = None) -> bytes:
    """Ma hoa aes128gcm (Python thuan). as_private/salt chi truyen khi test (vector RFC 8291)."""
    as_private = as_private or generate_private_key()
    salt = salt or os.urandom(16)
    as_public = public_from_private(as_private)
    shared = ecdh(as_private, ua_public)
    header, cek, nonce = _build_body(shared, ua_public, as_public, auth, salt)
    return header + aes128gcm_encrypt(cek, nonce, plaintext + b"\x02")


# ---------------------------------------------------------------- WebCrypto (Cloudflare/Pyodide)
def _js():
    import js  # type: ignore
    from pyodide.ffi import to_js  # type: ignore

    def obj(d):
        return to_js(d, dict_converter=js.Object.fromEntries)

    def u8(b: bytes):
        arr = js.Uint8Array.new(len(b))
        arr.assign(b)
        return arr

    def to_bytes(buf) -> bytes:
        return bytes(js.Uint8Array.new(buf).to_py())

    return js, obj, u8, to_bytes, to_js


async def encrypt_payload_webcrypto(plaintext: bytes, ua_public: bytes, auth: bytes) -> bytes:
    js, obj, u8, to_bytes, to_js = _js()
    subtle = js.crypto.subtle
    curve = obj({"name": "ECDH", "namedCurve": "P-256"})
    eph = await subtle.generateKey(curve, True, to_js(["deriveBits"]))
    as_public = to_bytes(await subtle.exportKey("raw", eph.publicKey))
    peer = await subtle.importKey("raw", u8(ua_public), curve, False, to_js([]))
    shared = to_bytes(await subtle.deriveBits(obj({"name": "ECDH", "public": peer}), eph.privateKey, 256))
    salt = os.urandom(16)
    header, cek, nonce = _build_body(shared, ua_public, as_public, auth, salt)
    key = await subtle.importKey("raw", u8(cek), obj({"name": "AES-GCM"}), False, to_js(["encrypt"]))
    ct = to_bytes(await subtle.encrypt(obj({"name": "AES-GCM", "iv": u8(nonce)}), key, u8(plaintext + b"\x02")))
    return header + ct


async def _sign_webcrypto(private_d: bytes, public: bytes, msg: bytes) -> bytes:
    js, obj, u8, to_bytes, to_js = _js()
    subtle = js.crypto.subtle
    jwk = obj({"kty": "EC", "crv": "P-256", "d": b64u_encode(private_d),
               "x": b64u_encode(public[1:33]), "y": b64u_encode(public[33:]), "ext": True})
    key = await subtle.importKey("jwk", jwk, obj({"name": "ECDSA", "namedCurve": "P-256"}), False, to_js(["sign"]))
    return to_bytes(await subtle.sign(obj({"name": "ECDSA", "hash": "SHA-256"}), key, u8(msg)))


async def encrypt_payload(plaintext: bytes, ua_public: bytes, auth: bytes) -> bytes:
    if IS_PYODIDE:
        try:
            return await encrypt_payload_webcrypto(plaintext, ua_public, auth)
        except Exception as e:  # noqa: BLE001 - du phong Python thuan
            print(f"[web-push] WebCrypto encrypt loi, dung Python thuan: {e}")
    return encrypt_payload_py(plaintext, ua_public, auth)


# ---------------------------------------------------------------- VAPID JWT
_JWT_CACHE: dict = {}


async def vapid_authorization(audience: str, private_b64: str, public_b64: str, subject: str) -> str:
    """Header Authorization `vapid t=<jwt>, k=<public>`; JWT dung lai 12 gio cho moi dich vu push."""
    now = int(time.time())
    cache_key = (audience, public_b64, subject)
    hit = _JWT_CACHE.get(cache_key)
    if hit and hit[1] - now > 3600:
        return hit[0]
    exp = now + 12 * 3600
    header = b64u_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = b64u_encode(json.dumps({"aud": audience, "exp": exp, "sub": subject}, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode()
    d = b64u_decode(private_b64)
    pub = b64u_decode(public_b64)
    sig = None
    if IS_PYODIDE:
        try:
            sig = await _sign_webcrypto(d, pub, signing_input)
        except Exception as e:  # noqa: BLE001
            print(f"[web-push] WebCrypto sign loi, dung Python thuan: {e}")
    if sig is None:
        sig = ecdsa_sign(d, signing_input)
    value = f"vapid t={signing_input.decode()}.{b64u_encode(sig)}, k={public_b64}"
    _JWT_CACHE[cache_key] = (value, exp)
    return value
