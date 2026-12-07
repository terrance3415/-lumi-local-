"""On-device password vault. AES-256-GCM + scrypt, stdlib only.

The key and entries live in process memory while unlocked. Nothing here is logged,
spoken, or added to an LLM prompt. vault.enc holds ciphertext only.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import threading

import config

FILE = config.ROOT / "vault.enc"
AAD = b"lumi.vault.v1"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
_ALPH = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*-_"
_lock = threading.Lock()
_key = None
_entries = None

# AES S-box. GCM only needs encrypt.
_SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16"
)


def _xt(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else (a << 1) & 0xFF


def _expand(key):
    w = [key[i:i + 4] for i in range(0, 32, 4)]
    rcon = 1
    while len(w) < 60:
        t = bytearray(w[-1])
        if len(w) % 8 == 0:
            t = bytearray([_SBOX[t[1]], _SBOX[t[2]], _SBOX[t[3]], _SBOX[t[0]]])
            t[0] ^= rcon
            rcon = ((rcon << 1) ^ 0x1B) & 0xFF if rcon & 0x80 else (rcon << 1) & 0xFF
        elif len(w) % 8 == 4:
            t = bytearray(_SBOX[b] for b in t)
        w.append(bytes(a ^ b for a, b in zip(w[-8], t)))
    return w


def _mix(s):
    out = []
    for c in range(4):
        a = s[c * 4:(c + 1) * 4]
        t = a[0] ^ a[1] ^ a[2] ^ a[3]
        u = a[0]
        out.extend((
            a[0] ^ t ^ _xt(a[0] ^ a[1]),
            a[1] ^ t ^ _xt(a[1] ^ a[2]),
            a[2] ^ t ^ _xt(a[2] ^ a[3]),
            a[3] ^ t ^ _xt(a[3] ^ u),
        ))
    return out


def _encrypt_block(block, words):
    s = list(block)
    def add(rnd):
        k = b"".join(words[rnd * 4:rnd * 4 + 4])
        for i in range(16):
            s[i] ^= k[i]
    add(0)
    for rnd in range(1, 15):
        s[:] = [_SBOX[b] for b in s]
        s[:] = [s[0], s[5], s[10], s[15], s[4], s[9], s[14], s[3],
                s[8], s[13], s[2], s[7], s[12], s[1], s[6], s[11]]
        if rnd != 14:
            s[:] = _mix(s)
        add(rnd)
    return bytes(s)


def _gmul(x, y):
    z, v = 0, x
    for i in range(128):
        if (y >> (127 - i)) & 1:
            z ^= v
        v = (v >> 1) ^ 0xE1000000000000000000000000000000 if v & 1 else v >> 1
    return z


def _ghash(h, aad, ct):
    y = 0

    def blocks(data):
        if not data:
            return
        data = data + b"\x00" * ((16 - len(data) % 16) % 16)
        for i in range(0, len(data), 16):
            yield int.from_bytes(data[i:i + 16], "big")

    for b in blocks(aad):
        y = _gmul(y ^ b, h)
    for b in blocks(ct):
        y = _gmul(y ^ b, h)
    lengths = int.from_bytes((len(aad) * 8).to_bytes(8, "big") + (len(ct) * 8).to_bytes(8, "big"), "big")
    return _gmul(y ^ lengths, h)


def _inc(block):
    n = int.from_bytes(block, "big")
    return ((n >> 32) << 32 | ((n + 1) & 0xFFFFFFFF)).to_bytes(16, "big")


def gcm_encrypt(key, nonce, plaintext, aad=AAD):
    """Return (ciphertext, tag). nonce is 12 bytes."""
    words = _expand(key)
    def E(block):
        return _encrypt_block(block, words)
    h = int.from_bytes(E(b"\x00" * 16), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    ctr, out = j0, bytearray()
    for i in range(0, len(plaintext), 16):
        ctr = _inc(ctr)
        ks = E(ctr)
        chunk = plaintext[i:i + 16]
        out.extend(a ^ b for a, b in zip(chunk, ks))
    tag = bytes(a ^ b for a, b in zip(E(j0), _ghash(h, aad, bytes(out)).to_bytes(16, "big")))
    return bytes(out), tag


def gcm_decrypt(key, nonce, ct, tag, aad=AAD):
    words = _expand(key)
    def E(block):
        return _encrypt_block(block, words)
    h = int.from_bytes(E(b"\x00" * 16), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    expect = bytes(a ^ b for a, b in zip(E(j0), _ghash(h, aad, ct).to_bytes(16, "big")))
    if not hmac.compare_digest(expect, tag):
        raise ValueError("authentication failed")
    ctr, out = j0, bytearray()
    for i in range(0, len(ct), 16):
        ctr = _inc(ctr)
        ks = E(ctr)
        chunk = ct[i:i + 16]
        out.extend(a ^ b for a, b in zip(chunk, ks))
    return bytes(out)


def _derive(password, salt, n, r, p):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=64 * 1024 * 1024)


def _write(salt, n, r, p):
    nonce = os.urandom(12)
    ct, tag = gcm_encrypt(_key, nonce, json.dumps(_entries, ensure_ascii=False).encode(), AAD)
    blob = {"v": 1, "n": n, "r": r, "p": p,
            "salt": base64.b64encode(salt).decode(), "nonce": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(ct).decode(), "tag": base64.b64encode(tag).decode()}
    tmp = FILE.parent / (FILE.name + ".tmp")
    tmp.write_text(json.dumps(blob))
    os.replace(tmp, FILE)


def _params():
    blob = json.loads(FILE.read_text())
    return blob, base64.b64decode(blob["salt"]), int(blob["n"]), int(blob["r"]), int(blob["p"])


def status():
    return {"unlocked": _key is not None, "count": len(_entries) if _key is not None and _entries is not None else 0}


def lock():
    global _key, _entries
    _key, _entries = None, None
    return {"ok": True, "unlocked": False}


def unlock(password):
    global _key, _entries
    password = str(password or "")
    if len(password) < 4:
        return {"ok": False, "error": "Master password must be at least 4 characters."}
    with _lock:
        try:
            if not FILE.exists():
                salt = os.urandom(16)
                _key, _entries = _derive(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P), []
                _write(salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
                return {"ok": True, "created": True, "unlocked": True, "count": 0}
            blob, salt, n, r, p = _params()
            key = _derive(password, salt, n, r, p)
            pt = gcm_decrypt(key, base64.b64decode(blob["nonce"]), base64.b64decode(blob["ct"]),
                             base64.b64decode(blob["tag"]), AAD)
            rows = json.loads(pt)
        except Exception:
            _key, _entries = None, None
            return {"ok": False, "error": "Wrong master password."}
        _key = key
        _entries = rows if isinstance(rows, list) else []
        return {"ok": True, "created": False, "unlocked": True, "count": len(_entries)}


def _need():
    if _key is None or _entries is None:
        return {"ok": False, "error": "Vault is locked."}
    return None


def list_entries(q=""):
    err = _need()
    if err:
        return err
    q = (q or "").strip().lower()
    rows = []
    for e in _entries:
        hay = " ".join((e.get("site") or "", e.get("username") or "", e.get("notes") or "")).lower()
        if not q or q in hay:
            rows.append(dict(e))
    return {"ok": True, "entries": rows}


def save_entry(body):
    err = _need()
    if err:
        return err
    site = " ".join(str(body.get("site") or "").split())
    password = str(body.get("password") or "")
    if not site or not password:
        return {"ok": False, "error": "Site and password are required."}
    if max(len(site), len(str(body.get("username") or ""))) > 200 or len(password) > 500 or len(str(body.get("notes") or "")) > 2000:
        return {"ok": False, "error": "That entry is too long."}
    eid = str(body.get("id") or "")
    row = {"id": eid or secrets.token_hex(4), "site": site,
           "username": " ".join(str(body.get("username") or "").split())[:200],
           "password": password, "notes": str(body.get("notes") or "")[:2000]}
    with _lock:
        if eid:
            for i, e in enumerate(_entries):
                if e.get("id") == eid:
                    _entries[i] = row
                    break
            else:
                return {"ok": False, "error": "No entry with that id."}
        else:
            if len(_entries) >= 500:
                return {"ok": False, "error": "Vault is full."}
            _entries.append(row)
        _b, salt, n, r, p = _params()
        _write(salt, n, r, p)
    return {"ok": True, "entry": dict(row)}


def delete_entry(eid):
    err = _need()
    if err:
        return err
    with _lock:
        kept = [e for e in _entries if e.get("id") != eid]
        if len(kept) == len(_entries):
            return {"ok": False, "error": "No entry with that id."}
        _entries[:] = kept
        _b, salt, n, r, p = _params()
        _write(salt, n, r, p)
    return {"ok": True}


def generate(length=20):
    try:
        n = int(length)
    except (TypeError, ValueError):
        n = 20
    n = min(64, max(12, n))
    return "".join(secrets.choice(_ALPH) for _ in range(n))
