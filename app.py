import base64, hmac, html, json, os, re, tempfile, threading, time
import urllib.request, urllib.error, urllib.parse
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request, Response

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# ======================================================================
#  Настройки (всё секретное — только через переменные окружения Render)
# ======================================================================
def env(name, default=""):
    """Читает переменную окружения и убирает пробелы/переводы строк по краям
    (частая причина «Bad credentials» при копировании токена)."""
    return os.environ.get(name, default).strip()

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = env("DATA_DIR", BASE)
DATA_FILE = os.path.join(DATA_DIR, "data.json")
META_FILE = os.path.join(DATA_DIR, "meta.json")  # подписчики Telegram + дата последней сводки

ADMIN_PASSWORD = env("ADMIN_PASSWORD", "admin")
TG_TOKEN = env("TG_TOKEN")
TZ_NAME = env("TZ_NAME", "Europe/Moscow")
SUMMARY_HOUR, SUMMARY_MINUTE = 16, 15  # во сколько по TZ_NAME слать сводку
PUSH_DELAY = 5  # секунд «успокоения» перед отправкой на GitHub/Google (склеивает частые правки)

GH_TOKEN = env("GITHUB_TOKEN")
GH_REPO = env("GITHUB_REPO")
GH_BRANCH = env("GITHUB_BRANCH", "main")
GH_PATH = env("GITHUB_PATH", "data.json")
GH_META_PATH = env("GITHUB_META_PATH", "meta.json")
GH_ON = bool(GH_TOKEN and GH_REPO)

SHEET_ID = env("SHEET_ID", "1NAO_sRLevFTpRgJ8z1st-rmrAsMYhiI69-NlRZ9ui8A")
SHEET_NAME = env("SHEET_NAME", "Очередь")

lock = threading.RLock()
app = Flask(__name__)
app.json.sort_keys = False  # иначе Flask сортирует ключи и ломает сравнение на клиенте
app.json.ensure_ascii = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

status = {
    "enabled": GH_ON,
    "last_ok": None,
    "last_error": None,
    "last_pull": None,   # что произошло при старте: восстановились ли данные из GitHub
    "last_auto_ok": None, # последняя АВТОМАТИЧЕСКАЯ выгрузка на GitHub (не по кнопке)
    "last_check": None,  # последняя периодическая сверка с GitHub
}


def now_local():
    if ZoneInfo:
        try:
            return datetime.now(ZoneInfo(TZ_NAME))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=3)))


# ======================================================================
#  Локальное хранилище (на бесплатном Render диск стирается при каждом
#  перезапуске/«засыпании» — поэтому источник истины это GitHub)
# ======================================================================
def empty_state():
    return {"pairs": [], "signups": [], "rev": 0}


def load():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return empty_state()
        d.setdefault("pairs", [])
        d.setdefault("signups", [])
        d.setdefault("rev", 0)
        return d
    except (FileNotFoundError, json.JSONDecodeError):
        return empty_state()


def atomic_write(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def store(data):
    atomic_write(DATA_FILE, data)


def load_meta():
    try:
        with open(META_FILE, encoding="utf-8") as f:
            m = json.load(f)
        if isinstance(m, dict):
            m.setdefault("subs", [])
            m.setdefault("last_summary", "")
            return m
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {"subs": [], "last_summary": ""}


def save_meta(meta):
    atomic_write(META_FILE, meta)
    push_event.set()  # отправим и на GitHub, чтобы подписчики не терялись


# ======================================================================
#  GitHub
# ======================================================================
def gh_url(path):
    return f"https://api.github.com/repos/{GH_REPO}/contents/{urllib.parse.quote(path)}"


def gh_request(method, url, body=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {GH_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "queue-backup",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        # Тело ответа GitHub содержит настоящую причину (Bad credentials, Not Found и т.д.)
        try:
            detail = json.loads(e.read().decode()).get("message", "")
        except Exception:
            detail = ""
        e.gh_message = detail
        raise


def gh_get_file(path):
    """Возвращает (объект, sha) или (None, None), если файла нет."""
    try:
        info = gh_request("GET", f"{gh_url(path)}?ref={urllib.parse.quote(GH_BRANCH)}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None
        raise
    if info.get("content"):
        raw = base64.b64decode(info["content"])
    else:  # файлы > 1 МБ API отдаёт без content — берём через download_url
        with urllib.request.urlopen(info["download_url"], timeout=20) as r:
            raw = r.read()
    return json.loads(raw.decode("utf-8")), info.get("sha")


def gh_put_file(path, obj, retries=3):
    for attempt in range(retries):
        _, sha = gh_get_file(path)
        body = {
            "message": "backup " + time.strftime("%Y-%m-%d %H:%M:%S"),
            "content": base64.b64encode(json.dumps(obj, ensure_ascii=False, indent=1).encode()).decode(),
            "branch": GH_BRANCH,
        }
        if sha:
            body["sha"] = sha
        try:
            return gh_request("PUT", gh_url(path), body)
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt < retries - 1:  # конфликт sha — пробуем заново
                time.sleep(1.5)
                continue
            raise
    raise RuntimeError("Не удалось обновить файл на GitHub")


def err_text(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}: {getattr(e, 'gh_message', '') or e.reason}"
    return f"{type(e).__name__}: {e}"


# ======================================================================
#  Google Sheets (необязательно)
# ======================================================================
GS_ON = False
gc = None


def init_google():
    global GS_ON, gc
    creds_json = env("GOOGLE_CREDENTIALS")
    if not creds_json:
        return
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
        creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=scopes)
        gc = gspread.authorize(creds)
        GS_ON = True
    except Exception as e:
        print("Ошибка подключения к Google Sheets:", repr(e))


def sync_to_google(data):
    if not GS_ON or not gc:
        return
    try:
        sheet = gc.open_by_key(SHEET_ID).worksheet(SHEET_NAME)
        rows = []
        for pair in data.get("pairs", []):
            if pair.get("reserve"):
                continue
            date = pair.get("date", "")
            subject = pair.get("subject") or pair.get("name", "")
            p_signups = [s for s in data.get("signups", []) if s.get("pairId") == pair.get("id")]
            tasks = {t["id"]: t["name"] for t in pair.get("tasks", [])}
            if not p_signups:
                rows.append([date, subject, "", ""])
            else:
                for s in p_signups:
                    rows.append([date, subject, tasks.get(s.get("taskId"), "Неизвестно"), s.get("name")])
        sheet.batch_clear(["A2:Z1000"])
        if rows:
            sheet.update(values=rows, range_name="A2")
    except Exception as e:
        print("Ошибка синхронизации с Google:", repr(e))


# ======================================================================
#  Фоновая запись на GitHub / Google (не тормозит ответ сайта)
# ======================================================================
push_event = threading.Event()
gh_lock = threading.Lock()   # не даём push и pull пересекаться
gh_sha = {"data": None}      # sha файла data.json, который мы видели/записали последним
gh_seen = []                 # последние известные sha: GitHub может отдавать устаревшую версию — её нельзя считать «чужой правкой»
quiet = {"until": 0.0}       # после подгрузки извне не шлём уведомления в Telegram
pushed = {"rev": -1}         # rev, который последний раз успешно ушёл на GitHub


def remember_sha(sha):
    if sha:
        gh_sha["data"] = sha
        if sha not in gh_seen:
            gh_seen.append(sha)
            del gh_seen[:-50]


def do_push():
    """Одна попытка выгрузки на GitHub (+Google). Возвращает (ok, текст_ошибки)."""
    ok, err = True, None
    if GH_ON and not restored and not gh_restore():
        err = "Данные с GitHub ещё не прочитаны (" + status["last_pull"] + ") — выгрузка отложена, чтобы не затереть сохранённые данные"
        status["last_error"] = err
        print(err)
        return False, err
    with lock:   # данные читаем ПОСЛЕ восстановления
        data = load()
        meta = load_meta()
    payload = {"pairs": data["pairs"], "signups": data["signups"], "rev": data["rev"]}
    if GH_ON:
        try:
            with gh_lock:
                res = gh_put_file(GH_PATH, payload)
                remember_sha((res.get("content") or {}).get("sha"))
                gh_put_file(GH_META_PATH, meta)
            pushed["rev"] = data["rev"]
            status.update(last_ok=time.strftime("%Y-%m-%d %H:%M:%S"), last_error=None)
            print(f"GitHub push OK: {GH_REPO}@{GH_BRANCH}:{GH_PATH} (rev {data['rev']})")
        except Exception as e:
            ok, err = False, err_text(e)
            status["last_error"] = err
            print("Ошибка записи на GitHub:", err)
    else:
        ok, err = False, "GitHub выключен: не заданы GITHUB_TOKEN и/или GITHUB_REPO"
        status["last_error"] = err
    sync_to_google(payload)
    return ok, err


def persist_worker():
    while True:
        triggered = push_event.wait(timeout=120)
        if triggered:
            time.sleep(PUSH_DELAY)   # ждём, пока серия правок закончится
            push_event.clear()
        elif load()["rev"] == pushed["rev"]:
            continue                 # ничего нового
        try:
            ok, _ = do_push()
            if ok and GH_ON:
                status["last_auto_ok"] = time.strftime("%Y-%m-%d %H:%M:%S")
        except Exception as e:  # поток не должен умирать
            print("persist_worker:", repr(e))
            ok = False
        if not ok and GH_ON:
            time.sleep(30)
            push_event.set()  # повторим позже


def do_pull(force=False):
    """Сверяет data.json на GitHub с тем, что мы знаем. Если файл изменился снаружи
    (ручная правка, другой экземпляр сервера) — подхватывает его. Возвращает текст-результат."""
    with gh_lock:
        data, sha = gh_get_file(GH_PATH)
        if data is None:
            return f"файл {GH_PATH} не найден в ветке {GH_BRANCH}"
        if not force and (sha == gh_sha["data"] or sha in gh_seen):
            return "без изменений"
        if not isinstance(data, dict) or not valid_list(data.get("pairs", [])) or not valid_list(data.get("signups", [])):
            return "файл на GitHub имеет неверный формат — пропущен"
        with lock:
            old = load()
            data.setdefault("pairs", [])
            data.setdefault("signups", [])
            # rev всегда растёт, чтобы открытые страницы поняли, что данные обновились
            data["rev"] = max(old["rev"], int(data.get("rev") or 0)) + 1
            store(data)
        remember_sha(sha)
        quiet["until"] = time.time() + 90
        return f"загружено с GitHub: пар {len(data['pairs'])}, записей {len(data['signups'])}"


def pull_worker():
    while True:
        time.sleep(60)
        if not GH_ON or push_event.is_set():   # есть неотправленные правки — не перетираем
            continue
        try:
            res = do_pull()
            status["last_check"] = time.strftime("%Y-%m-%d %H:%M:%S") + " — " + res
            if res != "без изменений":
                print("GitHub pull:", res)
        except Exception as e:
            status["last_check"] = time.strftime("%Y-%m-%d %H:%M:%S") + " — ОШИБКА " + err_text(e)


# ======================================================================
#  Telegram
# ======================================================================
def tg_call(method, params, timeout=15):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(url, data=data, timeout=timeout) as r:
        return json.loads(r.read().decode())


def split_message(msg, limit=3500):
    parts, cur = [], ""
    for line in msg.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def tg_send(chat_id, msg):
    """Отправляет сообщение в один чат (длинные режет на части)."""
    for part in split_message(msg):
        try:
            tg_call("sendMessage", {"chat_id": chat_id, "text": part, "parse_mode": "HTML"}, timeout=10)
        except Exception as e:
            print(f"Ошибка отправки для {chat_id}:", repr(e))


def send_telegram_to_all(msg):
    if not TG_TOKEN:
        print("TG_TOKEN пуст — рассылка пропущена")
        return
    subs = load_meta()["subs"]
    if not subs:
        print("Подписчиков нет (никто не нажал /start).")
        return
    for chat_id in subs:
        tg_send(chat_id, msg)


def notify(msg):
    threading.Thread(target=send_telegram_to_all, args=(msg,), daemon=True).start()


LIST_COMMANDS = {"/list", "/queue", "/список", "/spisok"}
HELP_TEXT = (
    "Команды:\n"
    "/list — список сдающих на ближайшую пару\n"
    "/start — подписаться на уведомления\n"
    "/stop — отписаться"
)


def handle_command(cid, text):
    """Обрабатывает сообщение пользователя боту. Ответ уходит только в его чат."""
    cmd = text.strip().split()[0].lower().split("@")[0] if text.strip() else ""
    if cmd in LIST_COMMANDS:
        tg_send(cid, build_schedule_message(load(), requested=True))
    elif cmd == "/stop":
        with lock:
            meta = load_meta()
            if cid in meta["subs"]:
                meta["subs"].remove(cid)
                save_meta(meta)
        tg_send(cid, "Вы отписались от уведомлений. Чтобы вернуться — /start")
    elif cmd == "/start":
        with lock:
            meta = load_meta()
            if cid not in meta["subs"]:
                meta["subs"].append(cid)
                save_meta(meta)
                print(f"Новый подписчик: {cid}")
        tg_send(cid, "✅ Вы подписаны на уведомления об очереди.\n\n" + HELP_TEXT)
    else:
        tg_send(cid, HELP_TEXT)


def telegram_polling_worker():
    if not TG_TOKEN:
        print("TG_TOKEN пуст — бот отключён")
        return
    try:  # меню команд в Telegram
        cmds = [{"command": "list", "description": "Список сдающих на ближайшую пару"},
                {"command": "start", "description": "Подписаться на уведомления"},
                {"command": "stop", "description": "Отписаться"}]
        tg_call("setMyCommands", {"commands": json.dumps(cmds)}, timeout=10)
    except Exception as e:
        print("setMyCommands:", repr(e))
    offset = 0
    while True:
        try:
            res = tg_call("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if not msg or "chat" not in msg:
                    continue
                try:
                    handle_command(msg["chat"]["id"], msg.get("text") or "")
                except Exception as e:
                    print("Ошибка обработки команды:", repr(e))
        except Exception as e:
            print("Ошибка Telegram polling:", repr(e))
            time.sleep(5)


# ---------- Порядок очереди (тот же алгоритм, что и на сайте) ----------
def prio(t):
    p = t.get("priority")
    if p is not None and p != "":
        try:
            return float(p)
        except (TypeError, ValueError):
            pass
    m = re.search(r"(\d+)\s*$", str(t.get("name", "")))
    return 100 - int(m.group(1)) if m else 100


def build_queue(pair, data):
    tasks = {t["id"]: t for t in pair.get("tasks", [])}
    people = {}
    for s in data.get("signups", []):
        if s.get("pairId") != pair["id"] or s.get("done"):
            continue
        t = tasks.get(s.get("taskId"))
        if not t:
            continue
        x = people.setdefault(str(s["name"]).lower(), {"name": s["name"], "items": [], "carried": False})
        x["items"].append((prio(t), s.get("time", 0), t["name"]))
        x["carried"] = x["carried"] or bool(s.get("carried"))
    out = []
    for x in people.values():
        weakest = max(x["items"], key=lambda i: (i[0], i[1]))
        x["key"], x["time"] = weakest[0], weakest[1]
        x["items"].sort(key=lambda i: i[0])
        out.append(x)
    out.sort(key=lambda x: (not x["carried"], x["key"], x["time"]))
    return out


def build_queue_text(pair, data):
    q = build_queue(pair, data)
    if not q:
        return "Никто не записан."
    esc = html.escape
    return "\n".join(
        f"{i}. {esc(str(x['name']))} — {esc(', '.join(n for _, _, n in x['items']))}" for i, x in enumerate(q, 1)
    )


def build_tasks_text(pair, data):
    """Список «по заданиям» — в том же порядке, что на вкладке «По заданиям» на сайте:
    задания по приоритету, внутри задания сначала переносы, потом по времени записи.
    Нумерация сквозная (1, 2, 3 ... через все задания пары)."""
    esc = html.escape
    tasks = sorted(pair.get("tasks", []), key=prio)  # sorted стабилен, как и на сайте
    # Личный порядок сдачи каждого человека: по приоритету заданий (как «очередь людей» на сайте)
    task_by_id = {t["id"]: t for t in tasks}
    own = {}
    for s in data.get("signups", []):
        t = task_by_id.get(s.get("taskId"))
        if s.get("pairId") == pair["id"] and t and not s.get("done"):
            own.setdefault(str(s["name"]).lower(), []).append((prio(t), s.get("time", 0), t["id"], t["name"]))
    for v in own.values():
        v.sort(key=lambda i: (i[0], i[1]))
    lines, n = [], 0
    for t in tasks:
        su = [s for s in data.get("signups", [])
              if s.get("pairId") == pair["id"] and s.get("taskId") == t["id"] and not s.get("done")]
        if not su:
            continue
        su.sort(key=lambda s: (not s.get("carried"), s.get("time", 0)))
        lines.append(f"\n📝 <b>{esc(str(t['name']))}</b>")
        for s in su:
            n += 1
            mark = " (перенос)" if s.get("carried") else ""
            seq = own.get(str(s["name"]).lower(), [])
            extra = ""
            if len(seq) > 1:
                pos = next((i for i, x in enumerate(seq, 1) if x[2] == t["id"]), 0)
                order = " → ".join(esc(str(x[3])) for x in seq)
                extra = f" — <i>{pos}-е из {len(seq)}: {order}</i>"
            lines.append(f"{n}. {esc(str(s['name']))}{mark}{extra}")
    return "\n".join(lines).strip() or "Никто не записан."


def build_schedule_message(data, requested=False):
    """Текст «кто что сдаёт». По расписанию — на завтра (None, если пар нет).
    По запросу — на завтра, а если завтра пар нет, на ближайшую дату."""
    now = now_local()
    today = now.strftime("%Y-%m-%d")
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    real = [p for p in data["pairs"] if p.get("date") and not p.get("reserve")]
    if not requested:
        date = tomorrow
    else:
        upcoming = sorted({p["date"] for p in real if p["date"] >= today})
        if not upcoming:
            return "Предстоящих пар нет."
        date = tomorrow if tomorrow in upcoming else upcoming[0]
    pairs = [p for p in real if p["date"] == date]
    if not pairs:
        return None
    if requested:
        head = "📋 <b>Список сдающих</b>\n"
        head += ("Завтра" if date == tomorrow else "Сегодня" if date == today else "Ближайшая сдача") + f" ({date}):\n\n"
    else:
        head = f"🔔 <b>Напоминание!</b>\nЗавтра ({date}) сдача:\n\n"
    body = ""
    for p in pairs:
        body += f"📚 <b>{html.escape(str(p.get('subject') or p.get('name')))}</b>\n"
        body += build_tasks_text(p, data) + "\n\n"
    return head + body


def daily_summary_worker():
    time.sleep(10)
    while True:
        try:
            now = now_local()
            today = now.strftime("%Y-%m-%d")
            if (now.hour, now.minute) >= (SUMMARY_HOUR, SUMMARY_MINUTE):
                with lock:
                    meta = load_meta()
                    already = meta.get("last_summary") == today
                    if not already:
                        meta["last_summary"] = today
                        save_meta(meta)
                if not already:
                    msg = build_schedule_message(load())
                    if msg:
                        send_telegram_to_all(msg)
                        print("Сводка на завтра отправлена")
        except Exception as e:
            print("Ошибка в ежедневной рассылке:", repr(e))
        time.sleep(60)


# ======================================================================
#  Запуск: восстановление данных из GitHub + фоновые потоки
# ======================================================================
_started = False


restored = not GH_ON  # True, когда состояние с GitHub успешно прочитано (или GitHub не используется)


def gh_restore():
    """Читает данные и подписчиков из GitHub в локальные файлы. Пока это не удалось,
    выгрузка на GitHub запрещена — иначе пустое состояние затёрло бы сохранённые данные."""
    global restored
    if not GH_ON:
        return True
    try:
        data, sha0 = gh_get_file(GH_PATH)
        remember_sha(sha0)
        if data is not None:
            data.setdefault("rev", 0)
            data.setdefault("pairs", [])
            data.setdefault("signups", [])
            with lock:
                store(data)
            status["last_pull"] = f"ok: пар {len(data['pairs'])}, записей {len(data['signups'])}"
        else:
            status["last_pull"] = f"файл {GH_PATH} не найден в ветке {GH_BRANCH} (404) — старт с пустыми данными"
        meta, _ = gh_get_file(GH_META_PATH)
        if isinstance(meta, dict):
            meta.setdefault("subs", [])
            meta.setdefault("last_summary", "")
            with lock:
                atomic_write(META_FILE, meta)
        restored = True
    except Exception as e:
        status["last_pull"] = "ОШИБКА: " + err_text(e)
        status["last_error"] = "restore: " + err_text(e)
        restored = False
    print("GitHub pull:", status["last_pull"])
    return restored


def startup():
    """ВАЖНО: раньше эта функция нигде не вызывалась, поэтому данные из GitHub
    никогда не подтягивались, а бот и сводки не запускались."""
    global _started
    if _started:
        return
    _started = True
    print("=== ЗАПУСК ПРИЛОЖЕНИЯ ===")
    print(f"GH_ON={GH_ON}, repo={GH_REPO!r}, branch={GH_BRANCH!r}, path={GH_PATH!r}, TG={'on' if TG_TOKEN else 'off'}")
    init_google()
    gh_restore()
    for target in (persist_worker, pull_worker, telegram_polling_worker, daily_summary_worker):
        threading.Thread(target=target, daemon=True).start()


# ======================================================================
#  API
# ======================================================================
def valid_list(x):
    return isinstance(x, list) and all(isinstance(i, dict) and isinstance(i.get("id"), str) for i in x)


@app.get("/api/state")
def get_state():
    with lock:
        resp = jsonify(load())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.put("/api/state")
def put_state():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not valid_list(body.get("pairs")) or not valid_list(body.get("signups")):
        return jsonify(error="bad state"), 400

    with lock:
        old = load()
        base_rev = body.get("baseRev")
        if base_rev is not None and base_rev != old["rev"]:
            # Кто-то успел записать раньше — отдаём клиенту актуальное состояние, он сольёт изменения
            return jsonify(error="conflict", state=old), 409
        new = {"pairs": body["pairs"], "signups": body["signups"], "rev": old["rev"] + 1}
        store(new)
    push_event.set()

    # ----- Уведомления в Telegram -----
    old_by_id = {s["id"]: s for s in old["signups"]}
    new_by_id = {s["id"]: s for s in new["signups"]}
    pairs_by_id = {p["id"]: p for p in new["pairs"]}
    now_ms = time.time() * 1000
    muted = time.time() < quiet["until"]
    for sid, s in new_by_id.items():
        if sid in old_by_id or muted:
            continue
        # уведомляем только о ДЕЙСТВИТЕЛЬНО свежих записях (защита от повторной рассылки старых)
        if abs(now_ms - float(s.get("time") or 0)) > 15 * 60 * 1000:
            continue
        pair = pairs_by_id.get(s.get("pairId"))
        task = next((t for t in pair.get("tasks", []) if t["id"] == s.get("taskId")), None) if pair else None
        p_name = (pair.get("subject") or pair.get("name")) if pair else "Неизвестно"
        t_name = task.get("name") if task else "Неизвестно"
        notify(
            "🔔 <b>Новая запись!</b>\n"
            f"👤 <b>Кто:</b> {html.escape(str(s.get('name', '')))}\n"
            f"📚 <b>Предмет:</b> {html.escape(str(p_name))}\n"
            f"📝 <b>Задание:</b> {html.escape(str(t_name))}"
        )
    for sid, s in old_by_id.items():
        # «отмена» — только если пара осталась (а не удалилась автоматически) и человек не сдал
        if not muted and sid not in new_by_id and s.get("pairId") in pairs_by_id and not s.get("done"):
            notify(f"🗑 <b>Запись отменена:</b> {html.escape(str(s.get('name', '')))}")

    return jsonify(ok=True, rev=new["rev"])


@app.post("/api/admin-check")
def admin_check():
    pw = (request.get_json(silent=True) or {}).get("password", "")
    if hmac.compare_digest(str(pw).encode(), ADMIN_PASSWORD.encode()):
        return jsonify(ok=True)
    return jsonify(ok=False), 403


@app.get("/api/test-telegram")
def test_telegram_route():
    if not hmac.compare_digest(request.args.get("pw", "").encode(), ADMIN_PASSWORD.encode()):
        return jsonify(error="forbidden"), 403
    notify("🧪 <b>Тестовое сообщение!</b>\nЕсли вы это видите, значит бот работает.")
    return jsonify(status="ok", subscribers=len(load_meta()["subs"]))


@app.get("/api/force-backup")
def force_backup():
    if not hmac.compare_digest(request.args.get("pw", "").encode(), ADMIN_PASSWORD.encode()):
        return jsonify(error="forbidden"), 403
    ok, err = do_push()
    return jsonify(ok=ok, error=err, repo=GH_REPO, branch=GH_BRANCH, path=GH_PATH, token_set=bool(GH_TOKEN))


@app.get("/api/force-pull")
def force_pull():
    if not hmac.compare_digest(request.args.get("pw", "").encode(), ADMIN_PASSWORD.encode()):
        return jsonify(error="forbidden"), 403
    if not GH_ON:
        return jsonify(ok=False, error="GitHub выключен"), 200
    try:
        return jsonify(ok=True, result=do_pull(force=True))
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.get("/api/backup-status")
def backup_status():
    return jsonify(status)


@app.get("/healthz")
def healthz():
    return "ok"


# ======================================================================
#  Страница
# ======================================================================
HTML_CONTENT = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Очередность на сдачу</title>
<style>
:root{--bg:#0f1220;--card:#181c33;--ac:#7c5cff;--ac2:#22d3ee;--tx:#e8eaf6;--mu:#8b90b3;--ok:#34d399;--warn:#fbbf24}
*{box-sizing:border-box}
body{margin:0;font-family:Inter,system-ui,Segoe UI,sans-serif;background:radial-gradient(1200px 600px at 10% -10%,#262a5a 0,transparent 60%),var(--bg);color:var(--tx);min-height:100vh}
.wrap{max-width:980px;margin:0 auto;padding:24px 16px 60px}
h1{margin:0;font-size:28px;background:linear-gradient(90deg,var(--ac),var(--ac2));-webkit-background-clip:text;color:transparent;cursor:pointer;user-select:none;display:inline-block}
.sub{color:var(--mu);margin:4px 0 20px}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}
.tab{padding:9px 16px;border-radius:999px;background:var(--card);color:var(--mu);border:1px solid #2a2f55;cursor:pointer;font-size:14px}
.tab.on{background:linear-gradient(90deg,var(--ac),#5b8cff);color:#fff;border-color:transparent}
.card{background:var(--card);border:1px solid #2a2f55;border-radius:16px;padding:18px;margin-bottom:16px;box-shadow:0 8px 30px #0005}
.card h3{margin:0 0 12px}
input,select,button{font:inherit;color:var(--tx);background:#11142a;border:1px solid #2f3566;border-radius:10px;padding:9px 12px;outline:none}
input[type=date]{color-scheme:dark}
input[type=checkbox]{width:22px;height:22px;accent-color:var(--ok);cursor:pointer;padding:0}
input:focus,select:focus{border-color:var(--ac)}
button{cursor:pointer;background:linear-gradient(90deg,var(--ac),#5b8cff);border:0;color:#fff;font-weight:600}
button.g{background:#2a2f55}button.d{background:#5b2230}
button:hover{filter:brightness(1.15)}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{padding:5px 11px;border-radius:999px;background:#11142a;border:1px solid #2f3566;font-size:13px;cursor:pointer}
.chip.on{background:var(--ac);border-color:var(--ac)}
.tag{display:inline-block;padding:2px 9px;border-radius:999px;background:#2a2f55;font-size:12px;margin:2px 3px 2px 0}
.pr{background:#0e3b4a;color:var(--ac2)}
.carry{background:#4a3a0e;color:var(--warn)}
.place{width:36px;height:36px;border-radius:50%;display:grid;place-items:center;font-weight:700;background:linear-gradient(135deg,var(--ac),var(--ac2));flex:none}
.item{display:flex;gap:12px;align-items:center;padding:10px 0;border-top:1px solid #262b50}
.item:first-of-type{border-top:0}
.done .nm{text-decoration:line-through;opacity:.5}
.done .place{background:var(--ok)}
.mu{color:var(--mu);font-size:13px}
.grow{flex:1}
#sync{position:fixed;right:12px;bottom:10px;font-size:12px;padding:4px 10px;border-radius:999px;background:#5b2230;color:#fff;display:none}
</style>
</head>
<body>
<div class="wrap">
  <h1 id="logo">Очередность на сдачу</h1>
  <div class="sub">Записывайся на пары и задания, смотри очередь</div>
  <div class="tabs" id="tabs"></div>
  <div id="view"></div>
</div>
<div id="sync">⚠ нет связи с сервером, повторяю…</div>
<script>
const INIT=/*__INIT__*/;
const BK='queue_backup';
let db={pairs:INIT.pairs||[],signups:INIT.signups||[]};
let rev=INIT.rev||0;
let ui={tab:'tasks',pair:null,admin:false,sel:[],pw:''};
const uid=()=>Math.random().toString(36).slice(2,9);
// детерминированный id: два клиента, одновременно создающие «одно и то же», получат одинаковый id
function hid(s){let h=5381;for(const c of s)h=((h<<5)+h+c.charCodeAt(0))|0;return (h>>>0).toString(36)}
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// JSON с отсортированными ключами — для надёжного сравнения объектов
const sj=o=>JSON.stringify(o,(k,v)=>v&&typeof v==='object'&&!Array.isArray(v)?Object.keys(v).sort().reduce((a,x)=>(a[x]=v[x],a),{}):v);
let synced=sj(db);

// ---------- Синхронизация с сервером ----------
let saving=false,dirty=false,lastSave=0;
const syncBadge=on=>{document.getElementById('sync').style.display=on?'block':'none'};

function mergeColl(base,mine,theirs){
  const B=new Map(base.map(x=>[x.id,x])),M=new Map(mine.map(x=>[x.id,x])),out=[],seen=new Set();
  for(const t of theirs){
    seen.add(t.id);
    const b=B.get(t.id),m=M.get(t.id);
    if(b&&!m)continue;                                   // я удалил
    if(b&&m&&sj(m)!==sj(b))out.push(m);                  // я изменил
    else out.push(t);                                    // не трогал — берём серверную версию
  }
  for(const m of mine)if(!seen.has(m.id)&&!B.has(m.id))out.push(m);   // я добавил
  return out;
}
function mergeState(base,mine,theirs){
  const pairs=mergeColl(base.pairs,mine.pairs,theirs.pairs);
  const ids=new Set(pairs.map(p=>p.id));
  const signups=mergeColl(base.signups,mine.signups,theirs.signups).filter(s=>ids.has(s.pairId));
  return {pairs,signups};
}
function save(){
  dirty=true;lastSave=Date.now();
  try{if(db.pairs.length)localStorage.setItem(BK,JSON.stringify(db))}catch(e){}
  flush();
}
async function flush(){
  if(saving)return;saving=true;
  try{
    while(dirty){
      dirty=false;
      const sent=sj(db);let r;
      try{
        r=await fetch('/api/state',{method:'PUT',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({pairs:db.pairs,signups:db.signups,baseRev:rev})});
      }catch(e){dirty=true;syncBadge(true);break}
      if(r.status===409){            // кто-то записал раньше нас — сливаем изменения и повторяем
        const j=await r.json(),srv={pairs:j.state.pairs,signups:j.state.signups};
        db=mergeState(JSON.parse(synced),db,srv);
        rev=j.state.rev;synced=sj(srv);dirty=true;render();continue;
      }
      if(!r.ok){dirty=true;syncBadge(true);break}
      const j=await r.json();rev=j.rev;synced=sent;syncBadge(false);
    }
  }finally{saving=false}
}
setInterval(()=>{if(dirty&&!saving)flush()},5000);
setInterval(async()=>{
  if(dirty||saving||Date.now()-lastSave<2500)return;
  const a=document.activeElement;
  if(a&&(a.tagName==='INPUT'||a.tagName==='SELECT'))return;
  try{
    const s=await (await fetch('/api/state',{cache:'no-store'})).json();
    if(dirty||saving)return;
    if(s.rev!==rev){db={pairs:s.pairs,signups:s.signups};rev=s.rev;synced=sj(db);render()}
  }catch(e){}
},5000);

// ---------- Даты ----------
const pad=n=>String(n).padStart(2,'0');
const ymd=d=>`${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}`;
const todayStr=()=>ymd(new Date());
function addDays(s,n){const [y,m,d]=s.split('-').map(Number);return ymd(new Date(y,m-1,d+n))}
function fmtDate(s){if(!s)return '';const [y,m,d]=s.split('-');return `${d}.${m}.${y}`}
const WD=['вс','пн','вт','ср','чт','пт','сб'];
function wd(s){const [y,m,d]=s.split('-').map(Number);return WD[new Date(y,m-1,d).getDay()]}
function pairLabel(p){
  const subj=p.subject||p.name;
  if(p.reserve)return `${subj} — резерв`;
  return p.date?`${subj} · ${fmtDate(p.date)} (${wd(p.date)})`:subj;
}

// ---------- Логика очереди ----------
function numOf(name){const m=String(name).match(/(\d+)\s*$/);return m?+m[1]:null}
function prio(t){
  if(t.priority!==null&&t.priority!==undefined&&t.priority!=='')return +t.priority;
  const n=numOf(t.name);return n===null?100:100-n;
}
const pairById=id=>db.pairs.find(p=>p.id===id);
const taskById=(p,id)=>p&&p.tasks.find(t=>t.id===id);

function subjOf(p){return (p.subject||p.name||'').trim().toLowerCase()}
function nextPair(subject,today){
  return db.pairs.filter(p=>!p.reserve&&p.date&&p.date>=today&&subjOf(p)===subject.trim().toLowerCase())
    .sort((a,b)=>a.date.localeCompare(b.date))[0];
}
function getReserve(subject){
  let r=db.pairs.find(p=>p.reserve&&subjOf(p)===subject.trim().toLowerCase());
  if(!r){r={id:'r'+hid(subject.trim().toLowerCase()),name:subject,subject,date:null,reserve:true,tasks:[]};db.pairs.push(r)}
  return r;
}
function moveSignup(s,src,dst){
  const t=taskById(src,s.taskId);if(!t){return}
  let dt=dst.tasks.find(x=>x.name.trim().toLowerCase()===t.name.trim().toLowerCase());
  if(!dt){dt={id:'t'+hid(dst.id+'|'+t.name.trim().toLowerCase()),name:t.name,priority:t.priority??null};dst.tasks.push(dt)}
  const dup=db.signups.some(x=>x.pairId===dst.id&&x.taskId===dt.id&&x.name.toLowerCase()===s.name.toLowerCase());
  db.signups=db.signups.filter(x=>x.id!==s.id);
  if(!dup)db.signups.push({...s,pairId:dst.id,taskId:dt.id,carried:true,done:false});
}
function maintain(){
  const today=todayStr();let ch=false;
  db.pairs.filter(p=>p.reserve).forEach(r=>{
    const t=nextPair(r.subject||r.name,today);
    if(t&&db.signups.some(s=>s.pairId===r.id)){db.signups.filter(s=>s.pairId===r.id).forEach(s=>moveSignup(s,r,t));ch=true}
  });
  db.pairs.filter(p=>!p.reserve&&p.date&&p.date<today).sort((a,b)=>a.date.localeCompare(b.date)).forEach(p=>{
    const pend=db.signups.filter(s=>s.pairId===p.id&&!s.done);
    if(!pend.length)return;
    const dst=nextPair(p.subject||p.name,today)||getReserve(p.subject||p.name);
    pend.forEach(s=>moveSignup(s,p,dst));ch=true;
  });
  const before=db.pairs.length;
  db.pairs=db.pairs.filter(p=>{
    if(p.reserve)return db.signups.some(s=>s.pairId===p.id);
    return !(p.date&&addDays(p.date,2)<=today);
  });
  const ids=new Set(db.pairs.map(p=>p.id));
  const sb=db.signups.length;
  db.signups=db.signups.filter(s=>ids.has(s.pairId));
  if(db.pairs.length!==before||db.signups.length!==sb)ch=true;
  if(ch)save();
  return ch;
}

function buildQueue(pair){
  const byPerson={};
  db.signups.filter(s=>s.pairId===pair.id&&!s.done).forEach(s=>{
    const t=taskById(pair,s.taskId);if(!t)return;
    const x=(byPerson[s.name.toLowerCase()]??={name:s.name,items:[],carried:false});
    x.items.push({t,time:s.time,p:prio(t)});
    if(s.carried)x.carried=true;
  });
  const list=Object.values(byPerson).map(x=>{
    const weakest=x.items.reduce((a,b)=>b.p>a.p||(b.p===a.p&&b.time>a.time)?b:a);
    x.key=weakest.p;x.time=weakest.time;x.weak=weakest.t;
    x.items.sort((a,b)=>a.p-b.p);return x;
  });
  list.sort((a,b)=>(b.carried-a.carried)||a.key-b.key||a.time-b.time);
  return list;
}

function sortedPairs(){
  return [...db.pairs].sort((a,b)=>{
    if(!a.date&&!b.date)return 0;if(!a.date)return 1;if(!b.date)return -1;
    return a.date.localeCompare(b.date);
  });
}

// ---------- Отрисовка ----------
function render(){
  const nmEl=document.getElementById('nm'),keep=nmEl?nmEl.value:'';   // не теряем введённое имя
  const tabs=[['tasks','По заданиям'],['people','Очередь людей'],['signup','Записаться'],['pairs','Пары']];
  if(ui.admin)tabs.push(['admin','⚙ Админ']);
  document.getElementById('tabs').innerHTML=tabs.map(([k,n])=>`<div class="tab ${ui.tab===k?'on':''}" onclick="go('${k}')">${n}</div>`).join('');
  if(!pairById(ui.pair))ui.pair=sortedPairs()[0]?.id||null;
  document.getElementById('view').innerHTML=({tasks:vTasks,people:vPeople,signup:vSignup,pairs:vPairs,admin:vAdmin}[ui.tab])();
  if(keep){const e=document.getElementById('nm');if(e)e.value=keep}
}
const go=t=>{ui.tab=t;render()};
function pairPicker(){
  if(!db.pairs.length)return '<div class="card mu">Пока нет пар. Добавь во вкладке «Пары».</div>';
  return `<div class="chips" style="margin-bottom:14px">${sortedPairs().map(p=>`<div class="chip ${p.id===ui.pair?'on':''}" onclick="ui.pair='${p.id}';ui.sel=[];render()">${esc(pairLabel(p))}</div>`).join('')}</div>`;
}
function vTasks(){
  const p=pairById(ui.pair);let h=pairPicker();if(!p)return h;
  if(!p.tasks.length)return h+'<div class="card mu">В этой паре ещё нет заданий.</div>';
  const tasks=[...p.tasks].sort((a,b)=>prio(a)-prio(b));
  return h+tasks.map(t=>{
    const s=db.signups.filter(x=>x.pairId===p.id&&x.taskId===t.id).sort((a,b)=>(b.carried?1:0)-(a.carried?1:0)||a.time-b.time);
    return `<div class="card"><div class="row"><h3 class="grow" style="margin:0">${esc(t.name)}</h3><span class="tag pr">приоритет ${prio(t)}</span></div>
    ${s.length?s.map((x,i)=>`<div class="item ${x.done?'done':''}"><div class="place">${x.done?'✓':i+1}</div>
    <div class="grow"><span class="nm">${esc(x.name)}</span> ${x.carried?'<span class="tag carry">перенос</span>':''}<div class="mu">${new Date(x.time).toLocaleString('ru')}</div></div>
    <label class="mu" style="display:flex;gap:6px;align-items:center;cursor:pointer"><input type="checkbox" ${x.done?'checked':''} onchange="toggleDone('${x.id}')"> сдал</label>
    <button class="g" onclick="unsign('${x.id}')">Убрать</button></div>`).join(''):'<div class="mu">Никто не записан</div>'}</div>`;
  }).join('');
}
function vPeople(){
  const p=pairById(ui.pair);let h=pairPicker();if(!p)return h;
  const q=buildQueue(p);
  if(!q.length)return h+'<div class="card mu">Очередь пуста (или все сдали 🎉).</div>';
  return h+`<div class="card"><h3>Общая очередь</h3>${q.map((x,i)=>`<div class="item"><div class="place">${i+1}</div><div class="grow"><b>${esc(x.name)}</b> ${x.carried?'<span class="tag carry">перенос с прошлой пары</span>':''}
  <div>${x.items.map(i=>`<span class="tag ${i.t.id===x.weak.id?'pr':''}">${esc(i.t.name)}</span>`).join('')}</div>
  <div class="mu">решает: ${esc(x.weak.name)} · запись ${new Date(x.time).toLocaleString('ru')}</div></div></div>`).join('')}</div>`;
}
function vSignup(){
  const p=pairById(ui.pair);let h=pairPicker();if(!p)return h;
  if(!p.tasks.length)return h+'<div class="card mu">Сначала добавь задания (вкладка «Пары»).</div>';
  return h+`<div class="card"><h3>Запись на сдачу</h3>
  <div class="row"><input id="nm" placeholder="Имя" maxlength="60" style="min-width:220px"></div>
  <div class="mu" style="margin-bottom:8px">Выбери одно или несколько заданий:</div>
  <div class="chips" style="margin-bottom:14px">${p.tasks.map(t=>`<div class="chip ${ui.sel.includes(t.id)?'on':''}" onclick="tog('${t.id}')">${esc(t.name)}</div>`).join('')}</div>
  <button onclick="doSign()">Записаться</button></div>`;
}
function tog(id){ui.sel=ui.sel.includes(id)?ui.sel.filter(x=>x!==id):[...ui.sel,id];render()}
function doSign(){
  const name=document.getElementById('nm').value.trim();
  if(!name||!ui.sel.length)return alert('Введи имя и выбери задания');
  const now=Date.now();
  ui.sel.forEach((tid,i)=>{
    if(!db.signups.some(s=>s.pairId===ui.pair&&s.taskId===tid&&s.name.toLowerCase()===name.toLowerCase()))
      db.signups.push({id:uid(),pairId:ui.pair,taskId:tid,name,time:now+i,done:false,carried:false});
  });
  ui.sel=[];save();go('people');
}
function unsign(id){db.signups=db.signups.filter(s=>s.id!==id);save();render()}
function toggleDone(id){const s=db.signups.find(x=>x.id===id);if(!s)return;s.done=!s.done;save();render()}

function vPairs(){
  const p=pairById(ui.pair);
  return `<div class="card"><h3>Добавить пару</h3>
  <div class="row"><input id="pn" placeholder="Предмет (напр. Программирование)" style="min-width:260px">
  <input id="pd" type="date" value="${todayStr()}"><button onclick="addPair()">Добавить</button></div>
  <div class="mu">Через 2 дня после даты пара удалится автоматически. Кто не сдал, перейдёт на следующую пару этого предмета (с повышенным приоритетом) или в «резерв».</div></div>`
  +pairPicker()+
  (p?`<div class="card"><h3>Задания: ${esc(pairLabel(p))}</h3>
  <div class="row"><input id="tn" placeholder="Задание (напр. python 6, реферат)"><button onclick="addTask()">Добавить задание</button></div>
  <div>${p.tasks.map(t=>`<span class="tag">${esc(t.name)}</span>`).join('')||'<span class="mu">Нет заданий</span>'}</div></div>`:'');
}
function addPair(){
  const n=document.getElementById('pn').value.trim(),d=document.getElementById('pd').value;
  if(!n||!d)return alert('Введи предмет и дату');
  const prev=db.pairs.filter(p=>subjOf(p)===n.toLowerCase()&&!p.reserve&&p.tasks.length).sort((a,b)=>(b.date||'').localeCompare(a.date||''))[0];
  const tasks=prev?prev.tasks.map(t=>({id:uid(),name:t.name,priority:t.priority??null})):[];
  const np={id:uid(),name:n,subject:n,date:d,tasks};
  db.pairs.push(np);ui.pair=np.id;maintain();save();render();
}
function addTask(){const n=document.getElementById('tn').value.trim();const p=pairById(ui.pair);if(!n||!p)return;p.tasks.push({id:uid(),name:n,priority:null});save();render()}

// ---------- Админка ----------
let bkStatus=null;
function vAdmin(){
  let h=pairPicker();const p=pairById(ui.pair);
  let body='';
  if(p)body=`<div class="card"><h3>Приоритеты заданий</h3>
  <div class="mu" style="margin-bottom:10px">Меньше число = сдают раньше. Пусто = авто (100 − номер задания). Например: реферат 1, доклад 2, python 4 → 3…</div>
  ${p.tasks.map(t=>`<div class="item"><div class="grow">${esc(t.name)} <span class="mu">(сейчас ${prio(t)})</span></div>
  <input type="number" style="width:90px" value="${t.priority??''}" placeholder="авто" onchange="setPr('${t.id}',this.value)">
  <button class="d" onclick="delTask('${t.id}')">✕</button></div>`).join('')||'<div class="mu">Нет заданий</div>'}</div>
  <div class="card"><button class="d" onclick="delPair()">Удалить эту пару</button> <button class="g" onclick="resetAll()">Сбросить всё</button></div>`;
  let st='';
  if(bkStatus){
    st=!bkStatus.enabled?'<div class="mu">Авто-бэкап на GitHub: выключен (не заданы GITHUB_TOKEN / GITHUB_REPO)</div>'
      :bkStatus.last_error?'<div class="mu" style="color:#f87171">Авто-бэкап на GitHub: ошибка — '+esc(bkStatus.last_error)+'</div>'
      :'<div class="mu" style="color:#34d399">Авто-бэкап на GitHub: включён'+(bkStatus.last_ok?', последний '+esc(bkStatus.last_ok):'')+'</div>'+(bkStatus.last_auto_ok?'<div class="mu">Последняя автоматическая выгрузка: '+esc(bkStatus.last_auto_ok)+'</div>':'<div class="mu" style="color:#fbbf24">Автоматических выгрузок с момента запуска ещё не было</div>');
    if(bkStatus.last_pull)st+='<div class="mu">При старте сервера: '+esc(bkStatus.last_pull)+'</div>';
    if(bkStatus.last_check)st+='<div class="mu">Сверка с GitHub: '+esc(bkStatus.last_check)+'</div>';
  }
  return h+body+`<div class="card"><h3>Резервная копия</h3>
  <div class="mu" style="margin-bottom:6px">Сейчас: пар — ${db.pairs.length}, записей — ${db.signups.length}.</div>${st}
  <div class="row" style="margin-top:10px">
    <button onclick="dlBackup()">⬇ Скачать копию</button>
    <label class="tab" style="cursor:pointer">⬆ Загрузить из файла<input type="file" accept=".json,application/json" style="display:none" onchange="loadBackup(this)"></label>
    <button class="g" onclick="restoreLocal()">↩ Из копии в браузере</button>
    <button class="g" onclick="forceBackup()">☁ Отправить на GitHub сейчас</button>
    <button class="g" onclick="forcePull()">⬇ Загрузить с GitHub сейчас</button>
  </div></div>`;
}
function setPr(id,v){const t=taskById(pairById(ui.pair),id);if(!t)return;t.priority=v===''?null:+v;save();render()}
function delTask(id){const p=pairById(ui.pair);p.tasks=p.tasks.filter(t=>t.id!==id);db.signups=db.signups.filter(s=>s.taskId!==id);save();render()}
function delPair(){if(!confirm('Удалить пару?'))return;db.signups=db.signups.filter(s=>s.pairId!==ui.pair);db.pairs=db.pairs.filter(p=>p.id!==ui.pair);save();ui.pair=null;render()}
function resetAll(){if(confirm('Сбросить все данные?')){db={pairs:[],signups:[]};save();render()}}

function dlBackup(){
  const b=new Blob([JSON.stringify(db,null,2)],{type:'application/json'});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(b);a.download='queue-backup-'+todayStr()+'.json';a.click();
}
function applyBackup(o){
  if(!o||!Array.isArray(o.pairs)||!Array.isArray(o.signups))return alert('Неверный файл копии');
  if(!confirm('Заменить ВСЕ текущие данные копией ('+o.pairs.length+' пар, '+o.signups.length+' записей)?'))return;
  db={pairs:o.pairs,signups:o.signups};save();render();
}
function loadBackup(inp){
  const f=inp.files[0];if(!f)return;
  const r=new FileReader();
  r.onload=()=>{try{applyBackup(JSON.parse(r.result))}catch(e){alert('Не удалось прочитать файл')}};
  r.readAsText(f);
}
function restoreLocal(){
  const v=localStorage.getItem(BK);
  if(!v)return alert('В этом браузере нет сохранённой копии');
  applyBackup(JSON.parse(v));
}
async function forcePull(){
  if(!confirm('Заменить данные на сервере файлом с GitHub?'))return;
  try{
    const j=await (await fetch('/api/force-pull?pw='+encodeURIComponent(ui.pw))).json();
    alert(j.ok?j.result:'ОШИБКА: '+j.error);
    const s=await (await fetch('/api/state',{cache:'no-store'})).json();
    db={pairs:s.pairs,signups:s.signups};rev=s.rev;synced=sj(db);render();loadStatus();
  }catch(e){alert('Нет связи с сервером')}
}
async function forceBackup(){
  try{
    const j=await (await fetch('/api/force-backup?pw='+encodeURIComponent(ui.pw))).json();
    alert(j.ok?'Успешно записано на GitHub':'ОШИБКА: '+j.error+'\n\nрепозиторий: '+j.repo+'\nветка: '+j.branch+'\nфайл: '+j.path);
    loadStatus();
  }catch(e){alert('Нет связи с сервером')}
}
async function loadStatus(){
  try{bkStatus=await (await fetch('/api/backup-status')).json();if(ui.tab==='admin'&&!document.activeElement?.matches('input'))render()}catch(e){}
}

// ---------- Вход в админку (5 кликов по заголовку или #admin) ----------
let clicks=0,ct;
async function unlock(){
  if(ui.admin)return;
  const p=prompt('Пароль администратора');if(p===null)return;
  try{
    const r=await fetch('/api/admin-check',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p})});
    if(r.ok){ui.admin=true;ui.pw=p;go('admin');loadStatus()}else alert('Неверно');
  }catch(e){alert('Нет связи с сервером')}
}
document.getElementById('logo').onclick=()=>{clicks++;clearTimeout(ct);ct=setTimeout(()=>clicks=0,1500);if(clicks>=5){clicks=0;unlock()}};
if(location.hash==='#admin')unlock();

maintain();render();
setInterval(()=>{if(maintain())render()},60000);
loadStatus();setInterval(loadStatus,30000);
</script>
</body>
</html>"""


@app.get("/")
def index():
    with lock:
        state = json.dumps(load(), ensure_ascii=False).replace("</", "<\\/")
    page = HTML_CONTENT.replace("/*__INIT__*/", state, 1)
    resp = Response(page, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


# Запуск при импорте — работает и под gunicorn (раньше startup() не вызывался вообще)
startup()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
