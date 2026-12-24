"""Steam Workshop Downloader. pip install customtkinter pillow"""
import array, io, json, math, os, queue, random, re, shutil, subprocess, sys, threading, time, wave
import urllib.parse, urllib.request, zipfile
from pathlib import Path
import tkinter as tk
from tkinter import filedialog
import customtkinter as ctk
from PIL import Image

BASE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CMD_DIR = BASE / "steamcmd"
CMD = CMD_DIR / "steamcmd.exe"
API = "https://api.steampowered.com/ISteamRemoteStorage/"
ACCENT, CARD, MUTED = "#3b82f6", "#111113", "#8b8b93"
SETTINGS = BASE / "folder.txt"
events = queue.Queue()
pending = queue.Queue()
stop = threading.Event()
process = None


def send(kind, value=None):
    events.put((kind, value))


def api(method, count_key, ids):
    data = {count_key: len(ids)}
    data.update({f"publishedfileids[{i}]": x for i, x in enumerate(ids)})
    body = urllib.parse.urlencode(data).encode()
    with urllib.request.urlopen(API + method + "/v1/", body, timeout=30) as r:
        return json.load(r)["response"]


def parse_ids(text):
    ids = []
    for token in re.split(r"[\s,;]+", text.strip()):
        m = re.search(r"[?&]id=(\d+)", token) or re.fullmatch(r"(\d+)", token)
        if m:
            ids.append(m.group(1))
    return list(dict.fromkeys(ids))


def expand(ids, seen):
    ids = [i for i in ids if i not in seen]
    seen.update(ids)
    if not ids:
        return []
    result = []
    for item in api("GetCollectionDetails", "collectioncount", ids)["collectiondetails"]:
        children = item.get("children")
        if children:
            result += expand([c["publishedfileid"] for c in children], seen)
        else:
            result.append(item["publishedfileid"])
    return result


def run(args):
    global process
    if stop.is_set():
        return ""
    process = subprocess.Popen(
        [str(CMD), *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    output = []
    for line in process.stdout:
        output.append(line)
        if "nLockCount" not in line and "m_unLockedItems" not in line:
            send("log", line.rstrip())
    process.wait()
    return "".join(output)


def install_steamcmd():
    if CMD.exists():
        return
    send("status", "Устанавливаю SteamCMD...")
    CMD_DIR.mkdir(exist_ok=True)
    archive = CMD_DIR / "steamcmd.zip"
    urllib.request.urlretrieve(
        "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip", archive)
    with zipfile.ZipFile(archive) as z:
        z.extractall(CMD_DIR)
    archive.unlink()
    run(["+quit"])


def folder_size(path):
    total = 0
    try:
        with os.scandir(path) as entries:
            for e in entries:
                total += folder_size(e.path) if e.is_dir() else e.stat().st_size
    except OSError:
        pass
    return total


def watch(path, total, done):
    last, last_time = folder_size(path), time.time()
    while not done.wait(5):
        size, now = folder_size(path), time.time()
        send("progress", (size, total, max(size - last, 0) / (now - last_time)))
        last, last_time = size, now


def preview(url):
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            image = Image.open(io.BytesIO(r.read()))
            image.load()
            return image
    except Exception:
        return None


def download_item(item, folder):
    item_id, app = item["publishedfileid"], str(item["consumer_app_id"])
    total = int(item.get("file_size") or 0)
    done = threading.Event()
    part = Path(folder) / "steamapps/workshop/downloads" / app / item_id
    threading.Thread(target=watch, args=(part, total, done), daemon=True).start()
    errors = 0
    try:
        for attempt in range(1, 41):
            out = run(["+force_install_dir", folder, "+login", "anonymous",
                       "+workshop_download_item", app, item_id, "validate", "+quit"])
            if f"Success. Downloaded item {item_id}" in out:
                return True
            if stop.is_set() or "Not enough free disk space" in out:
                break
            if "Timeout downloading item" not in out:
                errors += 1
                if errors > 3:
                    break
            send("status", f"Перезапуск после сбоя (попытка {attempt + 1})...")
        return False
    finally:
        done.set()


def fetch(text, seen):
    ids = expand(parse_ids(text), seen)
    items = []
    for n in range(0, len(ids), 100):
        items += api("GetPublishedFileDetails", "itemcount",
                     ids[n:n + 100])["publishedfiledetails"]
    return items


def show_queue(items, states):
    send("queue", [(item.get("title", item["publishedfileid"]), states.get(i, "ждёт"))
                   for i, item in enumerate(items)])


def process_item(item, folder, number, count):
    if not item.get("consumer_app_id"):
        send("log", f"{item['publishedfileid']}: не найден или скрыт")
        return False
    send("item", (number, count, item, preview(item.get("preview_url", ""))))
    app, item_id = str(item["consumer_app_id"]), item["publishedfileid"]
    root = Path(folder) / "steamapps/workshop"
    Path(folder).mkdir(parents=True, exist_ok=True)
    need = int(item.get("file_size") or 0) - folder_size(root / "downloads" / app / item_id)
    free = shutil.disk_usage(folder).free
    if need > free:
        send("log", f"Мало места: нужно минимум {need / 2**30:.1f} ГБ, "
                    f"свободно {free / 2**30:.1f} ГБ")
        return False
    if not download_item(item, folder):
        return False
    send("complete", str(root / "content" / app / item_id))
    return True


def download(folder):
    try:
        if not folder.isascii() or not str(BASE).isascii():
            send("status", "Уберите русские буквы из пути")
            return
        items, states, seen = [], {}, set()
        index = good = 0
        while not stop.is_set():
            while not pending.empty():
                send("status", "Получаю информацию...")
                items += fetch(pending.get(), seen)
                show_queue(items, states)
            if index >= len(items):
                break
            install_steamcmd()
            states[index] = "качается"
            show_queue(items, states)
            ok = process_item(items[index], folder, index + 1, len(items))
            states[index] = "готово" if ok else "ошибка"
            show_queue(items, states)
            good += ok
            index += 1
        send("status", "Остановлено" if stop.is_set() else
             f"Готово: {good} из {len(items)}")
    except Exception as e:
        stop.set()
        send("status", f"Ошибка: {e}")
        send("log", repr(e))
    finally:
        send("finished")


COLORS = {"ждёт": MUTED, "качается": ACCENT, "готово": "#22c55e", "ошибка": "#ef4444"}
SOFT = "#1c1c20"


def chime():
    """Короткий перезвон колокольчиков после загрузки (Windows)."""
    if os.name != "nt":
        return
    import winsound
    path = BASE / "done.wav"
    if not path.exists():
        rate, notes = 22050, (1047, 1319, 1568, 2093)
        samples = [0.0] * int(rate * 1.2)
        for n, freq in enumerate(notes):
            start = int(n * 0.11 * rate)
            for i in range(start, len(samples)):
                t = (i - start) / rate
                wave_value = math.sin(2 * math.pi * freq * t) * math.exp(-5 * t)
                samples[i] += wave_value * min(t * 200, 1) * 6000
        with wave.open(str(path), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(rate)
            f.writeframes(array.array("h", map(int, samples)).tobytes())
    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)


class Snow:
    """Прозрачное окно поверх программы: снежинки и сугробы (Windows)."""
    KEY = "#010203"

    def __init__(self, app, targets, blockers):
        self.app, self.targets, self.place = app, targets, None
        self.blockers, self.boxes = blockers, []
        self.window = tk.Toplevel(app)
        self.window.overrideredirect(True)
        self.window.transient(app)
        self.window.attributes("-transparentcolor", self.KEY)
        self.canvas = tk.Canvas(self.window, bg=self.KEY, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.flakes = []
        for _ in range(90):
            r = random.choice((1, 1, 2, 2, 3))
            item = self.canvas.create_oval(0, 0, 0, 0, fill="#e8f1ff", outline="")
            self.flakes.append([item, random.random() * 1600, random.random() * 900, r, 1.0])
        self.enabled = True
        self.frames = 0
        app.bind("<FocusIn>", self.raise_layer, add="+")
        app.bind("<ButtonRelease-1>", self.raise_layer, add="+")
        app.after(300, self.tick)

    def raise_layer(self, event=None):
        try:
            if self.enabled and self.app.focus_displayof() is not None:
                self.window.lift()
        except (KeyError, tk.TclError):
            pass

    def drifts(self):
        self.canvas.delete("drift")
        for widget in self.targets:
            x = widget.winfo_rootx() - self.app.winfo_rootx()
            y = widget.winfo_rooty() - self.app.winfo_rooty()
            rnd = random.Random(str(widget))
            left, end = x + 14, x + widget.winfo_width() - 14
            while left < end:
                w = min(rnd.randint(16, 34), end - left)
                h = rnd.randint(3, 6)
                self.canvas.create_oval(left - 4, y - h, left + w + 4, y + 4,
                                        fill="#f4f8ff", outline="", tags="drift")
                left += w

    def tick(self):
        app = self.app
        self.frames += 1
        if self.frames % 10 == 0:
            self.raise_layer()
        if not self.enabled or app.state() == "iconic":
            self.window.withdraw()
            self.place = None
        else:
            width, height = app.winfo_width(), app.winfo_height()
            place = f"{width}x{height}+{app.winfo_rootx()}+{app.winfo_rooty()}"
            key = [place] + [(w.winfo_rootx(), w.winfo_rooty(), w.winfo_width())
                             for w in self.targets + self.blockers]
            if key != self.place or self.window.state() != "normal":
                self.place = key
                self.window.deiconify()
                self.window.geometry(place)
                self.drifts()
                self.boxes = []
                for w in self.blockers:
                    x = w.winfo_rootx() - app.winfo_rootx()
                    y = w.winfo_rooty() - app.winfo_rooty()
                    self.boxes.append((x, y, x + w.winfo_width(), y + w.winfo_height()))
            for flake in self.flakes:
                item, x, y, r, light = flake
                y = y + r * 0.7 if y < height else -5
                x = (x + random.uniform(-0.6, 0.8)) % max(width, 1)
                behind = any(a <= x <= c and b <= y <= d for a, b, c, d in self.boxes)
                light += ((0.22 if behind else 1.0) - light) * 0.12
                flake[1], flake[2], flake[4] = x, y, light
                color = "#%02x%02x%02x" % tuple(
                    int(dark + (bright - dark) * light)
                    for dark, bright in ((17, 232), (17, 241), (19, 255)))
                size = r * (0.65 + 0.35 * light)
                self.canvas.itemconfigure(item, fill=color)
                self.canvas.coords(item, x - size, y - size, x + size, y + size)
        app.after(40, self.tick)


class App(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color="#070b16")
        self.title("Workshop Downloader")
        self.geometry("1040x640")
        self.minsize(960, 600)
        self.target = self.shown = 0.0
        self.worker = self.last_mod = None
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        left = ctk.CTkFrame(self, width=360, corner_radius=22, fg_color=CARD)
        left.grid(row=0, column=0, sticky="nsew", padx=(16, 8), pady=16)
        left.pack_propagate(False)
        self.text(left, "Workshop\nDownloader", 28, pady=(22, 2))
        self.text(left, "Моды из мастерской Steam", 13, MUTED)
        self.text(left, "Ссылки на моды или коллекции", 14, pady=(20, 6))
        self.links = ctk.CTkTextbox(left, height=110, corner_radius=14, fg_color=SOFT)
        self.links.pack(fill="x", padx=20)
        self.paste_button = self.button(left, "Вставить из буфера", self.paste)
        self.paste_button.pack(fill="x", padx=20, pady=8)
        self.start = self.button(left, "⬇  Скачать", self.add, height=54,
                                 fg_color=ACCENT, hover_color="#2563eb",
                                 font=("Segoe UI", 17, "bold"))
        self.start.pack(fill="x", padx=20)
        self.stop_button = self.button(left, "Остановить", self.halt, state="disabled")
        self.stop_button.pack(fill="x", padx=20, pady=8)

        row = ctk.CTkFrame(left, fg_color="transparent")
        row.pack(side="bottom", fill="x", padx=20, pady=(6, 20))
        self.button(row, "Выбрать папку", self.choose, width=150).pack(side="left")
        self.button(row, "Открыть", self.open_folder, width=150).pack(side="right")
        self.folder = ctk.StringVar(value=SETTINGS.read_text(encoding="utf-8")
                                    if SETTINGS.exists() else str(BASE / "downloads"))
        self.entry = ctk.CTkEntry(left, textvariable=self.folder, height=36,
                                  corner_radius=12, fg_color=SOFT, border_width=0)
        self.entry.pack(side="bottom", fill="x", padx=20)
        self.text(left, "Куда скачивать", 14, side="bottom", pady=(0, 6))

        right = ctk.CTkFrame(self, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 16), pady=16)
        card = ctk.CTkFrame(right, corner_radius=22, fg_color=CARD)
        card.pack(fill="x")
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=18, pady=18)
        self.picture = ctk.CTkLabel(top, text="🎮", width=140, height=140,
                                    corner_radius=16, fg_color=SOFT, font=("Segoe UI", 44))
        self.picture.pack(side="left", padx=(0, 18))
        self.name = ctk.CTkLabel(top, text="Здесь появится ваш мод", anchor="w",
                                 justify="left", wraplength=390,
                                 font=("Segoe UI", 20, "bold"))
        self.name.pack(fill="x", pady=(12, 0))
        self.details = ctk.CTkLabel(top, text="Обложка, название и размер",
                                    anchor="w", text_color=MUTED)
        self.details.pack(fill="x")
        self.percent = ctk.CTkLabel(top, text="0%", anchor="w", text_color=ACCENT,
                                    font=("Segoe UI", 34, "bold"))
        self.percent.pack(fill="x")
        self.bar = ctk.CTkProgressBar(card, height=12, corner_radius=6,
                                      fg_color=SOFT, progress_color=ACCENT)
        self.bar.set(0)
        self.bar.pack(fill="x", padx=18)
        self.status = ctk.CTkLabel(card, text="Готов к загрузке", text_color=MUTED)
        self.status.pack(pady=8)

        tabs = ctk.CTkTabview(right, corner_radius=22, fg_color=CARD)
        tabs.pack(fill="both", expand=True, pady=(8, 0))
        self.queue_box = ctk.CTkScrollableFrame(tabs.add("Очередь"), fg_color="transparent")
        self.queue_box.pack(fill="both", expand=True)
        self.log = ctk.CTkTextbox(tabs.add("Лог"), fg_color=CARD,
                                  text_color=MUTED, font=("Consolas", 11))
        self.log.pack(fill="both", expand=True)

        settings = tabs.add("Настройки")
        saved = BASE / "snow.txt"
        snow_on = ctk.BooleanVar(value=not saved.exists() or saved.read_text() == "1")

        def switch_snow():
            saved.write_text("1" if snow_on.get() else "0")
            if self.snow:
                self.snow.enabled = snow_on.get()

        ctk.CTkSwitch(settings, text="❄  Снегопад и сугробы", variable=snow_on,
                      command=switch_snow, progress_color=ACCENT).pack(anchor="w", padx=20, pady=20)
        self.snow = None
        if os.name == "nt":
            self.snow = Snow(self, [self.paste_button, self.start, self.stop_button, card],
                             [self.links, self.paste_button, self.start, self.stop_button,
                              self.entry, row, card, tabs])
            self.snow.enabled = snow_on.get()

        self.bind_all("<Control-KeyPress>", self.hotkeys)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()
        self.animate()

    def text(self, parent, value, size, color="white", side="top", pady=0):
        ctk.CTkLabel(parent, text=value, anchor="w", justify="left", text_color=color,
                     font=("Segoe UI", size, "bold")).pack(
            side=side, fill="x", padx=22, pady=pady)

    def button(self, parent, text, command, **kw):
        style = dict(height=38, corner_radius=14, fg_color=SOFT, hover_color="#2a2a30")
        style.update(kw)
        return ctk.CTkButton(parent, text=text, command=command, **style)

    def choose(self):
        chosen = filedialog.askdirectory()
        if chosen:
            self.folder.set(chosen)
            self.last_mod = None

    def open_folder(self):
        path = Path(self.last_mod or self.folder.get())
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def paste(self):
        try:
            self.links.insert("end", self.clipboard_get().strip() + "\n")
        except Exception:
            self.status.configure(text="Буфер обмена пуст")

    def hotkeys(self, event):
        action = {65: "<<SelectAll>>", 67: "<<Copy>>", 86: "<<Paste>>"}.get(event.keycode)
        if action and event.keysym.lower() not in ("a", "c", "v"):
            event.widget.event_generate(action)

    def running(self):
        return self.worker is not None and self.worker.is_alive()

    def add(self):
        text = self.links.get("1.0", "end").strip()
        if not parse_ids(text):
            self.status.configure(text="Сначала вставьте ссылку")
        elif self.running() and stop.is_set():
            self.status.configure(text="Подождите, ещё останавливаюсь")
        else:
            pending.put(text)
            self.links.delete("1.0", "end")
            if not self.running():
                self.run_worker()

    def run_worker(self):
        stop.clear()
        SETTINGS.write_text(self.folder.get(), encoding="utf-8")
        self.target = self.shown = 0.0
        self.start.configure(text="➕  В очередь")
        self.stop_button.configure(state="normal")
        self.worker = threading.Thread(target=download, daemon=True,
                                       args=(self.folder.get(),))
        self.worker.start()

    def halt(self):
        stop.set()
        while not pending.empty():
            pending.get()
        if process and process.poll() is None:
            process.kill()

    def close(self):
        self.halt()
        self.destroy()

    def draw_queue(self, rows):
        for child in self.queue_box.winfo_children():
            child.destroy()
        for title, state in rows:
            row = ctk.CTkFrame(self.queue_box, corner_radius=12, fg_color=SOFT)
            row.pack(fill="x", pady=3)
            ctk.CTkLabel(row, text="●  " + state, width=110, anchor="w",
                         text_color=COLORS[state]).pack(side="left", padx=12, pady=6)
            ctk.CTkLabel(row, text=title[:60], anchor="w").pack(side="left", fill="x")

    def handle(self, kind, value):
        if kind == "log":
            self.log.insert("end", value + "\n")
            self.log.see("end")
        elif kind == "queue":
            self.draw_queue(value)
        elif kind == "status":
            self.status.configure(text=value)
        elif kind == "item":
            number, count, item, image = value
            size = int(item.get("file_size") or 0)
            size = f"{size / 2**30:.2f} ГБ" if size >= 2**30 else f"{size / 2**20:.1f} МБ"
            self.name.configure(text=item.get("title", item["publishedfileid"]))
            self.details.configure(text=f"Мод {number} из {count}  •  {size}")
            self.photo = ctk.CTkImage(image or Image.new("RGB", (1, 1), SOFT),
                                      size=(140, 140))
            self.picture.configure(image=self.photo, text="")
            self.target = self.shown = 0.0
            self.status.configure(text="Подключаюсь и качаю...")
        elif kind == "progress":
            size, total, speed = value
            if total and size:
                self.target = min(size / total, 0.99)
                text = (f"{size / 2**30:.2f} из {total / 2**30:.2f} ГБ"
                        f"  •  {speed / 2**20:.1f} МБ/с")
                if speed > 0:
                    text += f"  •  ~{max(int((total - size) / speed / 60), 1)} мин"
                self.status.configure(text=text)
        elif kind == "complete":
            self.target = 1.0
            self.last_mod = value
            chime()
        elif kind == "finished":
            self.start.configure(text="⬇  Скачать")
            self.stop_button.configure(state="disabled")
            if not pending.empty() and not stop.is_set():
                self.after(300, self.run_worker)

    def poll(self):
        while not events.empty():
            self.handle(*events.get())
        self.after(100, self.poll)

    def animate(self):
        self.shown += (self.target - self.shown) * 0.08
        if self.target - self.shown < 0.002:
            self.shown = self.target
        self.bar.set(self.shown)
        self.percent.configure(text=f"{int(self.shown * 100)}%")
        self.after(30, self.animate)


if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    App().mainloop()
