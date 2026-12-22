import ctypes
import ctypes.wintypes as wintypes
import importlib.util
import json
import logging
import os
import queue
import re
import shutil
import sys

# ----------------------------------------------------------------------------
# Режим отдельного процесса для офлайн-перевода (Argos Translate).
# Argos тянет тяжёлые нативные библиотеки (ctranslate2 и др.); если загружать их
# внутри основного процесса, Windows может отключить перехватчик клавиатуры
# (он не успевает отвечать) и горячая клавиша перестаёт работать. Поэтому Argos
# живёт в своём процессе и общается с программой строками JSON через stdin/stdout.
# ----------------------------------------------------------------------------
if __name__ == "__main__" and "--argos-worker" in sys.argv:
    def _argos_worker():
        proto = sys.stdout
        try:
            sys.stdin.reconfigure(encoding="utf-8")
            proto.reconfigure(encoding="utf-8")
        except Exception:
            pass
        sys.stdout = sys.stderr  # любые print из библиотек не должны ломать протокол
        cache = {}

        def get_tr(src, dst):
            import argostranslate.translate as at
            key = (src, dst)
            if key not in cache:
                langs = at.get_installed_languages()
                a = next((lg for lg in langs if lg.code == src), None)
                b = next((lg for lg in langs if lg.code == dst), None)
                cache[key] = a.get_translation(b) if a and b else None
            return cache[key]

        def install(src, dst):
            import argostranslate.package as pkg
            pkg.update_package_index()
            found = next((p for p in pkg.get_available_packages()
                          if p.from_code == src and p.to_code == dst), None)
            if found is None:
                raise RuntimeError(f"модель {src}->{dst} не найдена в индексе Argos")
            pkg.install_from_path(found.download())
            cache.clear()

        def remove_broken(src, dst):
            """Удаляет папку установленной модели (например, недокачанной)."""
            import shutil
            import argostranslate.package as pkg
            for p in pkg.get_installed_packages():
                if p.from_code == src and p.to_code == dst:
                    path = getattr(p, "package_path", None)
                    if path:
                        shutil.rmtree(path, ignore_errors=True)
            cache.clear()

        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                cmd, src, dst = req.get("cmd"), req.get("src"), req.get("dst")
                if cmd == "install":
                    install(src, dst)
                    resp = {"ok": True}
                elif cmd == "reinstall":
                    remove_broken(src, dst)
                    install(src, dst)
                    resp = {"ok": True}
                elif cmd == "status":
                    resp = {"ok": True, "installed": get_tr(src, dst) is not None}
                else:  # "load" (прогрев) или "translate"
                    tr = get_tr(src, dst)
                    if tr is None:
                        resp = {"ok": False, "error": f"офлайн-модель {src}->{dst} не установлена"}
                    elif cmd == "load":
                        tr.translate("hello")  # реальный пробный перевод, а не просто поиск модели
                        resp = {"ok": True}
                    else:
                        resp = {"ok": True, "text": tr.translate(req["text"])}
            except Exception as ex:
                resp = {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
            proto.write(json.dumps(resp, ensure_ascii=False) + "\n")
            proto.flush()

    _argos_worker()
    sys.exit(0)

import subprocess
import threading
import time
import tkinter as tk
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import messagebox

import pytesseract
import requests
from deep_translator import GoogleTranslator
from PIL import Image, ImageEnhance, ImageGrab, ImageOps, ImageStat, ImageTk
from pynput import keyboard

# Tesseract по умолчанию запускает много потоков OpenMP, на небольших картинках
# это часто медленнее, чем один поток
os.environ["OMP_THREAD_LIMIT"] = "1"

BASE_DIR = (
    Path(sys.executable).parent if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)

# ----------------------------------------------------------------- логирование
log = logging.getLogger("screentranslator")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
_handlers = []
if sys.stderr is not None:  # под pythonw консоли нет
    _handlers.append(logging.StreamHandler())
try:
    _handlers.append(RotatingFileHandler(
        BASE_DIR / "screentranslator.log", maxBytes=500_000, backupCount=2, encoding="utf-8"))
except OSError:
    pass
for _h in _handlers:
    _h.setFormatter(_fmt)
    log.addHandler(_h)

# ------------------------------------------------------------------ настройки
DEFAULT_CFG = {
    "hotkey": "<ctrl>+<alt>+t",       # выделить область и перевести
    "exit_hotkey": "<ctrl>+<alt>+q",  # выйти из программы
    "tesseract_cmd": "",              # пусто = искать автоматически
    "ocr_lang": "eng",                # язык распознавания Tesseract
    "source_lang": "en",              # язык оригинала для переводчика
    "target_lang": "ru",              # язык перевода
    "min_confidence": 25,             # слова с меньшей уверенностью OCR отбрасываются
    "join_lines": True,               # склеивать строки одного предложения
    "max_chars": 3000,                # максимум символов на один перевод
    "close_previous": True,           # новая горячая клавиша закрывает прошлые окна перевода
    "auto_close_sec": 0,              # автозакрытие окна перевода через N секунд (0 = не закрывать)
    "offline_data_dir": "",           # папка для офлайн-модели (только латиница в пути); пусто = авто
    "offline_enabled": True,          # False = полностью отключить офлайн-перевод
    "offline_first": False,            # True = сначала офлайн-перевод (Argos), потом онлайн
    "offline_auto_install": True,     # скачать офлайн-модель, если пакет argostranslate установлен
    "connect_timeout": 3,
    "read_timeout": 8,
}
CFG_PATH = BASE_DIR / "config.json"


def load_config() -> dict:
    cfg = dict(DEFAULT_CFG)
    if CFG_PATH.exists():
        try:
            cfg.update(json.loads(CFG_PATH.read_text(encoding="utf-8-sig")))
        except Exception as ex:
            log.warning("config.json не прочитан (%s), использую значения по умолчанию", ex)
    else:
        try:
            CFG_PATH.write_text(
                json.dumps(DEFAULT_CFG, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    for key in ("min_confidence", "max_chars", "connect_timeout", "read_timeout", "auto_close_sec"):
        try:
            cfg[key] = (float(cfg[key]) if "timeout" in key or key in ("min_confidence", "auto_close_sec")
                        else int(cfg[key]))
        except (TypeError, ValueError):
            log.warning("Неверное значение %s в config.json, беру по умолчанию", key)
            cfg[key] = DEFAULT_CFG[key]
    return cfg


CFG = load_config()
SRC, DST = CFG["source_lang"], CFG["target_lang"]

# Одна постоянная сессия: соединение переиспользуется, нет лишних TLS-рукопожатий
session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0"})

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

trigger = queue.Queue()  # команды из потока горячих клавиш: "translate" / "quit"
results = queue.Queue()  # результаты фонового потока: (win, оригинал, перевод, ошибка)
root = None              # создаётся в main()
STATE = {"stop": False}


class TranslationError(Exception):
    pass


# ------------------------------------------------------- запуск и окружение
def already_running() -> bool:
    """Не даём запустить вторую копию (иначе горячая клавиша срабатывает дважды)."""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW(None, False, "ScreenTranslator_single_instance")
        return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return False


def ascii_root():
    """Папка с латинским путём для копий ресурсов (нативные библиотеки на Windows
    плохо открывают файлы по путям с русскими буквами)."""
    for var in ("PUBLIC", "PROGRAMDATA"):
        v = os.environ.get(var)
        if v:
            d = Path(v) / "ScreenTranslator"
            if str(d).isascii():
                try:
                    d.mkdir(parents=True, exist_ok=True)
                    return d
                except OSError:
                    continue
    return None


def prepare_bundled_tesseract():
    """Tesseract из папки Tesseract-OCR рядом с программой (портативная сборка).
    Если путь к программе содержит не-латинские символы, копируем его в латинскую папку."""
    src = BASE_DIR / "Tesseract-OCR"
    exe = src / "tesseract.exe"
    if not exe.is_file():
        return None
    if str(src).isascii():
        return str(exe)
    root = ascii_root()
    if root is None:
        return str(exe)
    dst = root / "Tesseract-OCR"
    if not (dst / "tesseract.exe").is_file():
        tmp = root / "Tesseract-OCR.tmp"
        try:
            log.info("Копирую Tesseract в %s (один раз)…", dst)
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(src, tmp)
            tmp.rename(dst)
        except OSError as ex:
            log.warning("Не удалось скопировать Tesseract (%s), использую исходный путь", ex)
            return str(exe)
    return str(dst / "tesseract.exe")


def find_tesseract():
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        CFG["tesseract_cmd"],
        prepare_bundled_tesseract(),
        shutil.which("tesseract"),
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        str(Path(local) / "Programs" / "Tesseract-OCR" / "tesseract.exe") if local else "",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


# -------------------------------------------------------------------- захват
def select_region():
    """Замораживает экран в момент нажатия: показывает скриншот, на нём мышкой
    выделяем область (можно не торопиться). Возвращает (box, картинка) или (None, None)."""
    full = ImageGrab.grab()  # снимок делаем сразу, до появления оверлея
    result = {}
    win = tk.Toplevel(root)
    win.attributes("-fullscreen", True)
    win.attributes("-topmost", True)
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    view = full if full.size == (sw, sh) else full.resize((sw, sh))
    photo = ImageTk.PhotoImage(ImageEnhance.Brightness(view).enhance(0.55))
    canvas = tk.Canvas(win, cursor="cross", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.create_image(0, 0, image=photo, anchor="nw")
    canvas.image = photo  # держим ссылку, иначе картинку удалит сборщик мусора
    canvas.create_text(
        sw // 2, 30, fill="white", font=("Segoe UI", 16),
        text="Выделите область с текстом мышкой  •  Esc или правая кнопка — отмена",
    )
    state = {}

    def on_press(e):
        state["origin"] = (e.x, e.y)
        state["rect"] = canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=2)

    def on_drag(e):
        if "rect" in state:
            ox, oy = state["origin"]
            canvas.coords(state["rect"], ox, oy, e.x, e.y)

    def on_release(e):
        if "origin" in state:
            ox, oy = state["origin"]
            x1, y1, x2, y2 = min(ox, e.x), min(oy, e.y), max(ox, e.x), max(oy, e.y)
            if x2 - x1 > 5 and y2 - y1 > 5:
                fx, fy = full.width / sw, full.height / sh
                result["box"] = (x1, y1, x2, y2)
                result["shot"] = full.crop((int(x1 * fx), int(y1 * fy), int(x2 * fx), int(y2 * fy)))
        win.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    canvas.bind("<Button-3>", lambda e: win.destroy())
    win.bind("<Escape>", lambda e: win.destroy())
    canvas.bind("<Escape>", lambda e: win.destroy())
    canvas.focus_set()
    win.after(50, lambda: (win.focus_force(), canvas.focus_set()))
    win.wait_window()
    return result.get("box"), result.get("shot")


# ----------------------------------------------------------------- распознавание
def preprocess(image: Image.Image) -> Image.Image:
    img = ImageOps.grayscale(image)
    # Светлый текст на тёмном фоне (игры, тёмные темы) Tesseract читает хуже — инвертируем
    if ImageStat.Stat(img).mean[0] < 110:
        img = ImageOps.invert(img)
    img = ImageOps.autocontrast(img, cutoff=1)
    # Увеличиваем только небольшие выделения (мелкий шрифт)
    if img.width < 700:
        scale = 3 if img.width < 300 else 2
        img = img.resize((img.width * scale, img.height * scale), Image.LANCZOS)
    return ImageOps.expand(img, border=10, fill=255)  # белая рамка помогает Tesseract


LIST_RE = re.compile(r"^(\d+[.)]|[-•*–])\s")
LINE_END = (".", "!", "?", ":", ";", "…", '"', "”")


def merge_lines(lines):
    """Склеивает строки, разорванные шириной окна, в целые предложения;
    заголовки, пункты списков и строки, закончившиеся знаком препинания, не трогает."""
    out = []
    for ln in lines:
        if not out:
            out.append(ln)
            continue
        prev = out[-1]
        can_merge = (
            not prev.endswith(LINE_END)
            and not LIST_RE.match(ln)
            and not (len(prev.split()) <= 3 and ln[:1].isupper())
        )
        if not can_merge:
            out.append(ln)
        elif prev.endswith("-") and len(prev) > 1 and prev[-2].isalpha() and ln[:1].islower():
            out[-1] = prev[:-1] + ln  # перенос слова: exam-\nple -> example
        else:
            out[-1] = f"{prev} {ln}"
    return out


def ocr(image: Image.Image) -> str:
    img = preprocess(image)
    data = pytesseract.image_to_data(
        img, lang=CFG["ocr_lang"], config="--psm 6", output_type=pytesseract.Output.DICT)
    lines = {}
    for i, word in enumerate(data["text"]):
        word = word.strip()
        if not word:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if conf < CFG["min_confidence"]:
            continue  # шум и мусорные символы
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        lines.setdefault(key, []).append(word)
    result = [" ".join(words) for words in lines.values()]
    if CFG["join_lines"]:
        result = merge_lines(result)
    return "\n".join(result)


# ---------------------------------------------------------------------- перевод
SENT_RE = re.compile(r"(?<=[.!?])\s+")


def split_long(line: str, limit: int):
    """Режет слишком длинную строку по предложениям (а если надо — по словам)."""
    if len(line) <= limit:
        return [line]
    pieces, cur = [], ""
    for sent in SENT_RE.split(line):
        while len(sent) > limit:
            cut = sent.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            head, sent = sent[:cut], sent[cut:].lstrip()
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(head)
        if not sent:
            continue
        if cur and len(cur) + 1 + len(sent) > limit:
            pieces.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        pieces.append(cur)
    return pieces


def make_chunks(text: str, limit: int):
    """Группирует строки в порции не длиннее limit (по границам строк/предложений)."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        for piece in split_long(line, limit):
            if cur and len(cur) + 1 + len(piece) > limit:
                chunks.append(cur)
                cur = piece
            else:
                cur = f"{cur}\n{piece}" if cur else piece
    if cur:
        chunks.append(cur)
    return chunks


def svc_google_fast(text: str) -> str:
    r = session.get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": SRC, "tl": DST, "dt": "t", "q": text},
        timeout=(CFG["connect_timeout"], CFG["read_timeout"]),
    )
    r.raise_for_status()
    return "".join(part[0] for part in r.json()[0] if part[0])


def svc_deep_google(text: str) -> str:
    return GoogleTranslator(source=SRC, target=DST).translate(text)


def svc_mymemory(text: str) -> str:
    # Напрямую через requests: у deep_translator для MyMemory нет таймаута,
    # и при сбое сервиса программа ждала бы по 20+ секунд
    parts = []
    for chunk in make_chunks(text, 450):  # лимит сервиса ~500 символов
        r = session.get(
            "https://api.mymemory.translated.net/get",
            params={"q": chunk, "langpair": f"{SRC}|{DST}"},
            timeout=(CFG["connect_timeout"], CFG["read_timeout"]),
        )
        r.raise_for_status()
        data = r.json()
        if str(data.get("responseStatus")) != "200":
            raise RuntimeError(f"MyMemory {data.get('responseStatus')}: {data.get('responseDetails')}")
        parts.append(data["responseData"]["translatedText"])
    return "\n".join(parts)


# Офлайн-перевод (Argos Translate): работает без интернета и без лимитов.
# Подключается, только если установлен пакет: pip install argostranslate
# Выполняется в ОТДЕЛЬНОМ процессе (см. начало файла), поэтому не может ни
# заблокировать программу, ни сломать горячие клавиши, ни уронить её при сбое.
_ARGOS_INSTALLED = importlib.util.find_spec("argostranslate") is not None
ARGOS_AVAILABLE = bool(CFG["offline_enabled"]) and _ARGOS_INSTALLED
HINT = "" if (ARGOS_AVAILABLE or not CFG["offline_enabled"]) else \
    " Совет: pip install argostranslate — появится офлайн-перевод."


def argos_data_dir():
    """Папка для файлов офлайн-модели с путём ТОЛЬКО из латиницы.
    Нативные библиотеки перевода (sentencepiece, ctranslate2) на Windows не умеют
    открывать файлы по путям с русскими буквами (например, C:\\Users\\Адм\\...) и
    сообщают «No such file or directory», хотя файл есть. Поэтому модель хранится
    вне профиля пользователя. Возвращает None, если подходящей папки нет."""
    cands = []
    portable = BASE_DIR / "argos_data"  # портативная сборка: модель лежит рядом с программой
    if portable.is_dir():
        cands.append(portable)
    if CFG["offline_data_dir"]:
        cands.append(Path(CFG["offline_data_dir"]))
    for var in ("PUBLIC", "PROGRAMDATA"):
        if os.environ.get(var):
            cands.append(Path(os.environ[var]) / "ScreenTranslator" / "argos")
    for d in cands:
        if str(d).isascii():
            try:
                d.mkdir(parents=True, exist_ok=True)
                seed_argos_model(d)
                return d
            except OSError:
                continue
    return None


def seed_argos_model(dst: Path):
    """Если рядом с программой есть готовая модель (argos_data), а рабочая папка
    другая — копируем её при первом запуске, чтобы ничего не скачивать."""
    src = BASE_DIR / "argos_data"
    marker = dst / ".seeded"
    if not src.is_dir() or src.resolve() == dst.resolve() or marker.exists():
        return
    try:
        log.info("Копирую офлайн-модель из %s (один раз)…", src)
        shutil.copytree(src, dst, dirs_exist_ok=True)
        marker.write_text("1", encoding="utf-8")
    except OSError as ex:
        log.warning("Не удалось скопировать офлайн-модель: %s", ex)


ARGOS_DIR = argos_data_dir() if ARGOS_AVAILABLE else None


class ArgosClient:
    """Обмен с процессом-переводчиком: одна строка JSON на запрос, одна на ответ."""

    def __init__(self):
        self._proc = None
        self._lines = queue.Queue()
        self._lock = threading.Lock()

    def _start(self):
        exe = sys.executable
        if exe.lower().endswith("pythonw.exe"):  # у pythonw нет нормальных stdin/stdout
            cand = exe[: -len("pythonw.exe")] + "python.exe"
            if Path(cand).is_file():
                exe = cand
        cmd = [exe] + ([] if getattr(sys, "frozen", False) else [str(Path(__file__).resolve())]) \
            + ["--argos-worker"]
        try:
            errf = open(BASE_DIR / "argos_worker.log", "a", encoding="utf-8")
        except OSError:
            errf = subprocess.DEVNULL
        self._lines = queue.Queue()
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errf,
            text=True, encoding="utf-8", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=self._env(),
        )
        threading.Thread(target=self._reader, args=(self._proc, self._lines), daemon=True).start()

    @staticmethod
    def _env():
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if ARGOS_DIR is not None:  # переносим данные Argos в папку с латинским путём
            data = ARGOS_DIR / "data"
            env.update({
                "XDG_DATA_HOME": str(data),
                "XDG_CACHE_HOME": str(ARGOS_DIR / "cache"),
                "XDG_CONFIG_HOME": str(ARGOS_DIR / "config"),
                "ARGOS_PACKAGES_DIR": str(data / "argos-translate" / "packages"),
            })
        return env

    @staticmethod
    def _reader(proc, q):
        try:
            for line in proc.stdout:
                q.put(line)
        except Exception:
            pass
        q.put(None)  # процесс завершился

    def stop(self):
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def call(self, payload: dict, timeout: float, wait_lock=None) -> dict:
        if not self._lock.acquire(timeout=timeout if wait_lock is None else wait_lock):
            raise RuntimeError("офлайн-модуль занят (идёт загрузка модели)")
        try:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except OSError as ex:
                self.stop()
                raise RuntimeError(f"офлайн-модуль недоступен ({ex})")
            try:
                line = self._lines.get(timeout=timeout)
            except queue.Empty:
                self.stop()  # зависший процесс убиваем, следующий вызов запустит новый
                raise TimeoutError("офлайн-модуль не ответил вовремя")
            if line is None:
                self._proc = None
                raise RuntimeError("офлайн-модуль завершился с ошибкой (см. argos_worker.log)")
            resp = json.loads(line)
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error", "ошибка офлайн-модуля"))
            return resp
        finally:
            self._lock.release()


_argos = ArgosClient()


def svc_argos(text: str) -> str:
    # Ждём процесс не дольше 3 с: если идёт скачивание модели, сразу пробуем другие сервисы
    resp = _argos.call({"cmd": "translate", "src": SRC, "dst": DST, "text": text},
                       timeout=90, wait_lock=3)
    return resp["text"]


SERVICES = [
    ("google-gtx", svc_google_fast),
    ("google-deep", svc_deep_google),
    ("mymemory", svc_mymemory),
]
if ARGOS_AVAILABLE:
    SERVICES.append(("offline-argos", svc_argos))
if CFG["offline_first"]:
    SERVICES.sort(key=lambda s: s[0] != "offline-argos")  # стабильная сортировка: офлайн первым

# "Предохранитель": сервис, упавший 3 раза подряд, пропускается на минуту,
# чтобы не ждать таймауты при каждом переводе
_fails = {}


def _available(name: str) -> bool:
    return time.time() >= _fails.get(name, (0, 0.0))[1]


def _mark(name: str, ok: bool):
    if ok:
        _fails.pop(name, None)
        return
    count = _fails.get(name, (0, 0.0))[0] + 1
    _fails[name] = (count, time.time() + 60 if count >= 3 else 0.0)


# Оба Google-варианта ходят на один и тот же лимитер, поэтому при 429
# блокируются вместе; повторять запрос при 429 бессмысленно (только ухудшает бан)
RATE_GROUP = {"google-gtx": "google", "google-deep": "google", "mymemory": "mymemory"}
RATE_BLOCK_SEC = 300


def _is_rate_limit(ex) -> bool:
    msg = str(ex).lower()
    return "429" in msg or "too many requests" in msg


def _is_timeout(ex) -> bool:
    if isinstance(ex, (requests.exceptions.Timeout, requests.exceptions.ConnectionError, TimeoutError)):
        return True
    return "timed out" in str(ex).lower()


def _block(name: str, seconds: float):
    group = RATE_GROUP.get(name, name)
    until = time.time() + seconds
    _fails[name] = (0, until)
    for n, g in RATE_GROUP.items():
        if g == group:
            _fails[n] = (0, until)


def _chain(text: str) -> str:
    active = [s for s in SERVICES if _available(s[0])]
    if not active:  # всё заблокировано — не долбим сервисы, а честно говорим, сколько ждать
        wait = int(max(0, min(_fails[s[0]][1] for s in SERVICES) - time.time()))
        raise TranslationError(
            f"сервисы перевода временно ограничили запросы, повторите через ~{wait} с.{HINT}")
    last = None
    for name, fn in active:
        if not _available(name):  # мог заблокироваться в этом же проходе (группа)
            continue
        for attempt in (1, 2):
            try:
                res = fn(text)
                if not res or not res.strip():
                    raise ValueError("пустой ответ")
                _mark(name, True)
                log.info("Переведено сервисом: %s", name)
                return res
            except Exception as ex:
                last = ex
                log.warning("%s, попытка %d: %s", name, attempt, ex)
                if _is_rate_limit(ex):
                    _block(name, RATE_BLOCK_SEC)
                    break
                if _is_timeout(ex):  # сервис недоступен — не ждём повторно, пропускаем на минуту
                    _block(name, 60)
                    break
                if attempt == 1:
                    time.sleep(0.3)
        else:
            _mark(name, False)
    if last is not None and _is_rate_limit(last):
        raise TranslationError(
            "сервисы перевода ограничили запросы (ошибка 429). Подождите несколько минут, "
            "отключите VPN или смените сеть." + HINT)
    raise TranslationError(f"все сервисы недоступны ({last}).{HINT}")


def translate_chunk(chunk: str) -> str:
    out = _chain(chunk)
    # Если сервис слепил строки — переводим каждую отдельно
    if "\n" in chunk and out.count("\n") != chunk.count("\n"):
        out = "\n".join(_chain(ln) if ln.strip() else "" for ln in chunk.split("\n"))
    return out


_cache = OrderedDict()  # повторный перевод того же текста — мгновенно
CACHE_SIZE = 200


def translate(text: str) -> str:
    text = text[: CFG["max_chars"]]
    key = (SRC, DST, text)
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    chunks = make_chunks(text, 1200)
    if len(chunks) > 1:
        with ThreadPoolExecutor(max_workers=3) as pool:
            parts = list(pool.map(translate_chunk, chunks))
    else:
        parts = [translate_chunk(chunks[0])]
    result = "\n".join(parts)
    _cache[key] = result
    while len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return result


def warm_up():
    """Прогрев при старте: первый запуск tesseract.exe самый медленный.
    К переводчикам не обращаемся — лишний запрос при старте только приближает лимит."""
    try:
        ocr(Image.new("RGB", (120, 40), "white"))
    except Exception as ex:
        log.info("Прогрев не удался: %s", ex)


def offline_setup():
    """Фоновая подготовка офлайн-перевода (в отдельном процессе): проверка модели,
    при необходимости однократное скачивание, пробный перевод."""
    if not CFG["offline_enabled"]:
        log.info("Офлайн-перевод отключён в config.json")
        return
    if not _ARGOS_INSTALLED:
        log.info("Офлайн-перевод не подключён (pip install argostranslate)")
        return
    base = {"src": SRC, "dst": DST}
    if ARGOS_DIR is not None:
        log.info("Данные офлайн-модели: %s", ARGOS_DIR)
    try:
        if not _argos.call({"cmd": "status", **base}, timeout=180)["installed"]:
            if not CFG["offline_auto_install"]:
                log.info("Офлайн-модель %s->%s не установлена", SRC, DST)
                return
            log.info("Скачиваю офлайн-модель %s->%s (около 100 МБ), пока перевод идёт онлайн…", SRC, DST)
            _argos.call({"cmd": "install", **base}, timeout=1800)
        try:
            _argos.call({"cmd": "load", **base}, timeout=300)
        except RuntimeError as ex:
            # Папка модели есть, а файлов в ней нет (скачивание было прервано) — чиним сами
            broken = any(k in str(ex) for k in ("NOT_FOUND", "No such file", "sentencepiece"))
            if broken and ARGOS_DIR is None:
                log.warning("Путь к офлайн-модели содержит не-латинские символы, и модель не может "
                            "её открыть. Укажите в config.json параметр offline_data_dir "
                            "(например, \"C:\\\\ScreenTranslatorData\") — папка с латинским путём.")
                raise
            if not (broken and CFG["offline_auto_install"]):
                raise
            log.warning("Файлы офлайн-модели повреждены (%s). Скачиваю заново…", ex)
            _argos.call({"cmd": "reinstall", **base}, timeout=1800)
            _argos.call({"cmd": "load", **base}, timeout=300)
        log.info("Офлайн-перевод: готов (пробный перевод выполнен)")
    except Exception as ex:
        log.warning("Офлайн-перевод не подготовлен: %s", ex)

# -------------------------------------------------------------------- интерфейс
OPEN_WINDOWS = []  # открытые окна перевода


def close_results() -> bool:
    """Закрывает все окна перевода; True, если что-то было закрыто."""
    closed = False
    for w in OPEN_WINDOWS:
        try:
            if w.winfo_exists():
                w.destroy()
                closed = True
        except tk.TclError:
            pass
    OPEN_WINDOWS.clear()
    return closed


def show_placeholder(box):
    """Показать окно сразу, пока OCR/перевод считаются в фоне."""
    w, h = 520, 220
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    x = max(0, min(box[0], sw - w))
    y = box[3] + 10
    if y + h > sh - 40:  # снизу нет места — показываем над областью
        y = max(0, box[1] - h - 10)

    win = tk.Toplevel(root)
    win.attributes("-topmost", True)
    win.title("Перевод")
    win.geometry(f"{w}x{h}+{x}+{y}")
    win.translated = ""
    OPEN_WINDOWS[:] = [w for w in OPEN_WINDOWS if w.winfo_exists()]
    OPEN_WINDOWS.append(win)
    if CFG["auto_close_sec"] > 0:
        win.after(int(CFG["auto_close_sec"] * 1000), win.destroy)

    bar = tk.Frame(win)
    bar.pack(side="bottom", fill="x")
    btn = tk.Button(bar, text="Копировать перевод")

    def copy():
        root.clipboard_clear()
        root.clipboard_append(win.translated)
        btn.config(text="Скопировано ✓")
        win.after(1500, lambda: btn.winfo_exists() and btn.config(text="Копировать перевод"))

    btn.config(command=copy)
    btn.pack(side="right", padx=6, pady=4)

    body = tk.Frame(win)
    body.pack(fill="both", expand=True)
    sb = tk.Scrollbar(body)
    sb.pack(side="right", fill="y")
    txt = tk.Text(body, wrap="word", font=("Segoe UI", 12), padx=8, pady=8, yscrollcommand=sb.set)
    sb.config(command=txt.yview)
    txt.pack(side="left", fill="both", expand=True)
    txt.insert("1.0", "Распознаю и перевожу…")
    txt.config(state="disabled")
    win.txt = txt

    win.bind("<Escape>", lambda e: win.destroy())
    txt.bind("<Escape>", lambda e: win.destroy())
    win.focus_force()
    win.after(50, win.focus_force)
    return win


def fill_result(win, original: str, translated: str, error):
    if not win.winfo_exists():
        return  # окно уже закрыто (Esc) — не трогаем
    txt = win.txt
    txt.config(state="normal")
    txt.delete("1.0", "end")
    if error:
        txt.insert("1.0", error, "err")
        txt.tag_config("err", foreground="#b00020")
    else:
        txt.insert("1.0", translated)
    win.translated = translated
    if original:
        sep_start = txt.index("end-1c")  # запоминаем, где кончился текст, ДО вставки разделителя
        txt.insert("end", f"\n\n— оригинал —\n{original}")
        txt.tag_add("orig", sep_start, "end")
        txt.tag_config("orig", foreground="gray", font=("Segoe UI", 9))
    txt.config(state="disabled")


def work(shot, win):
    """Фоновый поток: OCR + перевод. Любая ошибка доходит до окна, а не «теряется»."""
    try:
        t0 = time.perf_counter()
        text = ocr(shot)
        t1 = time.perf_counter()
        if not text:
            log.info("OCR: %.2f c (текст не найден)", t1 - t0)
            results.put((win, "", "", "Текст не распознан"))
            return
        try:
            ru, err = translate(text), None
        except Exception as ex:
            ru, err = "", f"Не удалось перевести: {ex}"
        t2 = time.perf_counter()
        log.info("OCR: %.2f c | перевод: %.2f c | символов: %d", t1 - t0, t2 - t1, len(text))
        results.put((win, text, ru, err))
    except Exception as ex:
        log.exception("Сбой обработки")
        results.put((win, "", "", f"Ошибка: {ex}"))


def handle():
    # Старые окна закрываем ДО снимка экрана — иначе они попадут на скриншот
    if CFG["close_previous"] and close_results():
        root.update()
        time.sleep(0.15)  # даём Windows время убрать окно с экрана
    try:
        box, shot = select_region()
    except Exception:
        log.exception("Не удалось сделать снимок экрана")
        return
    if not box:
        return
    win = show_placeholder(box)
    threading.Thread(target=work, args=(shot, win), daemon=True).start()


def poll():
    """Опрос очередей. Ошибка внутри не должна останавливать опрос — иначе
    программа «зависнет» молча, поэтому переподписка стоит в finally."""
    try:
        cmd = None
        try:
            cmd = trigger.get_nowait()
        except queue.Empty:
            pass
        if cmd:
            log.info("Получена команда: %s", cmd)
        if cmd == "quit":
            STATE["stop"] = True
            root.quit()
            return
        if cmd == "translate":
            try:
                handle()
            except Exception:
                log.exception("Сбой при обработке запроса")
            quit_req = False
            while True:  # нажатия горячей клавиши во время выделения игнорируем
                try:
                    if trigger.get_nowait() == "quit":
                        quit_req = True
                except queue.Empty:
                    break
            if quit_req:
                STATE["stop"] = True
                root.quit()
                return
        while True:
            try:
                win, original, translated, error = results.get_nowait()
            except queue.Empty:
                break
            try:
                fill_result(win, original, translated, error)
            except Exception:
                log.exception("Не удалось показать результат")
    finally:
        if not STATE["stop"]:
            root.after(50, poll)


VK_NAMES = {
    "space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "backspace": 0x08, "delete": 0x2E,
    "insert": 0x2D, "home": 0x24, "end": 0x23, "page_up": 0x21, "page_down": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
}
MOD_FLAGS = {"alt": 0x0001, "ctrl": 0x0002, "shift": 0x0004, "cmd": 0x0008, "win": 0x0008}
MOD_NOREPEAT = 0x4000


def parse_hotkey(spec: str):
    """'<ctrl>+<alt>+t' -> (модификаторы, код виртуальной клавиши) для RegisterHotKey."""
    mods, vk = 0, None
    for raw in spec.lower().split("+"):
        part = raw.strip().strip("<>")
        base = part.split("_")[0]
        if part in MOD_FLAGS or (base in MOD_FLAGS and part not in VK_NAMES):
            mods |= MOD_FLAGS[base]
        elif len(part) == 1 and part.isascii() and part.isalnum():
            vk = ord(part.upper())  # коды букв A-Z и цифр 0-9 совпадают с ASCII
        elif part in VK_NAMES:
            vk = VK_NAMES[part]
        elif re.fullmatch(r"f([1-9]|1\d|2[0-4])", part):
            vk = 0x70 + int(part[1:]) - 1
        else:
            raise ValueError(f"неизвестная клавиша «{raw.strip()}» в сочетании {spec}")
    if vk is None or not mods & 0x000F:
        raise ValueError(f"в сочетании {spec} нужен модификатор (ctrl/alt/shift/win) и обычная клавиша")
    return mods | MOD_NOREPEAT, vk


class WinHotkeys:
    """Горячие клавиши через RegisterHotKey. В отличие от перехватчика клавиатуры (pynput),
    не зависят от раскладки (Ctrl+Alt+T работает и на русской раскладке) и не отключаются
    Windows, если программа заметно занята."""
    WM_HOTKEY = 0x0312

    def __init__(self, mapping):
        self.items = [(parse_hotkey(spec), cb, spec) for spec, cb in mapping.items()]
        self._tid = None
        self._error = None
        self._ready = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        self._ready.wait(5)
        if self._error:
            raise RuntimeError(self._error)

    def _loop(self):
        registered = {}
        user32 = None
        try:
            user32 = ctypes.windll.user32
            self._tid = ctypes.windll.kernel32.GetCurrentThreadId()
            for i, ((mods, vk), cb, spec) in enumerate(self.items, 1):
                if not user32.RegisterHotKey(None, i, mods, vk):
                    self._error = f"сочетание {spec} занято другой программой или недоступно"
                    break
                registered[i] = cb
        except Exception as ex:
            self._error = str(ex)
        finally:
            self._ready.set()
        if self._error:
            for i in registered:
                user32.UnregisterHotKey(None, i)
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY and msg.wParam in registered:
                try:
                    registered[msg.wParam]()
                except Exception:
                    log.exception("Сбой в обработчике горячей клавиши")
        for i in registered:
            user32.UnregisterHotKey(None, i)

    def stop(self):
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT


def make_listener():
    def mapping(hotkey, exit_hotkey):
        return {hotkey: lambda: trigger.put("translate"), exit_hotkey: lambda: trigger.put("quit")}

    pairs = [(CFG["hotkey"], CFG["exit_hotkey"]), (DEFAULT_CFG["hotkey"], DEFAULT_CFG["exit_hotkey"])]
    for hk, ex in pairs:  # 1) основной способ: RegisterHotKey
        try:
            listener = WinHotkeys(mapping(hk, ex))
            listener.start()
            log.info("Горячие клавиши зарегистрированы (RegisterHotKey, работают на любой раскладке)")
            return listener
        except Exception as e:
            log.warning("RegisterHotKey не сработал для %s / %s: %s", hk, ex, e)
    for hk, ex in pairs:  # 2) запасной способ: перехватчик клавиатуры pynput
        try:
            listener = keyboard.GlobalHotKeys(mapping(hk, ex))
            listener.start()
            log.warning("Использую pynput: на русской раскладке сочетание может не срабатывать")
            return listener
        except Exception as e:
            log.error("pynput: %s", e)
    raise RuntimeError("Не удалось включить горячие клавиши")


def main():
    global root
    root = tk.Tk()
    root.withdraw()

    if already_running():
        messagebox.showinfo("ScreenTranslator", "Программа уже запущена.")
        return

    path = find_tesseract()
    if not path:
        messagebox.showerror(
            "ScreenTranslator",
            "Tesseract OCR не найден.\nУстановите его или укажите путь в config.json "
            "(параметр tesseract_cmd).")
        return
    pytesseract.pytesseract.tesseract_cmd = path
    tessdata = Path(path).parent / "tessdata"
    if tessdata.is_dir():  # языковые данные лежат рядом с tesseract.exe
        os.environ["TESSDATA_PREFIX"] = str(tessdata)
    log.info("Tesseract: %s", path)

    try:
        have = set(pytesseract.get_languages(config=""))
        missing = [lang for lang in CFG["ocr_lang"].split("+") if lang not in have]
        if missing:
            messagebox.showerror(
                "ScreenTranslator",
                f"В Tesseract нет языковых данных: {', '.join(missing)}.\nПереустановите его "
                "с нужным языком или измените ocr_lang в config.json.")
            return
    except Exception as ex:
        log.warning("Не удалось проверить языки Tesseract: %s", ex)

    listener = make_listener()
    threading.Thread(target=warm_up, daemon=True).start()
    threading.Thread(target=offline_setup, daemon=True).start()
    log.info("Готово. %s — выделить область и перевести, %s — выход. Лог: %s",
             CFG["hotkey"], CFG["exit_hotkey"], BASE_DIR / "screentranslator.log")
    root.after(100, poll)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        listener.stop()
        _argos.stop()


if __name__ == "__main__":
    main()
