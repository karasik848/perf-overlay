import atexit
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from tkinter import colorchooser

import psutil

# ---------- DPI: координаты и размер совпадают при масштабе 125/150% ----------
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

user32 = ctypes.windll.user32
SCREEN_W = user32.GetSystemMetrics(0)
SCREEN_H = user32.GetSystemMetrics(1)


# ---------- пути ----------
def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE = app_dir()
CFG_PATH = os.path.join(BASE, "config.json")


def find_file(name):
    for d in (BASE, getattr(sys, "_MEIPASS", BASE)):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return None


PRESENTMON = find_file("PresentMon.exe") or os.path.join(BASE, "PresentMon.exe")
LHM_DLL = find_file("LibreHardwareMonitorLib.dll")

BG = "#101014"
PANEL = "#1B1B22"

# key: (название, единица, максимум для полоски, цвет по умолчанию)
METRICS = {
    "fps":  ("FPS",      "",   144, "#00FFB3"),
    "cpu":  ("CPU",      "%",  100, "#4FC3F7"),
    "cput": ("CPU темп", "°C", 100, "#FF8A65"),
    "gpu":  ("GPU",      "%",  100, "#BA68C8"),
    "gput": ("GPU темп", "°C", 100, "#FF5252"),
    "ram":  ("RAM",      "%",  100, "#FFD54F"),
}

DEFAULT = {
    "alpha": 0.85, "scale": 1.0, "x": 40, "y": 40, "click_through": False,
    "m": {k: {"on": k in ("fps", "cpu", "gpu", "cput", "gput"), "color": v[3]}
          for k, v in METRICS.items()},
}


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULT))
    if os.path.exists(CFG_PATH):
        try:
            with open(CFG_PATH, encoding="utf-8") as f:
                saved = json.load(f)
            for k in ("alpha", "scale", "x", "y", "click_through"):
                cfg[k] = saved.get(k, cfg[k])
            for k in METRICS:
                if k in saved.get("m", {}):
                    cfg["m"][k].update(saved["m"][k])
        except Exception:
            pass
    # не даём окну уехать за пределы экрана
    cfg["x"] = max(0, min(int(cfg["x"]), SCREEN_W - 120))
    cfg["y"] = max(0, min(int(cfg["y"]), SCREEN_H - 60))
    return cfg


cfg = load_cfg()
data = {k: None for k in METRICS}
data["fps_app"] = None
status = {"lhm": "", "pm": "", "gpu": ""}
fps_last = [0.0]
fps_proc = None


def save_cfg():
    try:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------- NVIDIA через NVML (быстрее и точнее для карт NVIDIA) ----------
NV = None
try:
    import pynvml
    pynvml.nvmlInit()
    NV = pynvml.nvmlDeviceGetHandleByIndex(0)
except Exception:
    NV = None
    pynvml = None

# ---------- LibreHardwareMonitor: CPU и GPU любых производителей ----------
lhm = None
Hardware = None
if LHM_DLL is None:
    status["lhm"] = "нет LibreHardwareMonitorLib.dll"
else:
    try:
        import clr  # pythonnet
        try:
            clr.AddReference(LHM_DLL)
        except Exception:
            clr.AddReferenceToFileAndPath(LHM_DLL)
        from LibreHardwareMonitor import Hardware
        lhm = Hardware.Computer()
        lhm.IsCpuEnabled = True
        lhm.IsGpuEnabled = True
        lhm.Open()
        status["lhm"] = "ок"
    except Exception as e:
        lhm = None
        status["lhm"] = f"не запустился ({e.__class__.__name__}). Нужен .NET 8 Desktop Runtime и админ-права"


def iter_hw(hws):
    """Обходит всё железо, включая вложенные датчики (SubHardware)."""
    for h in hws:
        h.Update()
        yield h
        yield from iter_hw(h.SubHardware)


def poll_lhm():
    cpu_t, gpu_t, gpu_load = [], [], []
    for h in iter_hw(lhm.Hardware):
        kind = str(h.HardwareType)  # "Cpu", "GpuNvidia", "GpuAmd", "GpuIntel"
        for s in h.Sensors:
            if s.Value is None:
                continue
            v = float(s.Value)
            st = str(s.SensorType)
            name = str(s.Name)
            if kind == "Cpu" and st == "Temperature" and ("Core" in name or "Package" in name):
                cpu_t.append(v)
            elif kind.startswith("Gpu"):
                if st == "Temperature" and ("Core" in name or "Hot Spot" in name):
                    gpu_t.append(v)
                elif st == "Load" and name in ("GPU Core", "D3D 3D"):
                    gpu_load.append(v)
    return (
        max(cpu_t) if cpu_t else None,
        max(gpu_t) if gpu_t else None,
        max(gpu_load) if gpu_load else None,
    )


# ---------- сенсоры: CPU, RAM, GPU ----------
def sensors_loop():
    psutil.cpu_percent(None)
    while True:
        data["cpu"] = psutil.cpu_percent(None)
        data["ram"] = psutil.virtual_memory().percent

        lhm_cput = lhm_gput = lhm_gpu = None
        if lhm is not None:
            try:
                lhm_cput, lhm_gput, lhm_gpu = poll_lhm()
            except Exception as e:
                status["lhm"] = f"ошибка чтения: {e.__class__.__name__}"
        data["cput"] = lhm_cput

        nv_load = nv_temp = None
        if NV is not None:
            try:
                nv_load = pynvml.nvmlDeviceGetUtilizationRates(NV).gpu
                nv_temp = pynvml.nvmlDeviceGetTemperature(NV, pynvml.NVML_TEMPERATURE_GPU)
            except Exception:
                pass
        data["gpu"] = nv_load if nv_load is not None else lhm_gpu
        data["gput"] = nv_temp if nv_temp is not None else lhm_gput

        # FPS, если давно не было кадров, показываем прочерк
        if fps_last[0] and time.time() - fps_last[0] > 2:
            data["fps"] = None
            data["fps_app"] = None
        time.sleep(1)


# ---------- FPS через PresentMon ----------
def foreground_exe():
    hwnd = user32.GetForegroundWindow()
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    try:
        return psutil.Process(pid.value).name()
    except Exception:
        return None


def fps_loop():
    global fps_proc
    if not os.path.exists(PRESENTMON):
        status["pm"] = "нет PresentMon.exe рядом с программой"
        return
    try:
        fps_proc = subprocess.Popen(
            [PRESENTMON, "--output_stdout", "--no_console_stats", "--stop_existing_session"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="ignore",
            creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        status["pm"] = f"не запустился: {e}"
        return

    idx = app_idx = None
    buffers = {}      # приложение -> последние кадры
    last_seen = {}    # приложение -> время последнего кадра
    target = None     # приложение, FPS которого показываем
    fg, fg_t = None, 0.0

    for line in fps_proc.stdout:
        cols = line.rstrip("\r\n").split(",")
        if idx is None:
            if "MsBetweenPresents" in cols and "Application" in cols:
                idx = cols.index("MsBetweenPresents")
                app_idx = cols.index("Application")
            continue
        try:
            app = cols[app_idx]
            ms = float(cols[idx])
        except (IndexError, ValueError):
            continue
        if ms <= 0:
            continue

        now = time.time()
        buffers.setdefault(app, deque(maxlen=60)).append(ms)
        last_seen[app] = now

        # активное окно обновляем раз в секунду
        if now - fg_t > 1:
            fg, fg_t = foreground_exe(), now

        # выбор цели: активное окно, если оно рисует кадры, иначе последнее активное приложение
        if fg in last_seen and now - last_seen[fg] < 2:
            target = fg
        elif now - last_seen.get(target, 0) > 2:
            target = app

        # обновляем значение только для выбранного приложения (нет мерцания)
        if app == target:
            buf = buffers[app]
            data["fps"] = 1000 / (sum(buf) / len(buf))
            data["fps_app"] = app
            fps_last[0] = now


@atexit.register
def _cleanup():
    try:
        if fps_proc and fps_proc.poll() is None:
            fps_proc.kill()
    except Exception:
        pass
    save_cfg()


# ---------- оверлей ----------
root = tk.Tk()
root.title("Perf Overlay")
root.overrideredirect(True)
root.attributes("-topmost", True)
root.attributes("-alpha", cfg["alpha"])
root.configure(bg=BG)
root.geometry(f"+{cfg['x']}+{cfg['y']}")

header = tk.Frame(root, bg=BG)
header.pack(fill="x", padx=10, pady=(6, 0))
tk.Label(header, text="● PERF", fg="#00FFB3", bg=BG,
         font=("Segoe UI", 8, "bold")).pack(side="left")
gear = tk.Label(header, text="⚙", fg="#888", bg=BG, font=("Segoe UI", 10), cursor="hand2")
gear.pack(side="right")

body = tk.Frame(root, bg=BG, padx=10, pady=6)
body.pack()

# перетаскивание мышкой
drag = {}


def drag_start(e):
    drag["x"], drag["y"] = e.x, e.y


def drag_move(e):
    x = root.winfo_x() + e.x - drag["x"]
    y = root.winfo_y() + e.y - drag["y"]
    root.geometry(f"+{x}+{y}")
    cfg["x"], cfg["y"] = x, y


root.bind("<Button-1>", drag_start)
root.bind("<B1-Motion>", drag_move)

rows = {}
swatches = {}


def build_rows():
    for w in body.winfo_children():
        w.destroy()
    rows.clear()
    s = cfg["scale"]
    bw, bh = int(90 * s), max(3, int(6 * s))
    for key, (name, unit, mx, _) in METRICS.items():
        m = cfg["m"][key]
        if not m["on"]:
            continue
        r = tk.Frame(body, bg=BG)
        r.pack(fill="x", pady=2)
        tk.Label(r, text=name, width=9, anchor="w", fg="#AAAAAA", bg=BG,
                 font=("Segoe UI", int(9 * s))).pack(side="left")
        val = tk.Label(r, text="--", width=6, anchor="e", fg=m["color"], bg=BG,
                       font=("Consolas", int(13 * s), "bold"))
        val.pack(side="left")
        bar = tk.Canvas(r, width=bw, height=bh, bg="#2A2A33", highlightthickness=0)
        bar.pack(side="left", padx=(6, 0))
        fill = bar.create_rectangle(0, 0, 0, bh, fill=m["color"], width=0)
        rows[key] = (val, bar, fill, unit, mx, bw, bh)


def refresh():
    for key, (val, bar, fill, unit, mx, bw, bh) in rows.items():
        v = data.get(key)
        if v is None:
            val.config(text="--")
            bar.coords(fill, 0, 0, 0, bh)
            continue
        val.config(text=f"{v:.0f}{unit}")
        bar.coords(fill, 0, 0, bw * min(v / mx, 1), bh)
    root.after(500, refresh)


def set_click_through(on):
    """Клик-сквозь через WinAPI (опция, включается в настройках)."""
    try:
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT = -20, 0x80000, 0x20
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if on:
            style |= WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            style &= ~WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    except Exception:
        pass


# ---------- окно настроек ----------
st = tk.Toplevel(root)
st.title("Настройки монитора")
st.configure(bg=PANEL)
st.geometry("+320+120")
st.attributes("-topmost", True)
st.protocol("WM_DELETE_WINDOW", st.withdraw)  # крестик тоже сворачивает


def open_settings():
    st.deiconify()
    st.lift()


gear.bind("<Button-1>", lambda e: open_settings())


def label(text):
    tk.Label(st, text=text, bg=PANEL, fg="#EEE",
             font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=14, pady=(10, 0))


def slider(text, frm, to, res, init, cmd):
    s = tk.Scale(st, from_=frm, to=to, resolution=res, orient="horizontal", label=text,
                 length=260, bg=PANEL, fg="#EEE", troughcolor="#333", highlightthickness=0,
                 activebackground="#00FFB3", command=cmd)
    s.set(init)
    s.pack(padx=14, fill="x")
    return s


def set_alpha(v):
    cfg["alpha"] = float(v)
    root.attributes("-alpha", cfg["alpha"])


def set_scale(v):
    cfg["scale"] = float(v)
    build_rows()


def set_pos(_=None):
    cfg["x"], cfg["y"] = px.get(), py.get()
    root.geometry(f"+{cfg['x']}+{cfg['y']}")


def pick_color(key):
    c = colorchooser.askcolor(color=cfg["m"][key]["color"], parent=st)[1]
    if c:
        cfg["m"][key]["color"] = c
        swatches[key].config(bg=c)
        build_rows()


def toggle_click_through():
    cfg["click_through"] = bool(ct_var.get())
    set_click_through(cfg["click_through"])


def on_exit():
    save_cfg()
    root.destroy()


label("Внешний вид")
slider("Прозрачность", 0.2, 1.0, 0.05, cfg["alpha"], set_alpha)
slider("Размер", 0.6, 2.0, 0.1, cfg["scale"], set_scale)

label("Позиция")
px = slider("X", 0, SCREEN_W, 1, cfg["x"], set_pos)
py = slider("Y", 0, SCREEN_H, 1, cfg["y"], set_pos)

label("Показатели и цвета")
for key, (name, _u, _m, _c) in METRICS.items():
    row = tk.Frame(st, bg=PANEL)
    row.pack(fill="x", padx=14, pady=2)
    var = tk.BooleanVar(value=cfg["m"][key]["on"])

    def toggle(k=key, v=var):
        cfg["m"][k]["on"] = v.get()
        build_rows()

    tk.Checkbutton(row, text=name, variable=var, command=toggle, bg=PANEL, fg="#EEE",
                   selectcolor="#333", activebackground=PANEL, activeforeground="#EEE",
                   font=("Segoe UI", 10)).pack(side="left")
    sw = tk.Button(row, width=4, relief="flat", bg=cfg["m"][key]["color"],
                   command=lambda k=key: pick_color(k))
    sw.pack(side="right")
    swatches[key] = sw

label("Поведение")
ct_var = tk.BooleanVar(value=cfg["click_through"])
tk.Checkbutton(st, text="Клик-сквозь (оверлей не перехватывает мышь)", variable=ct_var,
               command=toggle_click_through, bg=PANEL, fg="#EEE", selectcolor="#333",
               activebackground=PANEL, activeforeground="#EEE",
               font=("Segoe UI", 9)).pack(anchor="w", padx=14)

label("Статус датчиков")
status_lines = [
    f"CPU темп / GPU (LHM): {status['lhm'] or 'ок'}",
    f"FPS (PresentMon): {status['pm'] or 'ок'}",
    f"NVIDIA (NVML): {'найдена' if NV is not None else 'не найдена (используется LHM)'}",
    "Нужны админ-права. FPS не видно в эксклюзивном полноэкранном режиме.",
]
tk.Label(st, text="\n".join(status_lines), bg=PANEL, fg="#AAAAAA", justify="left",
         wraplength=290, font=("Segoe UI", 8)).pack(anchor="w", padx=14, pady=(2, 0))

bottom = tk.Frame(st, bg=PANEL)
bottom.pack(fill="x", padx=14, pady=12)
tk.Button(bottom, text="Сохранить", command=save_cfg, bg="#00FFB3", relief="flat").pack(side="left")
tk.Button(bottom, text="Свернуть", command=st.withdraw, bg="#333", fg="#EEE",
          relief="flat").pack(side="left", padx=8)
tk.Button(bottom, text="Выход", command=on_exit, bg="#FF5252", relief="flat").pack(side="right")

root.protocol("WM_DELETE_WINDOW", on_exit)

# ---------- запуск ----------
threading.Thread(target=sensors_loop, daemon=True).start()
threading.Thread(target=fps_loop, daemon=True).start()
build_rows()
refresh()
root.after(300, lambda: set_click_through(cfg["click_through"]))
root.mainloop()
