# -*- coding: utf-8 -*-
"""口令与保护逻辑（文件夹保护 / 栏目加密 / 登录验证 / 锁定验证）。

原版语义：
- 文件夹保护：为若干“文件夹”快捷项加口令，打开前必须输入（默认口令 12345）。
- 栏目加密：栏目可单独加密，展开/启动前输入口令。
- 登录验证：启动程序时要求输入口令，否则退出。
- 锁定验证：启用“启动锁定”后，取消锁定时需要口令。

说明：原版把口令哈希保存在 User50\\enFolder.vsf 中（32 位十六进制），
其具体算法未完全还原；这里用带固定前缀的 SHA-256，功能等价但不与之逐字节兼容。
"""
from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

import ui_tokens as T

import vault

from errlog import swallow as _swallow


SALT = "VStart50"


def hash_pwd(pwd: str) -> str:
    return hashlib.sha256((SALT + "|" + (pwd or "")).encode("utf-8")).hexdigest()


def verify(pwd: str, digest: str) -> bool:
    return bool(digest) and hash_pwd(pwd) == digest


# ---------------------------------------------------------------- 通用口令框
def ask_password(parent, title: str, prompt: str, digest: str | None = None) -> str | None:
    """弹出口令输入框；digest 非空时校验，错误则提示并保持打开。取消返回 None。

    提示文字按 324px 自动换行，窗口高度跟着行数长——否则长提示会被截断。
    """
    d = tk.Toplevel(parent)
    d.title(title)
    d.transient(parent)
    d.resizable(False, False)
    d.grab_set()
    w = 360
    lines = max(1, (len(prompt) + 21) // 22)      # 9 号字约 15px/汉字，324px 约 21 字
    h = 150 + 20 * (lines - 1)
    d.geometry("%dx%d+%d+%d" % (w, h,
                               (d.winfo_screenwidth() - w) // 2,
                               (d.winfo_screenheight() - h) // 2))
    tk.Label(d, text=prompt, font=("Microsoft YaHei", 9), anchor="w",
             justify="left", wraplength=324).pack(fill="x", padx=18, pady=(22, 6))
    var = tk.StringVar()
    entry = tk.Entry(d, textvariable=var, show="*", width=38)
    entry.pack(padx=18, pady=2)
    entry.focus_set()
    state = {"value": None, "done": False}

    def ok(_e=None):
        value = var.get()
        if digest is not None and not verify(value, digest):
            messagebox.showerror(title, "口令错误，请重试。", parent=d)
            var.set("")
            entry.focus_set()
            return
        state["value"] = value
        state["done"] = True
        d.destroy()

    def cancel(_e=None):
        state["done"] = True
        d.destroy()

    bar = tk.Frame(d)
    bar.pack(side="bottom", pady=12)
    tk.Button(bar, text="确定", width=10, command=ok).pack(side="left", padx=8)
    tk.Button(bar, text="取消", width=10, command=cancel).pack(side="left", padx=8)
    d.bind("<Return>", ok)
    d.bind("<Escape>", cancel)
    parent.wait_window(d)
    return state["value"]


def set_password(parent, title: str) -> str | None:
    """两次输入设置新口令，返回哈希；取消或为空返回 None。"""
    first = ask_password(parent, title, "请输入新口令：")
    if not first:
        return None
    second = ask_password(parent, title, "请再次输入新口令：")
    if second is None:
        return None
    if first != second:
        messagebox.showerror(title, "两次输入不一致，未修改。", parent=parent)
        return None
    return hash_pwd(first)


def ask_new_password(parent, title: str, min_len: int = 6,
                     prompt: str = "设置口令",
                     confirm: str = "再输入一次确认：") -> str | None:
    """两次输入设置新口令，返回**明文**口令（加密要用它派生密钥）。"""
    while True:
        first = ask_password(parent, title, f"{prompt}（至少 {min_len} 位，中文英文都可以）：")
        if first is None:
            return None
        if len(first) < min_len:
            messagebox.showwarning(title, f"至少要 {min_len} 位。", parent=parent)
            continue
        second = ask_password(parent, title, confirm)
        if second is None:
            return None
        if first != second:
            messagebox.showwarning(title, "两次输入不一致，请重新设置。", parent=parent)
            continue
        return first


def ask_recovery(parent, title: str = "恢复密钥") -> str | None:
    """让用户输入自己设置的恢复密钥（中文英文都行）。"""
    return ask_password(parent, title, "请输入恢复密钥（你自己设的那串文字）：")


# ---------------------------------------------------------------- 文件夹保护
# 真锁：用 NTFS 权限（icacls）对当前用户拒绝读取/遍历。
# 上锁后资源管理器里也打不开（提示“拒绝访问”），不依赖本程序是否在运行；
# 解锁 = 用口令把那条 deny 权限删掉。
DEFAULT_PWD = "12345"

# 这些位置不允许上锁：锁了会把系统或本程序自己弄坏
_CREATE_NO_WINDOW = 0x08000000


def _norm(path: str) -> str:
    p = (path or "").strip().strip('"')
    p = p.replace("/", "\\")
    return p.rstrip("\\").lower()


def _user() -> str:
    return os.environ.get("USERNAME") or os.environ.get("USER") or ""


def _forbidden_roots() -> list[tuple[str, bool]]:
    """(路径, 是否连子目录一起禁)。

    系统目录和本程序自己的目录，连子目录也不许锁 —— 否则一锁就把程序
    或系统弄坏（这一条曾经漏掉，把 src 目录锁成了只读不可改）。
    """
    roots = [
        (os.environ.get("SystemRoot", r"C:\Windows"), True),
        (os.environ.get("ProgramFiles", r"C:\Program Files"), True),
        (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), True),
        (os.environ.get("SystemDrive", "C:") + "\\Users", False),
        (os.environ.get("USERPROFILE", ""), False),
    ]
    try:
        import app_paths
        roots.append((str(app_paths.app_dir()), True))
        roots.append((str(app_paths.config_dir()), True))
    except Exception as exc:
        _swallow('security._forbidden_roots', exc)
    return [(r, sub) for r, sub in roots if r]


def _run_icacls(args: list[str]) -> tuple[bool, str]:
    try:
        cp = subprocess.run(["icacls"] + args, capture_output=True, timeout=60,
                            creationflags=_CREATE_NO_WINDOW)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    out = b""
    for chunk in (cp.stdout, cp.stderr):
        if chunk:
            out += chunk
    try:
        text = out.decode("mbcs", "replace")
    except Exception:
        text = out.decode("utf-8", "replace")
    return cp.returncode == 0, text.strip()


# ---------------------------------------------------------------- 直接读 DACL
# 为什么不用「打开试一下」判断是否上锁：Windows 对目录的 FILE_LIST_DIRECTORY
# 检查很宽松，被 deny 了 os.scandir 照样能列出文件名，靠它判断会漏。
# 这里直接读安全描述符里针对当前用户的 deny 掩码，准确且不碰文件内容。
_win = {}
_USER_SID: str | None = None


def _api():
    if _win:
        return _win
    try:
        import ctypes
        from ctypes import wintypes

        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.HANDLE)]
        adv.GetNamedSecurityInfoW.argtypes = [
            wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p)]
        adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p,
                                              ctypes.POINTER(ctypes.c_void_p)]
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        _win.update(ctypes=ctypes, wintypes=wintypes, adv=adv, k32=k32)
    except Exception:  # noqa: BLE001
        _win["failed"] = True
    return _win


def _user_sid() -> str | None:
    global _USER_SID
    if _USER_SID is not None:
        return _USER_SID or None
    api = _api()
    if api.get("failed"):
        _USER_SID = ""
        return None
    ctypes, wintypes = api["ctypes"], api["wintypes"]
    adv, k32 = api["adv"], api["k32"]
    try:
        h = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(h)):
            _USER_SID = ""
            return None
        need = wintypes.DWORD()
        adv.GetTokenInformation(h, 1, None, 0, ctypes.byref(need))
        buf = ctypes.create_string_buffer(max(need.value, 16))
        if not adv.GetTokenInformation(h, 1, buf, need.value, ctypes.byref(need)):
            _USER_SID = ""
            return None
        sid_ptr = ctypes.c_void_p.from_address(ctypes.addressof(buf)).value
        out = ctypes.c_void_p()
        if sid_ptr and adv.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr),
                                                  ctypes.byref(out)) and out.value:
            _USER_SID = ctypes.wstring_at(out.value)
            k32.LocalFree(out)
        else:
            _USER_SID = ""
    except Exception:  # noqa: BLE001
        _USER_SID = ""
    return _USER_SID or None


def _deny_mask(path: str, explicit_only: bool = False) -> int:
    """DACL 里针对当前用户的所有 deny ACE 掩码按位或；读不到返回 0。

    explicit_only=True 时只算「本对象自己写的那条」，忽略从上级继承来的
    —— 解锁必须打在真正持锁的那一层，否则删不掉。
    """
    api = _api()
    if api.get("failed"):
        return 0
    ctypes, wintypes = api["ctypes"], api["wintypes"]
    adv, k32 = api["adv"], api["k32"]
    me = _user_sid()
    if not me:
        return 0
    pdacl = ctypes.c_void_p()
    psec = ctypes.c_void_p()
    try:
        rc = adv.GetNamedSecurityInfoW(ctypes.c_wchar_p(path), 1, 0x00000004,
                                       None, None, ctypes.byref(pdacl), None,
                                       ctypes.byref(psec))
        if rc != 0 or not pdacl.value:
            return 0
        base = pdacl.value
        count = ctypes.c_uint16.from_address(base + 4).value
        addr = base + 8
        mask = 0
        for _ in range(count):
            ace_type = ctypes.c_ubyte.from_address(addr).value
            ace_flags = ctypes.c_ubyte.from_address(addr + 1).value   # ACE_HEADER.AceFlags
            ace_size = ctypes.c_uint16.from_address(addr + 2).value
            if ace_size < 8:
                break
            if ace_type in (0x01, 0x0A, 0x0B):     # ACCESS_DENIED 系列
                if explicit_only and (ace_flags & 0x10):   # INHERITED_ACE
                    addr += ace_size
                    continue
                m = ctypes.c_uint32.from_address(addr + 4).value
                out = ctypes.c_void_p()
                if adv.ConvertSidToStringSidW(ctypes.c_void_p(addr + 8),
                                              ctypes.byref(out)) and out.value:
                    s = ctypes.wstring_at(out.value)
                    k32.LocalFree(out)
                    if s.lower() == me.lower():
                        mask |= m
            addr += ace_size
        return mask
    except Exception:  # noqa: BLE001
        return 0
    finally:
        if psec.value:
            try:
                k32.LocalFree(psec)
            except Exception as exc:  # noqa: BLE001
                _swallow('security._deny_mask', exc)


def locked_root(path: str) -> str | None:
    """往上找真正持锁的那一层（自己写了 deny 的那个文件夹/文件）。"""
    p = _norm(path)
    for _ in range(12):
        if not p:
            break
        if _deny_mask(p, explicit_only=True) & 0x1:
            return p
        parent = os.path.dirname(p)
        if not parent or parent == p:
            break
        p = parent
    return None



def _check_lockable(path: str) -> str | None:
    p = _norm(path)
    if not p:
        return "路径为空"
    if len(p) <= 3:
        return "不能锁整个磁盘"
    for r, forbid_children in _forbidden_roots():
        nr = _norm(r)
        if not nr:
            continue
        if p == nr or nr.startswith(p + "\\"):
            return f"这个位置不能锁（会波及 {r}）"
        if forbid_children and p.startswith(nr + "\\"):
            return f"这个位置不能锁（在 {r} 里面，锁了程序或系统会坏）"
    if not os.path.exists(path):
        return "路径不存在"
    return None


# 上锁状态要频繁查（每帧画小锁），真去碰一次文件系统太贵，加 2 秒缓存
_LOCK_TTL = 2.0
_lock_cache: dict[str, tuple[float, bool]] = {}


def _invalidate(path: str) -> None:
    """清缓存：目标本身 + 它下面所有子项（上锁/解锁会连带改变子项）。"""
    key = _norm(path)
    for k in list(_lock_cache):
        if k == key or k.startswith(key + "\\"):
            _lock_cache.pop(k, None)


def is_locked_path(path: str, is_dir: bool | None = None) -> bool:
    """是否已上锁：DACL 里针对当前用户 deny 了「读数据 / 列目录」就算。"""
    key = _norm(path)
    now = time.time()
    hit = _lock_cache.get(key)
    if hit is not None and now - hit[0] < _LOCK_TTL:
        return hit[1]
    mask = _deny_mask(path)
    locked = bool(mask & 0x1)              # FILE_READ_DATA == FILE_LIST_DIRECTORY
    if not mask:
        # 读不到 DACL（网络盘 / 特殊卷）时退回实际访问测试
        if is_dir is None:
            is_dir = os.path.isdir(path)
        try:
            if is_dir:
                it = os.scandir(path)
                it.close()
            else:
                with open(path, "rb"):
                    pass
            locked = False
        except PermissionError:
            locked = True
        except OSError:
            locked = False
    _lock_cache[key] = (now, locked)
    return locked


def lock_path(path: str) -> str | None:
    """给一个文件/文件夹上锁。返回错误信息，成功返回 None。

    写两条 ACE：
    1. 目标本身显式 deny（不带 OI/CI）—— 资源管理器点进去直接「无权访问」；
    2. 目录再补一条可继承的「拒读」—— 里面的文件按完整路径也读不到。
    两条都不 deny 同步/读控制权，所以任何时候都能用 icacls 解回来。
    """
    err = _check_lockable(path)
    if err:
        return err
    user = _user()
    if not user:
        return "取不到当前用户名"
    is_dir = os.path.isdir(path)
    _invalidate(path)
    errs = []
    ok, out = _run_icacls([path, "/deny", f"{user}:(F)"])
    if not ok:
        errs.append(out or "第一条权限写入失败")
    spec = "(OI)(CI)(RD,RA)" if is_dir else "(RD,RA)"
    ok, out = _run_icacls([path, "/deny", f"{user}:{spec}"])
    if not ok:
        errs.append(out or "第二条权限写入失败")
    _invalidate(path)
    if not is_locked_path(path, is_dir):
        return "；".join(errs) or "权限已写入但仍能访问（可能被上级目录的继承权限放行）"
    return None


def unlock_path(path: str) -> str | None:
    """解锁：删掉本程序加的那几条 deny。返回错误信息，成功返回 None。

    带 /T：目录上那条可继承的 ACE 会被复制到子项里，只删父级的话子项
    会留下一条「孤儿」继承 ACE，文件照样读不出来。
    """
    user = _user()
    if not user:
        return "取不到当前用户名"
    _invalidate(path)
    ok, out = _run_icacls([path, "/remove:d", user, "/T", "/C"])
    _invalidate(path)
    if is_locked_path(path):
        ok2, out2 = _run_icacls([path, "/remove:d", user])
        _invalidate(path)
        if is_locked_path(path):
            # 还是锁着：往上找真正持锁的那一层再删一次
            root = locked_root(path)
            if root and _norm(root) != _norm(path):
                _run_icacls([root, "/remove:d", user, "/T", "/C"])
                _invalidate(root)
                _invalidate(path)
            if is_locked_path(path):
                return (out2 or out or "权限没能去掉（可能被上级目录的继承权限锁住）").strip()
    return None


def protected_paths(app) -> list[str]:
    """受保护的文件夹 + 文件（原样保存，比较时才归一化）。"""
    opt = app.cfg["options"]
    out: list[str] = []
    for key in ("protected_folders", "protected_files"):
        for p in opt.get(key) or []:
            p = str(p or "").strip()
            if p:
                out.append(p)
    return out


def _is_dir_item(app, path: str) -> bool:
    folders = {_norm(x) for x in (app.cfg["options"].get("protected_folders") or [])}
    return _norm(path) in folders


def is_protected(app, target: str) -> bool:
    """target 是否就是某个受保护文件，或位于某个受保护文件夹下。"""
    t = _norm(target)
    if not t:
        return False
    for f in protected_paths(app):
        nf = _norm(f)
        if not nf:
            continue
        if t == nf or t.startswith(nf + "\\"):
            return True
    return False


# 兼容旧名字（其它模块可能还在调）
is_protected_folder = is_protected


def owner_of(app, target: str) -> str | None:
    """target 归属哪个受保护项（取最长匹配）。"""
    t = _norm(target)
    best = None
    for f in protected_paths(app):
        nf = _norm(f)
        if nf and (t == nf or t.startswith(nf + "\\")):
            if best is None or len(nf) > len(_norm(best)):
                best = f
    return best


def locked_paths(app) -> list[str]:
    """当前真正处于上锁状态的受保护项。"""
    return [p for p in protected_paths(app) if is_locked_path(p, _is_dir_item(app, p))]


def is_locked_target(app, target: str, locked: list[str] | None = None) -> bool:
    locked = locked_paths(app) if locked is None else locked
    t = _norm(target)
    if not t:
        return False
    for p in locked:
        n = _norm(p)
        if n and (t == n or t.startswith(n + "\\")):
            return True
    return False


def is_locked(app) -> bool:
    """保护开着、有受保护对象、且至少有一项真的锁着。"""
    return bool(app.cfg["options"].get("folder_guard") and locked_paths(app))


def lock_all(app) -> tuple[int, list[str]]:
    """把全部受保护项上锁。返回 (成功数, 错误列表)。"""
    done, errs = 0, []
    for p in protected_paths(app):
        err = lock_path(p)
        if err:
            errs.append(f"{p}：{err}")
        else:
            done += 1
    if done:
        app.cfg["options"]["folder_unlocked"] = False
        try:
            app.save()
        except Exception as exc:
            _swallow('security.lock_all', exc)
    return done, errs


def unlock_all(app) -> tuple[int, list[str]]:
    done, errs = 0, []
    for p in protected_paths(app):
        err = unlock_path(p)
        if err:
            errs.append(f"{p}：{err}")
        else:
            done += 1
    if done:
        app.cfg["options"]["folder_unlocked"] = True
        try:
            app.save()
        except Exception as exc:
            _swallow('security.unlock_all', exc)
    return done, errs


def relock_if_needed(app) -> tuple[int, list[str]]:
    """启动/退出时按「退出时自动重新上锁」把还没锁的受保护项补上锁。"""
    opt = app.cfg["options"]
    if not opt.get("folder_guard") or not opt.get("relock_on_exit"):
        return 0, []
    done, errs = 0, []
    for p in protected_paths(app):
        if is_locked_path(p, _is_dir_item(app, p)):
            continue                     # 已经锁着，不用再跑一次 icacls
        err = lock_path(p)
        if err:
            errs.append(f"{p}：{err}")
        else:
            done += 1
    if done:
        opt["folder_unlocked"] = False
        try:
            app.save()
        except Exception as exc:
            _swallow('security.relock_if_needed', exc)
    return done, errs


def require_folder_pwd(app, target: str) -> bool:
    """要打开的目标在锁里时，先要口令，答对就解密（解开后保持解锁）。

    返回 True 表示可以继续打开。
    """
    opt = app.cfg["options"]
    if not opt.get("folder_guard"):
        return True
    if not is_protected(app, target):
        return True
    owner = owner_of(app, target)
    if owner is None:
        return True
    encrypted = has_vault_files(owner)
    if not (encrypted or is_locked_path(owner, _is_dir_item(app, owner))):
        return True                       # 没上锁，直接放行

    if vault_ready(app):
        pwd = ask_password(app, "文件夹保护",
                           "该文件/文件夹已加密，请输入口令：")
        if pwd is None:
            return False
        master = vault_unwrap(app, pwd)
        if not master:
            messagebox.showerror("文件夹保护",
                                 "口令不对。\n忘了口令的话，请到「文件夹保护」里用恢复密钥解锁。",
                                 parent=app)
            return False
        unlock_path(owner)                 # 先撤 ACL，否则自己都读不了
        _files, errs = vault_unlock_item(app, master, owner)
        if errs:
            messagebox.showerror("文件夹保护",
                                 "解密失败：\n" + "\n".join(errs[:5]), parent=app)
            return False
        opt["folder_unlocked"] = True
        try:
            app.save()
        except Exception as exc:  # noqa: BLE001
            _swallow('security.require_folder_pwd', exc)
        return True

    # 老配置：只有 ACL 锁，没有加密密钥
    digest = opt.get("folder_pwd_hash") or hash_pwd(DEFAULT_PWD)
    pwd = ask_password(app, "文件夹保护", "该文件/文件夹已上锁，请输入口令：", digest)
    if pwd is None:
        return False
    # 文件上的 deny 可能是从受保护文件夹继承来的，必须打在真正持锁的那一层
    root = locked_root(owner) or owner
    err = unlock_path(root)
    if err:
        messagebox.showerror("文件夹保护", f"解锁失败：\n{err}", parent=app)
        return False
    opt["folder_unlocked"] = True
    try:
        app.save()
    except Exception as exc:
        _swallow('security.require_folder_pwd', exc)
    return True


def reset_password(app) -> tuple[int, list[str]]:
    """老配置（只有 ACL 锁）的口令重置。

    一旦用过加密（vault_locked），这个口子必须关掉——否则就成了「不用口令也能
    解开」的后门，等于白加密。
    """
    if vault_is_locked(app) or vault_ready(app):
        return 0, ["内容已加密，必须用口令或恢复密钥解开"]
    done, errs = unlock_all(app)
    opt = app.cfg["options"]
    opt["folder_pwd_hash"] = ""
    opt["folder_unlocked"] = True
    try:
        app.save()
    except Exception as exc:
        _swallow('security.reset_password', exc)
    return done, errs


def lock_now(app) -> None:
    """立即上锁（兼容旧调用）。"""
    lock_all(app)


# ---------------------------------------------------------------- 加密保管
# 口令不直接加密文件，而是把随机主密钥「包」起来；文件用主密钥加密。
# 好处：改口令不用重加密全部文件，而且能导出「恢复密钥」给用户自己保管。

def _vsalt(app) -> bytes | None:
    s = app.cfg["options"].get("vault_salt")
    if not s:
        return None
    try:
        return bytes.fromhex(s)
    except ValueError:
        return None


def vault_ready(app) -> bool:
    """是否已经建过密钥（配置里有 salt + wrapped）。"""
    return bool(_vsalt(app) and app.cfg["options"].get("vault_wrapped"))


def vault_fingerprint(app) -> str:
    return str(app.cfg["options"].get("vault_fp") or "")


def vault_unwrap(app, pwd: str) -> bytes | None:
    """口令 → 主密钥；口令不对返回 None。"""
    salt = _vsalt(app)
    wrapped = app.cfg["options"].get("vault_wrapped")
    if not salt or not wrapped:
        return None
    try:
        raw = base64.b64decode(wrapped)
    except Exception:  # noqa: BLE001
        return None
    return vault.unwrap_master(raw, pwd, salt)


def vault_init(app, pwd: str, recovery: str | None = None) -> bytes:
    """首次建立密钥，返回主密钥。

    ``recovery`` 是用户自己设的恢复密钥（中文英文都行）。它和主口令各自把同一个
    主密钥包一份存下来——两把钥匙都能开，但都不以明文落盘。
    """
    salt = vault.new_salt()
    master = vault.new_master_key()
    opt = app.cfg["options"]
    opt["vault_salt"] = salt.hex()
    opt["vault_wrapped"] = base64.b64encode(
        vault.wrap_master(master, pwd, salt)).decode("ascii")
    opt["vault_fp"] = vault.key_fingerprint(master)
    if recovery:
        vault_set_recovery(app, master, recovery, save=False)
    try:
        app.save()
    except Exception as exc:  # noqa: BLE001
        _swallow('security.vault_init', exc)
    return master


def vault_set_recovery(app, master: bytes, text: str, save: bool = True) -> None:
    """用用户自己设的文字（中文/英文）再包一份主密钥。"""
    salt = vault.new_salt()
    opt = app.cfg["options"]
    opt["vault_recovery_salt"] = salt.hex()
    opt["vault_recovery_wrapped"] = base64.b64encode(
        vault.wrap_master(master, text, salt)).decode("ascii")
    opt["vault_recovery_hint"] = (text[:1] + "***") if text else ""
    if save:
        try:
            app.save()
        except Exception as exc:  # noqa: BLE001
            _swallow('security.vault_set_recovery', exc)


def has_recovery(app) -> bool:
    return bool(app.cfg["options"].get("vault_recovery_wrapped"))


def vault_unwrap_recovery(app, text: str) -> bytes | None:
    """用恢复密钥解出主密钥；不对返回 None。"""
    opt = app.cfg["options"]
    salt = opt.get("vault_recovery_salt")
    wrapped = opt.get("vault_recovery_wrapped")
    if not salt or not wrapped:
        return None
    try:
        raw = base64.b64decode(wrapped)
        return vault.unwrap_master(raw, text, bytes.fromhex(salt))
    except Exception:  # noqa: BLE001
        return None


def vault_rekey(app, master: bytes, new_pwd: str) -> None:
    """换口令：只重新包一遍主密钥，文件不用动。"""
    salt = vault.new_salt()
    opt = app.cfg["options"]
    opt["vault_salt"] = salt.hex()
    opt["vault_wrapped"] = base64.b64encode(
        vault.wrap_master(master, new_pwd, salt)).decode("ascii")
    opt["vault_fp"] = vault.key_fingerprint(master)
    try:
        app.save()
    except Exception as exc:  # noqa: BLE001
        _swallow('security.vault_rekey', exc)


def _iter_plain_files(path):
    """列出待加密的明文文件（跳过已加密的和半成品）。"""
    p = Path(path)
    if p.is_file():
        if not p.name.endswith(vault.SUFFIX) and not p.name.endswith(".part"):
            yield p
        return
    for root, dirs, files in os.walk(p):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for name in files:
            if name.endswith(vault.SUFFIX) or name.endswith(".part"):
                continue
            yield Path(root) / name


def _iter_vault_files(path):
    p = Path(path)
    if p.is_file():
        if p.name.endswith(vault.SUFFIX):
            yield p
        return
    for root, dirs, files in os.walk(p):
        for name in files:
            if name.endswith(vault.SUFFIX):
                yield Path(root) / name


def vault_lock_item(app, master: bytes, path: str) -> tuple[int, list[str]]:
    """把一个文件/文件夹的内容加密。返回 (加密文件数, 错误列表)。"""
    done, errs = 0, []
    for f in list(_iter_plain_files(path)):
        try:
            vault.encrypt_file(master, f)
            done += 1
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{f}：{exc}")
    return done, errs


def vault_unlock_item(app, master: bytes, path: str) -> tuple[int, list[str]]:
    """把一个文件/文件夹的内容解密。返回 (解密文件数, 错误列表)。"""
    done, errs = 0, []
    for f in list(_iter_vault_files(path)):
        try:
            vault.decrypt_file(master, f)
            done += 1
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{f}：{exc}")
    return done, errs


def vault_is_locked(app) -> bool:
    return bool(app.cfg["options"].get("vault_locked"))


def has_plain_files(path: str) -> bool:
    return any(True for _ in _iter_plain_files(path))


def has_vault_files(path: str) -> bool:
    return any(True for _ in _iter_vault_files(path))


def lock_all_vault(app, master: bytes) -> tuple[int, list[str]]:
    """全部受保护项：先加密内容，再叠加 ACL 拒绝（双保险）。"""
    files, errs = 0, []
    for p in protected_paths(app):
        if not os.path.exists(p):
            errs.append(f"{p}：路径不存在")
            continue
        n, e = vault_lock_item(app, master, p)
        files += n
        errs.extend(e)
        if not e:
            err = lock_path(p)          # 内容已加密，再拒绝读取
            if err:
                errs.append(f"{p}（加密成功，但 ACL 未生效）：{err}")
    opt = app.cfg["options"]
    opt["vault_locked"] = True
    opt["folder_unlocked"] = False
    try:
        app.save()
    except Exception as exc:  # noqa: BLE001
        _swallow('security.lock_all_vault', exc)
    return files, errs


def unlock_all_vault(app, master: bytes) -> tuple[int, list[str]]:
    """先撤 ACL，再解密内容。"""
    files, errs = 0, []
    for p in protected_paths(app):
        if not os.path.exists(p):
            errs.append(f"{p}：路径不存在")
            continue
        unlock_path(p)                  # 自己加的 deny 先撤掉，否则读不了
        n, e = vault_unlock_item(app, master, p)
        files += n
        errs.extend(e)
    opt = app.cfg["options"]
    opt["vault_locked"] = False
    opt["folder_unlocked"] = True
    try:
        app.save()
    except Exception as exc:  # noqa: BLE001
        _swallow('security.unlock_all_vault', exc)
    return files, errs


def dialog_folder_guard(app):
    """文件夹保护管理器：口令 + 受保护项 + 上锁/解锁。"""
    opt = app.cfg["options"]
    d = tk.Toplevel(app)
    d.title("文件夹保护")
    d.transient(app)
    d.resizable(False, False)
    w, h = 600, 520
    d.geometry("%dx%d+%d+%d" % (w, h,
                               (d.winfo_screenwidth() - w) // 2,
                               (d.winfo_screenheight() - h) // 2))

    head = tk.Frame(d)
    head.pack(side="top", fill="x", padx=12, pady=(10, 2))
    tk.Label(head, text="受保护的文件 / 文件夹（上锁后内容会被加密，只有口令能解）：",
             font=("Microsoft YaHei", 9)).pack(side="left")

    body = tk.Frame(d)
    body.pack(fill="both", expand=True, padx=12, pady=(4, 0))
    sb = tk.Scrollbar(body)
    sb.pack(side="right", fill="y")
    listbox = tk.Listbox(body, height=10, activestyle="dotbox",
                         font=("Microsoft YaHei", 9), yscrollcommand=sb.set)
    listbox.pack(side="left", fill="both", expand=True)
    sb.config(command=listbox.yview)

    status = tk.StringVar()
    tk.Label(d, textvariable=status, anchor="w",
             font=("Microsoft YaHei", 9), fg="#333333").pack(fill="x", padx=14, pady=(6, 0))

    relock = tk.BooleanVar(value=bool(opt.get("relock_on_exit")))

    def _toggle_relock():
        opt["relock_on_exit"] = bool(relock.get())
        app.save()

    tk.Checkbutton(d, text="退出 MStart 时自动重新上锁", variable=relock,
                   command=_toggle_relock,
                   font=("Microsoft YaHei", 9)).pack(anchor="w", padx=12, pady=(4, 0))

    tk.Label(d, justify="left", anchor="w", fg=T.TEXT_SECONDARY, font=("Microsoft YaHei", 8),
             wraplength=568,
             text=("上锁 = 用 AES-256 把文件内容加密（原文件被 .vsvault 密文替换），再叠加 NTFS 拒绝读取。\n"
                   "没有主口令、也没有恢复密钥，谁都解不开——包括本程序和系统管理员。\n"
                   "恢复密钥由你自己设置，中文英文都行；它和主口令各把同一把主密钥包一份。\n"
                   "两把钥匙都丢了，数据就永久无法恢复。")).pack(
                       fill="x", padx=14, pady=(2, 0))

    def refresh():
        listbox.delete(0, "end")
        folders = {_norm(x) for x in (opt.get("protected_folders") or [])}
        locked = 0
        for p in protected_paths(app):
            is_dir = _norm(p) in folders
            tag = "[文件夹] " if is_dir else "[文件]   "
            if has_vault_files(p):
                state = "已加密"
            elif is_locked_path(p, is_dir):
                state = "已锁定"
            else:
                state = "未锁定"
            if state != "未锁定":
                locked += 1
            listbox.insert("end", f"{tag}{p}    〔{state}〕")
        parts = ["状态：%s" % ("已启用" if opt.get("folder_guard") else "未启用"),
                 "受保护 %d 项" % len(protected_paths(app)),
                 "已上锁 %d 项" % locked,
                 "主口令：%s" % ("已设置" if vault_ready(app) else "未设置"),
                 "恢复密钥：%s" % ("已设置" if has_recovery(app) else "未设置")]
        status.set("　".join(parts))

    def _add(key: str, path: str) -> None:
        lst = opt.setdefault(key, [])
        if not isinstance(lst, list):
            lst = opt[key] = []
        norm = _norm(path)
        if any(_norm(x) == norm for x in lst):
            return
        lst.append(path)
        opt["folder_guard"] = True
        app.save()
        refresh()

    def add_folder():
        from tkinter import filedialog
        p = filedialog.askdirectory(title="选择要保护的文件夹")
        if p:
            _add("protected_folders", os.path.normpath(p))

    def add_file():
        from tkinter import filedialog
        ps = filedialog.askopenfilenames(title="选择要保护的文件")
        for p in ps or ():
            _add("protected_files", os.path.normpath(p))
        if ps:
            refresh()

    def del_item():
        sel = listbox.curselection()
        if not sel:
            return
        i = int(sel[0])
        all_paths = protected_paths(app)
        if not (0 <= i < len(all_paths)):
            return
        target = all_paths[i]
        if is_locked_path(target, _is_dir_item(app, target)):
            if not messagebox.askyesno(
                    "文件夹保护",
                    f"“{target}”还锁着，移除前会先解锁。\n继续吗？", parent=d):
                return
            unlock_path(target)
        n = _norm(target)
        for key in ("protected_folders", "protected_files"):
            lst = opt.get(key) or []
            opt[key] = [x for x in lst if _norm(x) != n]
        app.save()
        refresh()

    def _ask_master(prompt="请输入口令："):
        """拿主密钥：先试口令，不对再让用户改用恢复密钥。"""
        if not vault_ready(app):
            return None
        pwd = ask_password(d, "文件夹保护", prompt)
        if pwd is not None:
            master = vault_unwrap(app, pwd)
            if master:
                return master
            messagebox.showerror("文件夹保护", "口令不对。", parent=d)
        if not has_recovery(app):
            messagebox.showinfo(
                "文件夹保护",
                "这份配置还没设过恢复密钥。\n口令忘了就只能靠备份了。", parent=d)
            return None
        if messagebox.askyesno("文件夹保护", "改用恢复密钥解锁？", parent=d):
            text = ask_recovery(d)
            if text is None:
                return None
            master = vault_unwrap_recovery(app, text)
            if master:
                return master
            messagebox.showerror("文件夹保护", "恢复密钥不对。", parent=d)
        return None

    def change_pwd():
        if not vault_ready(app):
            messagebox.showinfo("文件夹保护", "还没设置口令——第一次上锁时会让你设。",
                                parent=d)
            return
        master = _ask_master("请输入当前口令：")
        if not master:
            return
        new = ask_new_password(d, "文件夹保护口令")
        if not new:
            return
        vault_rekey(app, master, new)
        opt["folder_pwd_hash"] = hash_pwd(new)
        try:
            app.save()
        except Exception as exc:  # noqa: BLE001
            _swallow('security.change_pwd', exc)
        refresh()
        messagebox.showinfo("文件夹保护", "口令已更新，文件不用重新加密。", parent=d)

    def do_lock():
        items = protected_paths(app)
        if not items:
            messagebox.showinfo("文件夹保护", "还没有受保护的文件或文件夹。", parent=d)
            return

        if not vault_ready(app):
            pwd = ask_new_password(d, "设置加密口令", prompt="设置主口令")
            if not pwd:
                return
            rec = ask_new_password(
                d, "设置恢复密钥", min_len=4,
                prompt="设置恢复密钥（忘了主口令时用）",
                confirm="再输入一次恢复密钥：")
            if rec is None:
                if not messagebox.askyesno(
                        "恢复密钥",
                        "不设恢复密钥的话，主口令一旦忘记，加密的文件就永远解不开，\n"
                        "本程序、管理员、谁都救不了。\n\n确定不设吗？", parent=d,
                        icon="warning"):
                    return
            elif rec == pwd:
                messagebox.showwarning(
                    "恢复密钥",
                    "恢复密钥和主口令一样，就失去「两把钥匙」的意义了。\n"
                    "已按你的选择继续，但建议以后改成不一样的内容。", parent=d)
            master = vault_init(app, pwd, rec)
            opt["folder_pwd_hash"] = hash_pwd(pwd)
            try:
                app.save()
            except Exception as exc:  # noqa: BLE001
                _swallow('security.do_lock', exc)
            if not master:
                messagebox.showerror("文件夹保护", "密钥初始化失败，已中止。", parent=d)
                return
        else:
            master = _ask_master("上锁前请确认口令：")
            if not master:
                return

        tip = "\n".join("  " + p for p in items[:8])
        if len(items) > 8:
            tip += f"\n  …等 {len(items)} 项"
        if not messagebox.askyesno(
                "上锁确认",
                "⚠️ 上锁会把这些位置里的文件内容**加密**，原文件被密文替换：\n"
                "· 资源管理器里会提示“拒绝访问”，关掉本程序也一样；\n"
                "· 没有口令、也没有恢复密钥，文件就**永远解不开**，谁都救不了；\n"
                "· 加密过程中断会保留原文件，不会丢数据。\n\n"
                f"{tip}\n\n确定上锁吗？", parent=d, icon="warning"):
            return
        opt["folder_guard"] = True
        files, errs = lock_all_vault(app, master)
        refresh()
        msg = f"已加密 {files} 个文件。"
        if errs:
            msg += "\n\n以下没能完成：\n" + "\n".join(errs[:6])
        messagebox.showinfo("文件夹保护", msg, parent=d)

    def do_unlock():
        # 老配置可能只有 ACL 锁（没建过密钥），走旧路径
        if not vault_ready(app):
            if not any(is_locked_path(p, _is_dir_item(app, p)) for p in protected_paths(app)):
                messagebox.showinfo("文件夹保护", "当前没有已锁定的项。", parent=d)
                return
            digest = opt.get("folder_pwd_hash") or hash_pwd(DEFAULT_PWD)
            pwd = ask_password(d, "文件夹保护", "请输入口令以解锁：", digest)
            if pwd is None:
                return
            done, errs = unlock_all(app)
            refresh()
            msg = f"已解锁 {done} 项。"
            if errs:
                msg += "\n\n以下没能解开：\n" + "\n".join(errs[:6])
            messagebox.showinfo("文件夹保护", msg, parent=d)
            return

        if not (vault_is_locked(app)
                or any(is_locked_path(p, _is_dir_item(app, p)) for p in protected_paths(app))):
            messagebox.showinfo("文件夹保护", "当前没有已锁定的项。", parent=d)
            return
        master = _ask_master("请输入口令以解锁：")
        if not master:
            return
        files, errs = unlock_all_vault(app, master)
        refresh()
        msg = f"已解密 {files} 个文件。"
        if errs:
            msg += "\n\n以下没能解开：\n" + "\n".join(errs[:6])
        messagebox.showinfo("文件夹保护", msg, parent=d)

    def set_recovery():
        """设置/修改恢复密钥——一串用户自己记得住的文字，中文英文都行。"""
        if not vault_ready(app):
            messagebox.showinfo("文件夹保护",
                                "还没设过主口令。第一次上锁时会让你一起设。", parent=d)
            return
        master = _ask_master("修改恢复密钥前，请先确认主口令：")
        if not master:
            return
        rec = ask_new_password(
            d, "设置恢复密钥", min_len=4,
            prompt="设置恢复密钥（忘了主口令时用）",
            confirm="再输入一次恢复密钥：")
        if rec is None:
            return
        vault_set_recovery(app, master, rec)
        refresh()
        messagebox.showinfo(
            "恢复密钥",
            "恢复密钥已设置。\n\n"
            "· 它不会以明文存在配置里，程序也不会再显示给你看；\n"
            "· 忘了主口令时，在解锁框里点「改用恢复密钥」，输入这串文字即可；\n"
            "· 请自己记住或写在别处，丢了就只剩主口令一把钥匙了。", parent=d)

    def toggle():
        if opt.get("folder_guard"):
            # 停用前必须先把内容解密，否则用户会「保护已停用但文件还是打不开」
            need = (vault_is_locked(app)
                    or any(is_locked_path(p, _is_dir_item(app, p))
                           for p in protected_paths(app)))
            if need:
                if not messagebox.askyesno(
                        "文件夹保护",
                        "停用保护前必须先解锁（要口令或恢复密钥）。\n现在解锁吗？",
                        parent=d):
                    return
                if vault_ready(app):
                    master = _ask_master("请输入口令以解锁：")
                    if not master:
                        return
                    unlock_all_vault(app, master)
                else:
                    digest = opt.get("folder_pwd_hash") or hash_pwd(DEFAULT_PWD)
                    if ask_password(d, "文件夹保护", "请输入口令以解锁：", digest) is None:
                        return
                    unlock_all(app)
            opt["folder_guard"] = False
        else:
            opt["folder_guard"] = True
        app.save()
        refresh()

    btns = tk.Frame(d)
    btns.pack(fill="x", padx=12, pady=(8, 4))
    tk.Button(btns, text="添加文件夹...", width=13, command=add_folder).pack(side="left")
    tk.Button(btns, text="添加文件...", width=12, command=add_file).pack(side="left", padx=6)
    tk.Button(btns, text="移除", width=8, command=del_item).pack(side="left", padx=6)

    btns2 = tk.Frame(d)
    btns2.pack(fill="x", padx=12, pady=(0, 4))
    tk.Button(btns2, text="上锁（全部）", width=13, command=do_lock).pack(side="left")
    tk.Button(btns2, text="解锁（要口令）", width=14, command=do_unlock).pack(side="left", padx=6)
    tk.Button(btns2, text="设置/修改口令", width=13, command=change_pwd).pack(side="left", padx=6)

    btns3 = tk.Frame(d)
    btns3.pack(fill="x", padx=12, pady=(0, 10))
    tk.Button(btns3, text="启用/停用", width=10, command=toggle).pack(side="left")
    tk.Button(btns3, text="设置恢复密钥…", width=14, fg="#0055aa",
              command=set_recovery).pack(side="left", padx=6)
    tk.Button(btns3, text="关闭", width=8, command=d.destroy).pack(side="right")

    refresh()
    d.grab_set()
    app.wait_window(d)


# ---------------------------------------------------------------- 栏目加密
def category_locked(cat: dict) -> bool:
    return bool(cat.get("encrypted"))


def unlock_category(app, ci: int) -> bool:
    """展开加密栏目时调用；返回 True 表示可展开。"""
    cats = app._cur_page()["cats"]
    if not (0 <= ci < len(cats)):
        return False
    cat = cats[ci]
    if not category_locked(cat):
        return True
    if cat.get("_unlocked"):
        return True
    digest = cat.get("pwd_hash") or ""
    if not digest:
        # 历史数据没有口令：要求立即设置
        new_digest = set_password(app, "栏目加密")
        if not new_digest:
            return False
        cat["pwd_hash"] = new_digest
        app.save()
        cat["_unlocked"] = True
        return True
    pwd = ask_password(app, "栏目加密", "该栏目已加密，请输入口令：", digest)
    if pwd is None:
        return False
    cat["_unlocked"] = True
    return True


def toggle_category_encrypt(app, ci: int):
    cats = app._cur_page()["cats"]
    if not (0 <= ci < len(cats)):
        return
    cat = cats[ci]
    if not cat.get("encrypted"):
        digest = set_password(app, "栏目加密")
        if not digest:
            return
        cat["encrypted"] = True
        cat["pwd_hash"] = digest
        cat["_unlocked"] = True
        app.save()
        app._render()
        messagebox.showinfo("栏目加密", f"栏目“{cat.get('name', '')}”已加密。", parent=app)
        return
    # 取消加密需要验证原口令
    digest = cat.get("pwd_hash") or ""
    if digest:
        pwd = ask_password(app, "栏目加密", "请输入当前口令以取消加密：", digest)
        if pwd is None:
            return
    cat["encrypted"] = False
    cat.pop("pwd_hash", None)
    cat.pop("_unlocked", None)
    app.save()
    app._render()
    messagebox.showinfo("栏目加密", f"栏目“{cat.get('name', '')}”已取消加密。", parent=app)


# ---------------------------------------------------------------- 登录/锁定
def startup_gate(app) -> bool:
    """启动时登录验证；返回 False 表示应退出。"""
    return require_login_pwd(app)


def require_login_pwd(app) -> bool:
    """需要登录口令时验一次；没设口令直接放行。"""
    digest = app.cfg["options"].get("login_pwd_hash")
    if not digest:
        return True
    pwd = ask_password(app, "登录验证", "请输入登录口令：", digest)
    return pwd is not None and verify(pwd, digest)


def dialog_login_pwd(app):
    opt = app.cfg["options"]
    if opt.get("login_pwd_hash"):
        r = messagebox.askyesnocancel(
            "登录验证", "已设置登录口令。\n\n是：修改口令\n否：清除口令\n取消：返回", parent=app)
        if r is None:
            return
        if r:
            digest = set_password(app, "登录验证")
            if digest:
                opt["login_pwd_hash"] = digest
                app.save()
                messagebox.showinfo("登录验证", "登录口令已修改。", parent=app)
        else:
            pwd = ask_password(app, "登录验证", "请输入当前口令：", opt["login_pwd_hash"])
            if pwd is not None:
                opt["login_pwd_hash"] = ""
                app.save()
                messagebox.showinfo("登录验证", "登录口令已清除。", parent=app)
        return
    digest = set_password(app, "登录验证")
    if digest:
        opt["login_pwd_hash"] = digest
        app.save()
        messagebox.showinfo("登录验证", "登录口令已设置，下次启动生效。", parent=app)


def dialog_lock_pwd(app):
    opt = app.cfg["options"]
    if not opt.get("lock_pwd_hash"):
        digest = set_password(app, "锁定验证")
        if digest:
            opt["lock_pwd_hash"] = digest
            app.save()
            messagebox.showinfo("锁定验证", "锁定口令已设置。", parent=app)
        return
    pwd = ask_password(app, "锁定验证", "请输入当前锁定口令：", opt["lock_pwd_hash"])
    if pwd is None:
        return
    digest = set_password(app, "锁定验证")
    if digest:
        opt["lock_pwd_hash"] = digest
        app.save()
        messagebox.showinfo("锁定验证", "锁定口令已修改。", parent=app)


def require_lock_pwd(app) -> bool:
    """取消“启动锁定”前验证口令。"""
    digest = app.cfg["options"].get("lock_pwd_hash")
    if not digest:
        return True
    pwd = ask_password(app, "锁定验证", "请输入锁定口令：", digest)
    return pwd is not None and verify(pwd, digest)
