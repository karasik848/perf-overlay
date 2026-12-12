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

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

user32 = ctypes.windll.user32
SCREEN_W = user32.GetSystemMetrics(0)
SCREEN_H = user32.GetSystemMetrics(1)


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


PRESENTMON = find_file("PresentMon.exe")
LHM_DLL = find_file("LibreHardwareMonitorLib.dll")

# цвета интерфейса (тёмная тема)
BG = "#0B0B0F"
PANEL = "#16161D"
TRACK = "#2A2A33"
FG = "#E6E6EA"
MUTED = "#8A8A96"
ACCENT = "#00FFB3"

# key: (название, формат текста, цвет по умолчанию, включён по умолчанию)
METRICS = {
    "fps":  ("FPS",      "{:.0f}",    "#00FFB3", True),
    "cpu":  ("CPU",      "{:.0f}%",   "#4FC3F7", True),
    "cput": ("CPU темп", "{:.0f}°C",  "#FF8A65", True),
    "cpuw": ("CPU Вт",   "{:.0f} Вт", "#FFB74D", False),
    "gpu":  ("GPU",      "{:.0f}%",   "#BA68C8", True),
    "gput": ("GPU темп", "{:.0f}°C",  "#FF5252", True),
    "gpuw": ("GPU Вт",   "{:.0f} Вт", "#F06292", True),
    "ram":  ("RAM",      "{:.0f}%",   "#FFD54F", False),
    "ramg": ("RAM ГБ",   "{:.1f} ГБ", "#FFD54F", True),
    "vram": ("VRAM ГБ",  "{:.1f} ГБ", "#4DB6AC", True),
}


def clamp(x, y, w, h):
    return max(0, min(int(x), SCREEN_W - w)), max(0, min(int(y), SCREEN_H - h))


def default_cfg():
    m = {}
    for i, (k, v) in enumerate(METRICS.items()):
        m[k] = {"on": v[3], "color": v[2], "x": 40, "y": 40 + i * 60}
    return {"alpha": 0.9, "scale": 1.0, "mode": "group", "orient": "vertical",
            "x": 40, "y": 40, "click_through": False, "m": m}


def load_cfg():
    cfg = default_cfg()
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        for k in ("alpha", "scale", "mode", "orient", "x", "y", "click_through"):
            if k in saved:
                cfg[k] = saved[k]
        for k in METRICS:
            if k in saved.get("m", {}):
                cfg["m"][k].update(saved["m"][k])
    except Exception:
        pass
    cfg["x"], cfg["y"] = clamp(cfg["x"], cfg["y"], 120, 60)
    for k in METRICS:
        m = cfg["m"][k]
        m["x"], m["y"] = clamp(m["x"], m["y"], 120, 40)
    return cfg


def save_cfg():
    try:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


cfg = load_cfg()
data = {k: None for k in METRICS}   # значения для текста
frac = {k: None for k in METRICS}   # доли 0..1 для полосок
status = {"lhm": "", "pm": "", "nv": ""}
fps_last = [0.0]
fps_proc = None


def set_val(k, v, f=None):
    data[k] = v
    frac[k] = None if (v is None or f is None) else max(0.0, min(1.0, f))


def first(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def mx(lst):
    return max(lst) if lst else None


# ---------- NVIDIA через NVML ----------
NV = None
pynvml = None
try:
    import pynvml
    pynvml.nvmlInit()
    NV = pynvml.nvmlDeviceGetHandleByIndex(0)
    status["nv"] = "найдена"
except Exception:
    NV = None
    pynvml = None
    status["nv"] = "не найдена (используется LHM)"

# ---------- LibreHardwareMonitor: CPU и GPU любых производителей ----------
lhm = None
Hardware = None
if LHM_DLL is None:
    status["lhm"] = "нет LibreHardwareMonitorLib.dll рядом с программой"
else:
    try:
        import clr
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
        status["lhm"] = f"не запустился ({e.__class__.__name__}). Нужны админ-права и .NET 8 Desktop Runtime"


def iter_hw(hws):
    for h in hws:
        h.Update()
        yield h
        yield from iter_hw(h.SubHardware)


def poll_lhm():
    r = {"cput": [], "cpuw": [], "gput": [], "gpu": [], "gpuw": [], "vu": None, "vt": None}
    for h in iter_hw(lhm.Hardware):
        kind = str(h.HardwareType)
        for s in h.Sensors:
            if s.Value is None:
                continue
            v = float(s.Value)
            st = str(s.SensorType)
            n = str(s.Name)
            if kind == "Cpu":
                if st == "Temperature" and ("Core" in n or "Package" in n):
                    r["cput"].append(v)
                elif st == "Power" and "Package" in n:
                    r["cpuw"].append(v)
            elif kind.startswith("Gpu"):
                if st == "Temperature" and ("Core" in n or "Hot Spot" in n):
                    r["gput"].append(v)
                elif st == "Load" and n in ("GPU Core", "D3D 3D"):
                    r["gpu"].append(v)
                elif st == "Power" and ("Package" in n or "Core" in n or n == "GPU Power"):
                    r["gpuw"].append(v)
                elif st == "SmallData" and n == "GPU Memory Used":
                    r["vu"] = v
                elif st == "SmallData" and n == "GPU Memory Total":
                    r["vt"] = v
    return r


# ---------- сбор данных (отдельный поток) ----------
def sensors_loop():
    psutil.cpu_percent(None)
    total_gb = psutil.virtual_memory().total / 1024 ** 3
    while True:
        cpu = psutil.cpu_percent(None)
        set_val("cpu", cpu, cpu / 100)

        vm = psutil.virtual_memory()
        set_val("ram", vm.percent, vm.percent / 100)
        used_gb = vm.used / 1024 ** 3
        set_val("ramg", used_gb, used_gb / total_gb if total_gb else None)

        L = {}
        if lhm is not None:
            try:
                L = poll_lhm()
            except Exception:
                status["lhm"] = "ошибка чтения датчиков"

        nv = {}
        if NV is not None:
            try:
                nv["gpu"] = pynvml.nvmlDeviceGetUtilizationRates(NV).gpu
                nv["gput"] = pynvml.nvmlDeviceGetTemperature(NV, pynvml.NVML_TEMPERATURE_GPU)
                mem = pynvml.nvmlDeviceGetMemoryInfo(NV)
                nv["vu"] = mem.used / 1024 ** 3
                nv["vt"] = mem.total / 1024 ** 3
                nv["gpuw"] = pynvml.nvmlDeviceGetPowerUsage(NV) / 1000
            except Exception:
                nv = {}

        cput = mx(L.get("cput", []))
        set_val("cput", cput, None if cput is None else cput / 100)

        gpu = first(nv.get("gpu"), mx(L.get("gpu", [])))
        set_val("gpu", gpu, None if gpu is None else gpu / 100)

        gput = first(nv.get("gput"), mx(L.get("gput", [])))
        set_val("gput", gput, None if gput is None else gput / 100)

        gpuw = first(nv.get("gpuw"), mx(L.get("gpuw", [])))
        set_val("gpuw", gpuw, None if gpuw is None else gpuw / 300)

        cpuw = mx(L.get("cpuw", []))
        set_val("cpuw", cpuw, None if cpuw is None else cpuw / 150)

        lhm_vu = None if L.get("vu") is None else L["vu"] / 1024
        lhm_vt = None if L.get("vt") is None else L["vt"] / 1024
        vu = first(nv.get("vu"), lhm_vu)
        vt = first(nv.get("vt"), lhm_vt)
        set_val("vram", vu, None if (vu is None or not vt) else vu / vt)

        if fps_last[0] and time.time() - fps_last[0] > 2:
            set_val("fps", None)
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
    if not PRESENTMON:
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
    buffers = {}
    last_seen = {}
    target = None
    fg, fg_t = None, 0.0

    for line in fps_proc.stdout:
        cols = line.rstrip("\r\n").split(",")
        if idx is None:
            if "MsBetweenPresents" in cols and "Application" in cols:
                idx = cols.index("MsBetweenPresents")
                app_idx = cols.index("Application")
                status["pm"] = "ок"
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

        if now - fg_t > 1:
            fg, fg_t = foreground_exe(), now

        if fg in last_seen and now - last_seen[fg] < 2:
            target = fg
        elif now - last_seen.get(target, 0) > 2:
            target = app

        if app == target:
            buf = buffers[app]
            fps = 1000 / (sum(buf) / len(buf))
            set_val("fps", fps, fps / 144)
            fps_last[0] = now


@atexit.register
def _cleanup():
    try:
        if fps_proc and fps_proc.poll() is None:
            fps_proc.kill()
    except Exception:
        pass
    save_cfg()


# ---------- окна оверлея ----------
root = tk.Tk()
root.title("PERF")
root.withdraw()  # главное окно не нужно, всё живёт в дочерних окнах
root.configure(bg=BG)

overlay_wins = []
rows = {}       # key -> (label, canvas, fill, формат, ширина, высота)
gears = set()   # ⚙ не должен начинать перетаскивание


def make_win(x, y):
    w = tk.Toplevel(root)
    w.overrideredirect(True)
    w.attributes("-topmost", True)
    w.attributes("-alpha", cfg["alpha"])
    w.configure(bg=BG)
    w.geometry(f"+{x}+{y}")
    overlay_wins.append(w)
    return w


def open_settings():
    st.deiconify()
    st.lift()


def add_header(parent, title):
    top = tk.Frame(parent, bg=BG)
    top.pack(fill="x", padx=8, pady=(4, 0))
    tk.Label(top, text=title, fg=ACCENT, bg=BG, font=("Segoe UI", 7, "bold")).pack(side="left")
    g = tk.Label(top, text="⚙", fg=MUTED, bg=BG, font=("Segoe UI", 9), cursor="hand2")
    g.pack(side="right")
    g.bind("<ButtonRelease-1>", lambda e: open_settings())
    gears.add(g)


def bind_drag(win, on_save):
    d = {}

    def press(e):
        d["ox"] = e.x_root - win.winfo_x()
        d["oy"] = e.y_root - win.winfo_y()

    def move(e):
        win.geometry(f"+{e.x_root - d['ox']}+{e.y_root - d['oy']}")

    def release(e):
        on_save(win.winfo_x(), win.winfo_y())

    def walk(w):
        if w in gears:
            return
        w.bind("<ButtonPress-1>", press, add="+")
        w.bind("<B1-Motion>", move, add="+")
        w.bind("<ButtonRelease-1>", release, add="+")
        for c in w.winfo_children():
            walk(c)

    walk(win)


def make_cell(parent, key, horiz):
    name, fmt, _, _ = METRICS[key]
    m = cfg["m"][key]
    s = cfg["scale"]
    bw, bh = int(90 * s), max(3, int(6 * s))
    if horiz:
        f = tk.Frame(parent, bg=BG, padx=6)
        f.pack(side="left", anchor="n")
        tk.Label(f, text=name, fg=MUTED, bg=BG, font=("Segoe UI", int(8 * s))).pack(anchor="w")
        val = tk.Label(f, text="--", fg=m["color"], bg=BG, font=("Consolas", int(13 * s), "bold"))
        val.pack(anchor="w")
        bar = tk.Canvas(f, width=bw, height=bh, bg=TRACK, highlightthickness=0)
        bar.pack(anchor="w", pady=(2, 0))
    else:
        f = tk.Frame(parent, bg=BG)
        f.pack(fill="x", pady=2)
        tk.Label(f, text=name, width=10, anchor="w", fg=MUTED, bg=BG,
                 font=("Segoe UI", int(9 * s))).pack(side="left")
        val = tk.Label(f, text="--", width=8, anchor="e", fg=m["color"], bg=BG,
                       font=("Consolas", int(13 * s), "bold"))
        val.pack(side="left")
        bar = tk.Canvas(f, width=bw, height=bh, bg=TRACK, highlightthickness=0)
        bar.pack(side="left", padx=(6, 0))
    fill = bar.create_rectangle(0, 0, 0, bh, fill=m["color"], width=0)
    rows[key] = (val, bar, fill, fmt, bw, bh)


def build_overlays():
    for w in overlay_wins:
        w.destroy()
    overlay_wins.clear()
    rows.clear()
    gears.clear()

    active = [k for k in METRICS if cfg["m"][k]["on"]]

    if cfg["mode"] == "group":
        w = make_win(cfg["x"], cfg["y"])
        add_header(w, "● PERF")
        body = tk.Frame(w, bg=BG, padx=10, pady=4)
        body.pack()
        horiz = cfg["orient"] == "horizontal"
        container = tk.Frame(body, bg=BG) if horiz else body
        if horiz:
            container.pack()
        for k in active:
            make_cell(container, k, horiz)
        bind_drag(w, lambda x, y: cfg.update(x=x, y=y))
    else:
        for k in active:
            w = make_win(cfg["m"][k]["x"], cfg["m"][k]["y"])
            add_header(w, "")
            body = tk.Frame(w, bg=BG, padx=10, pady=0)
            body.pack()
            make_cell(body, k, False)
            bind_drag(w, lambda x, y, k=k: cfg["m"][k].update(x=x, y=y))

    root.after(200, apply_click_through)


def apply_click_through():
    for w in overlay_wins:
        try:
            hwnd = user32.GetParent(w.winfo_id()) or w.winfo_id()
            style = user32.GetWindowLongW(hwnd, -20)
            if cfg["click_through"]:
                style |= 0x80000 | 0x20   # WS_EX_LAYERED | WS_EX_TRANSPARENT
            else:
                style &= ~0x20
            user32.SetWindowLongW(hwnd, -20, style)
        except Exception:
            pass


def refresh():
    for key, (val, bar, fill, fmt, bw, bh) in rows.items():
        v = data.get(key)
        txt = "--" if v is None else fmt.format(v)
        if val.cget("text") != txt:
            val.config(text=txt)
        f = frac.get(key)
        bar.coords(fill, 0, 0, 0 if f is None else int(bw * f), bh)
    status_label.config(text="\n".join([
        f"CPU темп / GPU (LHM): {status['lhm'] or 'ок'}",
        f"FPS (PresentMon): {status['pm'] or 'ок'}",
        f"NVIDIA (NVML): {status['nv']}",
        "Нужны админ-права. FPS не видно в эксклюзивном полноэкранном режиме.",
    ]))
    root.after(700, refresh)


# ---------- окно настроек (тёмная тема) ----------
st = tk.Toplevel(root)
st.title("PERF — настройки")
st.configure(bg=PANEL)
st.geometry("+320+120")
st.attributes("-topmost", True)
st.protocol("WM_DELETE_WINDOW", st.withdraw)


def section(text):
    tk.Label(st, text=text, bg=PANEL, fg=FG,
             font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=14, pady=(10, 2))


def radio(parent, text, var, value, cmd):
    tk.Radiobutton(parent, text=text, variable=var, value=value, command=cmd,
                   bg=PANEL, fg=FG, selectcolor=TRACK, activebackground=PANEL,
                   activeforeground=FG, font=("Segoe UI", 9)).pack(side="left", padx=(0, 10))


def scale(text, frm, to, res, init, cmd, on_release=None):
    s = tk.Scale(st, from_=frm, to=to, resolution=res, orient="horizontal", label=text,
                 length=260, bg=PANEL, fg=FG, troughcolor=TRACK, highlightthickness=0,
                 activebackground=ACCENT, command=cmd)
    s.set(init)
    s.pack(padx=14, fill="x")
    if on_release:
        s.bind("<ButtonRelease-1>", on_release)
    return s


def set_alpha(v):
    cfg["alpha"] = round(float(v), 2)
    for w in overlay_wins:
        w.attributes("-alpha", cfg["alpha"])


def set_scale(v):
    cfg["scale"] = round(float(v), 1)


def apply_layout():
    cfg["mode"] = mode_var.get()
    cfg["orient"] = orient_var.get()
    build_overlays()


def pick_color(k):
    c = colorchooser.askcolor(color=cfg["m"][k]["color"], parent=st)[1]
    if c:
        cfg["m"][k]["color"] = c
        swatches[k].config(bg=c)
        build_overlays()


def toggle_ct():
    cfg["click_through"] = bool(ct_var.get())
    apply_click_through()


def reset_pos():
    d = default_cfg()
    cfg["x"], cfg["y"] = d["x"], d["y"]
    for k in METRICS:
        cfg["m"][k]["x"], cfg["m"][k]["y"] = d["m"][k]["x"], d["m"][k]["y"]
    build_overlays()


def on_exit():
    save_cfg()
    root.destroy()


section("Расположение")
lay1 = tk.Frame(st, bg=PANEL)
lay1.pack(anchor="w", padx=14)
mode_var = tk.StringVar(value=cfg["mode"])
radio(lay1, "Одна панель", mode_var, "group", apply_layout)
radio(lay1, "Каждый отдельно", mode_var, "separate", apply_layout)

lay2 = tk.Frame(st, bg=PANEL)
lay2.pack(anchor="w", padx=14, pady=(2, 0))
orient_var = tk.StringVar(value=cfg["orient"])
radio(lay2, "Вертикально", orient_var, "vertical", apply_layout)
radio(lay2, "Горизонтально", orient_var, "horizontal", apply_layout)

section("Внешний вид")
scale("Прозрачность", 0.2, 1.0, 0.05, cfg["alpha"], set_alpha)
scale("Размер", 0.6, 2.0, 0.1, cfg["scale"], set_scale,
      on_release=lambda e: build_overlays())

section("Показатели и цвета")
swatches = {}
for k, (name, _f, _c, _d) in METRICS.items():
    row = tk.Frame(st, bg=PANEL)
    row.pack(fill="x", padx=14, pady=1)
    var = tk.BooleanVar(value=cfg["m"][k]["on"])

    def toggle(k=k, v=var):
        cfg["m"][k]["on"] = v.get()
        build_overlays()

    tk.Checkbutton(row, text=name, variable=var, command=toggle, bg=PANEL, fg=FG,
                   selectcolor=TRACK, activebackground=PANEL, activeforeground=FG,
                   font=("Segoe UI", 9)).pack(side="left")
    sw = tk.Button(row, width=4, relief="flat", bg=cfg["m"][k]["color"],
                   command=lambda k=k: pick_color(k))
    sw.pack(side="right")
    swatches[k] = sw

section("Поведение")
ct_var = tk.BooleanVar(value=cfg["click_through"])
tk.Checkbutton(st, text="Клик-сквозь (мышь проходит сквозь оверлей)", variable=ct_var,
               command=toggle_ct, bg=PANEL, fg=FG, selectcolor=TRACK,
               activebackground=PANEL, activeforeground=FG,
               font=("Segoe UI", 9)).pack(anchor="w", padx=14)
tk.Label(st, text="Перетаскивай показатели мышкой. При включённом клик-сквозь перетаскивать нельзя.",
         bg=PANEL, fg=MUTED, wraplength=290, justify="left",
         font=("Segoe UI", 8)).pack(anchor="w", padx=14, pady=(2, 0))

section("Статус датчиков")
status_label = tk.Label(st, text="", bg=PANEL, fg=MUTED, justify="left",
                        wraplength=290, font=("Segoe UI", 8))
status_label.pack(anchor="w", padx=14)

bottom = tk.Frame(st, bg=PANEL)
bottom.pack(fill="x", padx=14, pady=12)
tk.Button(bottom, text="Сохранить", command=save_cfg, bg=ACCENT, fg="#000",
          relief="flat").pack(side="left")
tk.Button(bottom, text="Сбросить позиции", command=reset_pos, bg=TRACK, fg=FG,
          relief="flat").pack(side="left", padx=6)
tk.Button(bottom, text="Свернуть", command=st.withdraw, bg=TRACK, fg=FG,
          relief="flat").pack(side="left")
tk.Button(bottom, text="Выход", command=on_exit, bg="#FF5252", fg="#FFF",
          relief="flat").pack(side="right")

root.protocol("WM_DELETE_WINDOW", on_exit)

# ---------- запуск ----------
threading.Thread(target=sensors_loop, daemon=True).start()
threading.Thread(target=fps_loop, daemon=True).start()
build_overlays()
refresh()
root.mainloop()
