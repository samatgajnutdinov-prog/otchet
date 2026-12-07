import json, os, tempfile, threading
from flask import Flask, jsonify, request, Response

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE)
DATA_FILE = os.path.join(DATA_DIR, "data.json")
EMPTY = {"pairs": [], "signups": []}
lock = threading.Lock()
app = Flask(__name__)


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


@app.get("/api/state")
def get_state():
    with lock:
        return jsonify(load())


@app.put("/api/state")
def put_state():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "pairs" not in data or "signups" not in data:
        return jsonify(error="bad state"), 400
    with lock:
        store({"pairs": data["pairs"], "signups": data["signups"]})
    return jsonify(ok=True)


HEAD = """<script>
(function(){
  const KEY='queue_v2';
  const init=%s;
  const rawSet=Storage.prototype.setItem;
  rawSet.call(localStorage,KEY,JSON.stringify(init));
  Storage.prototype.setItem=function(k,v){
    rawSet.call(this,k,v);
    if(k===KEY){fetch('/api/state',{method:'PUT',headers:{'Content-Type':'application/json'},body:v,keepalive:true}).catch(()=>{});}
  };
})();
</script>"""

TAIL = """<script>
setInterval(async()=>{
  const a=document.activeElement;
  if(a&&(a.tagName==='INPUT'||a.tagName==='SELECT'))return;
  try{
    const r=await fetch('/api/state',{cache:'no-store'});const s=await r.json();
    if(JSON.stringify(s)!==JSON.stringify(db)){db=s;render();}
  }catch(e){}
},5000);
</script>
</body>"""


@app.get("/")
def index():
    with open(os.path.join(BASE, "index.html"), encoding="utf-8") as f:
        html = f.read()
    with lock:
        state = json.dumps(load(), ensure_ascii=False).replace("</", "<\\/")
    html = html.replace("<script>", HEAD % state + "\n<script>", 1)
    html = html.replace("</body>", TAIL, 1)
    return Response(html, mimetype="text/html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
