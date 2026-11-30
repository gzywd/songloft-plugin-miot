#!/usr/bin/env python3
"""miot-local-bridge — 把 Songloft miot 插件的云端 ubus 调用改为局域网直连。

POST /ubus  {"deviceId":"..","path":"mediaplayer","method":"player_play_url","message":{...}}
  -> {"ok":true,"data":{...},"ms":8.1}

只接受白名单内的 mediaplayer 方法；不做任何固件/系统调用。
"""
import json, os, re, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DEV_FILE = os.path.join(BASE, "devices.json")
TOKEN_FILE = os.path.join(BASE, "token.txt")
PASS_FILE = os.path.join(BASE, "pass.txt")
KNOWN = os.path.join(BASE, "known_hosts")
LOG = os.path.join(BASE, "logs", "bridge.log")
PORT = int(os.environ.get("BRIDGE_PORT", "18940"))

ALLOW_RE = re.compile(r"^(player_|get_|set_|notify_|media_control)")
PATH_ALLOW = {"mediaplayer"}

def log(msg):
    line = "%s %s\n" % (time.strftime("%F %T"), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass

class Session:
    def __init__(self, ip):
        self.ip = ip
        self.p = None
        self.lock = threading.Lock()
        self.n = 0
        self.last_ms = None
        self.error = None

    def _start(self):
        # 设备根文件系统是只读 squashfs，/root 不可写，无法放 authorized_keys；
        # 改用 dropbear 口令认证（口令存在 600 的 pass.txt，经 sshpass -e 以环境变量传，不进进程列表）
        env = dict(os.environ)
        env["SSHPASS"] = open(PASS_FILE, encoding="utf-8").read().strip()
        cmd = ["sshpass", "-e", "ssh", "-T", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=" + KNOWN, "-o", "HostKeyAlgorithms=+ssh-rsa",
               "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa", "-o", "LogLevel=ERROR",
               "-o", "ConnectTimeout=5", "root@" + self.ip, "sh"]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, bufsize=0, env=env)
        # 握手探针
        self._raw("echo __READY__")

    def _raw(self, cmd, timeout=4.0):
        self.n += 1
        end = "__E%d__" % self.n
        payload = "%s\necho %s\n" % (cmd, end)
        self.p.stdin.write(payload.encode())
        self.p.stdin.flush()
        out = []
        deadline = time.time() + timeout
        while True:
            if time.time() > deadline:
                raise TimeoutError("timeout")
            line = self.p.stdout.readline()
            if not line:
                raise IOError("session closed")
            s = line.decode("utf-8", "replace").rstrip("\r\n")
            if s == end:
                break
            out.append(s)
        return "\n".join(out)

    def call(self, path, method, message):
        body = json.dumps(message, separators=(",", ":"))
        cmd = "ubus call %s %s '%s'" % (path, method, body.replace("'", "'\\''"))
        with self.lock:
            t0 = time.time()
            for attempt in (1, 2):
                try:
                    if self.p is None or self.p.poll() is not None:
                        self._start()
                    txt = self._raw(cmd)
                    self.error = None
                    break
                except Exception as e:
                    self.error = "%s: %s" % (type(e).__name__, e)
                    try:
                        if self.p: self.p.kill()
                    except Exception:
                        pass
                    self.p = None
                    if attempt == 2:
                        raise
            ms = (time.time() - t0) * 1000
            self.last_ms = ms
            txt = (txt or "").strip()
            if not txt:
                return {}, ms
            try:
                return json.loads(txt), ms
            except Exception:
                return {"_raw": txt[:400]}, ms

SESS = {}
DEV = {}
TOKEN = ""

def load_cfg():
    global DEV, TOKEN
    with open(DEV_FILE, encoding="utf-8") as f:
        DEV = json.load(f)
    with open(TOKEN_FILE, encoding="utf-8") as f:
        TOKEN = f.read().strip()

class H(BaseHTTPRequestHandler):
    server_version = "miot-local-bridge/1.0"

    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path != "/health":
            return self._send(404, {"ok": False, "error": "not found"})
        out = {}
        for did, d in DEV.items():
            s = SESS.get(d["ip"])
            out[did] = {"name": d.get("name"), "ip": d["ip"],
                        "alive": bool(s and s.p and s.p.poll() is None),
                        "last_ms": round(s.last_ms, 1) if s and s.last_ms else None,
                        "error": s.error if s else None}
        self._send(200, {"ok": True, "devices": out})

    def do_POST(self):
        if self.path != "/ubus":
            return self._send(404, {"ok": False, "error": "not found"})
        if self.headers.get("X-Bridge-Token") != TOKEN:
            return self._send(401, {"ok": False, "error": "unauthorized"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            return self._send(400, {"ok": False, "error": "bad json: %s" % e})
        did = str(req.get("deviceId") or "")
        path = str(req.get("path") or "")
        method = str(req.get("method") or "")
        msg = req.get("message") or {}
        d = DEV.get(did)
        if not d:
            return self._send(404, {"ok": False, "error": "unknown device"})
        if path not in PATH_ALLOW or not ALLOW_RE.match(method):
            return self._send(403, {"ok": False, "error": "method not allowed"})
        s = SESS.setdefault(d["ip"], Session(d["ip"]))
        try:
            data, ms = s.call(path, method, msg)
        except Exception as e:
            log("ERR %s %s.%s %s" % (did, path, method, e))
            return self._send(502, {"ok": False, "error": str(e)})
        log("OK  %s %-22s %5.1fms" % (d.get("name", did[:8]), method, ms))
        return self._send(200, {"ok": True, "data": data, "ms": round(ms, 1)})

def main():
    load_cfg()
    for ip in {v["ip"] for v in DEV.values()}:
        SESS[ip] = Session(ip)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    log("listen %d, devices=%d" % (PORT, len(DEV)))
    srv.serve_forever()

if __name__ == "__main__":
    main()