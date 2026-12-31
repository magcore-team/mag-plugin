"""Локальный MCP-сервер плагина MAG: файлы на компьютере пользователя.

Удалённый хаб не видит диск. Этот модуль читает выбранные файлы, готовит план загрузки, передаёт байты частями прямо
в хранилище и скачивает их обратно. Решения о правах принимает DAM, согласие человека фиксирует dam_upload_start:
без него хранилище не примет ни одной части."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat as modes
import sys
import threading
import time
import uuid
from urllib.parse import unquote

sys.dont_write_bytecode = True  # папка установленного плагина остаётся неизменной
sys.path.insert(0, str(Path(__file__).resolve().parent))
import media_files as files
import login
import osfile
from hub import LOGIN, Dam, Hub, Refused

VERSION = "0.15.0"
STATE = login.STATE / "dam-files"
KEEP_S = 30 * 24 * 3600
WAIT_S = float(os.environ.get("MAG_LOCAL_WAIT_S") or 40)
PLAN_FILES = 150
IMPORT_ROWS = 300
PARALLEL = 4
RETRIES = 5
UMASK = os.umask(0o077)
os.umask(UMASK)
CARD = ("brand", "category", "title", "summary", "language", "tags", "people", "meta")

hub = Hub()
# Identify the MAG client consistently to both the hub and Media.
hub.opener.addheaders = [("User-Agent", "MAG-DAM/" + VERSION + " (Python-urllib)")]


# ---------- состояние на диске ----------

OWNER, OWNED = ".mag-dam-files", "mag local\n"  # метка папки, которую создал этот модуль


def own_state():
    try:
        mark = STATE / OWNER
        return not STATE.is_symlink() and modes.S_ISREG(mark.lstat().st_mode) and mark.read_text() == OWNED
    except (OSError, UnicodeDecodeError):
        return False


def home(folder):
    """Папка состояния. Чужую с таким же именем модуль не занимает и не чистит."""
    STATE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        STATE.mkdir(mode=0o700)
        (STATE / OWNER).write_text(OWNED)
    except FileExistsError:
        pass
    target = STATE / folder
    if not own_state() or target.is_symlink():
        raise Refused(f"{STATE}: папка занята другой программой. Укажите другую в MAG_STATE_DIR.")
    target.mkdir(exist_ok=True, mode=0o700)
    return target


def store(folder, name, data):
    target = home(folder)
    draft = target / f".{name}.{os.getpid()}.{threading.get_ident()}"
    fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    osfile.steady(lambda: os.replace(draft, target / name))


def load(folder, name):
    try:
        return json.loads(osfile.steady(lambda: (STATE / folder / name).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


OWN = {"files": r"[0-9a-f]{64}", "uploads": r"opr_[0-9a-f]{32}\.json", "downloads": r"[0-9a-f]{64}(\.lock)?"}


def forget_old():
    if not own_state():
        return
    for folder, name in OWN.items():
        if (STATE / folder).is_symlink():
            continue
        for path in (STATE / folder).glob("*"):
            try:
                s = path.lstat()
                if re.fullmatch(rf"{name}|\.{name}\.\d+\.\d+", path.name) and modes.S_ISREG(s.st_mode) and time.time() - s.st_mtime > KEEP_S:
                    path.unlink()
            except OSError:
                pass


# ---------- включён ли каталог ----------

def catalog_open(x=None):
    """До любой работы с файлами каталог должен быть включён и в хабе, и в DAM. Ответ не запоминается:
    выключение и отзыв прав действуют со следующего вызова."""
    if not hub.has("dam_upload_plan"):
        raise Refused("Каталог DAM в MAG сейчас выключен. Файлы на компьютере не читались.")
    if x and x.get("product"):
        hub.tool("dam_context", scope(x))
        forget_old()


# ---------- долгая работа ----------

class Job:
    """Работа в фоне: вызов инструмента ждёт её недолго, следующий такой же вызов продолжает ждать ту же работу.
    Итог отдаётся один раз и в памяти не остаётся. Дольше живёт только ход загрузки: его спрашивают по plan_id."""
    all = {}
    lock = threading.Lock()

    def __init__(self, name, work):
        self.name, self.progress, self.result, self.error, self.started = name, {}, None, None, time.time()
        self.actor = login.bound.get()
        self.seen, self.made = False, getattr(work, "made", [])
        self.thread = threading.Thread(target=self.run, args=(work,), daemon=True)

    def run(self, work):
        login.bound.set(self.actor)
        try:
            self.result = work(self.progress)
        except Refused as error:
            self.error = str(error)
        except Exception as error:  # noqa: BLE001 — сообщение без пути и данных пользователя
            self.error = f"Сбой на компьютере: {type(error).__name__}. Повторите вызов."

    @classmethod
    def start(cls, name, work, valid=lambda job: True):
        with cls.lock:
            job = cls.all.get(name)
            if job and job.actor != login.bound.get():
                if job.thread.is_alive():
                    raise Refused("Эту работу ещё выполняет другой аккаунт. Повтори позже.")
                job = None
            if job is None or (not job.thread.is_alive() and (job.seen or not valid(job))):
                job = cls.all[name] = cls(name, work)
                job.thread.start()
        return job

    def wait(self):
        self.thread.join(WAIT_S)
        if not self.thread.is_alive():
            self.shown()
        return self

    def shown(self):
        self.seen = True
        with self.lock:
            if not self.name.startswith("upload:") and self.all.get(self.name) is self:
                del self.all[self.name]

    def view(self):
        if self.thread.is_alive():
            return {"state": "running", **self.progress}
        if self.error:
            return {"state": "failed", "error": self.error, **self.progress}
        return {"state": "done", **self.progress, **(self.result or {})}


# ---------- файлы ----------

def stamp(path):
    s = path.stat()
    return [s.st_size, s.st_mtime_ns, osfile.changed(path)]


def record(path):
    return hashlib.sha256(str(path).encode()).hexdigest()


def tools():
    return [bool(shutil.which(t)) for t in ("ffprobe", "ffmpeg")]


def identity(path, progress, frames):
    """Хеш, параметры и отпечаток одной и той же версии файла. Результат хранится, чтобы повтор плана не перечитывал гигабайты."""
    shown, path = path.name, path.resolve()  # ссылку могут переставить между чтениями, поэтому дальше только сам файл
    name = record(path)
    known, now = load("files", name) or {}, stamp(path)

    def keep():
        same = 2 if osfile.WINDOWS else 3  # в Windows отметку изменения сдвигают и антивирус, и индексатор
        if stamp(path)[:same] != now[:same]:
            raise Refused(f"{shown}: файл меняется во время чтения.")
        store("files", name, known)
    if known.get("stamp") != now or "blocks" not in known:
        if not now[0]:
            raise Refused(f"{shown}: пустой файл.")

        def tick(n):
            progress["bytes_read"] = progress.get("bytes_read", 0) + n
        blocks = []
        known = {"stamp": now, "mime": files.mime_of(path), "sha256": files.sha256(path, tick, blocks), "blocks": blocks, "technical": None, "tools": [False, False]}
        keep()
    # Без FFmpeg части данных нет. Когда его поставят, они досчитаются без повторного чтения файла.
    have = tools()
    if files.kind_of(known["mime"]) != "document" and (any(h and not k for h, k in zip(have, known["tools"])) or (have[0] and not known["technical"])):
        known.update(technical=files.probe(path) or known["technical"], tools=have)
        keep()
    ms = (known["technical"] or {}).get("duration_ms")
    if frames != "no" and files.kind_of(known["mime"]) == "video" and not known.get("fingerprint") and (frames == "always" or (ms and ms <= files.MATCH_MAX_MS)):
        known["fingerprint"] = files.fingerprint(path, ms)
        keep()
    return known


def title_of(path):
    return (path.stem.replace("_", " ").strip() or path.name)[:300]


def plan_rows(raw):
    path, rows = files.absolute(raw), []
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        raise Refused(f"{raw}: файл не читается.") from None
    for n, line in enumerate(lines, 1):
        if line.strip():
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError
            except ValueError:
                raise Refused(f"{raw}, строка {n}: нужен JSON-объект.") from None
            rows.append(row)
    if not rows:
        raise Refused(f"{raw}: файл пуст.")
    return rows


def selection(x, missed):
    """Файлы и карточки: из папок и общих полей либо из JSONL того же вида, что пишет local_save_plan и `assets plan`."""
    if bool(x.get("paths")) == bool(x.get("plan_file")):
        raise Refused("Укажите paths или plan_file.")
    out = []
    if x.get("plan_file"):
        for n, row in enumerate(plan_rows(x["plan_file"]), 1):
            if not isinstance(row.get("path"), str):
                raise Refused(f"Строка {n}: нет path.")
            path = files.absolute(row["path"])
            if not path.is_file():
                raise Refused(f"Строка {n}: файла {row['path']} нет.")
            separate = x.get("separate") if row.get("separate") is None else row["separate"]  # строка точнее общего параметра
            if separate is not None and not isinstance(separate, bool):
                raise Refused(f"Строка {n}: separate — true или false.")
            out.append((path, path.name, {**{k: x[k] for k in CARD if x.get(k)}, **{k: row[k] for k in CARD if row.get(k) is not None}}, separate))
    else:
        found = [f for p in x["paths"] for f in files.walk(p, missed)]
        for path, key in found:
            card = {k: x[k] for k in CARD if x.get(k)}
            if len(found) > 1 and x.get("mode") != "variants":
                card.pop("title", None)
            card["meta"] = {**(card.get("meta") or {}), "source_path": key}
            out.append((path, key, card, x.get("separate")))
    if not out:
        raise Refused(f"Не удалось прочитать папки: {', '.join(missed[:20])}. Других файлов в выбранном месте нет." if missed else "В выбранной папке нет файлов.")
    keys = {}
    named = []
    for path, key, card, separate in out:
        keys[key] = keys.get(key, 0) + 1
        named.append((path, key if keys[key] == 1 else f"{key} ({keys[key]})", {"title": title_of(path), **card}, separate))
    return named


# ---------- инструменты ----------

def scope(x):
    return {"product": x["product"]}


def named(kind, x):
    return kind + ":" + hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()


def unread(missed):
    return {"unreadable_folders": missed[:20], "warning": f"Не удалось прочитать папок: {len(missed)}. Файлов из них в списке нет."} if missed else {}


def listing(x):
    rows, missed = [], []
    for raw in x["paths"]:
        for path, key in files.walk(raw, missed):
            rows.append({"path": str(path), "mime": files.mime_of(path), "size": path.stat().st_size, "brand": x.get("brand"), "category": x.get("category"),
                         "title": title_of(path), "summary": None, "language": x.get("language"), "tags": x.get("tags") or [], "people": x.get("people"), "meta": {"source_path": key}})
    return rows, {"files": len(rows), "bytes": sum(r["size"] for r in rows), **unread(missed)}


def local_plan(x):
    rows, total = listing(x)
    return {**total, "rows": rows[:50], **({"note": f"Показаны первые 50 из {len(rows)}. Полный список сохранит local_save_plan."} if len(rows) > 50 else {})}


def local_save_plan(x):
    rows, total = listing(x)
    out = files.absolute(x["out"])
    if out.suffix != ".jsonl" or out.name.startswith("."):
        raise Refused("out: нужно имя файла .jsonl.")
    try:
        with open(out, "x", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    except FileExistsError:
        raise Refused(f"{out}: файл уже есть. Выберите другое имя.") from None
    except OSError:
        raise Refused(f"{out}: не удалось записать файл.") from None
    return {**total, "plan_file": str(out),
            "next": "Заполните brand, category, title и другие поля строк, затем вызовите local_prepare_upload с plan_file."}


def local_prepare_upload(x):
    def work(progress):
        missed = []
        rows, offset = selection(x, missed), x.get("offset") or 0
        page = rows[offset:offset + PLAN_FILES]
        if not page:
            raise Refused("offset за концом списка.")
        if x.get("mode") == "variants" and len(rows) > PLAN_FILES:
            raise Refused(f"У одного ролика не больше {PLAN_FILES} вариантов.")
        # Без карточки имена людей никуда не попадут: лучше сказать до чтения файлов, чем потерять ответ человека.
        for _, key, card, _ in page:
            if card.get("people") and x.get("asset_id"):
                raise Refused("people действует только для новых карточек. Уберите его, а людей на готовой карточке отметьте через dam_edit_plan.")
            if card.get("people") and not (card.get("brand") and card.get("category")):
                raise Refused(f"{key}: чтобы отметить людей, укажите brand и category.")
        role, body, kept = x.get("role") or "original", [], []
        progress.update(files=len(page), files_read=0)
        for path, key, card, separate in page:
            known = identity(path, progress, "short" if role == "original" else "no")
            body.append({"key": key, "name": path.name, "mime": known["mime"], "size": known["stamp"][0], "sha256": known["sha256"], "role": role,
                         **({"technical": known["technical"]} if known["technical"] else {}),
                         **({"fingerprint": known["fingerprint"]} if role == "original" and known.get("fingerprint") else {}),
                         **({"separate": True} if separate else {}),
                         **({"asset": card} if card.get("brand") and card.get("category") else {})})
            kept.append({"path": str(path.resolve()), "key": key, "stamp": known["stamp"], "sha256": known["sha256"], "blocks": known["blocks"]})
            progress["files_read"] += 1
        left = len(rows) - offset - len(page)
        return body, kept, {**unread(missed), **({"more": f"В этом плане файлы {offset + 1}–{offset + len(page)} из {len(rows)}. Остальные: повторите вызов с offset={offset + len(page)}."} if left > 0 else {})}
    job = Job.start(named("prepare", x), work).wait()
    if job.thread.is_alive():
        return {**job.view(), "next": "Файлы ещё читаются. Повторите тот же вызов, работа продолжится с места остановки."}
    if job.error:
        raise Refused(job.error)
    # План и совпадения каталог считает сейчас, по правам на этот момент: фоновая работа их не хранит.
    body, kept, notes = job.result
    plan = hub.tool("dam_upload_plan", {**scope(x), **{k: x[k] for k in ("mode", "asset_id", "low_priority", "analyze") if k in x}, "files": body})
    store("uploads", plan["plan_id"] + ".json", {**scope(x), "files": kept})
    return {**plan, **notes}


def local_prepare_import(x):
    rows, offset = plan_rows(x["file"]), x.get("offset") or 0
    # Владелец DAM может разрешить меньше строк за раз, чем принимает инструмент.
    allowed = (hub.tool("dam_context", scope(x)).get("limits", {}).get("import") or {}).get("rows") or IMPORT_ROWS
    page = rows[offset:offset + min(IMPORT_ROWS, allowed)]
    if not page:
        raise Refused("offset за концом списка.")
    plan = hub.tool("dam_import_plan", {**scope(x), "source": x["source"], "rows": page})
    left = len(rows) - offset - len(page)
    return {**plan, **({"more": f"В этом плане строки {offset + 1}–{offset + len(page)} из {len(rows)}. Остальные: повторите вызов с offset={offset + len(page)}."} if left > 0 else {})}


class Changed(Refused):
    def __init__(self):
        super().__init__("Файл изменился или исчез после согласования. Подготовьте новый план для него.", 409, "CHANGED")


def agreed(item, start, size):
    """Часть файла кусками. Кусок уходит дальше из памяти и только после сверки с файлом, который видел человек.
    Поэтому подмена не попадёт в сеть даже при том же размере и времени, а докачка не соберёт файл из двух версий."""
    if start % files.BLOCK:
        raise Refused("Хранилище предложило неверный размер части.")
    try:
        with open(item["path"], "rb") as f:
            f.seek(start)
            for n in range(start // files.BLOCK, (start + size - 1) // files.BLOCK + 1):
                chunk = f.read(min(files.BLOCK, start + size - n * files.BLOCK))
                if n >= len(item["blocks"]) or files.block_sum(chunk) != item["blocks"][n]:
                    raise Changed()
                yield chunk
    except OSError:
        raise Changed() from None


def patiently(action, stop=lambda: False):
    """Повтор при обрыве связи и временных отказах. Отказ по существу возвращается сразу."""
    for attempt in range(RETRIES + 1):
        try:
            return action()
        except Refused as error:
            if error.status not in (0, 429) and error.status < 500 or attempt == RETRIES or stop():
                raise
        except OSError:
            if attempt == RETRIES or stop():
                raise Refused("Связь оборвалась. Повторите вызов: передача продолжится с места обрыва.") from None
        time.sleep(min(20, 0.5 * 2 ** attempt))


def send_file(dam, plan_id, n, item, progress):
    at, path = f"/mag/items/{plan_id}/{n}", Path(item["path"])
    state = patiently(lambda: dam.json("POST", at + "/begin"))
    if state["state"] != "send":
        return state
    try:
        send_parts(dam, at, path, item, state, progress)
    except Changed:
        (STATE / "files" / record(path)).unlink(missing_ok=True)  # новый план перечитает файл
        patiently(lambda: dam.json("POST", at + "/fail", {"error": "Файл на диске изменился или исчез после согласования"}))
        raise
    return patiently(lambda: dam.json("POST", at + "/complete"))


def send_parts(dam, at, path, item, state, progress):
    try:
        if path.stat().st_size != item["stamp"][0]:
            raise Changed()
    except OSError:
        raise Changed() from None
    size, step = item["stamp"][0], state["part_size"]
    todo = [p for p in range(1, state["part_count"] + 1) if p not in set(state["uploaded_parts"])]
    progress["bytes_sent"] = progress.get("bytes_sent", 0) + size - sum(min(step, size - (p - 1) * step) for p in todo)
    broken = threading.Event()

    def send(p):
        if broken.is_set():
            return
        start, length = (p - 1) * step, min(step, size - (p - 1) * step)
        digest = hashlib.sha256()
        for chunk in agreed(item, start, length):
            digest.update(chunk)

        def put():
            with dam.open("PUT", f"{at}/parts/{p}", agreed(item, start, length), {"Content-Type": "application/octet-stream", "Content-Length": str(length), "x-part-sha256": digest.hexdigest()}, 900):
                pass
        try:
            patiently(put, broken.is_set)
        except Exception:
            broken.set()
            raise
        progress["bytes_sent"] += length
    with ThreadPoolExecutor(min(PARALLEL, len(todo) or 1), initializer=login.bound.set, initargs=(login.bound.get(),)) as pool:
        list(pool.map(send, todo))


def local_upload(x):
    saved = load("uploads", x["plan_id"] + ".json")
    if not saved or saved["product"] != x["product"]:
        raise Refused("На этом компьютере нет файлов для такого плана. Подготовьте его через local_prepare_upload.")
    state = hub.tool("dam_job", {**scope(x), "plan_id": x["plan_id"]})["state"]
    if state not in ("running", "done"):
        raise Refused("План ещё не согласован или остановлен. Покажите его человеку и вызовите dam_upload_start.")

    def work(progress):
        dam = Dam(hub, **scope(x), act="upload", plan_id=x["plan_id"])
        progress.update(files=len(saved["files"]), files_done=0, bytes_sent=0, bytes_total=sum(f["stamp"][0] for f in saved["files"]), failed=[])
        done, cut, changed = 0, False, False
        for n, item in enumerate(saved["files"]):
            progress["now"] = item["key"]
            try:
                r = send_file(dam, x["plan_id"], n, item, progress)
                if r["state"] != "done":  # повтор файла, который ещё не сохранён
                    continue
                done += 1
                progress["files_done"] += 1
            except Refused as error:
                # Ссылки на карточки здесь не хранятся: их покажет dam_job по правам на момент вопроса.
                progress["failed"].append({"file": item["key"], "error": re.sub(r"https?://\S+|\b(?:ast|fil)_\w+", "…", str(error))})
                changed = changed or isinstance(error, Changed)
                # Отозванное право, остановка или обрыв связи касаются всех следующих файлов.
                if error.status in (0, 401, 403) or error.status >= 500:
                    cut = True
                    break
        progress.pop("now", None)
        return outcome(done, len(saved["files"]), cut, changed)
    view = Job.start("upload:" + x["plan_id"], work).wait().view()
    if view["state"] == "running" or not view["files_done"]:
        return {**view, "stored": []}
    items = hub.tool("dam_job", {**scope(x), "plan_id": x["plan_id"]})["items"]
    return {**view, "stored": [{"file": i["item"], **{k: i[k] for k in ("asset_id", "file_id", "web_url", "note") if i.get(k)}} for i in items if i["state"] == "done"]}


def outcome(done, total, cut, changed):
    """Чем кончилась передача и что делать дальше. Повтор local_upload помогает только после обрыва."""
    if done == total:
        return {"state": "done", "next": "Готово. Карточки уже в каталоге."}
    if cut:
        return {"state": "interrupted", "next": "Передача прервана. Причина — в failed. Если это связь или временный сбой, повторите local_upload: он продолжит с места обрыва."}
    return {"state": "partial" if done else "failed",
            "next": ("Изменившимся файлам нужен новый план: local_prepare_upload. " if changed else "") +
                    "Причины — в failed. Если там просят новый план, начните с local_prepare_upload. Если карточка в архиве, спросите человека, восстановить ли её. Остальные файлы с ошибкой: снова dam_upload_start с этим plan_id и согласием человека, затем local_upload."}


def safe_name(name, fallback):
    name = re.sub(r'[\x00-\x1f\x7f/\\:<>"|?*]' if osfile.WINDOWS else r"[\x00-\x1f\x7f/\\:]", "_", name).strip().lstrip(".")[:200]
    if osfile.WINDOWS:
        name = re.sub(r"(?i)^(?=(?:con|prn|aux|nul|com\d|lpt\d)\s*(?:\.|$))", "_", name.rstrip(". "))  # имена устройств
    return name or fallback


def target_for(raw, name):
    out = files.absolute(raw)
    if str(raw).endswith(("/", os.sep)) or out.is_dir():
        out.mkdir(parents=True, exist_ok=True)
        return out / name
    if not out.parent.is_dir():
        raise Refused(f"{out.parent}: такой папки нет.")
    return out


def fetch(dam, path, raw_out, fallback, overwrite, progress, name=None):
    """Скачивание в .part с докачкой, сверкой размера и SHA-256; готовый файл появляется под своим именем целиком."""
    with patiently(lambda: dam.open("GET", path, None, {"Range": "bytes=0-0"})) as head:
        total = int(head.headers["Content-Range"].rpartition("/")[2]) if head.headers.get("Content-Range") else int(head.headers["Content-Length"])
        want = head.headers["x-sha256"]
        name = name or safe_name(unquote(head.headers.get("x-file-name") or ""), fallback)
    target = target_for(raw_out, name)
    if target.exists() and not overwrite:
        if target.is_file() and target.stat().st_size == total and files.sha256(target) == want:
            return {"path": str(target), "size": total, "sha256": want, "note": "Этот файл уже скачан."}
        raise Refused(f"{target}: файл уже есть. Заменить его можно только с согласия человека, через overwrite=true.")
    with claimed(target, want) as (part, f):
        out = receive(dam, path, f, total, want, progress)
        if out:
            try:
                publish(f, part, target, want, overwrite)
            except Refused:
                discard(part, f)
                raise
    if not out:
        raise Refused("Скачанный файл не совпал с оригиналом. Повторите скачивание.")
    return {"path": str(target), **out}


@contextmanager
def claimed(target, want):
    """Временный файл этой загрузки в собственной закрытой папке рядом с целью. Чужой файл с похожим именем не найдётся,
    а два процесса не возьмут одну загрузку."""
    key = hashlib.sha256(f"{target}\n{want}".encode()).hexdigest()
    with open(home("downloads") / f"{key}.lock", "a") as lock:
        try:
            osfile.lock(lock.fileno(), wait=False)
        except OSError:
            raise Refused(f"{target}: этот файл уже скачивается. Дождитесь конца, ход покажет local_status.") from None
        os.utime(lock.name)  # уборка старых записей не тронет блокировку в работе
        known, f = load("downloads", key), None
        if known:
            part = Path(known["dir"]) / "part"
            try:
                if modes.S_ISDIR(os.lstat(part.parent).st_mode):
                    f = osfile.open_own(part)
                    if file_id(f) != known["id"]:  # на этом месте уже не тот файл: он остаётся нетронутым
                        f.close()
                        f = None
            except OSError:
                f = None
        if f is None:
            part = target.with_name(f".mag-{uuid.uuid4().hex[:16]}") / "part"
            try:
                part.parent.mkdir(mode=0o700)
                f = osfile.open_own(part, new=True)
            except OSError:
                raise Refused(f"{target.parent}: сюда не удалось записать файл.") from None
            store("downloads", key, {"dir": str(part.parent), "id": file_id(f)})
        with f:
            yield part, f
            # Сюда доходит только законченная загрузка. После обрыва временный файл ждёт продолжения.
            discard(part, f)
        (STATE / "downloads" / key).unlink(missing_ok=True)


def discard(part, f):
    try:
        if same(part, f):
            part.unlink()
        part.parent.rmdir()
    except OSError:
        pass  # в папке появилось чужое: она остаётся


def file_id(f):
    s = os.fstat(f.fileno())
    return [s.st_dev, s.st_ino]


def same(path, f):
    try:
        return os.path.samestat(os.lstat(path), os.fstat(f.fileno()))
    except OSError:
        return False


def content(f):
    """SHA-256 того, что лежит на диске, и отметка, по которой видна более поздняя запись."""
    f.flush()
    f.seek(0)
    digest = hashlib.sha256()
    while chunk := f.read(4 << 20):
        digest.update(chunk)
    s = os.fstat(f.fileno())
    return digest.hexdigest(), (s.st_size, s.st_mtime_ns)


def publish(f, part, target, want, overwrite):
    """Под именем цели появляется ровно тот файл, который открыт и сверен."""
    was, version = content(f)
    if was != want or not same(part, f):
        raise Refused(f"{target}: временный файл подменён. Повторите скачивание.")
    try:
        mode = target.stat().st_mode & 0o777 if overwrite else 0o666 & ~UMASK  # замена не меняет доступ к файлу
    except OSError:
        mode = 0o666 & ~UMASK
    os.chmod(part, mode)
    if overwrite:
        os.replace(part, target)
    else:
        try:
            os.link(part, target)  # не заменит файл, появившийся за время скачивания
        except FileExistsError:
            raise Refused(f"{target}: файл уже есть.") from None
        except OSError:
            return copy(f, target, mode, want)
    s = os.fstat(f.fileno())
    if not same(target, f) or (s.st_size, s.st_mtime_ns) != version:
        raise Refused(f"{target}: файл изменила другая программа. Проверьте его.")


def copy(f, target, mode, want):
    """Диск без жёстких ссылок (exFAT): запись прямо в новый файл, который создан здесь. Чужой не заменяется никогда."""
    try:
        out = osfile.open_own(target, new=True, mode=mode)
    except FileExistsError:
        raise Refused(f"{target}: файл уже есть.") from None
    with out:
        try:
            f.seek(0)
            shutil.copyfileobj(f, out, 4 << 20)
            out.flush()
        except BaseException:
            if same(target, out):
                target.unlink()
            raise
        if content(out)[0] != want or not same(target, out):
            raise Refused(f"{target}: файл изменила другая программа. Проверьте его.")


def receive(dam, path, f, total, want, progress):
    """Докачка в открытый файл. None — содержимое не совпало с оригиналом."""
    digest, have = hashlib.sha256(), 0
    while chunk := f.read(4 << 20):
        digest.update(chunk)
        have += len(chunk)
    if have > total:
        f.seek(0), f.truncate()
        digest, have = hashlib.sha256(), 0
    resumed = have
    progress["bytes_total"] = progress.get("bytes_total", 0) + total
    progress["bytes_done"] = progress.get("bytes_done", 0) + have
    where = {"have": have}

    def pull():
        if where["have"] >= total:
            return
        with dam.open("GET", path, None, {"Range": f"bytes={where['have']}-"}, 120) as response:
            if response.status != 206:
                raise Refused("Хранилище не поддержало докачку.", 409)
            f.seek(where["have"])
            while chunk := response.read(1 << 20):
                f.write(chunk)
                digest.update(chunk)
                where["have"] += len(chunk)
                progress["bytes_done"] += len(chunk)
        if where["have"] < total:
            raise ConnectionError
    patiently(pull)
    if where["have"] != total or digest.hexdigest() != want:
        return None
    return {"size": total, "sha256": want, **({"resumed_from": resumed} if resumed else {})}


def local_download(x):
    if sum(bool(x.get(k)) for k in ("file_id", "frames_of", "plan_id")) != 1:
        raise Refused("Укажите одно: file_id, frames_of или plan_id выгрузки.")
    files.absolute(x["out"])
    again, made = bool(x.get("overwrite")), []

    def take(*args):
        out = fetch(*args)
        made.append((Path(out["path"]), stamp(Path(out["path"]))))
        return out

    def intact(job):
        try:
            return bool(job.error) or all(stamp(path) == was for path, was in job.made)
        except OSError:
            return False

    def work(progress):
        if x.get("file_id"):
            dam = Dam(hub, **scope(x), act="read", files=[x["file_id"]])
            return {"saved": [take(dam, "/mag/files/" + x["file_id"], x["out"], x["file_id"], again, progress)]}
        folder = x["out"].rstrip("/" + os.sep) + "/"
        if x.get("plan_id"):
            job = hub.tool("dam_job", {**scope(x), "plan_id": x["plan_id"]})
            if not job.get("export"):
                raise Refused("Это не готовая выгрузка каталога.")
            dam = Dam(hub, **scope(x), act="result", plan_id=x["plan_id"])
            return {"saved": [take(dam, f"/mag/exports/{x['plan_id']}/{t}", folder, t, again, progress, t + ".ndjson") for t in job["export"]["tables"]]}
        frames, cursor = [], None
        while True:
            page = hub.tool("dam_frames", {**scope(x), "file_id": x["frames_of"], "images": False, **({"cursor": cursor} if cursor else {})})
            frames += page["frames"]
            cursor = page.get("next_cursor")
            if not cursor:
                break
        if not frames:
            raise Refused(page.get("note") or "У файла нет ключевых кадров.")
        # У двух сцен может быть одно начало, поэтому в имени есть и код кадра.
        frames = list({(f["start_ms"], f["keyframe_file_id"]): f for f in frames}.values())
        saved = []
        for i in range(0, len(frames), 20):
            pack = frames[i:i + 20]
            dam = Dam(hub, **scope(x), act="read", files=sorted({f["keyframe_file_id"] for f in pack}))
            for f in pack:
                saved.append({"start_ms": f["start_ms"], **take(dam, "/mag/files/" + f["keyframe_file_id"], folder, "", again, progress, f"{f['start_ms']:09d}ms_{f['keyframe_file_id']}.jpg")})
            progress["frames_done"] = len(saved)
        return {"frames": len(saved), "folder": folder, "saved": saved[:20]}
    work.made = made
    job = Job.start(named("download", x), work, intact).wait()
    if not job.thread.is_alive() and job.error:
        raise Refused(job.error)
    return job.view()


def local_match(x):
    def work(progress):
        out = []
        for raw in x["paths"]:
            path = files.absolute(raw)
            if not path.is_file():
                raise Refused(f"{raw}: нет такого файла.")
            known = identity(path, progress, "always")
            out.append((str(path), {"sha256": known["sha256"], **({"fingerprint": known["fingerprint"]} if known.get("fingerprint") else {})}))
        return out
    job = Job.start(named("match", x), work).wait()
    if job.thread.is_alive():
        return {**job.view(), "next": "Файл ещё читается. Повторите тот же вызов."}
    if job.error:
        raise Refused(job.error)
    return {"files": [{"path": path, "matches": hub.tool("dam_match", {**scope(x), **what})["matches"]} for path, what in job.result]}


def local_status(x):
    """Только ход работы на этом компьютере. Сведения о карточках отдаёт DAM по правам на момент вопроса."""
    def look(job):
        view = {"state": "running" if job.thread.is_alive() else "failed" if job.error else "done", **{k: v for k, v in job.progress.items() if isinstance(v, int) or k == "failed"}}
        if not job.name.startswith("upload:"):
            return {**view, **({} if job.thread.is_alive() else {"next": "Повторите тот же вызов: он вернёт итог."})}
        if not job.thread.is_alive():
            job.shown()  # повтор local_upload продолжит передачу, а не вернёт этот же итог
        return {**view, **(job.result or {}), "note": "Сохранённые карточки покажет dam_job."}
    jobs = sorted(Job.all.values(), key=lambda j: j.started, reverse=True)
    if x.get("plan_id"):
        job = next((j for j in jobs if j.name == "upload:" + x["plan_id"]), None)
        return look(job) if job else {"state": "idle", "note": "В этой сессии передачи нет. Состояние плана покажет dam_job, продолжит передачу local_upload."}
    return {"jobs": [{"what": j.name.split(":")[0], **({"plan_id": j.name[7:]} if j.name.startswith("upload:") else {}), **look(j)} for j in jobs[:10]]}


# ---------- MCP ----------

TEXT = {"type": "string"}
PATHS = {"type": "array", "items": TEXT, "minItems": 1, "maxItems": 100, "description": "Полные пути к файлам или папкам"}
SCOPE = {"product": {"type": "string", "enum": ["ll", "kk", "mm"]}}
FIELDS = {
    "brand": {"type": "string", "description": "learnlink, kidskey, midmoon или unbranded"},
    "category": {"type": "string", "enum": ["footage", "ugc", "testimonial", "lesson", "creative", "generated", "photo", "brand_asset", "character", "audio", "other"]},
    "language": {"type": "string", "description": "Код языка речи: ru, en, es"},
    "tags": {"type": "array", "items": TEXT, "maxItems": 50},
    "people": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 120}, "maxItems": 20, "description": "Кто на съёмке, на всех выбранных файлах: имена или номера person-001. Только со слов человека"},
}
signing, signing_lock = {}, threading.Lock()


def sign_in(attempt, switch):
    try:
        login.login(lambda text: attempt.update(link=text), switch)
        attempt["done"] = True
    except Exception as error:  # noqa: BLE001
        attempt["error"] = "вход отменён или время вышло" if isinstance(error, login.NeedLogin) else type(error).__name__


def local_login(x):
    """Ждёт согласия в браузере в фоне: клиент обрывает вызовы дольше полутора минут."""
    with signing_lock:
        attempt = signing.get("now")
        if attempt is None:
            attempt = signing["now"] = {}
            attempt["thread"] = threading.Thread(target=sign_in, args=(attempt, x.get("switch", False)), daemon=True)
            attempt["thread"].start()
    attempt["thread"].join(WAIT_S)
    if attempt["thread"].is_alive():
        return {"state": "waiting", "next": "Жду согласия в браузере. Вызови local_login ещё раз.", "help": attempt.get("link", "")}
    with signing_lock:  # итог видят все, кто ждал эту попытку; следующий вызов начнёт новую
        if signing.get("now") is attempt:
            del signing["now"]
    if "error" in attempt:
        raise Refused(f"Вход не выполнен: {attempt['error']}.")
    return {"state": "done", "next": "Сверь account с id человека в context_get; если они разные, предложи local_login со switch=true. Если остальных local_* не видно, нужна новая сессия; в Claude Code можно переподключить local в /mcp."}


PLAN = {"type": "string", "pattern": "^opr_[0-9a-f]{32}$"}
FILE = {"type": "string", "pattern": "^fil_[A-Za-z0-9_-]{1,64}$"}
OFFSET = {"type": "integer", "minimum": 0, "description": "С какого файла или строки продолжить большой список"}

# Чтение; новый файл на диске; запись с возможной заменой; уже согласованное действие (байты плана после dam_upload_start, вход
# с согласием в браузере) — с openWorldHint=false Codex не спрашивает о нём второй раз.
READ, NEW, FILES, AGREED = (True, False), (False, False), (False, True), (False, False, False)
TOOLS = {
    "local_login": (local_login, AGREED, "Отдельный вход для передачи больших файлов с этого компьютера: откроет браузер. Вызывай, когда local_* просят войти. Остальные инструменты MAG входят через сам клиент.", {"switch": {"type": "boolean", "description": "Войти заново под другим аккаунтом"}}, []),
    "local_plan": (local_plan, READ, "Список файлов папки с размерами и названиями для карточек. На диск ничего не пишет.", {**SCOPE, "paths": PATHS, **FIELDS}, ["product", "paths"]),
    "local_save_plan": (local_save_plan, NEW, "Сохранить список файлов папки в новый JSONL, чтобы поправить карточки и передать его в local_prepare_upload. Сначала спроси человека, куда.",
                        {**SCOPE, "paths": PATHS, "out": {"type": "string", "description": "Полный путь к новому файлу .jsonl"}, **FIELDS}, ["product", "paths", "out"]),
    "local_prepare_upload": (local_prepare_upload, READ,
                             "Подготовить загрузку файлов или папки в каталог DAM: хеши, параметры, отпечатки кадров и план с дублями. Ничего не передаёт. "
                             "Для новых карточек нужны brand и category. mode=variants — форматы одного ролика в одной карточке, asset_id — добавить к карточке, separate — не объединять по кадрам.",
                             {**SCOPE, "paths": PATHS, "plan_file": {"type": "string", "description": "Полный путь к JSONL из local_save_plan"}, **FIELDS, "title": TEXT, "summary": TEXT,
                              "meta": {"type": "object"}, "mode": {"type": "string", "enum": ["separate", "variants"]}, "asset_id": {"type": "string", "pattern": "^ast_[A-Za-z0-9_-]{1,64}$"},
                              "role": {"type": "string", "enum": ["original", "transcript", "keyframe", "preview"]}, "separate": {"type": "boolean"},
                              "analyze": {"type": "boolean", "description": "Поставить в платную разметку, по умолчанию да"}, "low_priority": {"type": "boolean"}, "offset": OFFSET}, ["product"]),
    "local_prepare_import": (local_prepare_import, READ, "Проверить выборку импорта из JSONL на диске. drive: drive_id, path, size, brand, category. meta: video_id, brand.",
                             {**SCOPE, "source": {"type": "string", "enum": ["drive", "meta"]}, "file": TEXT, "offset": OFFSET}, ["product", "source", "file"]),
    "local_upload": (local_upload, AGREED, "Передать файлы согласованного плана после dam_upload_start. Большие файлы идут в фоне, повтор продолжает с места обрыва.",
                     {**SCOPE, "plan_id": PLAN}, ["product", "plan_id"]),
    "local_status": (local_status, READ, "Ход передач и скачиваний на этом компьютере.", {"plan_id": PLAN}, []),
    "local_download": (local_download, FILES,
                       "Скачать на компьютер со сверкой SHA-256 и докачкой: file_id — оригинал или вариант, frames_of — ключевые кадры видео, plan_id — выгрузку каталога. "
                       "overwrite=true заменяет файл, сначала спроси человека.",
                       {**SCOPE, "file_id": FILE, "frames_of": FILE, "plan_id": PLAN, "out": {"type": "string", "description": "Полный путь к файлу или папке"}, "overwrite": {"type": "boolean"}},
                       ["product", "out"]),
    "local_match": (local_match, READ, "Есть ли файлы с диска в каталоге: те же байты или те же кадры видео, даже если копию перекодировали.", {**SCOPE, "paths": {**PATHS, "maxItems": 20}}, ["product", "paths"]),
}
KINDS = {"string": str, "boolean": bool, "integer": int, "array": list, "object": dict}


def check(schema, required, x):
    for name in required:
        if name not in x:
            raise Refused(f"Не хватает параметра {name}.")
    # До 0.12.0 каталогу передавали канал. Он ни на что не влиял, поэтому привычка агента не повод для отказа.
    x.pop("contour", None)
    for name, value in x.items():
        rule = schema.get(name)
        if rule is None:
            raise Refused(f"Лишний параметр {name}.")
        if not isinstance(value, KINDS[rule["type"]]) or (rule["type"] == "integer" and isinstance(value, bool)):
            raise Refused(f"{name}: неверный тип.")
        if "enum" in rule and value not in rule["enum"] or "pattern" in rule and not re.fullmatch(rule["pattern"].strip("^$"), value):
            raise Refused(f"{name}: недопустимое значение.")
        if rule["type"] == "array" and (not all(isinstance(v, str) for v in value) or not rule.get("minItems", 0) <= len(value) <= rule["maxItems"]):
            raise Refused(f"{name}: неверный список.")
        if rule["type"] == "integer" and value < rule.get("minimum", 0):
            raise Refused(f"{name}: недопустимое значение.")


for name, tool in TOOLS.items():
    if name not in ("local_login", "local_status"):
        tool[3]["account"] = {"type": "string", "description": "id человека из context_get: модуль сверит, что вошёл он же"}


def signed_in():
    """Под кем работает модуль; локальному хабу вход не нужен."""
    if login.LOCAL.fullmatch(hub.url):
        return None
    try:
        return login.account()
    except (login.NeedLogin, OSError, ValueError, KeyError):
        return None


def same_person(name, x):
    """Вход модуля отдельный: до любой работы с файлами он должен совпасть с тем, под кем работает клиент."""
    expected = x.pop("account", None)
    login.bound.set(None)
    if name == "local_status" or login.LOCAL.fullmatch(hub.url):
        return
    who = signed_in()
    if not who:
        raise Refused(LOGIN)
    if not expected:
        raise Refused("Передай account — id человека из context_get.")
    if expected != who:
        raise Refused(f"Загрузка файлов подключена под {who}, а MAG — под {expected}. Предложи человеку local_login со switch=true.")
    login.bound.set(who)


def handle(msg):
    def reply(result):
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}
    method = msg.get("method")
    if method == "initialize":
        asked = (msg.get("params") or {}).get("protocolVersion")
        return reply({"protocolVersion": asked if asked in ("2025-11-25", "2025-06-18", "2025-03-26") else "2025-11-25", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "mag-local", "version": VERSION},
                      "instructions": "Файлы на этом компьютере для каталога DAM: подготовить загрузку, передать, скачать, найти копию."})
    if method == "ping":
        return reply({})
    if method == "tools/list":
        try:
            catalog_open()
            shown = TOOLS
        except Refused:
            shown = {"local_login": TOOLS["local_login"]}  # войти можно и без каталога
        return reply({"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r, "additionalProperties": False},
                                 "annotations": {"readOnlyHint": effect[0], "destructiveHint": effect[1], **({"openWorldHint": False} if len(effect) > 2 else {})}} for n, (_, effect, d, p, r) in shown.items()]})
    if method == "tools/call":
        params = msg.get("params") or {}
        tool, x = TOOLS.get(params.get("name")), params.get("arguments") or {}
        if not tool:
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32602, "message": "Нет такого инструмента"}}
        try:
            check(tool[3], tool[4], x)
            if tool[0] is not local_login:
                same_person(params["name"], x)
                catalog_open(x)
            out = tool[0](x)
            who = signed_in()
            if who:
                out = {**out, "account": who}
            return reply({"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], **({"isError": True} if out.get("state") in ("failed", "interrupted") else {})})
        except Refused as error:
            return reply({"content": [{"type": "text", "text": str(error)}], "isError": True})
        except Exception as error:  # noqa: BLE001
            return reply({"content": [{"type": "text", "text": f"Сбой на компьютере: {type(error).__name__}."}], "isError": True})
    return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Нет такого метода"}}


def main():
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # в Windows кодировка вывода иначе системная
    lock = threading.Lock()

    def answer(msg):
        text = json.dumps(handle(msg), ensure_ascii=False)
        with lock:
            print(text, flush=True)
    with ThreadPoolExecutor(8) as pool:
        for line in sys.stdin.buffer:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            # Долгий вызов не задерживает ping и проверку состояния.
            if isinstance(msg, dict) and "id" in msg:
                pool.submit(answer, msg)


if __name__ == "__main__":
    main()
