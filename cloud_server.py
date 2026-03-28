"""
deploy/cloud_server.py — Server cloud KNX (Render / Railway / Fly.io).

RULEAZĂ GRATUIT pe:
  - Render.com (free tier, https automat)
  - Railway.app (free tier)
  - Fly.io (free tier)
  - Oracle Cloud (always free VM)

ARHITECTURA:
  Tabletă ──HTTPS──► Cloud Server ──HTTP poll──► Bridge Agent ──UDP──► Gateway KNX
                     (Render.com)                (telefon vechi       (TJA670)
                                                  sau orice pe LAN)

DEPLOY PE RENDER.COM (cel mai simplu):
  1. Push codul pe GitHub
  2. render.com → New Web Service → Connect GitHub repo
  3. Build Command: pip install -r requirements.txt
  4. Start Command: python deploy/cloud_server.py
  5. Gata — primești URL HTTPS gratuit: https://knx-casa-ta.onrender.com
"""
import json
import time
import logging
import os
import sys
import hashlib
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)-16s] %(levelname)-5s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("knx.cloud")

PORT = int(os.environ.get("PORT", 8741))
PIN_HASH = os.environ.get("KNX_PIN_HASH", "")
BRIDGE_SECRET = os.environ.get("BRIDGE_SECRET", "knx-bridge-2024")


class CloudState:
    """Shared state between web UI and bridge agent."""

    def __init__(self):
        self.lock = threading.Lock()
        self.bridge_connected = False
        self.bridge_last_seen = None
        self.bridge_gateway = None
        self.pending_commands = []
        self.devices = []
        self.rooms = []
        self.scenarios = []
        self.device_states = {}

        # Load config if exists
        self._load_config()

    def _load_config(self):
        cfg = ROOT / "config_cloud_state.json"
        if cfg.exists():
            try:
                data = json.loads(cfg.read_text())
                self.devices = data.get("devices", [])
                self.rooms = data.get("rooms", [])
                self.scenarios = data.get("scenarios", [])
                log.info("Config loaded: %d devices, %d scenarios",
                         len(self.devices), len(self.scenarios))
            except Exception as e:
                log.warning("Cannot load config: %s", e)

    def save_config(self):
        cfg = ROOT / "config_cloud_state.json"
        try:
            cfg.write_text(json.dumps({
                "devices": self.devices,
                "rooms": self.rooms,
                "scenarios": self.scenarios,
            }, ensure_ascii=False, indent=2))
        except Exception as e:
            log.warning("Cannot save config: %s", e)

    def add_command(self, ga, value, dpt):
        with self.lock:
            self.pending_commands.append({
                "ga": ga, "value": value, "dpt": dpt,
                "ts": time.time()
            })

    def get_pending_commands(self):
        with self.lock:
            cmds = self.pending_commands[:]
            self.pending_commands.clear()
            return cmds

    def update_bridge_status(self, connected, gateway):
        with self.lock:
            self.bridge_connected = connected
            self.bridge_gateway = gateway
            self.bridge_last_seen = datetime.now().isoformat()


state = CloudState()


class CloudHandler(BaseHTTPRequestHandler):
    """HTTP handler for cloud server."""

    def log_message(self, format, *args):
        log.debug("HTTP: %s", format % args)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-KNX-Pin, X-Bridge-Secret")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._cors()
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _check_pin(self):
        if not PIN_HASH:
            return True
        pin = self.headers.get("X-KNX-Pin", "")
        if not pin:
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            pin = params.get("pin", [""])[0]
        return hashlib.sha256(pin.encode()).hexdigest() == PIN_HASH

    def _check_bridge_secret(self):
        secret = self.headers.get("X-Bridge-Secret", "")
        return secret == BRIDGE_SECRET

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/":
            self._html(PWA_HTML)
        elif path == "/api/status":
            self._json({
                "status": "online",
                "bridge_connected": state.bridge_connected,
                "bridge_gateway": state.bridge_gateway,
                "bridge_last_seen": state.bridge_last_seen,
                "devices_count": len(state.devices),
            })
        elif path == "/api/devices":
            if not self._check_pin():
                return self._json({"error": "PIN invalid"}, 401)
            self._json({"devices": state.devices})
        elif path == "/api/rooms":
            self._json({"rooms": state.rooms})
        elif path == "/api/scenarios":
            self._json({"scenarios": state.scenarios})
        elif path == "/api/bridge/poll":
            if not self._check_bridge_secret():
                return self._json({"error": "Unauthorized"}, 403)
            cmds = state.get_pending_commands()
            self._json({"commands": cmds})
        elif path == "/manifest.json":
            self._json({
                "name": "KNX Home Controller",
                "short_name": "KNX Acasă",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0a0c10",
                "theme_color": "#388bfd",
            })
        elif path == "/sw.js":
            body = b"self.addEventListener('install',e=>self.skipWaiting());"
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", len(body))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._json({"error": "Not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length > 0 else {}

        if path.startswith("/api/device/") and path.endswith("/set"):
            if not self._check_pin():
                return self._json({"error": "PIN invalid"}, 401)
            from urllib.parse import unquote
            ga = unquote(path[len("/api/device/"):-len("/set")])
            value = body.get("value")
            dpt = body.get("dpt", "1.001")
            state.add_command(ga, value, dpt)
            # Update local state
            for d in state.devices:
                if d.get("group_address") == ga:
                    d["last_value"] = value
                    break
            log.info("📤 Comandă: %s = %s (DPT %s)", ga, value, dpt)
            self._json({"ok": True, "ga": ga, "value": value, "queued": True})

        elif path.startswith("/api/scenario/") and path.endswith("/run"):
            if not self._check_pin():
                return self._json({"error": "PIN invalid"}, 401)
            sid = path[len("/api/scenario/"):-len("/run")]
            for s in state.scenarios:
                if s.get("_id") == sid or s.get("name") == sid:
                    for act in s.get("actions", []):
                        if act.get("delay_ms"):
                            continue
                        ga2 = act.get("ga", act.get("group_address", ""))
                        val2 = act.get("value")
                        dpt2 = act.get("dpt", "1.001")
                        if ga2 and val2 is not None:
                            state.add_command(ga2, val2, dpt2)
                    log.info("▶ Scenariu: %s (%d comenzi)", s.get("name"), len(s.get("actions", [])))
                    self._json({"ok": True, "scenario": s.get("name")})
                    return
            self._json({"error": "Scenariu negăsit"}, 404)

        elif path == "/api/bridge/status":
            if not self._check_bridge_secret():
                return self._json({"error": "Unauthorized"}, 403)
            state.update_bridge_status(
                body.get("connected", False),
                body.get("gateway", ""))
            self._json({"ok": True})

        elif path == "/api/config":
            if not self._check_pin():
                return self._json({"error": "PIN invalid"}, 401)
            state.devices = body.get("devices", state.devices)
            state.rooms = body.get("rooms", state.rooms)
            state.scenarios = body.get("scenarios", state.scenarios)
            state.save_config()
            self._json({"ok": True, "saved": True})

        else:
            self._json({"error": "Not found"}, 404)


# ═══════════════════════════════════════════════════════
#  PWA HTML (same as local version, with cloud status)
# ═══════════════════════════════════════════════════════

PWA_HTML = """<!DOCTYPE html>
<html lang="ro">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#0a0c10">
<link rel="manifest" href="/manifest.json">
<title>KNX Acasă</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
:root{--bg:#0a0c10;--bg2:#161b22;--txt:#e6edf3;--txt2:#7d8590;--accent:#388bfd;--ok:#3fb950;--err:#f85149;--warn:#d29922}
body{font-family:system-ui,sans-serif;background:var(--bg);color:var(--txt);min-height:100vh;-webkit-user-select:none}
.hdr{padding:14px 16px;display:flex;align-items:center;gap:10px;border-bottom:1px solid #21262d;position:sticky;top:0;background:var(--bg);z-index:9}
.hdr h1{font-size:16px;font-weight:600;color:var(--accent)}
.st{width:8px;height:8px;border-radius:50%;margin-left:auto}
.st.on{background:var(--ok)}.st.off{background:var(--err)}
.tabs2{display:flex;border-bottom:1px solid #21262d}.t2{flex:1;padding:10px;text-align:center;font-size:12px;color:var(--txt2);cursor:pointer;border-bottom:2px solid transparent}.t2.a{color:var(--txt);border-bottom-color:var(--accent);font-weight:600}
.devs{padding:0 12px 80px}
.rt{font-size:10px;color:var(--txt2);text-transform:uppercase;letter-spacing:1px;padding:14px 0 6px;font-weight:600}
.dev{background:var(--bg2);border-radius:10px;padding:12px;margin-bottom:6px}
.dr{display:flex;align-items:center;gap:10px}
.di{font-size:18px}.dn{font-size:14px;font-weight:500}.ds{font-size:11px;color:var(--txt2);margin-top:2px}
.qa2{display:flex;gap:4px;flex-wrap:wrap;margin-top:8px}
.qb2{border-radius:8px;padding:5px 12px;font-size:11px;font-weight:500;cursor:pointer;border:1px solid;font-family:inherit}
.qb2:active{transform:scale(.95)}
.slr2{display:flex;align-items:center;gap:6px;margin-top:6px}.slr2 label{font-size:11px;color:var(--txt2);min-width:55px}
.slr2 input[type=range]{flex:1;accent-color:var(--accent)}.slr2 .sv2{font-size:12px;color:var(--accent);font-weight:600;min-width:30px}
.slr2 button{background:var(--accent);color:#fff;border:0;border-radius:6px;padding:4px 10px;font-size:11px;cursor:pointer}
.sc3{background:var(--bg2);border-radius:10px;padding:12px;margin-bottom:6px;display:flex;align-items:center;gap:10px}
.sc3i{font-size:20px}.sc3n{font-size:13px;font-weight:500}.sc3a{font-size:10px;color:var(--txt2);margin-top:2px}
.sc3r{margin-left:auto;background:var(--accent);color:#fff;border:0;border-radius:8px;padding:7px 14px;font-size:12px;font-weight:600;cursor:pointer}
.nav2{position:fixed;bottom:0;left:0;right:0;background:var(--bg2);border-top:1px solid #21262d;display:flex;padding:6px 0 max(6px,env(safe-area-inset-bottom))}
.nb2{flex:1;display:flex;flex-direction:column;align-items:center;gap:2px;padding:4px;background:0;border:0;color:var(--txt2);font-size:9px;cursor:pointer}.nb2.a{color:var(--accent)}
.ni2{font-size:18px}
.toast2{position:fixed;top:60px;left:50%;transform:translateX(-50%);background:var(--bg2);border:1px solid #21262d;padding:8px 16px;border-radius:8px;font-size:12px;z-index:20;opacity:0;transition:opacity .3s}.toast2.show{opacity:1}
.pin2{position:fixed;inset:0;background:var(--bg);z-index:50;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px}
.pin2 input{background:var(--bg2);border:2px solid var(--accent);border-radius:10px;padding:12px;font-size:20px;letter-spacing:6px;text-align:center;color:var(--txt);width:160px;outline:0}
.pin2 label{font-size:13px;color:var(--txt2)}
.bridge-warn{background:#2a1f05;border:1px solid #4b3a12;border-radius:8px;padding:10px 14px;margin:12px;font-size:12px;color:var(--warn);display:flex;align-items:center;gap:8px}
</style>
</head>
<body>
<div class="hdr"><h1>⬡ KNX Acasă</h1><div class="st" id="dot"></div></div>
<div id="bwarn" class="bridge-warn" style="display:none">⚠️ <span id="bwt">Bridge deconectat — comenzile se pun în coadă</span></div>
<div class="tabs2" id="tabs3"></div>
<div id="main"></div>
<div class="nav2">
<button class="nb2 a" onclick="tab('d')"><span class="ni2">💡</span>Dispozitive</button>
<button class="nb2" onclick="tab('s')"><span class="ni2">🎬</span>Scenarii</button>
<button class="nb2" onclick="tab('c')"><span class="ni2">⚙️</span>Setări</button>
</div>
<div class="toast2" id="tst"></div>
<div class="pin2" id="psc" style="display:none"><label>Introdu PIN</label><input id="pin" type="password" inputmode="numeric" maxlength="6"></div>
<script>
const API=location.origin;let pin=localStorage.getItem('kp')||'',data={devices:[],rooms:[],scenarios:[]},ct='d',bc=false;
async function api(p,o){
const h={'Content-Type':'application/json'};if(pin)h['X-KNX-Pin']=pin;
try{const r=await fetch(API+p,{...o,headers:h});if(r.status===401){showPin();return null}return await r.json()}
catch(e){document.getElementById('dot').className='st off';return null}
}
async function load(){
const[d,s,r,st]=await Promise.all([api('/api/devices'),api('/api/scenarios'),api('/api/rooms'),api('/api/status')]);
if(d)data.devices=d.devices||[];if(s)data.scenarios=s.scenarios||[];if(r)data.rooms=r.rooms||[];
if(st){bc=st.bridge_connected;document.getElementById('dot').className='st '+(bc?'on':'off');
const bw=document.getElementById('bwarn');if(!bc){bw.style.display='flex'}else{bw.style.display='none'}}
draw()
}
function draw(){if(ct==='d')drawDevs();else if(ct==='s')drawSc();else drawSet()}
function tab(t){ct=t;document.querySelectorAll('.nb2').forEach((b,i)=>b.className='nb2'+(['d','s','c'][i]===t?' a':''));draw()}
function drawDevs(){
const rooms={};data.devices.forEach(d=>{const r=d.room_name||'Altele';if(!rooms[r])rooms[r]=[];rooms[r].push(d)});
let h='';for(const[r,ds]of Object.entries(rooms)){h+='<div class="rt">'+r+'</div>';ds.forEach(d=>{
const qa=(d.quick_actions||[]).map(a=>'<button class="qb2" style="background:'+a.color+'15;border-color:'+a.color+'50;color:'+a.color+'" onclick="cmd(\\''+d.group_address+'\\','+JSON.stringify(a.value)+',\\''+((a.dpt||a.d)||d.dpt||'1.001')+'\\',\\''+a.label+'\\')">'+a.icon+' '+a.label+'</button>').join('');
let sl='';if(d.device_type==='dimmer'||d.device_type==='shutter'){const sid='s'+d.group_address.replace(/\\//g,'');sl='<div class="slr2"><label>'+(d.device_type==='dimmer'?'Luminoz.:':'Poziție:')+'</label><input type=range min=0 max=100 value="'+(typeof d.last_value==='number'?d.last_value:0)+'" step=1 id="'+sid+'" oninput="document.getElementById(\\'v'+sid+'\\').textContent=this.value+\\'%\\'"><span class="sv2" id="v'+sid+'">'+(typeof d.last_value==='number'?d.last_value:0)+'%</span><button onclick="sendSl(\\''+d.group_address+'\\',\\''+sid+'\\')">Trimite</button></div>'}
h+='<div class="dev"><div class="dr"><span class="di">'+d.icon+'</span><div><div class="dn">'+d.name+'</div><div class="ds">'+d.group_address+'</div></div></div><div class="qa2">'+qa+'</div>'+sl+'</div>'
})}
document.getElementById('main').innerHTML='<div class="devs">'+h+'</div>';
}
function drawSc(){let h='<div class="devs">';data.scenarios.forEach(s=>{h+='<div class="sc3"><span class="sc3i">'+s.icon+'</span><div><div class="sc3n">'+s.name+'</div><div class="sc3a">'+(s.trigger_summary||'manual')+'</div></div><button class="sc3r" onclick="runSc(this,\\''+s._id+'\\',\\''+s.name+'\\')">Rulează</button></div>'});h+='</div>';document.getElementById('main').innerHTML=h}
function drawSet(){document.getElementById('main').innerHTML='<div class="devs"><div class="rt">Conexiune</div><div class="dev"><div class="dr"><span class="di">🌐</span><div><div class="dn">Server</div><div class="ds">'+API+'</div></div></div></div><div class="dev"><div class="dr"><span class="di">'+(bc?'✅':'❌')+'</span><div><div class="dn">Bridge</div><div class="ds">'+(bc?'Conectat':'Deconectat')+'</div></div></div></div><div class="rt">Date</div><div class="dev"><div class="dr"><div><div class="dn">'+data.devices.length+' dispozitive · '+data.scenarios.length+' scenarii</div></div></div></div><div class="rt">Acțiuni</div><div class="dev" style="cursor:pointer" onclick="load()"><div class="dr"><span class="di">🔄</span><div><div class="dn">Actualizează</div></div></div></div><div class="dev" style="cursor:pointer" onclick="localStorage.removeItem(\\'kp\\');pin=\\'\\';showPin()"><div class="dr"><span class="di">🔑</span><div><div class="dn">Schimbă PIN</div></div></div></div></div>'}
async function cmd(ga,v,dpt,l){const r=await api('/api/device/'+encodeURIComponent(ga)+'/set',{method:'POST',body:JSON.stringify({value:v,dpt:dpt})});if(r&&r.ok)toast(l+' trimis');else toast('Eroare',1);setTimeout(load,500)}
async function sendSl(ga,sid){const s=document.getElementById(sid);if(!s)return;await api('/api/device/'+encodeURIComponent(ga)+'/set',{method:'POST',body:JSON.stringify({value:parseInt(s.value),dpt:'5.001'})});toast(s.value+'% trimis')}
async function runSc(el,id,name){el.textContent='⏳...';const r=await api('/api/scenario/'+id+'/run',{method:'POST'});if(r&&r.ok)toast(name+' executat');el.textContent='Rulează'}
function toast(m,e){const t=document.getElementById('tst');t.textContent=m;t.style.borderColor=e?'var(--err)':'var(--accent)';t.className='toast2 show';setTimeout(()=>t.className='toast2',2000)}
function showPin(){document.getElementById('psc').style.display='flex';document.getElementById('pin').focus()}
document.getElementById('pin').addEventListener('input',async function(){if(this.value.length>=4){pin=this.value;localStorage.setItem('kp',pin);const r=await api('/api/status');if(r){document.getElementById('psc').style.display='none';load()}else{this.value=''}}});
if('serviceWorker'in navigator)navigator.serviceWorker.register('/sw.js');
(async()=>{const r=await api('/api/status');if(r)load();setInterval(load,15000)})();
</script>
</body>
</html>"""


def main():
    log.info("")
    log.info("═══════════════════════════════════════════════════")
    log.info("  KNX Home Controller — Cloud Server")
    log.info("  Port: %d", PORT)
    log.info("  PIN: %s", "DA (setat)" if PIN_HASH else "NU")
    log.info("═══════════════════════════════════════════════════")
    log.info("")

    server = HTTPServer(("0.0.0.0", PORT), CloudHandler)
    log.info("Server pornit pe port %d", PORT)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Oprire...")
        server.shutdown()


if __name__ == "__main__":
    main()
