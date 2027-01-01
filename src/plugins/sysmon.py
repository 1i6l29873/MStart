# -*- coding: utf-8 -*-
"""系统监控（内置小程序）。

内容：本机 IP、CPU 占用/温度/频率、GPU 使用率/温度/频率/显存、
内存占用、磁盘读写速度、网络上下行速度。

外观：
  · 内容区背景完全透明（透明色键），只留浮在桌面上的文字，存在感极低；
  · 顶部一条实心深色标题条 + 1px 外框，保证一眼能找到窗口在哪；
  · 文字用 PIL 渲染成图片（带 1px 深色描边），不依赖 Tk 抗锯齿，任何
    桌面背景上都清楚；
  · 按住任意位置可整体拖动，右上角 ✕ 关闭，右键菜单可置顶/透明切换。
"""
from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
import tkinter as tk

from PIL import Image, ImageDraw, ImageFont

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None

KEY = "#010203"           # 透明色键：这个颜色画的地方全部透明
TITLE_BG = "#2b3542"      # 顶部标题条：实心，带一点蓝灰，明显但不刺眼
TITLE_LINE = "#4b5a6b"    # 标题条下缘分割线
PLATE_BG = "#0c1218"      # 内容区背后的半透明底板颜色
FG = "#ffffff"
FG_DIM = "#ffffff"     # 前后文字统一白色，只靠字重区分标签与数值
FG_WARN = "#ffd166"    # 黄：正常负载
FG_HOT = "#ff6b6b"     # 红：满负荷

# 三档色标：白=空闲，黄=正常，红=满负荷
PCT_WARN = 30.0        # 占用率到 30% 转黄
PCT_HOT = 75.0         # 占用率到 75% 转红
TEMP_WARN = 55.0       # 温度到 55℃ 转黄
TEMP_HOT = 75.0        # 温度到 75℃ 转红


def pct_color(p: float) -> str:
    if p >= PCT_HOT:
        return FG_HOT
    if p >= PCT_WARN:
        return FG_WARN
    return FG


def temp_color(t: float) -> str:
    if t >= TEMP_HOT:
        return FG_HOT
    if t >= TEMP_WARN:
        return FG_WARN
    return FG
W = 236                   # 面板宽度
TITLE_H = 26
ROW_H = 20
PAD_TOP = 6
PAD_BOTTOM = 8
ROWS = 13
H = TITLE_H + PAD_TOP + ROWS * ROW_H + PAD_BOTTOM

LABEL_FONT = (r"C:\Windows\Fonts\msyh.ttc", 13)
VALUE_FONT = (r"C:\Windows\Fonts\msyhbd.ttc", 14)
TITLE_FONT = (r"C:\Windows\Fonts\msyhbd.ttc", 15)


def _font(spec):
    path, size = spec
    for p in (path, r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _fmt_speed(n: float) -> str:
    if n < 1024:
        return f"{n:.0f} B/s"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB/s"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB/s"
    return f"{n / (1024 * 1024 * 1024):.2f} GB/s"


def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "—"
    finally:
        s.close()


def _run_ps(cmd: str, timeout: float = 6) -> str:
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                         capture_output=True, text=True, timeout=timeout,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout.strip()


def _cpu_temp() -> tuple[str, str]:
    if psutil is not None:
        try:
            temps = psutil.sensors_temperatures() or {}
            for name in ("coretemp", "k10temp", "zenpower", "acpitz", "cpu_thermal"):
                if name in temps and temps[name]:
                    t = temps[name][0].current
                    if t:
                        return f"{t:.0f} ℃", FG
        except Exception:
            pass
    try:
        v = _run_ps("$t=(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature "
                    "-ErrorAction Stop | Select-Object -First 1).CurrentTemperature; "
                    "if($t){[math]::Round(($t/10)-273.15,0)}")
        if v:
            return f"{float(v):.0f} ℃", FG
    except Exception:
        pass
    return "—", FG_DIM


def _gpu_all() -> dict:
    try:
        q = "utilization.gpu,temperature.gpu,clocks.current.graphics,memory.used,memory.total"
        out = subprocess.run(["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        parts = [p.strip() for p in out.stdout.strip().splitlines()[0].split(",")]
        if len(parts) >= 5:
            return {"util": float(parts[0]), "temp": float(parts[1]), "clock": float(parts[2]),
                    "mem_used": float(parts[3]), "mem_total": float(parts[4])}
    except Exception:
        pass
    return {}


def main(argv: list[str] | None = None) -> int:
    root = tk.Tk()
    root.title("系统监控")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=KEY)
    try:
        root.attributes("-transparentcolor", KEY)   # 文字层：空白处全透明
    except Exception:
        root.attributes("-alpha", 0.92)

    # 背后的半透明底板：单独一个窗口，只负责铺一层淡淡的深色，
    # 这样字能保持 100% 不透明（清楚），底又是透的（不挡桌面）。
    plate = tk.Toplevel(root)
    plate.overrideredirect(True)
    plate.attributes("-topmost", True)
    plate.configure(bg=PLATE_BG)
    try:
        plate.attributes("-alpha", 0.34)
    except Exception:
        pass
    plate.geometry(f"{W}x{H - TITLE_H}+0+0")

    root.lift(plate)

    cv = tk.Canvas(root, width=W, height=H, bg=KEY, highlightthickness=0, bd=0)
    cv.pack()

    keep = []      # 防止 PhotoImage 被回收

    def text_image(text, font_spec, fill, stroke="#111820", sw=1, bg=KEY):
        f = _font(font_spec)
        tmp = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        d = ImageDraw.Draw(tmp)
        box = d.textbbox((0, 0), text, font=f, stroke_width=sw)
        w = max(1, box[2] - box[0])
        h = max(1, box[3] - box[1])
        img = Image.new("RGBA", (w + 4, h + 4), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.text((2 - box[0], 2 - box[1]), text, font=f, fill=fill,
               stroke_width=sw, stroke_fill=stroke)
        # Tk 不做 alpha 合成：把 alpha 直接混到背景色上，边缘才是渐隐的，
        # 不会在字周围留一圈生硬的深色。
        br, bg_, bb = int(bg[1:3], 16), int(bg[3:5], 16), int(bg[5:7], 16)
        px = img.load()
        lines = []
        for yy in range(img.size[1]):
            row = []
            for xx in range(img.size[0]):
                r, g, b, a = px[xx, yy]
                if a < 18:
                    row.append(bg)
                else:
                    k = a / 255.0
                    row.append("#%02x%02x%02x" % (int(r * k + br * (1 - k)),
                                                  int(g * k + bg_ * (1 - k)),
                                                  int(b * k + bb * (1 - k))))
            lines.append("{" + " ".join(row) + "}")
        photo = tk.PhotoImage(width=img.size[0], height=img.size[1])
        for yy, row in enumerate(lines):
            photo.put(row, to=(0, yy, img.size[0], yy + 1))
        keep.append(photo)
        return photo, img.size

    # ---------- 顶部标题条（实心，保证“找到窗口”） ----------
    cv.create_rectangle(0, 0, W, TITLE_H, fill=TITLE_BG, outline=TITLE_LINE)
    t_img, _ts = text_image("系统监控", TITLE_FONT, FG, stroke=TITLE_BG, bg=TITLE_BG)
    cv.create_image(10, TITLE_H // 2, anchor="w", image=t_img)

    def close(_e=None):
        root.destroy()

    cv.create_rectangle(W - 30, 0, W, TITLE_H, fill=TITLE_BG, outline=TITLE_BG)
    # 关闭按钮用两条线画（✕ 字符在某些字体里会变成方框）
    cx0, cy0 = W - 15, TITLE_H // 2
    cv.create_line(cx0 - 4, cy0 - 4, cx0 + 4, cy0 + 4, fill="#dfe7f1", width=2,
                   capstyle="round", tags=("close",))
    cv.create_line(cx0 - 4, cy0 + 4, cx0 + 4, cy0 - 4, fill="#dfe7f1", width=2,
                   capstyle="round", tags=("close",))
    cv.tag_bind("close", "<Button-1>", close)

    spec = [
        ("ip", "本机 IP"),
        ("cpu", "CPU 占用"),
        ("ctemp", "CPU 温度"),
        ("cfreq", "CPU 频率"),
        ("gutil", "GPU 使用率"),
        ("gtemp", "GPU 温度"),
        ("gclock", "GPU 频率"),
        ("gmem", "显存占用"),
        ("mem", "内存占用"),
        ("dread", "磁盘读取"),
        ("dwrite", "磁盘写入"),
        ("down", "下载速度"),
        ("up", "上传速度"),
    ]

    value_ids = {}
    y = TITLE_H + PAD_TOP
    for key, label in spec:
        l_img, _ = text_image(label, LABEL_FONT, FG_DIM, stroke="", sw=0)
        cv.create_image(14, y + ROW_H // 2, anchor="w", image=l_img)
        v_img, _ = text_image("—", VALUE_FONT, FG, stroke="", sw=0)
        value_ids[key] = cv.create_image(96, y + ROW_H // 2, anchor="w", image=v_img)
        y += ROW_H

    def put(key: str, text: str, color: str = FG) -> None:
        item = value_ids.get(key)
        if item is None:
            return
        img, _ = text_image(text, VALUE_FONT, color, stroke="", sw=0)
        cv.itemconfigure(item, image=img)

    # ---------- 拖动：画布任意位置都可拖 ----------
    drag = {"x": 0, "y": 0}

    def press(e):
        drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()
        return "break"

    def move(e):
        nx, ny = e.x_root - drag["x"], e.y_root - drag["y"]
        root.geometry(f"+{nx}+{ny}")
        try:
            plate.geometry(f"{W}x{H - TITLE_H}+{nx}+{ny + TITLE_H}")
        except Exception:
            pass

    cv.bind("<Button-1>", press)
    cv.bind("<B1-Motion>", move)

    def menu(e):
        m = tk.Menu(root, tearoff=0)
        m.add_command(label="置顶显示",
                      command=lambda: root.attributes("-topmost", not root.attributes("-topmost")))
        m.add_separator()
        m.add_command(label="退出", command=root.destroy)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    cv.bind("<Button-3>", menu)
    root.bind("<Escape>", lambda _e: root.destroy())

    # ---------- 采样 ----------
    net = {"t": time.monotonic(), "recv": 0, "sent": 0}
    dio = {"t": time.monotonic(), "r": 0, "w": 0}
    if psutil is not None:
        try:
            c0 = psutil.net_io_counters()
            net.update(recv=c0.bytes_recv, sent=c0.bytes_sent)
        except Exception:
            pass
        try:
            d0 = psutil.disk_io_counters()
            dio.update(r=d0.read_bytes, w=d0.write_bytes)
        except Exception:
            pass

    put("ip", _lan_ip())

    gpu_cache = {"data": {}}
    temp_cache = {"text": "—", "color": FG_DIM}

    def gpu_worker():
        while True:
            gpu_cache["data"] = _gpu_all()
            time.sleep(2.0)

    def temp_worker():
        while True:
            t, _col = _cpu_temp()
            num = None
            try:
                num = float(t.replace("℃", "").strip())
            except Exception:
                num = None
            temp_cache.update(text=t, color=(temp_color(num) if num is not None else FG_DIM))
            time.sleep(5.0)

    threading.Thread(target=gpu_worker, daemon=True).start()
    threading.Thread(target=temp_worker, daemon=True).start()

    last = {}

    def set_val(key, text, color=FG):
        if last.get(key) == (text, color):
            return
        last[key] = (text, color)
        put(key, text, color)

    def tick() -> None:
        try:
            if psutil is not None:
                cpu = psutil.cpu_percent(interval=None)
                set_val("cpu", f"{cpu:.0f}%", pct_color(cpu))

                vm = psutil.virtual_memory()
                set_val("mem", f"{vm.percent:.0f}%  {_fmt_bytes(vm.used)}", pct_color(vm.percent))

                freq = None
                try:
                    f = psutil.cpu_freq()
                    if f and f.current:
                        freq = f.current
                except Exception:
                    pass
                set_val("cfreq", f"{freq / 1000:.2f} GHz" if freq else "—",
                        FG if freq else FG_DIM)

                c = psutil.net_io_counters()
                now = time.monotonic()
                dt = now - net["t"]
                if dt >= 0.2:
                    set_val("down", _fmt_speed(max(0.0, (c.bytes_recv - net["recv"]) / dt)))
                    set_val("up", _fmt_speed(max(0.0, (c.bytes_sent - net["sent"]) / dt)))
                    net.update(t=now, recv=c.bytes_recv, sent=c.bytes_sent)

                d = psutil.disk_io_counters()
                if d is not None:
                    dn = time.monotonic()
                    ddt = dn - dio["t"]
                    if ddt >= 0.2:
                        set_val("dread", _fmt_speed(max(0.0, (d.read_bytes - dio["r"]) / ddt)))
                        set_val("dwrite", _fmt_speed(max(0.0, (d.write_bytes - dio["w"]) / ddt)))
                        dio.update(t=dn, r=d.read_bytes, w=d.write_bytes)

            g = gpu_cache["data"]
            if g:
                set_val("gutil", f"{g['util']:.0f}%", pct_color(g["util"]))
                set_val("gtemp", f"{g['temp']:.0f} ℃", temp_color(g["temp"]))
                set_val("gclock", f"{g['clock']:.0f} MHz")
                pct = 100.0 * g["mem_used"] / max(1.0, g["mem_total"])
                set_val("gmem", f"{pct:.0f}%  {g['mem_used']:.0f}M/{g['mem_total']:.0f}M",
                        pct_color(pct))
            else:
                for k in ("gutil", "gtemp", "gclock", "gmem"):
                    set_val(k, "—", FG_DIM)

            set_val("ctemp", temp_cache["text"], temp_cache["color"])
        except Exception:
            pass
        root.after(1000, tick)

    tick()
    try:
        px0 = root.winfo_screenwidth() - W - 28
        py0 = 72
        root.geometry(f"+{px0}+{py0}")
        plate.geometry(f"{W}x{H - TITLE_H}+{px0}+{py0 + TITLE_H}")
    except Exception:
        pass
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))