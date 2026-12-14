import base64, json, os, tempfile, threading, time, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timedelta
from flask import Flask, jsonify, request, Response
import gspread
from google.oauth2.service_account import Credentials

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE)
DATA_FILE = os.path.join(DATA_DIR, "data.json")
SUBS_FILE = os.path.join(DATA_DIR, "telegram_users.json")
SUMMARY_FILE = os.path.join(DATA_DIR, "last_summary.txt")
EMPTY = {"pairs": [], "signups": []}
lock = threading.Lock()
app = Flask(__name__)

# ---------- Настройки Telegram ----------
TG_TOKEN = os.environ.get("TG_TOKEN", "").strip()

def load_subs():
    try:
        with open(SUBS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return []

def save_subs(subs):
    with open(SUBS_FILE, "w", encoding="utf-8") as f:
        json.dump(list(set(subs)), f)

def send_telegram_to_all(msg):
    if not TG_TOKEN:
        print("ОШИБКА: TG_TOKEN пуст!")
        return
    subs = load_subs()
    print(f"Попытка рассылки для {len(subs)} подписчиков...")
    if not subs:
        print("Список подписчиков пуст (никто не нажал /start).")
        return
        
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    for chat_id in subs:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": msg, "parse_mode": "HTML"}).encode()
        try:
            urllib.request.urlopen(url, data=data, timeout=5)
            print(f"Успешно отправлено для {chat_id}")
        except Exception as e:
            print(f"Ошибка отправки для {chat_id}:", e)

def force_test_telegram():
    print("=== ЗАПУЩЕН ПРИНУДИТЕЛЬНЫЙ ТЕСТ TELEGRAM ===")
    msg = "🧪 <b>Тестовое сообщение!</b>\nЕсли вы это видите, значит бот работает."
    send_telegram_to_all(msg)
    return {"status": "ok", "message": "Тест вызван. Проверьте логи Render."}

def telegram_polling_worker():
    print("=== ЗАПУСК ФОНОВОГО ПОТОКА TELEGRAM ===")
    if not TG_TOKEN:
        print("ОШИБКА: TG_TOKEN пуст!")
        return

    last_update_id = 0
    while True:
        try:
            url = f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates?offset={last_update_id + 1}&timeout=10"
            req = urllib.request.urlopen(url, timeout=15)
            res = json.loads(req.read().decode())
            
            if res.get("ok") and res.get("result"):
                subs = load_subs()
                for update in res["result"]:
                    last_update_id = update["update_id"]
                    if "message" in update and "chat" in update["message"]:
                        cid = update["message"]["chat"]["id"]
                        name = update["message"]["chat"].get("first_name", "Пользователь")
                        if cid not in subs:
                            subs.append(cid)
                            print(f"!!! НОВЫЙ ПОДПИСЧИК: {name} (ID: {cid}) !!!")
                save_subs(subs)
        except Exception as e:
            time.sleep(5)

# ---------- Настройки Google Sheets ----------
SHEET_ID = "1NAO_sRLevFTpRgJ8z1st-rmrAsMYhiI69-NlRZ9ui8A"
SHEET_NAME = "Очередь"
CRED_PATH = r"C:\Users\samat\OneDrive\Desktop\templates\credentials.json"
GS_ON = False
gc = None

def init_google():
    global GS_ON, gc
    try:
        creds_json = os.environ.get("GOOGLE_CREDENTIALS")
        if creds_json:
            creds_dict = json.loads(creds_json)
            creds = Credentials.from_service_account_info(creds_dict, scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
        elif os.path.exists(CRED_PATH):
            creds = Credentials.from_service_account_file(CRED_PATH, scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
        else:
            return
        gc = gspread.authorize(creds)
        GS_ON = True
    except Exception as e:
        print("Ошибка подключения к Google Sheets:", e)

init_google()

def sync_to_google(data):
    if not GS_ON or not gc: return
    try:
        sheet = gc.open_by_key(SHEET_ID).worksheet(SHEET_NAME)
        sheet.batch_clear(["A2:Z1000"])
        rows = []
        for pair in data.get("pairs", []):
            if pair.get("reserve"): continue
            date = pair.get("date", "")
            subject = pair.get("subject") or pair.get("name", "")
            p_signups = [s for s in data.get("signups", []) if s.get("pairId") == pair.get("id")]
            tasks = {t["id"]: t["name"] for t in pair.get("tasks", [])}
            if not p_signups:
                rows.append([date, subject, "", ""])
            else:
                for s in p_signups:
                    task_name = tasks.get(s.get("taskId"), "Неизвестно")
                    rows.append([date, subject, task_name, s.get("name")])
        if rows:
            sheet.update(values=rows, range_name="A2")
    except Exception as e:
        print("Ошибка синхронизации с Google:", e)

# ---------- Настройки GitHub ----------
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GH_REPO = os.environ.get("GITHUB_REPO", "")
GH_PATH = os.environ.get("GITHUB_PATH", "data.json")
GH_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
GH_ON = bool(GH_TOKEN and GH_REPO)
GH_URL = f"https://api.github.com/repos/{GH_REPO}/contents/{GH_PATH}"
status = {"enabled": GH_ON, "last_ok": None, "last_error": None}

def gh(method, url, body=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json", "User-Agent": "queue-backup"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())

def gh_pull():
    try:
        info = gh("GET", f"{GH_URL}?ref={GH_BRANCH}")
    except urllib.error.HTTPError as e:
        if e.code == 404: return None
        raise
    return json.loads(base64.b64decode(info["content"]).decode("utf-8"))

def gh_push(data, retries=3):
    url_get = f"{GH_URL}?ref={GH_BRANCH}"
    url_put = GH_URL
    
    for attempt in range(retries):
        sha = None
        # 1. Получаем актуальный SHA (если файл существует)
        try:
            req = urllib.request.Request(
                url_get,
                headers={
                    "Authorization": f"Bearer {GH_TOKEN}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "queue-backup"
                }
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.loads(r.read().decode())
                sha = res.get("sha")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                sha = None  # Файла еще нет
            else:
                print(f"Ошибка получения SHA (попытка {attempt+1}): {e}")
                time.sleep(2)
                continue

        # 2. Формируем тело запроса
        body = {
            "message": "backup " + time.strftime("%Y-%m-%d %H:%M:%S"),
            "content": base64.b64encode(json.dumps(data, ensure_ascii=False, indent=1).encode()).decode(),
            "branch": GH_BRANCH,
        }
        if sha:
            body["sha"] = sha

        # 3. Отправляем PUT запрос
        try:
            req_put = urllib.request.Request(
                url_put,
                data=json.dumps(body).encode(),
                method="PUT",
                headers={
                    "Authorization": f"Bearer {GH_TOKEN}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "queue-backup",
                    "Content-Type": "application/json"
                }
            )
            with urllib.request.urlopen(req_put, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 409:
                print(f"Конфликт 409 при обновлении (попытка {attempt+1}). Повторяем...")
                time.sleep(2)
                continue  # Пробуем снова (получим новый SHA)
            else:
                print(f"Ошибка отправки (попытка {attempt+1}): {e}")
                raise e  # Если другая ошибка — выбрасываем исключение

    raise Exception("Не удалось обновить файл на GitHub после нескольких попыток")

def load():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(EMPTY)

def store(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, DATA_FILE)

def build_queue_text(pair, data):
    tasks = {t["id"]: t for t in pair.get("tasks", [])}
    signups = [s for s in data.get("signups", []) if s.get("pairId") == pair["id"] and not s.get("done")]
    if not signups: return "Никто не записан."
    by_person = {}
    for s in signups:
        name = s["name"]
        task = tasks.get(s["taskId"], {}).get("name", "?")
        if name not in by_person: by_person[name] = []
        by_person[name].append(task)
    lines = []
    for i, (name, t_list) in enumerate(by_person.items(), 1):
        lines.append(f"{i}. {name} — {', '.join(t_list)}")
    return "\n".join(lines)

def daily_summary_worker():
    time.sleep(10)
    while True:
        try:
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            
            # Проверяем, отправляли ли уже сегодня
            already_sent = False
            if os.path.exists(SUMMARY_FILE):
                with open(SUMMARY_FILE, "r") as f:
                    if f.read().strip() == today_str:
                        already_sent = True
            
            # 13:15 UTC = 16:15 МСК
            if (now.hour > 13 or (now.hour == 13 and now.minute >= 15)) and not already_sent:
                data = load()
                tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
                upcoming_pairs = [p for p in data.get("pairs", []) if p.get("date") == tomorrow and not p.get("reserve")]
                
                if upcoming_pairs:
                    msg = f"🔔 <b>Напоминание!</b>\nЗавтра ({tomorrow}) сдача:\n\n"
                    for p in upcoming_pairs:
                        subj = p.get("subject") or p.get("name")
                        msg += f"📚 <b>{subj}</b>\n"
                        msg += build_queue_text(p, data) + "\n\n"
                    send_telegram_to_all(msg)
                    print(f"Сводка на {tomorrow} отправлена!")
                
                # Сохраняем дату, чтобы не спамить
                with open(SUMMARY_FILE, "w") as f:
                    f.write(today_str)
                    
        except Exception as e:
            print("Ошибка в ежедневной рассылке:", e)
        time.sleep(60)

def startup():
    print("=== ЗАПУСК ПРИЛОЖЕНИЯ ===")
    print(f"GH_ON={GH_ON}, GH_REPO={GH_REPO}, GH_BRANCH={GH_BRANCH}, GH_PATH={GH_PATH}")
    if GH_ON:
        try:
            print(f"Пытаюсь скачать: {GH_URL}?ref={GH_BRANCH}")
            data = gh_pull()
            if data:
                store(data)
                print(f"Данные восстановлены. Пар: {len(data.get('pairs',[]))}, записей: {len(data.get('signups',[]))}")
            else:
                print("Файл на GitHub не найден (404).")
        except Exception as e:
            print("Ошибка восстановления из GitHub:", repr(e))
            status["last_error"] = "restore: " + str(e)
    threading.Thread(target=telegram_polling_worker, daemon=True).start()
    threading.Thread(target=daily_summary_worker, daemon=True).start()
# ---------- Маршруты ----------
@app.get("/api/state")
def get_state():
    with lock:
        return jsonify(load())

@app.get("/api/test-telegram")
def test_telegram_route():
    return jsonify(force_test_telegram())

@app.put("/api/state")
def put_state():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "pairs" not in data or "signups" not in data:
        return jsonify(error="bad state"), 400
    
    old_data = load()
    with lock:
        store({"pairs": data["pairs"], "signups": data["signups"]})
    
    if GH_ON:
        try:
            gh_push({"pairs": data["pairs"], "signups": data["signups"]})
            status.update(last_ok=time.strftime("%Y-%m-%d %H:%M:%S"), last_error=None)
        except Exception as e:
            status["last_error"] = str(e)

    sync_to_google({"pairs": data["pairs"], "signups": data["signups"]})

    old_signups = old_data.get("signups", [])
    new_signups = data.get("signups", [])
    
    if len(new_signups) > len(old_signups):
        old_ids = {s["id"] for s in old_signups}
        added = [s for s in new_signups if s["id"] not in old_ids]
        for s in added:
            pair = next((p for p in data["pairs"] if p["id"] == s["pairId"]), None)
            task = next((t for t in pair["tasks"] if t["id"] == s["taskId"]), None) if pair else None
            p_name = pair.get("subject") or pair.get("name") if pair else "Неизвестно"
            t_name = task.get("name") if task else "Неизвестно"
            msg = f"🔔 <b>Новая запись!</b>\n👤 <b>Кто:</b> {s['name']}\n📚 <b>Предмет:</b> {p_name}\n📝 <b>Задание:</b> {t_name}"
            send_telegram_to_all(msg)
    
    elif len(new_signups) < len(old_signups):
        send_telegram_to_all("🗑 <b>Кто-то отменил запись.</b>")

    return jsonify(ok=True)

@app.get("/api/backup-status")
def backup_status():
    return jsonify(status)

# ---------- Встроенный HTML ----------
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
</style>
</head>
<body>
<div class="wrap">
  <h1 id="logo">Очередность на сдачу</h1>
  <div class="sub">Записывайся на пары и задания, смотри очередь</div>
  <div class="tabs" id="tabs"></div>
  <div id="view"></div>
</div>
<script>
const PASS='admin';
const KEY='queue_v2';
let db=JSON.parse(localStorage.getItem(KEY)||'null')||{pairs:[],signups:[]};
let ui={tab:'tasks',pair:null,admin:false,sel:[]};
const save=()=>localStorage.setItem(KEY,JSON.stringify(db));
const uid=()=>Math.random().toString(36).slice(2,9);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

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
  if(!r){r={id:uid(),name:subject,subject,date:null,reserve:true,tasks:[]};db.pairs.push(r)}
  return r;
}
function moveSignup(s,src,dst){
  const t=taskById(src,s.taskId);if(!t){return}
  let dt=dst.tasks.find(x=>x.name.trim().toLowerCase()===t.name.trim().toLowerCase());
  if(!dt){dt={id:uid(),name:t.name,priority:t.priority??null};dst.tasks.push(dt)}
  const dup=db.signups.some(x=>x.pairId===dst.id&&x.taskId===dt.id&&x.name.toLowerCase()===s.name.toLowerCase());
  db.signups=db.signups.filter(x=>x.id!==s.id);
  if(!dup)db.signups.push({...s,pairId:dst.id,taskId:dt.id,carried:true,done:false});
}
function maintain(){
  const today=todayStr();let ch=false;
  db.pairs.filter(p=>p.reserve).forEach(r=>{
    const t=nextPair(r.subject||r.name,today);
    if(t){db.signups.filter(s=>s.pairId===r.id).forEach(s=>moveSignup(s,r,t));ch=true}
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
  db.signups=db.signups.filter(s=>ids.has(s.pairId));
  if(db.pairs.length!==before)ch=true;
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
function render(){
  const tabs=[['tasks','По заданиям'],['people','Очередь людей'],['signup','Записаться'],['pairs','Пары']];
  if(ui.admin)tabs.push(['admin','⚙ Админ']);
  document.getElementById('tabs').innerHTML=tabs.map(([k,n])=>`<div class="tab ${ui.tab===k?'on':''}" onclick="go('${k}')">${n}</div>`).join('');
  if(!pairById(ui.pair))ui.pair=sortedPairs()[0]?.id||null;
  document.getElementById('view').innerHTML=({tasks:vTasks,people:vPeople,signup:vSignup,pairs:vPairs,admin:vAdmin}[ui.tab])();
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
  <div class="row"><input id="nm" placeholder="Имя" style="min-width:220px"></div>
  <div class="mu" style="margin-bottom:8px">Выбери одно или несколько заданий:</div>
  <div class="chips" style="margin-bottom:14px">${p.tasks.map(t=>`<div class="chip ${ui.sel.includes(t.id)?'on':''}" onclick="tog('${t.id}')">${esc(t.name)}</div>`).join('')}</div>
  <button onclick="doSign()">Записаться</button></div>`;
}
function tog(id){const n=document.getElementById('nm')?.value;ui.sel=ui.sel.includes(id)?ui.sel.filter(x=>x!==id):[...ui.sel,id];render();if(n)document.getElementById('nm').value=n}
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
function toggleDone(id){const s=db.signups.find(x=>x.id===id);s.done=!s.done;save();render()}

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
function addTask(){const n=document.getElementById('tn').value.trim();if(!n)return;pairById(ui.pair).tasks.push({id:uid(),name:n,priority:null});save();render()}

function vAdmin(){
  let h=pairPicker();const p=pairById(ui.pair);if(!p)return h;
  return h+`<div class="card"><h3>Приоритеты заданий</h3>
  <div class="mu" style="margin-bottom:10px">Меньше число = сдают раньше. Пусто = авто (100 − номер задания). Например: реферат 1, доклад 2, python 4 → 3…</div>
  ${p.tasks.map(t=>`<div class="item"><div class="grow">${esc(t.name)} <span class="mu">(сейчас ${prio(t)})</span></div>
  <input type="number" style="width:90px" value="${t.priority??''}" placeholder="авто" onchange="setPr('${t.id}',this.value)">
  <button class="d" onclick="delTask('${t.id}')">✕</button></div>`).join('')||'<div class="mu">Нет заданий</div>'}</div>
  <div class="card"><button class="d" onclick="delPair()">Удалить эту пару</button> <button class="g" onclick="if(confirm('Сбросить все данные?')){db={pairs:[],signups:[]};save();render()}">Сбросить всё</button></div>`;
}
function setPr(id,v){const t=taskById(pairById(ui.pair),id);t.priority=v===''?null:+v;save();render()}
function delTask(id){const p=pairById(ui.pair);p.tasks=p.tasks.filter(t=>t.id!==id);db.signups=db.signups.filter(s=>s.taskId!==id);save();render()}
function delPair(){if(!confirm('Удалить пару?'))return;db.signups=db.signups.filter(s=>s.pairId!==ui.pair);db.pairs=db.pairs.filter(p=>p.id!==ui.pair);save();ui.pair=null;render()}

let clicks=0,ct;
function unlock(){
  if(ui.admin)return;
  const p=prompt('Пароль администратора');
  if(p===PASS){ui.admin=true;go('admin')}else if(p!==null)alert('Неверно');
}
document.getElementById('logo').onclick=()=>{clicks++;clearTimeout(ct);ct=setTimeout(()=>clicks=0,1500);if(clicks>=5){clicks=0;unlock()}};
if(location.hash==='#admin')unlock();
maintain();render();
setInterval(()=>{if(maintain())render()},60000);
</script>
</body>
</html>"""

HEAD = r"""<script>
(function(){
  const KEY='queue_v2', BK='queue_backup';
  const init=%s;
  const rawSet=Storage.prototype.setItem;
  rawSet.call(localStorage,KEY,JSON.stringify(init));
  if(init.pairs&&init.pairs.length)rawSet.call(localStorage,BK,JSON.stringify(init));
  Storage.prototype.setItem=function(k,v){
    rawSet.call(this,k,v);
    if(k===KEY){
      try{const o=JSON.parse(v);if(o.pairs&&o.pairs.length)rawSet.call(this,BK,v);}catch(e){}
      fetch('/api/state',{method:'PUT',headers:{'Content-Type':'application/json'},body:v,keepalive:true}).catch(()=>{});
    }
  };
})();
</script>"""

TAIL = r"""<script>
setInterval(async()=>{
  const a=document.activeElement;
  if(a&&(a.tagName==='INPUT'||a.tagName==='SELECT'))return;
  try{
    const r=await fetch('/api/state',{cache:'no-store'});const s=await r.json();
    if(JSON.stringify(s)!==JSON.stringify(db)){db=s;render();}
  }catch(e){}
},5000);

function dlBackup(){
  const b=new Blob([JSON.stringify(db,null,2)],{type:'application/json'});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(b);
  a.download='queue-backup-'+todayStr()+'.json';
  a.click();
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
  const v=localStorage.getItem('queue_backup');
  if(!v)return alert('В этом браузере нет сохранённой копии');
  applyBackup(JSON.parse(v));
}
let bkStatus=null;
async function loadStatus(){
  try{bkStatus=await (await fetch('/api/backup-status')).json();if(ui.tab==='admin')render();}catch(e){}
}
const _vAdmin=vAdmin;
vAdmin=function(){
  let st='';
  if(bkStatus){
    st=!bkStatus.enabled?'<div class="mu">Авто-бэкап на GitHub: выключен</div>'
      :bkStatus.last_error?'<div class="mu" style="color:#f87171">Авто-бэкап на GitHub: ошибка — '+esc(bkStatus.last_error)+'</div>'
      :'<div class="mu" style="color:#34d399">Авто-бэкап на GitHub: включён'+(bkStatus.last_ok?', последний '+bkStatus.last_ok:'')+'</div>';
  }
  return _vAdmin()+`<div class="card"><h3>Резервная копия</h3>
  <div class="mu" style="margin-bottom:6px">Сейчас: пар — ${db.pairs.length}, записей — ${db.signups.length}.</div>${st}
  <div class="row" style="margin-top:10px">
    <button onclick="dlBackup()">⬇ Скачать копию</button>
    <label class="tab" style="cursor:pointer">⬆ Загрузить из файла<input type="file" accept=".json,application/json" style="display:none" onchange="loadBackup(this)"></label>
    <button class="g" onclick="restoreLocal()">↩ Из копии в браузере</button>
  </div></div>`;
};
loadStatus();setInterval(loadStatus,30000);
if(ui.tab==='admin')render();
</script>
</body>"""

@app.get("/")
def index():
    with lock:
        state = json.dumps(load(), ensure_ascii=False).replace("</", "<\\/")
    html = HTML_CONTENT.replace("<script>", HEAD % state + "\n<script>", 1)
    html = html.replace("</body>", TAIL, 1)
    return Response(html, mimetype="text/html")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
