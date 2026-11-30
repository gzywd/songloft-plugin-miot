#!/usr/bin/env python3
"""miot-event-watcher — 从音箱本地 /tmp/mico_aivs_lab/event.log 读取实时语音事件。

每台设备一条 SSH 流，只读出「新增字节」（按文件大小推进，遇到截断重置）。
解析出 Query（RecognizeResult is_final）与 Answer（SpeechSynthesizer Speak），
按 dialog_id 配对成一条对话，供 Songloft 插件用 HTTP 拉取。

只读：不向设备写任何文件、不执行任何控制命令。
"""
import codecs, json, os, re, socket, subprocess, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DEV_FILE = os.path.join(BASE, "devices.json")
TOKEN_FILE = os.path.join(BASE, "token.txt")
PASS_FILE = os.path.join(BASE, "pass.txt")
LOG = os.path.join(BASE, "logs", "watcher.log")
PORT = int(os.environ.get("WATCHER_PORT", "18941"))
PUSH_FILE = os.path.join(BASE, "push_url.txt")
DEFAULT_PUSH = "http://127.0.0.1:58091/api/v1/jsplugin/miot/local-events/push"
REMOTE_LOG = "/tmp/mico_aivs_lab/event.log"
PUSH_Q = []
PUSH_LOCK = threading.Lock()
ANSWER_GRACE_S = 2.5          # 只有问句、没等到回答时的兜底等待
MAX_EVENTS = 200

REMOTE_CMD = (
    'f1=/tmp/mico_aivs_lab/event.log; f2=/tmp/mico_aivs_lab/instruction.log; l1=0; l2=0; hot=0; while :; do '
    'P=/tmp/mico_aivs_lab/.follow.pid; if [ -f $P ]; then o=$(cat $P 2>/dev/null); [ -n "$o" ] && [ "$o" != "$$" ] && kill -9 $o 2>/dev/null; fi; echo $$ > $P; trap "rm -f $P" EXIT; '
    'got=0; '
    's1=$(wc -c < "$f1" 2>/dev/null || echo 0); [ "$s1" -lt "$l1" ] && l1=0; '
    '[ "$s1" -gt "$l1" ] && { tail -c +$((l1+1)) "$f1" 2>/dev/null; l1=$s1; got=1; }; '
    's2=$(wc -c < "$f2" 2>/dev/null || echo 0); [ "$s2" -lt "$l2" ] && l2=0; '
    '[ "$s2" -gt "$l2" ] && { tail -c +$((l2+1)) "$f2" 2>/dev/null; l2=$s2; got=1; }; '
    'if [ "$got" = 1 ]; then hot=100; fi; '
    'if [ "$hot" -gt 0 ]; then hot=$((hot-1)); sleep 0.1; else sleep 0.5; fi; '
    'done'
)
STATE = {"seq": 0, "events": []}
LAST_EMIT = {}   # (device, query) -> ts，防同一句被重复发
LOCK = threading.Lock()
DEV = {}

def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%F %T"), msg))
    except Exception:
        pass

def norm(t):
    return re.sub(r"[\s，。！？,.!?]+", "", t or "")

class DeviceStream(threading.Thread):
    def __init__(self, did, d):
        super().__init__(daemon=True)
        self.did, self.name, self.ip = did, d.get("name", did[:8]), d["ip"]
        self.buf = ""
        self.dialogs = {}     # dialog_id -> dict
        self.first = True
        self.proc = None
        self.dec = codecs.getincrementaldecoder('utf-8')('replace')

    def _spawn(self):
        env = dict(os.environ)
        env["SSHPASS"] = open(PASS_FILE, encoding="utf-8").read().strip()
        cmd = ["sshpass", "-e", "ssh", "-T", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=" + os.path.join(BASE, "known_hosts"),
               "-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa",
               "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=20",
               "root@" + self.ip, REMOTE_CMD]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     bufsize=0, env=env)

    def run(self):
        while True:
            try:
                if self.proc is None or self.proc.poll() is not None:
                    self._spawn()
                    log("stream start %s(%s)" % (self.name, self.ip))
                chunk = os.read(self.proc.stdout.fileno(), 4096)
                if not chunk:
                    time.sleep(0.5)
                    continue
                self.feed(self.dec.decode(chunk))
            except Exception as e:
                log("stream error %s: %s" % (self.name, e))
                time.sleep(1)

    def feed(self, text):
        if self.first:
            # 第一块是文件里已有的历史内容，整块丢弃
            self.first = False
            self.buf = ""
            return
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            self.handle(ev)

    def handle(self, ev):
        h = ev.get("header") or {}
        name, ns, did = h.get("name"), h.get("namespace"), h.get("dialog_id")
        p = ev.get("payload") or {}
        if not did:
            return
        d = self.dialogs.setdefault(did, {"device_id": self.did, "device_name": self.name,
                                          "dialog_id": did, "query": "", "answer": "",
                                          "stream": "", "t": time.time()})
        if ns == "SpeechRecognizer" and name == "RecognizeResult" and p.get("is_final"):
            res = (p.get("results") or [{}])[0]
            txt = (res.get("text") or res.get("origin_text") or "").strip()
            if txt and not d["query"]:
                d["query"] = txt
                d["qt"] = time.time()
                self.emit(d, "query")   # 问句一到立即投递，不等回答
        elif ns == "SpeechSynthesizer":
            if name == "Speak":
                t = (p.get("text") or "").strip()
                if t and not d["answer"]:
                    d["answer"] = t
                    d["at"] = time.time()
            elif name == "SpeakStream":
                d["stream"] += (p.get("text") or "")
            elif name == "FinishSpeakStream":
                if not d["answer"] and d["stream"].strip():
                    d["answer"] = d["stream"].strip()
                    d["at"] = time.time()
        # 只有「有问句」的 dialog 才有意义；问句到了但 2.5s 没回答也发
        now = time.time()
        for k, v in list(self.dialogs.items()):
            if not v.get("query"):
                if now - v.get("t", now) > 30:
                    self.dialogs.pop(k, None)
                continue
            if v.get("answer") and not v.get("sent_answer"):
                v["sent_answer"] = True
                self.emit(v, "answer")

    def emit(self, d, kind="query"):
        key = (d["device_id"], norm(d.get("query", "")), kind)
        now = time.time()
        if kind == "query":
            if now - LAST_EMIT.get(key, 0) < 2:
                return
            LAST_EMIT[key] = now
            if len(LAST_EMIT) > 500:
                cut = now - 600
                for k in [k for k, v in LAST_EMIT.items() if v < cut]:
                    LAST_EMIT.pop(k, None)
        with LOCK:
            STATE["seq"] += 1
            item = {"seq": STATE["seq"], "device_id": d["device_id"], "device_name": d["device_name"],
                    "dialog_id": d["dialog_id"], "kind": kind, "query": d["query"],
                    "answer": d.get("answer", "") if kind == "answer" else "", "ts": time.time()}
            STATE["events"].append(item)
            if len(STATE["events"]) > MAX_EVENTS:
                STATE["events"] = STATE["events"][-MAX_EVENTS:]
        log("EVENT[%s] %s %s | %s" % (kind, d["device_name"], d["dialog_id"][:8], d["query"][:40]))
        if kind == "query":
            with PUSH_LOCK:
                PUSH_Q.append(item)
                del PUSH_Q[:-100]
        if kind == "answer":
            self.dialogs.pop(d["dialog_id"], None)

def push_worker():
    """把事件主动推给 Songloft 插件；失败进队列重试，最多保留 100 条。"""
    url = DEFAULT_PUSH
    try:
        if os.path.exists(PUSH_FILE):
            u = open(PUSH_FILE, encoding="utf-8").read().strip()
            if u:
                url = u
    except Exception:
        pass
    tok = open(TOKEN_FILE, encoding="utf-8").read().strip()
    while True:
        item = None
        with PUSH_LOCK:
            if PUSH_Q:
                item = PUSH_Q.pop(0)
        if item is None:
            time.sleep(0.2)
            continue
        body = json.dumps(item, ensure_ascii=False).encode()
        ok = False
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=body, headers={
                    "Content-Type": "application/json", "X-Watcher-Token": tok})
                urllib.request.urlopen(req, timeout=3).read()
                ok = True
                break
            except Exception as e:
                if attempt == 2:
                    log("push fail %s: %s" % (item.get("query", "")[:20], e))
                time.sleep(0.5)
        if not ok:
            with PUSH_LOCK:
                PUSH_Q.insert(0, item)
                if len(PUSH_Q) > 100:
                    # 保留正在重试的这条 + 最新的 99 条；丢掉中间最旧的
                    PUSH_Q[:] = [PUSH_Q[0]] + PUSH_Q[-99:]
            time.sleep(2)


class H(BaseHTTPRequestHandler):
    server_version = "miot-event-watcher/1.0"
    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == "/health":
            return self._send(200, {"ok": True, "seq": STATE["seq"], "devices": sorted(DEV)})
        if u.path != "/events":
            return self._send(404, {"ok": False})
        if self.headers.get("X-Watcher-Token") != TOKEN:
            return self._send(401, {"ok": False, "error": "unauthorized"})
        after = int((q.get("after") or ["0"])[0] or 0)
        wait = min(1.0, max(0.0, float((q.get("wait") or ["0"])[0] or 0)))
        deadline = time.time() + wait
        while True:
            with LOCK:
                items = [e for e in STATE["events"] if e["seq"] > after]
            if items or time.time() >= deadline:
                break
            time.sleep(0.05)
        return self._send(200, {"ok": True, "seq": STATE["seq"], "events": items})

def main():
    global DEV, TOKEN
    DEV = json.load(open(DEV_FILE, encoding="utf-8"))
    TOKEN = open(TOKEN_FILE, encoding="utf-8").read().strip()
    for did, d in DEV.items():
        DeviceStream(did, d).start()
    threading.Thread(target=push_worker, daemon=True).start()
    log("listen %d, devices=%d, push=%s" % (PORT, len(DEV), DEFAULT_PUSH))
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()

if __name__ == "__main__":
    main()