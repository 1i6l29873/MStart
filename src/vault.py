# -*- coding: utf-8 -*-
"""文件夹保护的真加密内核。

设计要点
--------
1. **主密钥是随机的 32 字节**，不是口令本身。口令只用来「包住」主密钥
   （KEK = scrypt(口令, salt)，再用 AES-GCM 把主密钥加密成 ``wrapped_key``）。
   这样做的好处：改口令不用重新加密所有文件；而且可以导出「恢复密钥」。
2. **恢复密钥 = 主密钥的 Base32 文本**，由用户在加密时自己抄下来。它和口令
   是并列的两把钥匙：有任意一把就能解开，两把都没有就真的解不开。
   这不是后门——恢复密钥不写在配置里，只在加密时显示一次。
3. **文件内容是分块 AES-256-GCM 加密**的，每块独立 nonce 并绑定块序号，
   改一个字节都会导致校验失败，不会解出垃圾数据。
4. 加密时先写密文、再回读校验、最后才删明文。任何一步出错都保留明文，
   宁可没锁上也不能丢数据。

文件格式（.vsvault）::

    b"VSV1"                         魔数
    repeat:  nonce(12) len(4,LE) ct(len)     ct 含 16 字节 GCM tag
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import struct
from pathlib import Path

MAGIC = b"VSV1"
CHUNK = 1 << 20              # 1 MiB
SUFFIX = ".vsvault"
SALT_LEN = 16
KEY_LEN = 32
SCRYPT_N = 1 << 15           # 约 0.1 秒，够挡暴力破解又不至于让用户等太久
SCRYPT_R = 8
SCRYPT_P = 1


# ------------------------------------------------------------------ 基础
def _aesgcm(key: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key)


def new_master_key() -> bytes:
    return os.urandom(KEY_LEN)


def new_salt() -> bytes:
    return os.urandom(SALT_LEN)


def _kek(pwd: str, salt: bytes) -> bytes:
    """口令 → 密钥加密密钥（KEK）。"""
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    kdf = Scrypt(salt=salt, length=KEY_LEN, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
    return kdf.derive(pwd.encode("utf-8"))


def wrap_master(master: bytes, pwd: str, salt: bytes) -> bytes:
    """用口令把主密钥包起来（存进配置的就是这坨）。"""
    nonce = os.urandom(12)
    return nonce + _aesgcm(_kek(pwd, salt)).encrypt(nonce, master, b"vstart-master")


def unwrap_master(wrapped: bytes, pwd: str, salt: bytes) -> bytes | None:
    """口令不对 / 数据被改过 → 返回 None，不抛异常。"""
    try:
        nonce, ct = wrapped[:12], wrapped[12:]
        return _aesgcm(_kek(pwd, salt)).decrypt(nonce, ct, b"vstart-master")
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ 恢复密钥
def recovery_code(master: bytes) -> str:
    """主密钥 → 人类可抄写的分组文本（Base32，去掉易混字符）。"""
    s = base64.b32encode(master).decode("ascii").rstrip("=")
    return "-".join(s[i:i + 5] for i in range(0, len(s), 5))


def parse_recovery(code: str) -> bytes | None:
    raw = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    if len(raw) < 16:
        return None
    raw += "=" * (-len(raw) % 8)
    try:
        key = base64.b32decode(raw)
    except Exception:  # noqa: BLE001
        return None
    return key if len(key) == KEY_LEN else None


def key_fingerprint(master: bytes) -> str:
    """给用户核对用的短指纹（不是密钥本身，泄露也无所谓）。"""
    return hmac.new(master, b"vstart-fingerprint", "sha256").hexdigest()[:8].upper()


# ------------------------------------------------------------------ 分块加解密
def encrypt_stream(master: bytes, fin, fout, meta: dict | None = None) -> int:
    """从 fin 读到 fout（密文）。返回写入的明文字节数。

    第 0 块固定是元数据（原文件名、修改时间），解密后据此还原时间戳。
    """
    a = _aesgcm(master)
    fout.write(MAGIC)
    payload = json.dumps(meta or {}, ensure_ascii=False).encode("utf-8")
    nonce = os.urandom(12)
    ct = a.encrypt(nonce, payload, MAGIC + struct.pack("<I", 0))
    fout.write(nonce)
    fout.write(struct.pack("<I", len(ct)))
    fout.write(ct)

    total = 0
    idx = 1
    while True:
        block = fin.read(CHUNK)
        if not block:
            break
        nonce = os.urandom(12)
        ct = a.encrypt(nonce, block, MAGIC + struct.pack("<I", idx))
        fout.write(nonce)
        fout.write(struct.pack("<I", len(ct)))
        fout.write(ct)
        total += len(block)
        idx += 1
    return total


def _read_chunk(a, fin, idx: int) -> bytes:
    nonce = fin.read(12)
    if not nonce:
        return b""
    if len(nonce) < 12:
        raise ValueError("文件已损坏（块头不完整）")
    head = fin.read(4)
    if len(head) < 4:
        raise ValueError("文件已损坏（长度字段不完整）")
    n = struct.unpack("<I", head)[0]
    ct = fin.read(n)
    if len(ct) < n:
        raise ValueError("文件已损坏（数据块不完整）")
    return a.decrypt(nonce, ct, MAGIC + struct.pack("<I", idx))


def decrypt_stream(master: bytes, fin, fout) -> tuple[dict, int]:
    """从 fin 读密文写到 fout。返回 (元数据, 明文字节数)。校验失败抛 ValueError。"""
    if fin.read(4) != MAGIC:
        raise ValueError("不是本程序生成的加密文件")
    a = _aesgcm(master)
    raw_meta = _read_chunk(a, fin, 0)
    try:
        meta = json.loads(raw_meta.decode("utf-8")) if raw_meta else {}
    except Exception:  # noqa: BLE001
        meta = {}
    total = 0
    idx = 1
    while True:
        block = _read_chunk(a, fin, idx)
        if not block:
            break
        fout.write(block)
        total += len(block)
        idx += 1
    return meta, total


def encrypt_file(master: bytes, src: Path) -> Path:
    """原地加密：生成 ``src.vsvault``，并回读校验，通过后删掉明文。"""
    dst = src.with_name(src.name + SUFFIX)
    tmp = dst.with_name(dst.name + ".part")
    st = src.stat()
    meta = {"name": src.name, "mtime": st.st_mtime, "size": st.st_size}
    size = st.st_size
    with open(src, "rb") as fi, open(tmp, "wb") as fo:
        encrypt_stream(master, fi, fo, meta)
    # 回读校验：解出来的字节数必须和原文件一致，且 GCM 全部通过
    try:
        with open(tmp, "rb") as fi, open(os.devnull, "wb") as fo:
            _, got = decrypt_stream(master, fi, fo)
        if got != size:
            raise ValueError(f"校验失败：解出 {got} 字节，原文件 {size} 字节")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, dst)
    src.unlink()
    return dst


def decrypt_file(master: bytes, src: Path) -> Path:
    """把 ``src``（.vsvault）解回原文件，成功后删掉密文，并还原修改时间。"""
    if not src.name.endswith(SUFFIX):
        raise ValueError("不是加密文件")
    out = src.with_name(src.name[: -len(SUFFIX)])
    tmp = out.with_name(out.name + ".part")
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            meta, _ = decrypt_stream(master, fi, fo)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, out)
    src.unlink()
    try:
        if meta.get("mtime"):
            os.utime(out, (meta["mtime"], meta["mtime"]))
    except OSError:
        pass
    return out


def looks_encrypted(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == MAGIC
    except OSError:
        return False
