# -*- coding: utf-8 -*-
"""SMB 共享环境直读：注册表 + Win32 API，全程不启动 PowerShell。

局域网互通的「网络共享」窗口原来靠两次 PowerShell 调用（Get-SmbShare /
Get-NetFirewallRule），在任何一台 Windows 上都要付 1 秒左右的进程启动加模块
加载成本，窗口每次刷新都会卡住。这里改成进程内读取：

  * 共享列表 / 路径 / 备注   -> HKLM\\SYSTEM\\CurrentControlSet\\Services\\LanmanServer\\Shares
  * 共享权限（ACL）          -> 同键下 Security\\<共享名> 的二进制安全描述符 -> SDDL
  * 共享服务状态             -> advapi32 OpenSCManager / QueryServiceStatus
  * 防火墙是否放通 445       -> ...\\FirewallPolicy\\FirewallRules 里的规则串
  * 免密（来宾）开关         -> LanmanServer\\Parameters / Control\\Lsa

设计原则：任何一步失败都不抛到界面上，返回 None 或空值，由调用方回退到
PowerShell 老路径（feiq._ps_list_smb_shares / feiq._ps_smb_env）。
"""

import ctypes
import os
import re
import time
from ctypes import wintypes

try:
    import winreg
except Exception:                                    # 非 Windows 环境下不应被导入
    winreg = None

FW_GROUP = "@FirewallAPI.dll,-28502"                 # 「文件和打印机共享」组的语言无关 ID

_SHARES_KEY = r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares"
_SEC_KEY = r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares\Security"
_FW_KEY = (r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters"
           r"\FirewallPolicy\FirewallRules")
_SRV_PARAMS = r"SYSTEM\CurrentControlSet\Services\LanmanServer\Parameters"
_LSA_KEY = r"SYSTEM\CurrentControlSet\Control\Lsa"

# 共享值里的字段名（Remark 里可能有空格，所以按 “字段名=” 切分）
_SHARE_FIELDS = ("CATimeout", "CSCFlags", "MaxUses", "Path", "Permissions",
                 "Remark", "ShareName", "Type", "Container", "Scope",
                 "Directory", "DependsOn", "Availability")
_SHARE_FIELD_RE = re.compile(r"(?:^|\s)(%s)=" % "|".join(_SHARE_FIELDS))

# 权限位：GENERIC_ALL / GENERIC_WRITE，以及会带来“写”能力的各项具体权限
# （写数据 0x2、追加 0x4、写扩展属性 0x10、删子项 0x40、写属性 0x100、
#   删除 0x10000、写 DAC 0x40000、写所有者 0x80000）
_GENERIC_ALL = 0x10000000
_GENERIC_WRITE = 0x40000000
_WRITE_MASK = 0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000
_FULL_MASK = 0x1F01FF
_TOKEN_LEVEL = {"GA": "Full", "FA": "Full", "GW": "Change", "FW": "Change",
                "GR": "Read", "FR": "Read", "GX": "Read", "FX": "Read"}
_LEVEL_ORDER = {"": 0, "Read": 1, "Change": 2, "Full": 3}

_EVERYONE_ALIASES = {"WD", "S-1-1-0", "AN", "S-1-5-7"}


# ---------------------------------------------------------------- 注册表小工具
def _values(path):
    """读一个注册表键下的全部值，返回 {名字: 值}；读不到返回 None。"""
    if winreg is None:
        return None
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ)
    except OSError:
        return None
    out = {}
    try:
        i = 0
        while True:
            try:
                name, val, _typ = winreg.EnumValue(key, i)
            except OSError:
                break
            out[name] = val
            i += 1
    finally:
        key.Close()
    return out


def _value(path, name, default=None):
    data = _values(path)
    if not data:
        return default
    return data.get(name, default)


# ---------------------------------------------------------------- 共享列表
def _parse_share_value(raw):
    """把共享值解析成 dict。

    这个值在不同系统上可能是 REG_SZ 的一整串
    “ShareName=Desktop Path=C:\\x Remark=... ”，也可能是 REG_MULTI_SZ（每个字段
    一个元素，Path/Remark 里允许有空格），两种都接。
    """
    if isinstance(raw, (list, tuple)):
        out = {}
        for item in raw:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                out[k.strip()] = v.strip()
        return out
    if not isinstance(raw, str):
        return {}
    marks = list(_SHARE_FIELD_RE.finditer(raw))
    out = {}
    for idx, m in enumerate(marks):
        start = m.end()
        end = marks[idx + 1].start() if idx + 1 < len(marks) else len(raw)
        out[m.group(1)] = raw[start:end].strip()
    return out


def _sddl_from_binary(blob):
    """二进制自相对安全描述符 -> SDDL 字符串；失败返回空串。"""
    if not blob:
        return ""
    try:
        buf = ctypes.create_string_buffer(bytes(blob), len(blob))
    except Exception:
        return ""
    advapi32 = ctypes.windll.advapi32
    out = ctypes.c_wchar_p()
    need = wintypes.DWORD(0)
    ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        ctypes.byref(buf), 1, 0x4,                 # 1 = SDDL_REVISION_1, 0x4 = DACL
        ctypes.byref(out), ctypes.byref(need))
    if not ok or not out.value:
        return ""
    return out.value


_ACE_RE = re.compile(r"\(([^()]*)\)")


def _ace_level(rights):
    """把 ACE 的权限字段翻译成 Full / Change / Read。"""
    r = (rights or "").strip()
    if not r:
        return ""
    low = r.lower()
    if low.startswith("0x") or low.isdigit():
        try:
            mask = int(low, 0)
        except ValueError:
            return ""
        if mask & _GENERIC_ALL or (mask & _FULL_MASK) == _FULL_MASK:
            return "Full"
        if mask & _GENERIC_WRITE or mask & _WRITE_MASK:
            return "Change"
        return "Read"
    level = ""
    for i in range(0, len(low), 2):
        cur = _TOKEN_LEVEL.get(low[i:i + 2].upper(), "")
        if _LEVEL_ORDER.get(cur, 0) > _LEVEL_ORDER.get(level, 0):
            level = cur
    return level or "Read"


def _everyone_rights(sddl):
    """从 SDDL 里取 Everyone/匿名 允许的最大权限：Full / Change / Read / 空。"""
    if not sddl:
        return ""
    best = ""
    order = {"Read": 1, "Change": 2, "Full": 3}
    for ace in _ACE_RE.findall(sddl):
        parts = ace.split(";")
        if len(parts) < 6:
            continue
        ace_type, rights, trustee = parts[0], parts[2], parts[5]
        if ace_type.upper() not in ("A", "OA"):
            continue
        if trustee not in _EVERYONE_ALIASES and not trustee.startswith("S-1-1-0"):
            continue
        lvl = _ace_level(rights)
        if order.get(lvl, 0) > order.get(best, 0):
            best = lvl
    return best


def _long_path(path):
    """把 8.3 短名（C:\\Users\\ADMINI~1\\...）还原成完整路径，失败就原样返回。"""
    if not path:
        return path
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetLongPathNameW(path, buf, 1024)
        if n and n < 1024:
            return buf.value
    except Exception:
        pass
    return path


def list_shares():
    """本机普通共享（不含 C$、IPC$ 这类以 $ 结尾的管理共享）。

    返回 [{"name","path","desc","access","writable","special"}]，读不到返回 None。
    """
    data = _values(_SHARES_KEY)
    if data is None:
        return None
    acl = _values(_SEC_KEY) or {}
    rows = []
    for share_name, raw in data.items():
        info = _parse_share_value(raw)
        name = info.get("ShareName") or share_name
        special = name.endswith("$")
        if special:
            continue
        level = _everyone_rights(_sddl_from_binary(acl.get(name) or acl.get(share_name)))
        access = ("Allow:" + level) if level else ""
        rows.append({"name": name,
                     "path": _long_path(info.get("Path", "")),
                     "desc": info.get("Remark", ""),
                     "access": access,
                     "writable": level in ("Change", "Full"),
                     "special": False})
    rows.sort(key=lambda r: r["name"].lower())
    return rows


# ---------------------------------------------------------------- 服务状态
_SC_MANAGER_CONNECT = 0x0001
_SERVICE_QUERY_STATUS = 0x0004
_SERVICE_RUNNING = 0x00000004


class _SERVICE_STATUS(ctypes.Structure):
    _fields_ = [("dwServiceType", wintypes.DWORD),
                ("dwCurrentState", wintypes.DWORD),
                ("dwControlsAccepted", wintypes.DWORD),
                ("dwWin32ExitCode", wintypes.DWORD),
                ("dwServiceSpecificExitCode", wintypes.DWORD),
                ("dwCheckPoint", wintypes.DWORD),
                ("dwWaitHint", wintypes.DWORD)]


def service_state(name="LanmanServer"):
    """"Running" / "Stopped" / "缺失" / None（查不到，交给上层回退）。"""
    try:
        advapi32 = ctypes.windll.advapi32
        hscm = advapi32.OpenSCManagerW(None, None, _SC_MANAGER_CONNECT)
        if not hscm:
            return None
        try:
            hsrv = advapi32.OpenServiceW(hscm, name, _SERVICE_QUERY_STATUS)
            if not hsrv:
                return "缺失"
            try:
                st = _SERVICE_STATUS()
                if not advapi32.QueryServiceStatus(hsrv, ctypes.byref(st)):
                    return None
                return "Running" if st.dwCurrentState == _SERVICE_RUNNING else "Stopped"
            finally:
                advapi32.CloseServiceHandle(hsrv)
        finally:
            advapi32.CloseServiceHandle(hscm)
    except Exception:
        return None


# ---------------------------------------------------------------- 防火墙
def _fw_rules():
    """解析 FirewallRules 里的每条规则串，返回 [{字段: 值}]；读不到返回 None。"""
    data = _values(_FW_KEY)
    if data is None:
        return None
    rules = []
    for _name, raw in data.items():
        if not isinstance(raw, str):
            continue
        fields = {}
        for seg in raw.split("|"):
            if "=" in seg:
                k, v = seg.split("=", 1)
                fields[k.strip()] = v.strip()
        rules.append(fields)
    return rules


def smb_inbound_profiles():
    """返回已放通 TCP 445 入站的配置文件集合，例如 ["Public"]；读不到返回 None。"""
    rules = _fw_rules()
    if rules is None:
        return None
    profiles = []
    for f in rules:
        if str(f.get("Active", "")).upper() != "TRUE":
            continue
        if str(f.get("Dir", "")).lower() != "in":
            continue
        if str(f.get("Action", "")).lower() not in ("allow", ""):
            continue
        if FW_GROUP not in str(f.get("EmbedCtxt", "")):
            continue
        ports = str(f.get("LPort", ""))
        if "445" not in ports:
            continue
        for p in str(f.get("Profile", "")).split(","):
            p = p.strip()
            if p and p not in profiles:
                profiles.append(p)
    return profiles


# ---------------------------------------------------------------- 免密开关
def guest_flags():
    """免密（来宾）相关三个开关的当前值：1 表示放开。"""
    out = {"allow_insecure": None, "blank_pwd": None, "everyone_anon": None}
    try:
        out["allow_insecure"] = _value(_SRV_PARAMS, "AllowInsecureGuestAuth")
        out["blank_pwd"] = _value(_LSA_KEY, "LimitBlankPasswordUse")
        out["everyone_anon"] = _value(_LSA_KEY, "everyoneincludesanonymous")
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- 汇总
def env():
    """一次拿全界面需要的环境状态；任何一项读不到就让它保持未知，不抛异常。"""
    profiles = smb_inbound_profiles()
    svc = service_state("LanmanServer")
    out = {"src": "reg",
           "svc": svc or "未知",
           "fw": len(profiles) if profiles is not None else 0,
           "fw_profiles": ",".join(profiles or []),
           "fw_known": profiles is not None}
    out.update(guest_flags())
    return out


def self_check():
    """给基准脚本用：逐项返回耗时与结果。"""
    res = {}
    for label, fn in (("list_shares", list_shares),
                      ("service_state", service_state),
                      ("smb_inbound_profiles", smb_inbound_profiles),
                      ("guest_flags", guest_flags),
                      ("env", env)):
        t0 = time.perf_counter()
        try:
            val = fn()
            ok = True
        except Exception as exc:                      # noqa: BLE001
            val, ok = "异常: %s" % exc, False
        res[label] = {"ms": (time.perf_counter() - t0) * 1000, "ok": ok, "val": val}
    return res


if __name__ == "__main__":
    for k, v in self_check().items():
        print("%-22s %6.1f ms  ok=%s  %s" % (k, v["ms"], v["ok"], str(v["val"])[:160]))
