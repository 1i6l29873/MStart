"""局域网互通 · 打印机小工具的数据层。

设计原则（装到任意一台 Windows 都成立）：
  * 只认系统自带的事实来源：注册表 HKLM\\SYSTEM\\CurrentControlSet\\Control\\Print
    和 Win32（advapi32 解析安全描述符、scm 查服务状态），不假设型号、IP、网段；
  * 读取走直读（毫秒级），只有“动手改”的动作才调用 PowerShell，并且每次改动前先快照；
  * 所有动作幂等：已经共享的不会重复设，已经放行的不会重复加。

角色判断：
  * 本机有实体打印机 → 共享端；本机有 \\\\主机\\共享名 的连接 → 客户端；两者可能有。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import webbrowser
import winreg
from pathlib import Path

PRINT_KEY = r"SYSTEM\CurrentControlSet\Control\Print"
PRINTERS_KEY = PRINT_KEY + r"\Printers"
ENVS_KEY = PRINT_KEY + r"\Environments"
FIREWALL_GROUP = "@FirewallAPI.dll,-28502"      # 「文件和打印机共享」规则组（语言无关）

ATTR_QUEUED = 0x00000001
ATTR_DIRECT = 0x00000002
ATTR_DEFAULT = 0x00000004
ATTR_SHARED = 0x00000008
ATTR_NETWORK = 0x00000010
ATTR_HIDDEN = 0x00000020
ATTR_LOCAL = 0x00000040
ATTR_WORK_OFFLINE = 0x00000400
ATTR_PUBLISHED = 0x00001000

PRINTER_ACCESS_USE = 0x00000008
GENERIC_ALL = 0x10000000

VIRTUAL_PORTS = {"portprompt:", "file:", "shrfax:", "nul:", "lpt1:", }
VIRTUAL_HINTS = ("pdf", "xps", "onenote", "fax", "document writer", "snagit",
                 "adobe", "cutepdf", "virtual")

# 虚拟打印机专用驱动的特征（只有在没有任何实体打印机使用该驱动时才隐藏）
VIRTUAL_DRIVER_HINTS = ("pdf", "xps", "onenote", "fax", "document writer",
                        "snagit", "cute", "virtual", "software printer",
                        "remote desktop easy print", "导向", "虚拟")

# 注册表里的架构/版本 → spool\drivers 下的实际目录名
ENV_DIRS = {"Windows x64": "x64", "Windows NT x86": "W32X86",
            "Windows ARM64": "ARM64", "Windows IA64": "IA64"}
VER_DIRS = {"Version-3": "3", "Version-4": "4"}

# 厂商官方驱动页（可达性已逐个实测；只用于“打开下载页”，不绑型号）
VENDORS = (
    (("hp", "惠普", "laserjet", "deskjet", "officejet", "pagewide", "smart tank"),
     "惠普 HP", "https://support.hp.com/cn-zh/drivers"),
    (("canon", "佳能", "lbp", "ir-", "mf4", "mf2"),
     "佳能 Canon", "https://www.canon.com.cn/supports/download/"),
    (("epson", "爱普生", "lq-", "stylus"),
     "爱普生 Epson", "https://www.epson.com.cn/services/supportproduct.html"),
    (("brother", "兄弟", "hl-", "dcp-", "mfc-"),
     "兄弟 Brother", "https://www.brother.cn/"),
    (("pantum", "奔图", "p2", "m6"),
     "奔图 Pantum", "https://www.pantum.cn/"),
    (("kyocera", "京瓷", "ecosys"),
     "京瓷 KYOCERA", "https://www.kyoceradocumentsolutions.com.cn/support/"),
    (("ricoh", "理光", "aficio"),
     "理光 Ricoh", "https://www.ricoh.com.cn/support/"),
    (("konica", "minolta", "柯尼卡", "美能达", "bizhub"),
     "柯尼卡美能达", "https://www.konicaminolta.com.cn/"),
    (("fuji", "xerox", "富士", "施乐", "apeos"),
     "富士胶片（施乐）", "https://www.fujifilm.com.cn/"),
    (("xerox", "phaser", "workcentre", "versalink"),
     "施乐 Xerox", "https://www.xerox.com/zh-cn"),
    (("lenovo", "联想", "lj2", "m7"),
     "联想 Lenovo", "https://support.lenovo.com.cn/"),
    (("deli", "得力"),
     "得力 Deli", "https://www.deliworld.com/"),
    (("jolimark", "映美"),
     "映美 Jolimark", "https://www.jolimark.com/"),
    (("sharp", "夏普"),
     "夏普 SHARP", "https://www.sharp.cn/"),
    (("toshiba", "东芝", "e-studio"),
     "东芝 TOSHIBA", "https://www.toshiba-tec.com.cn/"),
    (("oki", "冲电气", "microline"),
     "OKI", "https://www.okidata.com.cn/"),
    (("samsung", "三星"),
     "三星 Samsung（打印业务已并给惠普）", "https://support.hp.com/cn-zh/drivers"),
)
CATALOG_URL = "https://www.catalog.update.microsoft.com/Search.aspx?q="
GENERIC_DRIVER_PAGE = "https://www.catalog.update.microsoft.com/Home.aspx"

_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_TTL = 15.0


# ---------------------------------------------------------------- 通用小工具
def _ps(script: str, admin: bool = False, timeout: int = 120) -> tuple[bool, str]:
    """复用 feiq 的 PowerShell 通道（内部走 EncodedCommand + 临时文件回传）。"""
    try:
        import feiq                                    # 同目录插件，延迟导入避免循环
        return feiq._run_ps(script, admin=admin, timeout=timeout)
    except Exception as exc:                           # noqa: BLE001
        return False, "PowerShell 通道不可用：%s" % exc


def _quote(text) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def config_dir() -> Path:
    try:
        import feiq
        return feiq._config_dir()
    except Exception:                                  # noqa: BLE001
        base = Path(os.environ.get("APPDATA") or Path.home())
        return base / "MStart" / "feiq"


def _cache_get(key: str):
    item = _CACHE.get(key)
    if not item:
        return None
    ts, val = item
    if time.time() - ts > _CACHE_TTL:
        return None
    return val


def _cache_put(key: str, val):
    _CACHE[key] = (time.time(), val)
    return val


def _reg_values(path: str) -> dict:
    out: dict = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            i = 0
            while True:
                try:
                    name, value, _typ = winreg.EnumValue(k, i)
                except OSError:
                    break
                out[name] = value
                i += 1
    except OSError:
        return {}
    return out


def _reg_subkeys(path: str) -> list[str]:
    items: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            i = 0
            while True:
                try:
                    items.append(winreg.EnumKey(k, i))
                except OSError:
                    break
                i += 1
    except OSError:
        return []
    return items


def _dword(values: dict, key: str, default: int = 0) -> int:
    try:
        return int(values.get(key, default))
    except (TypeError, ValueError):
        return default


def local_ips() -> list[str]:
    """本机所有可用的 IPv4（多网卡时全列出来，让用户自己挑）。"""
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 53))                     # 只为拿默认出口地址，不发包
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127.") and ip not in ips:
            ips.insert(0, ip)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


def main_ip() -> str:
    ips = local_ips()
    return ips[0] if ips else "127.0.0.1"


# ---------------------------------------------------------------- 端口 / 打印机
def port_kind(port: str) -> str:
    p = (port or "").strip()
    low = p.lower()
    if low.startswith("\\\\"):
        return "共享"
    if low in ("portprompt:", "file:", "shrfax:", "nul:") or low.startswith("documents\\"):
        return "虚拟"
    if low.startswith("usb"):
        return "USB"
    if "wsd" in low:
        return "WSD"
    if low.startswith("ip_"):
        return "网络IP"
    if re.match(r"^(\d{1,3}\.){3}\d{1,3}", low):
        return "网络IP"
    if low.startswith("com") or low.startswith("lpt"):
        return "老式口"
    return "其它"


def is_virtual(name: str, driver: str, port: str) -> bool:
    if port_kind(port) == "虚拟":
        return True
    blob = ("%s %s" % (name, driver)).lower()
    if port.lower().startswith("documents\\") or port.lower().endswith(".pdf"):
        return True
    return any(h in blob for h in VIRTUAL_HINTS)


# ---------------------------------------------------------------- 安全描述符
class _ACL(ctypes.Structure):
    _fields_ = [("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte),
                ("AclSize", ctypes.c_ushort), ("AceCount", ctypes.c_ushort),
                ("Sbz2", ctypes.c_ushort)]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte),
                ("AceSize", ctypes.c_ushort)]


class _ACCESS_ACE(ctypes.Structure):
    _fields_ = [("Header", _ACE_HEADER), ("Mask", ctypes.c_uint32)]


_advapi32 = ctypes.windll.advapi32
_advapi32.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(ctypes.c_int),
                                                ctypes.POINTER(ctypes.c_void_p),
                                                ctypes.POINTER(ctypes.c_int)]
_advapi32.GetAce.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                             ctypes.POINTER(ctypes.c_void_p)]
_advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p,
                                             ctypes.POINTER(ctypes.c_wchar_p)]


def sd_aces(blob: bytes) -> list[dict]:
    """把打印机注册表里的自相对安全描述符解成 ACE 列表（SID + 掩码）。"""
    if not blob:
        return []
    buf = ctypes.create_string_buffer(blob, len(blob))
    present = ctypes.c_int(0)
    p_acl = ctypes.c_void_p()
    defaulted = ctypes.c_int(0)
    if not _advapi32.GetSecurityDescriptorDacl(ctypes.cast(buf, ctypes.c_void_p),
                                               ctypes.byref(present),
                                               ctypes.byref(p_acl),
                                               ctypes.byref(defaulted)):
        return []
    if not present.value or not p_acl.value:
        return []
    acl = ctypes.cast(p_acl, ctypes.POINTER(_ACL)).contents
    out: list[dict] = []
    for i in range(acl.AceCount):
        p_ace = ctypes.c_void_p()
        if not _advapi32.GetAce(p_acl, i, ctypes.byref(p_ace)):
            break
        ace = ctypes.cast(p_ace, ctypes.POINTER(_ACCESS_ACE)).contents
        atype = ace.Header.AceType
        if atype not in (0x00, 0x05, 0x09):            # 0=Allow 5=AllowObject 9=AllowCallback
            continue
        size = ace.Header.AceSize or 0
        extra = 4 if atype == 0x05 else 0               # 对象 ACE 多一个 Flags
        sid_off = ctypes.sizeof(_ACCESS_ACE) + extra
        if size <= sid_off:
            continue
        sid_ptr = ctypes.cast(p_ace.value + sid_off, ctypes.c_void_p)
        str_ptr = ctypes.c_wchar_p()
        try:
            if not _advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_ptr)):
                continue
            sid = str_ptr.value or ""
        finally:
            if str_ptr.value:
                ctypes.windll.kernel32.LocalFree(ctypes.cast(str_ptr, ctypes.c_void_p))
        mask = int(ace.Mask)
        out.append({"sid": sid, "mask": mask,
                    "print": bool(mask & PRINTER_ACCESS_USE) or
                             bool(mask & GENERIC_ALL) or
                             (mask & 0x000F0000) == 0x000F0000})
    return out


EVERYONE = "S-1-1-0"

_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
    ctypes.c_void_p, wt.DWORD, wt.DWORD,
    ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(wt.DWORD)]
EVERYONE_PRINT_ACE = "(A;;0x20008;;;WD)"        # 0x20008 = 读 + 使用（使用即打印）


def sd_to_sddl(blob: bytes) -> str:
    """注册表里的自相对安全描述符 → SDDL 字符串（只取 DACL 部分）。"""
    if not blob:
        return ""
    buf = ctypes.create_string_buffer(blob, len(blob))
    ptr = ctypes.c_wchar_p()
    size = wt.DWORD(0)
    ok = _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        ctypes.cast(buf, ctypes.c_void_p), 1, 0x00000004,
        ctypes.byref(ptr), ctypes.byref(size))
    if not ok:
        return ""
    try:
        return ptr.value or ""
    finally:
        if ptr.value:
            ctypes.windll.kernel32.LocalFree(ctypes.cast(ptr, ctypes.c_void_p))


def sddl_add_everyone_print(sddl: str) -> str:
    """在 DACL 最前面插一条 Everyone 打印 ACE（已有同样的就原样返回）。"""
    s = sddl or "D:"
    if EVERYONE_PRINT_ACE in s:
        return s
    i = s.find("D:")
    if i < 0:
        return "D:" + EVERYONE_PRINT_ACE + s
    return s[:i + 2] + EVERYONE_PRINT_ACE + s[i + 2:]


def _ps_act(script: str, admin: bool = True, timeout: int = 90) -> tuple[bool, str]:
    """跑一段动作脚本，失败时把 HRESULT 一起带出来，才能翻译成人话。

    _run_ps 只回传 Exception.Message，本地化之后往往只剩一句
    「执行指定操作时出错」，所以这里在 catch 里补上 FullyQualifiedErrorId。
    """
    wrapped = "\n".join([
        "try {",
        script,
        "} catch {",
        "  throw ('HRESULT=' + $_.FullyQualifiedErrorId + ' | ' + $_.Exception.Message)",
        "}",
    ])
    ok, out = _ps(wrapped, admin=admin, timeout=timeout)
    if not ok:
        return False, _explain(out)
    return True, out


def _explain(text: str) -> str:
    """把系统给的 HRESULT 翻译成能看懂的一句话。"""
    raw = text or ""
    low = raw.lower()
    if "0x80070bce" in low or "cannot be shared" in low or "无法共享" in raw:
        return "这台打印机不支持共享（PDF/传真这类虚拟打印机、部分类驱动都不能共享）"
    if "0x800706ba" in low:
        return "对方的打印服务连不上：对方关机、防火墙拦了 RPC，或那边共享没开"
    if "0x80070005" in low:
        return "系统拒绝了这次操作：权限不足（需要管理员，或用管理员账号连接）"
    if "0x00000bc4" in low or "0x80070706" in low:
        return "客户端被策略禁止安装共享驱动（去「驱动」页或「修复」页处理）"
    if "0x0000011b" in low:
        return "RPC 隐私认证两端不一致（去「修复」页跑一次 0x0000011b）"
    if "0x00000709" in low:
        return "和本机默认打印机冲突：先改掉默认打印机再试"
    if "拒绝" in raw or "denied" in low:
        return "系统拒绝了这次操作，通常是权限不足（需要管理员）"
    return raw


def acl_state(name: str) -> dict:
    """打印机 ACL 摘要：Everyone 能不能打印 / 有没有管理权。"""
    values = _reg_values(PRINTERS_KEY + "\\" + name)
    sec = values.get("Security")
    aces = sd_aces(sec) if isinstance(sec, (bytes, bytearray)) else []
    everyone_print = any(a["sid"] == EVERYONE and a["print"] for a in aces)
    everyone_full = any(a["sid"] == EVERYONE and (a["mask"] & GENERIC_ALL or
                                                  (a["mask"] & 0x000F0000) == 0x000F0000)
                        for a in aces)
    return {"aces": aces, "everyone_print": everyone_print,
            "everyone_full": everyone_full, "has_sd": bool(aces)}


# ---------------------------------------------------------------- 打印机清单
def list_printers() -> list[dict]:
    rows: list[dict] = []
    for name in _reg_subkeys(PRINTERS_KEY):
        if name.lower() in ("connections", "settings"):
            continue
        vals = _reg_values(PRINTERS_KEY + "\\" + name)
        if not vals:
            continue
        driver = str(vals.get("Printer Driver") or "")
        port = str(vals.get("Port") or "")
        attrs = _dword(vals, "Attributes")
        share = str(vals.get("Share Name") or "")
        acl = acl_state(name)
        rows.append({
            "name": name,
            "driver": driver,
            "port": port,
            "port_kind": port_kind(port),
            "shared": bool(attrs & ATTR_SHARED) and not (attrs & ATTR_NETWORK),
            "share_name": share,
            "network": bool(attrs & ATTR_NETWORK) or port.startswith("\\\\"),
            "default": bool(attrs & ATTR_DEFAULT),
            "offline": bool(attrs & ATTR_WORK_OFFLINE),
            "published": bool(attrs & ATTR_PUBLISHED),
            "virtual": is_virtual(name, driver, port),
            "everyone_print": acl["everyone_print"],
            "everyone_full": acl["everyone_full"],
            "host": port[2:].split("\\")[0] if port.startswith("\\\\") else "",
            "leaf": port.split("\\")[-1] if port.startswith("\\\\") else "",
        })
    rows.sort(key=lambda r: (r["network"], r["virtual"], r["name"].lower()))
    return rows


def local_printers() -> list[dict]:
    return [r for r in list_printers() if not r["network"] and not r["virtual"]]


def connections() -> list[dict]:
    return [r for r in list_printers() if r["network"]]


def role() -> str:
    """host / client / both / none"""
    has_local = bool(local_printers())
    has_conn = bool(connections())
    if has_local and has_conn:
        return "both"
    if has_local:
        return "host"
    if has_conn:
        return "client"
    return "none"


# ---------------------------------------------------------------- 环境检查
def service_state(name: str = "Spooler") -> dict:
    """用 SCM 直接查（比 Get-Service 快一个数量级）。"""
    advapi = ctypes.windll.advapi32
    scm = advapi.OpenSCManagerW(None, None, 0x0001 | 0x0004)      # SHIFT|ENUMERATE
    out = {"state": "未知", "running": False, "start": "未知"}
    if not scm:
        return out
    try:
        h = advapi.OpenServiceW(scm, name, 0x0004)                # QUERY_STATUS
        if not h:
            out["state"] = "缺失"
            return out
        try:
            class _SST(ctypes.Structure):
                _fields_ = [("dwServiceType", wt.DWORD), ("dwCurrentState", wt.DWORD),
                            ("dwControlsAccepted", wt.DWORD), ("dwWin32ExitCode", wt.DWORD),
                            ("dwServiceSpecificExitCode", wt.DWORD),
                            ("dwCheckPoint", wt.DWORD), ("dwWaitHint", wt.DWORD)]
            st = _SST()
            if advapi.QueryServiceStatus(h, ctypes.byref(st), ctypes.sizeof(st), None):
                names = {1: "已停止", 2: "启动中", 3: "已停止", 4: "运行中",
                         5: "继续中", 6: "暂停中", 7: "已暂停"}
                out["state"] = names.get(st.dwCurrentState, str(st.dwCurrentState))
                out["running"] = st.dwCurrentState == 4
        finally:
            advapi.CloseServiceHandle(h)
    finally:
        advapi.CloseServiceHandle(scm)
    cfg = _reg_values(r"SYSTEM\CurrentControlSet\Services" + "\\" + name)
    start = _dword(cfg, "Start", -1)
    out["start"] = {0: "引导", 1: "系统", 2: "自动", 3: "手动", 4: "禁用"}.get(start, "未知")
    return out


def rpc_privacy() -> dict:
    """CVE-2021-34527 缓解开关：服务端=1 而客户端=0（或反之）就是 0x0000011b。"""
    vals = _reg_values(PRINT_KEY)
    raw = vals.get("RpcAuthnLevelPrivacyEnabled")
    if raw is None:
        return {"value": None, "text": "未设置（新版系统按开启处理）", "enabled": True}
    try:
        v = int(raw)
    except (TypeError, ValueError):
        v = 1
    return {"value": v, "text": "开启" if v else "关闭", "enabled": bool(v)}


PNP_KEY = r"SOFTWARE\Policies\Microsoft\Windows NT\Printers\PointAndPrint"
PNP_ROOT = r"SOFTWARE\Policies\Microsoft\Windows NT\Printers"


def point_and_print() -> dict:
    pp = _reg_values(PNP_KEY)
    root = _reg_values(PNP_ROOT)
    restrict = root.get("RestrictDriverInstallationToAdministrators")
    if restrict is None:
        restrict = pp.get("RestrictDriverInstallationToAdministrators")
    return {
        "restricted": _dword(pp, "Restricted", -1),
        "trusted": _dword(pp, "TrustedServers", -1),
        "in_forest": _dword(pp, "InForest", -1),
        "no_warn": _dword(pp, "NoWarningNoElevationOnInstall", -1),
        "update_prompt": _dword(pp, "UpdatePromptSettings", -1),
        "restrict_install": None if restrict is None else int(restrict),
        "configured": bool(pp or root),
    }


def network_profiles() -> list[dict]:
    """NetworkList 里登记过的网络位置；公用网络下「网络发现」默认是关的。"""
    base = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\NetworkList\Profiles"
    out: list[dict] = []
    for sub in _reg_subkeys(base):
        vals = _reg_values(base + "\\" + sub)
        cat = _dword(vals, "Category", -1)
        out.append({"name": str(vals.get("ProfileName") or "(未命名)"),
                    "category": {0: "公用", 1: "专用", 2: "域"}.get(cat, "未知")})
    return out


def current_profiles() -> str:
    cats = sorted({p["category"] for p in network_profiles()})
    return "/".join(cats) if cats else "未知"


def firewall() -> dict:
    """「文件和打印机共享」组在当前各网络位置下的放行情况（PowerShell 兜底，带缓存）。"""
    cached = _cache_get("fw")
    if cached is not None:
        return cached
    ok, out = _ps(
        "$rs = @(Get-NetFirewallRule -Group " + _quote(FIREWALL_GROUP) +
        " -ErrorAction SilentlyContinue)\n"
        "$on = @($rs | Where-Object { $_.Enabled -eq 'True' })\n"
        "$pf = ($on | ForEach-Object { $_.Profile.ToString() } | Sort-Object -Unique) -join ','\n"
        "$act = ((Get-NetConnectionProfile -ErrorAction SilentlyContinue | "
        "ForEach-Object { $_.NetworkCategory.ToString() } | Sort-Object -Unique) -join ',')\n"
        "\"total=\" + $rs.Count + \";on=\" + $on.Count + \";profiles=\" + $pf + "
        "\";active=\" + $act")
    data = {"ok": False, "total": 0, "on": 0, "profiles": "", "active": []}
    if ok and out:
        for part in out.replace("\r", "").split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k in ("total", "on"):
                try:
                    data[k] = int(v)
                except ValueError:
                    pass
            elif k == "profiles":
                data["profiles"] = v
            elif k == "active":
                data["active"] = [x for x in v.split(",") if x]
            data["ok"] = True
    return _cache_put("fw", data)


def _drivers_all() -> list[dict]:
    """注册表里注册的全部驱动（含虚拟打印机的）。"""
    out: list[dict] = []
    for env in _reg_subkeys(ENVS_KEY):
        arch = {"Windows x64": "x64", "Windows NT x86": "x86",
                "Windows ARM64": "ARM64"}.get(env, env)
        for ver in _reg_subkeys(ENVS_KEY + "\\" + env + r"\Drivers"):
            for name in _reg_subkeys(ENVS_KEY + "\\" + env + r"\Drivers\\" + ver):
                vals = _reg_values(ENVS_KEY + "\\" + env + r"\Drivers\\" + ver + "\\" + name)
                out.append({"name": name, "arch": arch, "version": ver,
                            "manufacturer": str(vals.get("Manufacturer") or ""),
                            "monitor": str(vals.get("Monitor") or ""),
                            "env": env, "ver_key": ver})
    out.sort(key=lambda r: (r["name"].lower(), r["arch"]))
    return out


def driver_is_virtual(name: str, printers: list[dict] | None = None) -> bool:
    """这个驱动是不是只服务虚拟打印机（PDF/传真/XPS 那些）。

    只要有任何一台实体打印机在用，就不算虚拟——宁可多留一个，
    也不能把「通用驱动」这种实体机也在用的驱动藏掉。
    """
    printers = list_printers() if printers is None else printers
    if not name:
        return False
    if any((not p["virtual"]) and p["driver"] == name for p in printers):
        return False
    low = name.lower()
    if any(h in low for h in VIRTUAL_DRIVER_HINTS):
        return True
    return any(p["virtual"] and p["driver"] == name for p in printers)


def drivers_split(printers: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """返回（界面上要显示的实体驱动, 被隐藏的虚拟打印机驱动）。"""
    printers = list_printers() if printers is None else printers
    keep: list[dict] = []
    hidden: list[dict] = []
    for row in _drivers_all():
        (hidden if driver_is_virtual(row["name"], printers) else keep).append(row)
    return keep, hidden


def drivers() -> list[dict]:
    """已注册驱动，虚拟打印机专用的那些不返回。"""
    return drivers_split()[0]


def arch_list() -> list[str]:
    return sorted({d["arch"] for d in drivers()})


# ---------------------------------------------------------------- 驱动文件夹
def _driver_locations(name: str) -> list[dict]:
    """这个驱动在注册表里的落点（哪套架构、哪个版本）。"""
    out: list[dict] = []
    for env in _reg_subkeys(ENVS_KEY):
        for ver in _reg_subkeys(ENVS_KEY + "\\" + env + r"\Drivers"):
            if _reg_values(ENVS_KEY + "\\" + env + r"\Drivers\\" + ver + "\\" + name):
                out.append({"env": env, "ver": ver})
    return out


def spool_drivers_root() -> Path:
    return (Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32" / "spool" / "drivers")


def driver_folders(printers: list[dict] | None = None) -> list[dict]:
    """本机实体打印机对应的驱动文件目录（发给对方导入时就是它）。"""
    printers = list_printers() if printers is None else printers
    root = spool_drivers_root()
    out: list[dict] = []
    seen: set[str] = set()
    for p in printers:
        if p["virtual"] or p["network"] or not p["driver"]:
            continue
        for loc in _driver_locations(p["driver"])[:1]:
            folder = root / ENV_DIRS.get(loc["env"], loc["env"]) \
                         / VER_DIRS.get(loc["ver"], loc["ver"].replace("Version-", ""))
            key = str(folder).lower()
            if key in seen:
                continue
            seen.add(key)
            out.append({"printer": p["name"], "driver": p["driver"],
                        "arch": loc["env"], "version": loc["ver"],
                        "path": str(folder), "exists": folder.is_dir()})
    return out


def default_driver_folder() -> str:
    """「发给对方」时默认打开哪个文件夹：本机在用驱动的目录优先，其次 x64/3。"""
    for row in driver_folders():
        if row["exists"]:
            return row["path"]
    root = spool_drivers_root()
    for sub in ("x64\\3", "W32X86\\3"):
        cand = root / sub
        if cand.is_dir():
            return str(cand)
    return str(root) if root.is_dir() else os.environ.get("SystemRoot", r"C:\Windows")


def open_path(path: str) -> bool:
    """在资源管理器里打开一个文件夹/文件（不联网、不改系统）。"""
    try:
        os.startfile(path)                             # noqa: S606
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 驱动下载
def vendor_of(text: str) -> tuple[str, str]:
    """按打印机名/驱动名猜厂商，返回（厂商名, 官方驱动页）。猜不出给通用入口。"""
    blob = (text or "").lower()
    for keys, label, url in VENDORS:
        for k in keys:
            if k in blob:
                return label, url
    return "未知厂商（用 Windows 更新目录找）", GENERIC_DRIVER_PAGE


def catalog_url(model: str) -> str:
    """微软更新目录的搜索链接：任何厂商的 INF 驱动都能在这里直接下 CAB。"""
    q = re.sub(r"\s+", " ", (model or "").strip())
    return CATALOG_URL + urllib.parse.quote(q)


def driver_downloads(printers: list[dict] | None = None) -> list[dict]:
    """给界面上每台实体打印机一条下载线索：厂商官方页 + 更新目录搜索。"""
    printers = list_printers() if printers is None else printers
    real = [p for p in printers if not p["virtual"] and not p["network"]]
    out: list[dict] = []
    for p in real:
        label, page = vendor_of("%s %s" % (p["name"], p["driver"]))
        out.append({"printer": p["name"], "driver": p["driver"], "vendor": label,
                    "page": page, "catalog": catalog_url(p["name"]),
                    "has_driver": bool(p["driver"])})
    return out


def open_url(url: str) -> bool:
    """一键打开下载页（走系统默认浏览器）。"""
    if not url:
        return False
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:                                  # noqa: BLE001
        return False


def spool_files() -> int:
    """打印队列目录里残留的假脱机文件数量（>0 往往意味着卡住了）。"""
    base = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "spool" / "PRINTERS"
    try:
        return len([p for p in base.iterdir() if p.is_file() and p.suffix.upper() != ".SHD"])
    except OSError:
        return 0


def host_reachable(host: str, timeout: float = 0.6) -> bool:
    if not host:
        return False
    try:
        socket.setdefaulttimeout(timeout)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((host, 445)) == 0
    except OSError:
        return False
    finally:
        socket.setdefaulttimeout(None)


# ---------------------------------------------------------------- 汇总快照
def snapshot(force: bool = False, probe_hosts: bool = False) -> dict:
    """一次把界面要的东西全取出来，实测几十毫秒（防火墙那条走缓存）。"""
    t0 = time.perf_counter()
    key = "snap"
    cached = None if force else _cache_get(key)
    if cached is not None:
        data = dict(cached)
        data["elapsed"] = 0.0
        return data
    printers = [p for p in list_printers() if not p["virtual"]]
    all_printers = list_printers()
    drv_rows, drv_hidden = drivers_split(all_printers)
    conns = [p for p in printers if p["network"]]
    if probe_hosts:
        seen: dict[str, bool] = {}
        for c in conns:
            h = c["host"]
            if h not in seen:
                seen[h] = host_reachable(h)
            c["host_ok"] = seen[h]
    data = {
        "printers": printers,
        "local": [p for p in printers if not p["network"]],
        "virtual": [p for p in all_printers if p["virtual"]],
        "connections": conns,
        "role": role(),
        "spooler": service_state("Spooler"),
        "rpc": rpc_privacy(),
        "pnp": point_and_print(),
        "profiles": network_profiles(),
        "fw": firewall(),
        "drivers": drv_rows,
        "drivers_hidden": drv_hidden,
        "driver_folders": driver_folders(all_printers),
        "driver_default_dir": default_driver_folder(),
        "downloads": driver_downloads(all_printers),
        "spool_files": spool_files(),
        "ips": local_ips(),
        "admin": is_admin(),
        "elapsed": 0.0,
    }
    _cache_put(key, data)
    data = dict(data)
    data["elapsed"] = (time.perf_counter() - t0) * 1000.0
    return data


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                  # noqa: BLE001
        return False


def invalidate():
    _CACHE.clear()


# ---------------------------------------------------------------- 快照 / 撤销
SNAP_FILE = "printer_snap.json"


def _snap_path() -> Path:
    d = config_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d / SNAP_FILE


def load_snaps() -> dict:
    try:
        return json.loads(_snap_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_snap(kind: str, payload: dict):
    data = load_snaps()
    payload = dict(payload)
    payload["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    data[kind] = payload
    try:
        _snap_path().write_text(json.dumps(data, ensure_ascii=False, indent=1),
                                encoding="utf-8")
    except OSError:
        pass


def snap_printer(name: str) -> dict:
    """动手前把共享状态、共享名、权限 SDDL 全存下来。"""
    row = next((r for r in list_printers() if r["name"] == name), {})
    ok, sddl = _ps("(Get-Printer -Name %s).PermissionSDDL" % _quote(name))
    payload = {"name": name, "shared": bool(row.get("shared")),
               "share_name": row.get("share_name") or "",
               "sddl": sddl.strip() if ok else ""}
    save_snap("printer:" + name, payload)
    return payload


# ---------------------------------------------------------------- 动作
def printer_sddl(name: str) -> str:
    """直接从注册表拿 DACL 的 SDDL——Get-Printer 的 PermissionSDDL 有时是空的。"""
    values = _reg_values(PRINTERS_KEY + "\\" + name)
    sec = values.get("Security")
    return sd_to_sddl(sec) if isinstance(sec, (bytes, bytearray)) else ""


def act_share(name: str, share_name: str) -> tuple[bool, str]:
    """一键共享：开共享 + 设共享名 + 补 Everyone 打印权限（不给管理权）。"""
    if not name:
        return False, "没有选中打印机"
    share_name = (share_name or "").strip()
    if not share_name:
        return False, "共享名不能为空"
    if any(ch in share_name for ch in "\\/:*?\"<>| "):
        return False, "共享名不能包含空格或 \\ / : * ? \" < > |"
    snap_printer(name)
    script = "\n".join([
        "$n = %s" % _quote(name),
        "$s = %s" % _quote(share_name),
        "$p = Get-Printer -Name $n",
        "if (-not $p.Shared -or $p.ShareName -ne $s) {",
        "  Set-Printer -Name $n -Shared $true -ShareName $s",
        "}",
        "\"ok\"",
    ])
    ok, out = _ps_act(script, admin=True, timeout=90)
    invalidate()
    if not ok:
        return False, out
    row = next((r for r in list_printers() if r["name"] == name), {})
    if not row.get("shared"):
        return False, "设置命令执行了，但回读仍是未共享"
    granted, gmsg = act_grant_print(name)
    tail = "" if granted else "（权限没能补上：%s）" % gmsg
    return True, "已共享为 \\\\%s\\%s%s" % (main_ip(), row.get("share_name") or share_name, tail)


def act_unshare(name: str) -> tuple[bool, str]:
    snap_printer(name)
    ok, out = _ps_act("Set-Printer -Name %s -Shared $false" % _quote(name),
                      admin=True, timeout=60)
    invalidate()
    if not ok:
        return False, out
    row = next((r for r in list_printers() if r["name"] == name), {})
    if row.get("shared"):
        return False, "回读显示仍在共享"
    return True, "已取消共享"


def act_grant_print(name: str) -> tuple[bool, str]:
    """单独补权限：Everyone 只给打印（0x20008 = 读+使用），不给管理。

    系统自带的打印机会话里 Get-Printer 的 PermissionSDDL 经常是空字符串，
    所以这里不依赖它：先把注册表里的安全描述符转成 SDDL，插进去再写回。
    """
    acl = acl_state(name)
    if acl["everyone_print"]:
        return True, "Everyone 已经可以打印，无需修改"
    sddl = printer_sddl(name)
    if not sddl:
        return False, "读不到这台打印机的安全描述符，没法改权限"
    want = sddl_add_everyone_print(sddl)
    snap_printer(name)
    ok, out = _ps_act("Set-Printer -Name %s -PermissionSDDL %s"
                      % (_quote(name), _quote(want)), admin=True, timeout=60)
    invalidate()
    if not ok:
        return False, out
    row = next((r for r in list_printers() if r["name"] == name), {})
    return (True, "已给 Everyone 打印权限") if row.get("everyone_print") \
        else (False, "写入后回读权限仍不对，系统可能锁了打印机的安全设置")


def act_restore_printer(name: str) -> tuple[bool, str]:
    snap = load_snaps().get("printer:" + name)
    if not snap:
        return False, "没有这台打印机的修改快照"
    lines = ["$n = %s" % _quote(name)]
    if snap.get("sddl"):
        lines.append("Set-Printer -Name $n -PermissionSDDL %s" % _quote(snap["sddl"]))
    if snap.get("shared"):
        lines.append("Set-Printer -Name $n -Shared $true -ShareName %s"
                     % _quote(snap.get("share_name") or name))
    else:
        lines.append("Set-Printer -Name $n -Shared $false")
    lines.append("\"done\"")
    ok, out = _ps_act("\n".join(lines), admin=True, timeout=60)
    invalidate()
    return (True, "已恢复到修改前的状态") if ok else (False, out)


def act_start_spooler() -> tuple[bool, str]:
    script = "\n".join([
        "$s = Get-Service Spooler -ErrorAction Stop",
        "if ($s.StartType -ne 'Automatic') { Set-Service Spooler -StartupType Automatic }",
        "if ($s.Status -ne 'Running') { Start-Service Spooler }",
        "(Get-Service Spooler).Status.ToString()",
    ])
    ok, out = _ps_act(script, admin=True, timeout=90)
    invalidate()
    st = service_state("Spooler")
    if st["running"]:
        return True, "打印服务：%s / %s" % (st["state"], st["start"])
    return False, "打印服务仍是 %s%s" % (st["state"],
                                        ("（%s）" % out) if out and not ok else "")


def act_restart_spooler() -> tuple[bool, str]:
    ok, out = _ps_act("Restart-Service Spooler -Force\n'ok'", admin=True, timeout=90)
    invalidate()
    st = service_state("Spooler")
    if st["running"]:
        return True, "打印服务已重启（%s）" % st["state"]
    return False, out or "打印服务没起来"


_PROFILE_MAP = {"公用": "Public", "专用": "Private", "域": "Domain"}
_ACTIVE_MAP = {"Public": "Public", "Private": "Private",
               "DomainAuthenticated": "Domain", "Domain": "Domain"}


def current_profile_names() -> list[str]:
    """当前真正生效的网络位置 → 防火墙 profile 名。

    不能用 NetworkList 里登记过的历史网络，那会把以前连过的「专用」也算进来，
    一按就把不该开的规则全开了。优先用 Get-NetConnectionProfile 拿到的当前类别。
    """
    fw = firewall()
    active = [_ACTIVE_MAP.get(a, "") for a in (fw.get("active") or [])]
    names = sorted(n for n in set(active) if n)
    if names:
        return names
    cats = {_PROFILE_MAP.get(p["category"], "") for p in network_profiles()}
    return sorted(n for n in cats if n)


def act_enable_firewall() -> tuple[bool, str]:
    """只放行和当前网络位置相关的规则，不动其它 profile——避免一按就把全部打开。"""
    profs = current_profile_names() or ["Public"]
    pattern = "|".join(profs + ["Any"])
    script = "\n".join([
        "$g = %s" % _quote(FIREWALL_GROUP),
        "$pat = %s" % _quote(pattern),
        "$all = @(Get-NetFirewallRule -Group $g -ErrorAction Stop)",
        "if (-not $all.Count) { throw '系统里找不到「文件和打印机共享」规则组' }",
        "$t = @($all | Where-Object { $_.Profile.ToString() -match $pat })",
        "$off = @($t | Where-Object { $_.Enabled -ne 'True' })",
        "if ($off.Count) { $off | Enable-NetFirewallRule }",
        "\"target=\" + $t.Count + \";enabled=\" + @($t | Where-Object { $_.Enabled -eq 'True' }).Count",
    ])
    ok, out = _ps_act(script, admin=True, timeout=120)
    invalidate()
    if not ok:
        return False, out
    return True, "防火墙（%s）：%s" % ("/".join(profs), out)


def act_set_rpc_privacy(close: bool = True) -> tuple[bool, str]:
    """0x0000011b 的通用解法：把本机的 RPC 隐私认证关掉（两端要一致）。"""
    save_snap("rpc", {"value": rpc_privacy().get("value")})
    value = 0 if close else 1
    script = "\n".join([
        "$p = 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Print'",
        "New-ItemProperty -Path $p -Name RpcAuthnLevelPrivacyEnabled -Value %d "
        "-PropertyType DWord -Force | Out-Null" % value,
        "Restart-Service Spooler -Force",
        "(Get-ItemProperty -Path $p -Name RpcAuthnLevelPrivacyEnabled)."
        "RpcAuthnLevelPrivacyEnabled",
    ])
    ok, out = _ps_act(script, admin=True, timeout=90)
    invalidate()
    if not ok:
        return False, out
    return (str(value) in out), "RPC 隐私认证已设为 %d（另一台机器也要一致）" % value


def act_relax_point_and_print() -> tuple[bool, str]:
    """0x00000bc4 / 新版系统禁止客户端装驱动时的通用解法。"""
    save_snap("pnp", point_and_print())
    script = "\n".join([
        "$pp = 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows NT\\Printers\\PointAndPrint'",
        "$pr = 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows NT\\Printers'",
        "New-Item -Path $pp -Force | Out-Null",
        "New-ItemProperty -Path $pp -Name Restricted -Value 0 -PropertyType DWord -Force | Out-Null",
        "New-ItemProperty -Path $pp -Name TrustedServers -Value 0 -PropertyType DWord -Force | Out-Null",
        "New-ItemProperty -Path $pp -Name InForest -Value 0 -PropertyType DWord -Force | Out-Null",
        "New-ItemProperty -Path $pp -Name NoWarningNoElevationOnInstall -Value 0 "
        "-PropertyType DWord -Force | Out-Null",
        "New-ItemProperty -Path $pp -Name UpdatePromptSettings -Value 0 "
        "-PropertyType DWord -Force | Out-Null",
        "New-ItemProperty -Path $pp -Name RestrictDriverInstallationToAdministrators -Value 0 "
        "-PropertyType DWord -Force | Out-Null",
        "New-ItemProperty -Path $pr -Name RestrictDriverInstallationToAdministrators -Value 0 "
        "-PropertyType DWord -Force | Out-Null",
        "\"done\"",
    ])
    ok, out = _ps_act(script, admin=True, timeout=90)
    invalidate()
    return (True, "已放开驱动安装限制（Point and Print）") if ok else (False, out)


def act_clear_queue() -> tuple[bool, str]:
    """清掉卡在队列里的假脱机文件（先停服务再删，不然文件被占用）。"""
    script = "\n".join([
        "Stop-Service Spooler -Force -ErrorAction SilentlyContinue",
        "Start-Sleep -Milliseconds 400",
        "$dir = Join-Path $env:SystemRoot 'System32\\spool\\PRINTERS'",
        "$n = 0",
        "Get-ChildItem -LiteralPath $dir -File -ErrorAction SilentlyContinue | "
        "ForEach-Object { try { Remove-Item -LiteralPath $_.FullName -Force; $n++ } catch {} }",
        "Start-Service Spooler",
        "\"removed=\" + $n",
    ])
    ok, out = _ps_act(script, admin=True, timeout=90)
    invalidate()
    if not ok:
        return False, out
    return True, "已清空队列（%s）并重启打印服务" % out.replace("removed=", "")


def act_remove_connection(name: str) -> tuple[bool, str]:
    ok, out = _ps_act("Remove-Printer -Name %s -ErrorAction Stop`n'done'" % _quote(name),
                      admin=False, timeout=60)
    invalidate()
    return (True, "已删除这个连接") if ok else (False, out)


def _is_timeout(text: str) -> bool:
    low = (text or "").lower()
    return "timed out" in low or "超时" in (text or "")


def act_connect(unc: str, driver_name: str = "") -> tuple[bool, str]:
    """连接远端共享打印机：\\\\主机\\共享名。

    只给 45 秒：对方要账号密码时 Windows 会弹一个安全桌面输入框，
    PowerShell 在 -NonInteractive 下就卡死在那儿，与其等两分半不如早点告诉用户怎么办。
    """
    unc = (unc or "").strip().rstrip("\\")
    if not unc.startswith("\\\\") or unc.count("\\") < 3:
        return False, "地址要写成 \\\\主机\\共享名"
    script = "\n".join([
        "$u = %s" % _quote(unc),
        "$old = Get-Printer -ErrorAction SilentlyContinue | "
        "Where-Object { $_.PortName -eq $u }",
        "if (-not $old) { Add-Printer -ConnectionName $u -ErrorAction Stop }",
        "'done'",
    ])
    wrapped = "\n".join(["try {", script, "} catch {",
                         "  throw ('HRESULT=' + $_.FullyQualifiedErrorId + ' | ' + "
                         "$_.Exception.Message)", "}"])
    ok, raw = _ps(wrapped, admin=False, timeout=45)
    if not ok and ("0x80070005" in (raw or "") or "拒绝" in (raw or "") or
                   "denied" in (raw or "").lower()):
        ok, raw = _ps(wrapped, admin=True, timeout=60)         # 再试一次，带管理员
    invalidate()
    if ok:
        return True, "已连接：" + unc
    if _is_timeout(raw):
        return False, ("连接超时：对方要账号密码（或没开免密），系统在后台等输入。"
                       "先在资源管理器地址栏输入 %s，输入对方账号密码并勾选「记住」，"
                       "再回来点一次连接。" % unc)
    low = (raw or "").lower()
    hint = ""
    if "0x0000011b" in low:
        hint = "　→ 去「修复」页跑一次 0x0000011b"
    elif "0x00000bc4" in low or "0x80070706" in low:
        hint = "　→ 去「驱动」页导入驱动，或让共享端换通用驱动"
    elif "0x00000709" in low:
        hint = "　→ 先把本机默认打印机换成别的，再连一次"
    elif "0x800706ba" in low:
        hint = "　→ 先确认对方机器在线、共享已开"
    return False, _explain(raw) + hint


def act_list_remote(host: str) -> tuple[bool, list[dict]]:
    """问对方机器有哪些共享打印机。"""
    host = (host or "").strip().lstrip("\\").split("\\")[0]
    if not host:
        return False, []
    ok, out = _ps(
        "$rs = @(Get-Printer -ComputerName %s -ErrorAction Stop | "
        "Where-Object { $_.Shared -eq $true })\n"
        "$rs | ForEach-Object { $_.Name + \"`t\" + $_.ShareName + \"`t\" + $_.DriverName }"
        % _quote(host), timeout=45)
    if not ok:
        low = (out or "").lower()
        if _is_timeout(out):
            return False, [{"name": "（超时：对方要账号密码或没开共享。先确认对方已共享，"
                                    "必要时让对方在「共享」页开免密）"}]
        if "拒绝" in (out or "") or "denied" in low or "0x80070005" in low:
            return False, [{"name": "（对方拒绝访问：需要在对方机器上把打印机的 Everyone "
                                    "打印权限打开，或用管理员账号连接）"}]
        return False, [{"name": "（取不到对方共享列表：%s）" % (out or "超时")[:120]}]
    rows: list[dict] = []
    for line in out.replace("\r", "").split("\n"):
        parts = [p.strip() for p in line.split("\t")]
        if not parts or not parts[0]:
            continue
        rows.append({"name": parts[0],
                     "share": parts[1] if len(parts) > 1 else "",
                     "driver": parts[2] if len(parts) > 2 else "",
                     "unc": "\\\\%s\\%s" % (host, parts[1] if len(parts) > 1 else parts[0])})
    return bool(rows), rows


def act_test_page(name: str) -> tuple[bool, str]:
    ok, out = _ps(
        "$p = Get-CimInstance -ClassName Win32_Printer -Filter \"Name=%s\" "
        "-ErrorAction Stop\n"
        "$r = Invoke-CimMethod -InputObject $p -MethodName PrintTestPage\n"
        "\"ret=\" + $r.ReturnValue" % _quote(name), timeout=90)
    if not ok:
        return False, out
    return ("ret=0" in out.replace(" ", "")), "测试页已发送（%s）" % out


def act_import_driver(inf_path: str) -> tuple[bool, str]:
    inf = Path(inf_path or "")
    if not inf.is_file() or inf.suffix.lower() != ".inf":
        return False, "选一个 .inf 驱动文件"
    ok, out = _ps("$o = & pnputil.exe /add-driver %s /install 2>&1\n($o | Out-String).Trim()"
                  % _quote(str(inf)), admin=True, timeout=300)
    invalidate()
    if not ok:
        return False, out
    good = "成功" in out or "success" in out.lower() or "已添加" in out
    return good, out[:600]


def _visible_window_titles() -> set[str]:
    """当前可见的顶层窗口标题（用来确认「到底有没有打开」）。"""
    titles: set[str] = set()
    try:
        user32 = ctypes.windll.user32
        proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        def _cb(hwnd, _lp):
            if user32.IsWindowVisible(hwnd):
                n = user32.GetWindowTextLengthW(hwnd)
                if n:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(hwnd, buf, n + 1)
                    if buf.value:
                        titles.add(buf.value)
            return True

        user32.EnumWindows(proc(_cb), 0)
    except Exception:                                  # noqa: BLE001
        pass
    return titles


_PRINTER_WIN_HINTS = ("打印机", "printer", "devices", "设备和打印机", "扫描仪",
                      "settings", "设置", "面板")


def act_open_printer_ui(name: str = "") -> tuple[bool, str]:
    """打开系统自带的打印机界面，并确认真的打开了（原来点了没反应就是没确认）。"""
    cands: list[tuple[str, list[str]]] = []
    if name:
        cands.append(("打印机队列（%s）" % name,
                      ["rundll32.exe", "printui.dll,PrintUIEntry", "/o", "/n", name]))
    cands += [
        ("设置 · 打印机和扫描仪", ["cmd.exe", "/c", "start", "", "ms-settings:printers"]),
        ("控制面板 · 设备和打印机", ["control.exe", "printers"]),
        ("控制面板 · 设备和打印机（CLSID）",
         ["explorer.exe", "shell:::{A8A91A66-3A7D-4424-8D24-04E180695C7A}"]),
    ]
    before = _visible_window_titles()
    for label, args in cands:
        try:
            subprocess.Popen(args, creationflags=0x08000000, close_fds=True)
        except OSError:
            continue
        for _ in range(12):
            time.sleep(0.25)
            fresh = _visible_window_titles() - before
            for title in fresh:
                low = title.lower()
                if any(h in low for h in _PRINTER_WIN_HINTS):
                    return True, "已打开：%s" % label
    return False, ("没能唤出系统打印机界面（可能被组策略或精简系统限制）："
                   "手动按 Win+I → 蓝牙和其他设备 → 打印机和扫描仪")


# ---------------------------------------------------------------- 诊断
SYMPTOMS = [
    ("auto", "自动判断（推荐）", ""),
    ("0x0000011b", "0x0000011b 连不上共享打印机", "两端 RPC 隐私认证不一致"),
    ("0x00000bc4", "0x00000bc4 找不到驱动 / 装不上驱动", "客户端策略禁止下发驱动"),
    ("0x00000709", "0x00000709 无法设置默认打印机", "默认打印机与连接冲突"),
    ("0x00000006", "0x00000006 句柄无效 / 连接条目坏了", "旧连接指向已删的共享"),
    ("0x0000000b", "0x0000000b 连接无效", "共享名改了或对方已取消共享"),
    ("queue", "打印任务卡住、一直不出纸", "队列里有残留假脱机文件"),
    ("share", "共享了但对方连不上", "防火墙 / 权限 / 服务任一没到位"),
    ("see", "对方在局域网里看不到这台机器", "网络发现对公用网络默认关闭"),
    ("quality", "打印空白页、乱码、排版错位", "两端驱动不匹配"),
    ("slow", "打印特别慢、首张等很久", "WSD 端口或假脱机设置"),
]


# 症状专属的兜底建议：探测不到对应迹象时，也要给出“下一步该干嘛”
ADVICE = {
    "0x00000709": "没发现默认打印机冲突。这个错多半是连接时自动设默认被拦："
                  "先连上，再到「Windows 设置 → 蓝牙和其他设备 → 打印机和扫描仪」里手动设默认。",
    "0x00000006": "没有可清理的坏连接。这个错通常是旧连接指向已删的共享："
                  "去「连接」页把它删掉，再按 \\\\IP\\共享名 重连一次。",
    "0x0000000b": "没有失效连接。共享名可能被对方改过：问对方当前的共享名，"
                  "删掉旧连接后按新名字重连。",
    "queue": "队列里没有残留任务。若打印仍没反应，检查打印机是否离线、缺纸、"
             "或前端面板报错；也可以点「打印测试页」看是否进队列。",
    "quality": "本机没有共享连接可比对。乱码/空白页通常是两端驱动不一致："
               "让对方在他的「驱动」页把驱动名和版本报给你，对比一下。",
    "slow": "没发现 WSD 端口连接。慢一般是驱动渲染或打印机省电："
            "先在打印机面板关掉休眠，能直连 IP 的话别走共享。",
}


def _lvl(level: str, text: str) -> dict:
    return {"level": level, "text": text}


def diagnose(key: str = "auto", data: dict | None = None) -> list[dict]:
    """把探测到的事实翻译成人话 + 下一步动作，不猜型号也不猜 IP。"""
    d = data or snapshot()
    out: list[dict] = []
    sp = d["spooler"]
    fw = d["fw"]
    rpc = d["rpc"]
    pnp = d["pnp"]
    conns = d["connections"]
    locals_ = d["local"]
    shared = [p for p in locals_ if p["shared"]]
    no_perm = [p for p in shared if not p["everyone_print"]]
    hosts = {c["host"] for c in conns if c.get("host")}

    if not sp["running"]:
        out.append(_lvl("bad", "后台打印程序（Spooler）没有运行（%s），所有打印相关操作都会失败。"
                               % sp["state"]))
    if sp["start"] == "禁用":
        out.append(_lvl("bad", "后台打印程序被设成「禁用」，重启后也不会自己起来。"))
    base = len(out)                      # 这之前的都是与症状无关的通用检查

    if key in ("auto", "share", "0x0000011b"):
        if key in ("auto", "share"):
            if not fw.get("on"):
                out.append(_lvl("bad", "「文件和打印机共享」的防火墙规则一条都没放行，"
                                       "外部机器连不进来。"))
            elif d["fw"].get("profiles") and "Public" in (fw.get("profiles") or "") \
                    and current_profiles() == "专用":
                out.append(_lvl("warn", "防火墙只在公用网络下放行，当前网络位置是专用。"))
        if key in ("auto", "0x0000011b"):
            if rpc["enabled"]:
                out.append(_lvl("warn", "本机 RPC 隐私认证是「%s」。两台机器不一致时就是 0x0000011b："
                                       "把两端都设成关闭最稳。" % rpc["text"]))
        if key in ("auto", "share"):
            if shared and no_perm:
                out.append(_lvl("bad", "有 %d 台打印机已共享，但 Everyone 没有打印权限：%s。"
                                       "对方会看到打印机却连不上。"
                                % (len(no_perm), "、".join(p["name"] for p in no_perm[:3]))))
            bad_names = [p["share_name"] for p in shared
                         if p["share_name"] and (" " in p["share_name"]
                                                 or any("\u4e00" <= ch <= "\u9fff"
                                                        for ch in p["share_name"]))]
            if bad_names:
                out.append(_lvl("info", "共享名里有空格或中文（%s），老机器用 \\\\IP\\共享名 "
                                        "连接时容易认不出，建议改成纯英文短名。"
                                % "、".join(bad_names[:3])))
            if not shared and locals_:
                out.append(_lvl("info", "本机有 %d 台实体打印机，但一台都没共享。"
                                % len(locals_)))

    if key in ("auto", "0x00000bc4", "quality"):
        if pnp["restrict_install"] in (1, None) or pnp["restricted"] in (1, None):
            out.append(_lvl("warn", "驱动安装限制：客户端从共享打印机会话里自动装驱动会被拦"
                                   "（0x00000bc4）。新版 Win11 默认就是这个状态。"))
        arches = arch_list()
        if len(arches) > 1:
            out.append(_lvl("info", "本机注册了 %s 多种架构的驱动，接别人的共享时要看清对方架构。"
                            % "/".join(arches)))
        if key == "0x00000bc4":
            out.append(_lvl("info", "缺驱动就去「驱动」页点「驱动下载…」：按本机型号一键打开"
                                   "厂商官方驱动页，或微软更新目录（那里能直接下 CAB/INF，"
                                   "任何厂商都有）；下完点「导入 INF 驱动…」装上再连接。"))

    if key in ("auto", "0x00000006", "0x0000000b", "see"):
        if conns:
            for c in conns[:6]:
                ok = c.get("host_ok")
                if ok is False:
                    out.append(_lvl("bad", "连接「%s」的主机 %s 打不通（445 端口没响应），"
                                           "要么对方关机，要么共享没开。"
                                    % (c["name"], c["host"])))
                elif ok is True:
                    out.append(_lvl("info", "连接「%s」的主机在线，连不上就是权限或驱动的问题。"
                                    % c["name"]))
        if key in ("auto", "see"):
            cats = current_profiles()
            if "公用" in cats:
                out.append(_lvl("info", "网络位置是公用：Windows 默认关闭网络发现，"
                                        "所以「网络」里看不到对方机器——直接用 \\\\IP 连就行。"))
            if not conns and not shared:
                out.append(_lvl("info", "本机既没有共享打印机，也没有别人打印机的连接。"))

    if key in ("auto", "queue"):
        n = d.get("spool_files") or 0
        if n:
            out.append(_lvl("bad", "打印队列目录里还有 %d 个没送出去的假脱机文件，"
                                   "典型表现就是任务卡住、点了打印没反应。" % n))

    if key in ("auto", "quality"):
        for c in conns:
            out.append(_lvl("info", "连接「%s」用的驱动是本机已有的那一份，若打印乱码，"
                                    "去「驱动」页对比两端驱动名与版本。" % c["name"]))

    if key in ("auto", "slow"):
        for c in conns:
            if c["port_kind"] in ("WSD", "网络IP"):
                out.append(_lvl("info", "连接「%s」是 %s 端口，比 SMB 共享多一层发现，"
                                        "首张会慢；能直连 IP 就别走共享。"
                                % (c["name"], c["port_kind"])))

    if key != "auto" and len(out) <= base:
        advice = ADVICE.get(key)
        if advice:
            out.append(_lvl("info", advice))
    if not out:
        out.append(_lvl("ok", "没发现明显问题。若仍然报错，把错误码填到上面的下拉框里再诊断一次。"))
    if not d.get("admin"):
        out.append(_lvl("info", "当前是普通权限：改服务、改防火墙、改注册表时会弹 UAC。"))
    return out


REPAIR_ALL = ("spooler", "firewall", "rpc", "queue-if-stuck")


def repair(key: str, log=None) -> list[tuple[str, bool, str]]:
    """按症状跑动作，每步独立成败，不整条链一起失败。"""
    results: list[tuple[str, bool, str]] = []

    def put(title: str, ok: bool, msg: str):
        results.append((title, ok, msg))
        if log:
            try:
                log(title, ok, msg)
            except Exception:                          # noqa: BLE001
                pass

    d = snapshot(force=True)
    steps: list[str] = []
    if key in ("auto",) or key in ("0x0000011b", "queue", "share"):
        steps.append("spooler")
    if key in ("auto", "share", "0x0000011b"):
        steps.append("firewall")
    if key in ("auto", "0x0000011b"):
        steps.append("rpc")
    if key in ("auto", "queue") and (d.get("spool_files") or 0) > 0:
        steps.append("queue")
    if key in ("auto", "0x00000bc4"):
        steps.append("pnp")
    if key in ("auto",) and d["role"] in ("host", "both"):
        for p in d["local"]:
            if p["shared"] and not p["everyone_print"]:
                steps.append("perm:" + p["name"])

    if not steps:
        put("检查", True, "这个症状不需要动系统，按上面诊断里的提示处理即可")

    for step in steps:
        if step == "spooler":
            put("打印服务", *act_start_spooler())
        elif step == "firewall":
            put("防火墙放行", *act_enable_firewall())
        elif step == "rpc":
            put("RPC 隐私认证", *act_set_rpc_privacy(True))
        elif step == "queue":
            put("清空队列", *act_clear_queue())
        elif step == "pnp":
            put("放开驱动安装", *act_relax_point_and_print())
        elif step.startswith("perm:"):
            name = step.split(":", 1)[1]
            put("补打印权限", *act_grant_print(name))
    invalidate()
    return results


def share_name_for(name: str, taken) -> str:
    """按打印机名生成合规短共享名：字母数字，≤8 位，重名加序号。"""
    base = "".join(ch for ch in (name or "") if ch.isascii() and ch.isalnum())
    base = base[:8] or "PRN"
    taken_low = {str(t).lower() for t in (taken or [])}
    if base.lower() not in taken_low:
        return base
    for i in range(2, 100):
        cand = "%s%d" % (base[:7], i)
        if cand.lower() not in taken_low:
            return cand
    return base[:6] + "%02d" % (int(time.time()) % 100)


def report_text(data: dict | None = None) -> str:
    """可复制的诊断报告：只写事实，不写猜测。虚拟打印机不上报告。"""
    d = data or snapshot(force=True)
    lines = ["=== 打印机诊断报告 ===",
             "机器：%s  时间：%s" % (os.environ.get("COMPUTERNAME") or socket.gethostname(),
                                     time.strftime("%Y-%m-%d %H:%M:%S")),
             "本机 IP：%s" % "、".join(d["ips"]),
             "网络位置：%s" % current_profiles(),
             "角色：%s" % {"host": "共享端（本机有打印机）",
                          "client": "客户端（本机连别人的）",
                          "both": "共享端 + 客户端",
                          "none": "没有打印机"}.get(d["role"], d["role"]),
             "后台打印程序：%s / 启动类型 %s" % (d["spooler"]["state"], d["spooler"]["start"]),
             "防火墙（文件和打印机共享）：%s" % (
                 ("放行 %d/%d 条，覆盖 %s" % (d["fw"].get("on"), d["fw"].get("total"),
                                              d["fw"].get("profiles") or "-"))
                 if d["fw"].get("ok") else "读取失败"),
             "RPC 隐私认证：%s" % d["rpc"]["text"],
             "驱动安装限制：%s" % ("已限制" if d["pnp"]["restrict_install"] in (1, None)
                                   else "未限制"),
             "队列残留文件：%d" % d.get("spool_files", 0),
             "已装驱动架构：%s" % ("/".join(arch_list()) or "无"),
             "", "-- 打印机 --"]
    for p in d["printers"]:
        tag = "共享连接" if p["network"] else "本地"
        extra = ""
        if p["shared"]:
            extra = " · 共享名 %s" % (p["share_name"] or "(空)")
            extra += " · Everyone可打印" if p["everyone_print"] else " · 缺Everyone打印权限"
        lines.append("  [%s] %s | 端口 %s(%s) | 驱动 %s%s"
                     % (tag, p["name"], p["port"], p["port_kind"], p["driver"], extra))
    if d.get("virtual"):
        lines.append("  （另隐藏 %d 台虚拟打印机：PDF/传真/XPS 类，不参与共享与诊断）"
                     % len(d["virtual"]))
    if d["connections"]:
        lines.append("")
        lines.append("-- 连接状态 --")
        for c in d["connections"]:
            ok = c.get("host_ok")
            state = {True: "在线", False: "打不通", None: "未探测"}[ok]
            lines.append("  %s → %s" % (c["name"], state))
    return "\n".join(lines)
