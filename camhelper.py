#!/usr/bin/env python3
"""Camera helper: one database of cameras, recorder channels and switch ports.

Runs as background threads inside the web admin when it is switched on in the
Cameras page. Read-only towards the network: it never restarts anything.

  cameras.db    what was found, plus history (SQLite)
  helper.json   settings and secrets, mode 600, never sent to the browser
"""
import hashlib, json, os, re, socket, sqlite3, ssl, subprocess, threading, time
import urllib.error, urllib.parse, urllib.request
import ipaddress
from concurrent.futures import ThreadPoolExecutor
import yaml
from flask import Blueprint, jsonify, render_template, request

BASE = os.environ.get("VW_DIR", "/opt/videowall")
DB_PATH = f"{BASE}/cameras.db"
SET_PATH = f"{BASE}/helper.json"
CONFIG_PATH = f"{BASE}/config.yml"

POLL = 60                  # seconds between reachability and UniFi checks
RECORDER_EVERY = 600       # recorder channel list
SCAN_EVERY = 6 * 3600      # network scan
QUALITY_EVERY = 24 * 3600  # stream measurements
FAILS_TO_OFFLINE = 3
CAM_PORTS = (554, 37777, 34567, 8000, 9000, 80, 443)
RECORDER_EVENTS = ("VideoLoss", "NetMonitorAbort", "NetAbort", "IPConflict", "MACConflict",
                   "StorageNotExist", "StorageFailure", "StorageLowSpace")

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices(
  id INTEGER PRIMARY KEY, mac TEXT UNIQUE, ip TEXT, name TEXT DEFAULT '', location TEXT DEFAULT '',
  notes TEXT DEFAULT '', vendor TEXT DEFAULT '', model TEXT DEFAULT '', firmware TEXT DEFAULT '',
  kind TEXT DEFAULT 'camera', ports TEXT DEFAULT '', sw_mac TEXT, sw_port INTEGER, sw_seen REAL,
  online INTEGER, fails INTEGER DEFAULT 0, first_seen REAL, last_seen REAL, changed REAL,
  login TEXT DEFAULT '', login_tried TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS channels(
  rec TEXT, ch INTEGER, name TEXT, ip TEXT, mac TEXT, model TEXT, vendor TEXT, firmware TEXT,
  enabled INTEGER, device_id INTEGER, videoloss INTEGER DEFAULT 0, updated REAL, PRIMARY KEY(rec,ch));
CREATE TABLE IF NOT EXISTS streams(
  rec TEXT, ch INTEGER, kind TEXT, ok INTEGER, codec TEXT, w INTEGER, h INTEGER, fps REAL, kbps INTEGER,
  gap REAL, checked REAL, PRIMARY KEY(rec,ch,kind));
CREATE TABLE IF NOT EXISTS switches(mac TEXT PRIMARY KEY, name TEXT, model TEXT, ip TEXT, online INTEGER, updated REAL);
CREATE TABLE IF NOT EXISTS ports(
  sw_mac TEXT, idx INTEGER, name TEXT, up INTEGER, speed INTEGER, poe INTEGER, poe_on INTEGER, poe_w REAL,
  rx INTEGER, tx INTEGER, rx_bps INTEGER, tx_bps INTEGER, last_rx REAL, last_mac TEXT, uplink INTEGER, macs INTEGER DEFAULT 0,
  updated REAL, PRIMARY KEY(sw_mac,idx));
CREATE TABLE IF NOT EXISTS history(ts REAL, device_id INTEGER, kind TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS history_dev ON history(device_id, ts);
"""

_db_lock = threading.RLock()
_set_lock = threading.Lock()
_wake = threading.Event()
_jobs = {"scan": False, "quality": False, "logins": False}
_status = {"unifi": "", "unifi_ok": None, "recorders": {}, "last_poll": 0, "last_scan": 0,
           "last_quality": 0, "busy": "", "error": ""}


# ── Storage ───────────────────────────────────────────────────────────────────
class Db:
    """with Db() as c: one locked transaction."""
    def __enter__(self):
        _db_lock.acquire()
        try:
            self.c = sqlite3.connect(DB_PATH, timeout=20)
            self.c.row_factory = sqlite3.Row
            return self.c
        except BaseException:
            _db_lock.release()
            raise

    def __exit__(self, et, ev, tb):
        try:
            self.c.rollback() if et else self.c.commit()
            self.c.close()
        finally:
            _db_lock.release()


def init_db():
    with Db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
    os.chmod(DB_PATH, 0o600)


DEFAULTS = {"enabled": False, "unifi_host": "", "unifi_site": "default", "unifi_key": "", "unifi_key_set": 0,
            "cam_user": "admin", "cam_pw": ["", "", ""], "subnets": "", "salt": ""}


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SET_PATH) as f:
            s.update(json.load(f))
    except FileNotFoundError:
        pass
    return s


def save_settings(s):
    s["salt"] = s.get("salt") or os.urandom(16).hex()
    with _set_lock:
        tmp = SET_PATH + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(s, f)
        os.replace(tmp, SET_PATH)


def log(c, dev, kind, text):
    c.execute("INSERT INTO history VALUES(?,?,?,?)", (time.time(), dev, kind, text))


def norm_mac(m):
    h = re.sub(r"[^0-9a-f]", "", (m or "").lower())
    if len(h) != 12 or h in ("0" * 12, "f" * 12):
        return None
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


def upsert(c, ip, mac=None, trust_mac=True, create=True, **info):
    """Find the device by MAC, else by IP, and update it. Returns its id.
    trust_mac=False: the MAC comes from a recorder's saved settings, which can be old."""
    now = time.time()
    mac = norm_mac(mac)
    by_ip = c.execute("SELECT * FROM devices WHERE ip=?", (ip,)).fetchone() if ip else None
    if mac and not trust_mac and by_ip and by_ip["mac"]:
        mac = by_ip["mac"]
    row = c.execute("SELECT * FROM devices WHERE mac=?", (mac,)).fetchone() if mac else None
    if row is None and by_ip is not None and (not mac or not by_ip["mac"]):
        row = by_ip
        if mac:
            c.execute("UPDATE devices SET mac=? WHERE id=?", (mac, row["id"]))
    if row is None:
        if not create:
            return None
        if by_ip is not None:  # another device has taken over this address
            c.execute("UPDATE devices SET ip=NULL WHERE id=?", (by_ip["id"],))
            log(c, by_ip["id"], "ip", f"Address {ip} is now used by another device ({mac})")
        dev = c.execute("INSERT INTO devices(mac,ip,first_seen) VALUES(?,?,?)", (mac, ip, now)).lastrowid
        log(c, dev, "new", f"First seen at {ip or 'unknown address'}")
    else:
        dev = row["id"]
        if ip and row["ip"] != ip and (trust_mac or not row["ip"]):
            if by_ip is not None and by_ip["id"] != dev:
                if by_ip["mac"] is None:  # same camera, found by address before its MAC was known
                    for k in ("name", "location", "notes"):
                        if by_ip[k] and not row[k]:
                            c.execute(f"UPDATE devices SET {k}=? WHERE id=?", (by_ip[k], dev))
                    c.execute("UPDATE channels SET device_id=? WHERE device_id=?", (dev, by_ip["id"]))
                    c.execute("UPDATE history SET device_id=? WHERE device_id=?", (dev, by_ip["id"]))
                    c.execute("DELETE FROM devices WHERE id=?", (by_ip["id"],))
                else:
                    c.execute("UPDATE devices SET ip=NULL WHERE id=?", (by_ip["id"],))
                    log(c, by_ip["id"], "ip", f"Address {ip} is now used by another device ({mac})")
            if row["ip"]:
                log(c, dev, "ip", f"Address changed from {row['ip']} to {ip}")
            c.execute("UPDATE devices SET ip=? WHERE id=?", (ip, dev))
    for k, v in info.items():
        if v not in (None, ""):
            c.execute(f"UPDATE devices SET {k}=? WHERE id=?", (v, dev))
    return dev


# ── Recorders (Dahua) ─────────────────────────────────────────────────────────
def load_wall_config():
    try:
        with open(CONFIG_PATH) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def recorders():
    """{host: (user, password)} from the cameras already set up on the video wall."""
    seen, count = {}, {}
    for cam in load_wall_config().get("cameras") or []:
        u = urllib.parse.urlsplit(cam.get("url", ""))
        if u.hostname and "realmonitor" in u.path:
            seen.setdefault(u.hostname, (urllib.parse.unquote(u.username or ""), urllib.parse.unquote(u.password or "")))
            m = re.search(r"channel=(\d+)", u.query)
            count[u.hostname] = max(count.get(u.hostname, 0), int(m.group(1)) if m else 1)
    return {h: v for h, v in seen.items() if count[h] > 1}


def dahua_open(host, cred, path, timeout=15):
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, f"http://{host}/", *cred)
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPDigestAuthHandler(pm))
    return op.open(f"http://{host}/cgi-bin/{path}", timeout=timeout)


def dahua_get(host, cred, path):
    with dahua_open(host, cred, path) as r:
        return r.read().decode("utf-8", "replace")


def parse_channels(text):
    """getCameraAll -> {channel number from 1: fields}. Logins in the answer are dropped here."""
    want = {"DeviceInfo.Address": "ip", "DeviceInfo.Mac": "mac", "DeviceInfo.DeviceType": "model",
            "DeviceInfo.Vendor": "vendor", "DeviceInfo.ProtocolType": "proto", "DeviceInfo.Version": "firmware",
            "DeviceInfo.SoftwareVersion": "firmware", "Enable": "enabled", "UniqueChannel": "n", "Type": "type"}
    out = {}
    for line in text.splitlines():
        m = re.match(r"camera\[(\d+)\]\.([\w.]+)=(.*)", line.strip())
        if m and m.group(2) in want:
            out.setdefault(int(m.group(1)), {})[want[m.group(2)]] = m.group(3).strip()
    return {int(v.get("n") or k) + 1: v for k, v in out.items()}


def poll_recorder(host, cred):
    chans = parse_channels(dahua_get(host, cred, "LogicDeviceManager.cgi?action=getCameraAll"))
    titles = dict((int(a) + 1, b.strip()) for a, b in re.findall(
        r"ChannelTitle\[(\d+)\]\.Name=(.*)", dahua_get(host, cred, "configManager.cgi?action=getConfig&name=ChannelTitle")))
    now = time.time()
    with Db() as c:
        upsert(c, host, kind="recorder", name="" if c.execute(
            "SELECT 1 FROM devices WHERE ip=? AND name!=''", (host,)).fetchone() else f"Recorder {host}", vendor="Dahua")
        for ch, v in chans.items():
            ip = v.get("ip", "")
            if v.get("enabled") == "false" or not re.match(r"^\d+\.\d+\.\d+\.\d+$", ip) or ip in ("0.0.0.0", "192.168.0.0"):
                c.execute("DELETE FROM channels WHERE rec=? AND ch=?", (host, ch))
                continue
            title = titles.get(ch, "")
            generic = re.fullmatch(r"(ipc|channel ?\d+|cam(era)? ?\d*|)", title.strip(), re.I)
            vendor = v.get("vendor") or ("Dahua" if v.get("proto") in ("Private", "Dahua2", "Dahua3") else "")
            dev = upsert(c, ip, v.get("mac"), trust_mac=False, model=v.get("model"), firmware=v.get("firmware"), vendor=vendor)
            old = c.execute("SELECT * FROM channels WHERE rec=? AND ch=?", (host, ch)).fetchone()
            if old and old["ip"] != ip:
                log(c, dev, "recorder", f"{host} channel {ch} changed from {old['ip']} to {ip}")
            c.execute("INSERT INTO channels(rec,ch,name,ip,mac,model,vendor,firmware,enabled,device_id,updated) "
                      "VALUES(?,?,?,?,?,?,?,?,1,?,?) ON CONFLICT(rec,ch) DO UPDATE SET name=excluded.name, ip=excluded.ip,"
                      "mac=excluded.mac, model=excluded.model, vendor=excluded.vendor, firmware=excluded.firmware,"
                      "device_id=excluded.device_id, updated=excluded.updated",
                      (host, ch, title, ip, norm_mac(v.get("mac")), v.get("model"), vendor, v.get("firmware"), dev, now))
            if not generic:
                c.execute("UPDATE devices SET name=? WHERE id=? AND name=''", (title, dev))
        c.execute("DELETE FROM channels WHERE rec=? AND updated<?", (host, now - 86400))


def poll_videoloss(host, cred):
    text = dahua_get(host, cred, "eventManager.cgi?action=getEventIndexes&code=VideoLoss")
    lost = {int(x) + 1 for x in re.findall(r"channels\[\d+\]=(\d+)", text)}
    with Db() as c:
        for r in c.execute("SELECT ch,videoloss FROM channels WHERE rec=?", (host,)).fetchall():
            if bool(r["videoloss"]) != (r["ch"] in lost):
                c.execute("UPDATE channels SET videoloss=? WHERE rec=? AND ch=?", (int(r["ch"] in lost), host, r["ch"]))


def recorder_events(host):
    """Stay subscribed to the recorder's events and write the useful ones to the history."""
    while True:
        cred = recorders().get(host)
        if not cred or not load_settings()["enabled"]:
            time.sleep(60)
            continue
        try:
            codes = ",".join(RECORDER_EVENTS)
            with dahua_open(host, cred, f"eventManager.cgi?action=attach&codes=[{codes}]&heartbeat=20", timeout=60) as r:
                while load_settings()["enabled"]:
                    raw = r.readline()
                    if not raw:
                        break
                    m = re.match(r"Code=(\w+);action=(\w+);index=(\d+)", raw.decode("utf-8", "replace").strip())
                    if not m or m.group(1) not in RECORDER_EVENTS:
                        continue
                    code, action, ch = m.group(1), m.group(2), int(m.group(3)) + 1
                    with Db() as c:
                        per_channel = code in ("VideoLoss", "NetMonitorAbort")
                        row = c.execute("SELECT device_id FROM channels WHERE rec=? AND ch=?", (host, ch)).fetchone() if per_channel else None
                        dev = row["device_id"] if row else (c.execute("SELECT id FROM devices WHERE ip=?", (host,)).fetchone() or [None])[0]
                        word = {"Start": "started", "Stop": "ended"}.get(action, action)
                        log(c, dev, "recorder", f"{host}{f' channel {ch}' if per_channel else ''}: {code} {word}")
                        if code == "VideoLoss" and action in ("Start", "Stop"):
                            c.execute("UPDATE channels SET videoloss=? WHERE rec=? AND ch=?", (int(action == "Start"), host, ch))
        except Exception as e:
            _status["recorders"][host] = f"event feed: {type(e).__name__}"
        time.sleep(30)


# ── UniFi ─────────────────────────────────────────────────────────────────────
class UnifiError(Exception):
    pass


def unifi_get(s, path):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False          # UniFi gateways use their own certificate
    ctx.verify_mode = ssl.CERT_NONE
    scheme = "" if s["unifi_host"].startswith("http") else "https://"
    req = urllib.request.Request(f"{scheme}{s['unifi_host'].rstrip('/')}/proxy/network/api/s/{urllib.parse.quote(s['unifi_site'] or 'default')}/{path}",
                                 headers={"X-API-KEY": s["unifi_key"], "Accept": "application/json"})

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a):
            return None                 # never carry the key to another address
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx), NoRedirect)
    try:
        with op.open(req, timeout=20) as r:
            return json.loads(r.read())["data"]
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise UnifiError("UniFi refused the API key. Create a fresh one and paste it in Settings.")
        raise UnifiError(f"UniFi answered with error {e.code}.")
    except (KeyError, ValueError):
        raise UnifiError("UniFi sent an answer this app does not understand.")
    except OSError as e:
        raise UnifiError(f"Cannot reach UniFi at {s['unifi_host']} ({getattr(e, 'reason', e)}).")


def poll_unifi(s):
    devs = unifi_get(s, "stat/device")
    active = unifi_get(s, "stat/sta")
    try:
        known = unifi_get(s, "stat/alluser?type=all&within=8760")
    except UnifiError:
        known = []
    store_unifi(devs, active, known)


def store_unifi(devs, active, known):
    now = time.time()
    with Db() as c:
        infra = {norm_mac(d.get("mac")) for d in devs}
        wired = {}
        for u in active:
            if u.get("is_wired") and norm_mac(u.get("sw_mac")) and u.get("sw_port"):
                wired.setdefault((norm_mac(u["sw_mac"]), int(u["sw_port"])), set()).add(norm_mac(u.get("mac")))
        for d in devs:
            sw = norm_mac(d.get("mac"))
            if not sw or not d.get("port_table"):
                continue
            c.execute("INSERT OR REPLACE INTO switches VALUES(?,?,?,?,?,?)",
                      (sw, d.get("name") or d.get("model") or sw, d.get("model"), d.get("ip"), int(d.get("state") == 1), now))
            for p in d["port_table"]:
                idx = p.get("port_idx")
                if idx is None:
                    continue
                old = c.execute("SELECT * FROM ports WHERE sw_mac=? AND idx=?", (sw, idx)).fetchone()
                rx, tx = int(p.get("rx_bytes") or 0), int(p.get("tx_bytes") or 0)
                rxb = txb = 0
                last_rx = old["last_rx"] if old else None
                if old and now > old["updated"]:
                    dt = now - old["updated"]
                    rxb, txb = max(0, int((rx - old["rx"]) * 8 / dt)), max(0, int((tx - old["tx"]) * 8 / dt))
                    if rx > old["rx"]:
                        last_rx = now
                lc = p.get("last_connection") or {}
                last_mac = norm_mac(lc.get("mac")) or (old["last_mac"] if old else None)
                c.execute("INSERT OR REPLACE INTO ports VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (sw, idx, p.get("name") or f"Port {idx}", int(bool(p.get("up"))), p.get("speed") or 0,
                           int(bool(p.get("port_poe"))), int(p.get("poe_mode") not in (None, "off")), float(p.get("poe_power") or 0),
                           rx, tx, rxb, txb, last_rx, last_mac, int(bool(p.get("is_uplink"))), len(wired.get((sw, idx), ())), now))
        for u in active:
            mac, ip = norm_mac(u.get("mac")), u.get("ip") or u.get("last_ip")
            if not mac or mac in infra or not ip:
                continue
            # only cameras we already know, by address or MAC; other clients are not our business
            if c.execute("SELECT 1 FROM devices WHERE mac=? OR (ip=? AND mac IS NULL)", (mac, ip)).fetchone() is None \
                    and not c.execute("SELECT 1 FROM channels WHERE ip=?", (ip,)).fetchone() \
                    and not c.execute("SELECT 1 FROM devices WHERE ip=?", (ip,)).fetchone():
                continue
            dev = upsert(c, ip, mac)
            _fill_unifi(c, dev, u)
            if u.get("is_wired"):
                set_port(c, dev, norm_mac(u.get("sw_mac")), u.get("sw_port"), now)
        # cameras that are down right now: UniFi still remembers where they were
        macs = {r["mac"] for r in c.execute("SELECT mac FROM devices WHERE mac IS NOT NULL")}
        for u in known:
            mac = norm_mac(u.get("mac"))
            ip = u.get("last_ip") or u.get("fixed_ip")
            if not mac or mac in infra:
                continue
            row = c.execute("SELECT * FROM devices WHERE mac=?", (mac,)).fetchone()
            if row is None and ip:
                row = c.execute("SELECT * FROM devices WHERE ip=? AND mac IS NULL", (ip,)).fetchone()
                if row is not None and mac not in macs:
                    c.execute("UPDATE devices SET mac=? WHERE id=?", (mac, row["id"]))
                    macs.add(mac)
            if row is None:
                continue
            _fill_unifi(c, row["id"], u)
            if not row["sw_mac"]:
                set_port(c, row["id"], norm_mac(u.get("last_uplink_mac")), u.get("last_uplink_remote_port"), u.get("last_seen"))
        for r in c.execute("SELECT d.id, p.sw_mac, p.idx FROM devices d JOIN ports p ON p.last_mac=d.mac "
                           "WHERE d.sw_mac IS NULL AND p.uplink=0").fetchall():
            set_port(c, r["id"], r["sw_mac"], r["idx"], None)


def _fill_unifi(c, dev, u):
    r = c.execute("SELECT name,vendor FROM devices WHERE id=?", (dev,)).fetchone()
    if not r["name"] and u.get("name"):
        c.execute("UPDATE devices SET name=? WHERE id=?", (u["name"], dev))
    if not r["vendor"] and u.get("oui"):
        c.execute("UPDATE devices SET vendor=? WHERE id=?", (u["oui"], dev))


def set_port(c, dev, sw, port, seen):
    if not sw or not port or not c.execute("SELECT 1 FROM switches WHERE mac=?", (sw,)).fetchone():
        return
    port = int(port)
    r = c.execute("SELECT sw_mac,sw_port FROM devices WHERE id=?", (dev,)).fetchone()
    if (r["sw_mac"], r["sw_port"]) != (sw, port):
        name = c.execute("SELECT name FROM switches WHERE mac=?", (sw,)).fetchone()["name"]
        log(c, dev, "port", f"{'Moved to' if r['sw_mac'] else 'Connected to'} {name} port {port}")
    c.execute("UPDATE devices SET sw_mac=?, sw_port=?, sw_seen=COALESCE(?,sw_seen) WHERE id=?", (sw, port, seen, dev))


# ── Reachability and scan ─────────────────────────────────────────────────────
def answers(ip, ports):
    for p in ports:
        try:
            with socket.create_connection((ip, p), timeout=2):
                return True
        except ConnectionRefusedError:
            return True            # the device is there, only that port is closed
        except OSError:
            continue
    return subprocess.run(["ping", "-c1", "-W1", ip], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def poll_reachability():
    with Db() as c:
        rows = [dict(r) for r in c.execute("SELECT id,ip,ports FROM devices WHERE ip IS NOT NULL")]

    def one(r):
        known = [int(x) for x in r["ports"].split(",") if x]
        return r["id"], answers(r["ip"], known[:3] or (554, 80))
    with ThreadPoolExecutor(16) as ex:
        res = list(ex.map(one, rows))
    store_reachability(res)


def store_reachability(res):
    now = time.time()
    with Db() as c:
        for dev, ok in res:
            r = c.execute("SELECT online,fails,changed FROM devices WHERE id=?", (dev,)).fetchone()
            if r is None:
                continue
            if ok:
                if r["online"] == 0:
                    log(c, dev, "online", "Back online" + (f" after {span(now - r['changed'])}" if r["changed"] else ""))
                c.execute("UPDATE devices SET online=1, fails=0, last_seen=?, changed=CASE WHEN online=1 THEN changed ELSE ? END WHERE id=?",
                          (now, now, dev))
            else:
                f = r["fails"] + 1
                c.execute("UPDATE devices SET fails=? WHERE id=?", (f, dev))
                if f >= FAILS_TO_OFFLINE and r["online"] != 0:
                    c.execute("UPDATE devices SET online=0, changed=? WHERE id=?", (now, dev))
                    log(c, dev, "offline", "Stopped answering on the network")


def span(sec):
    sec = int(sec)
    for n, u in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if sec >= n:
            return f"{sec // n} {u}{'s' if sec // n != 1 else ''}"
    return "less than a minute"


def scan_nets(s):
    nets = [x for x in re.split(r"[,\s]+", s.get("subnets", "")) if x]
    return nets or sorted({str(ipaddress.ip_network(h + "/24", strict=False)) for h in recorders() if re.match(r"^[\d.]+$", h)})


def guess_vendor(ports):
    if 37777 in ports:
        return "Dahua"
    if 9000 in ports and 554 in ports:
        return "Reolink"
    return ""


def scan(s):
    for net in scan_nets(s):
        out = subprocess.run(["nmap", "-n", "-T3", "--open", "-p", ",".join(map(str, CAM_PORTS)), "-oG", "-", net],
                             capture_output=True, text=True, timeout=900).stdout
        with Db() as c:
            for line in out.splitlines():
                m = re.match(r"Host: ([\d.]+) .*Ports: (.*)", line)
                if not m:
                    continue
                ip, ports = m.group(1), [int(x) for x in re.findall(r"(\d+)/open/", m.group(2))]
                known = c.execute("SELECT * FROM devices WHERE ip=?", (ip,)).fetchone()
                if not known and not ({554, 37777, 34567, 9000} & set(ports)):
                    continue       # printers, switches and so on
                dev = upsert(c, ip)
                c.execute("UPDATE devices SET ports=? WHERE id=?", (",".join(map(str, ports)), dev))
                if known is None or not known["vendor"]:
                    c.execute("UPDATE devices SET vendor=? WHERE id=?", (guess_vendor(ports), dev))
    _status["last_scan"] = time.time()


# ── Stream quality (through the recorder, one stream at a time) ───────────────
def measure(url, secs=8):
    """Read a stream for a few seconds: codec, size, real frame rate, bitrate and longest gap."""
    try:
        r = subprocess.run(["ffprobe", "-v", "quiet", "-rtsp_transport", "tcp", "-select_streams", "v:0",
                            "-show_entries", "stream=codec_name,width,height", "-of", "json", url],
                           capture_output=True, text=True, timeout=20)
        st = json.loads(r.stdout or "{}").get("streams") or []
    except (subprocess.TimeoutExpired, ValueError):
        st = []
    if not st:
        return {"ok": 0}
    p = subprocess.Popen(["ffmpeg", "-v", "quiet", "-rtsp_transport", "tcp", "-i", url, "-map", "0:v:0", "-c", "copy",
                          "-flush_packets", "1", "-f", "framecrc", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    kill = threading.Timer(secs + 15, p.kill)
    kill.start()
    pk = []
    try:
        for line in p.stdout:
            if line.startswith("#"):
                continue
            pk.append((time.time(), int(line.split(",")[4])))
            if pk[-1][0] - pk[0][0] > secs:
                break
    except (ValueError, IndexError):
        pass
    finally:
        kill.cancel()
        p.kill()
        p.wait()
    pk = [x for x in pk if x[0] - pk[0][0] > 1.5]   # a recorder starts with a burst of old frames
    if len(pk) < 5 or pk[-1][0] - pk[0][0] < 1:
        return {"ok": 0}
    at, size = [x[0] for x in pk], sum(x[1] for x in pk[1:])
    d = at[-1] - at[0]
    return {"ok": 1, "codec": st[0].get("codec_name"), "w": st[0].get("width"), "h": st[0].get("height"),
            "fps": round((len(at) - 1) / d, 1), "kbps": int(size * 8 / 1000 / d), "gap": round(max(b - a for a, b in zip(at, at[1:])), 2)}


def quality():
    recs = recorders()
    with Db() as c:
        rows = [dict(r) for r in c.execute("SELECT rec,ch,device_id FROM channels ORDER BY rec,ch")]
    for n, r in enumerate(rows):
        if r["rec"] not in recs or not load_settings()["enabled"]:
            continue
        _status["busy"] = f"Measuring streams: {n + 1} of {len(rows)}"
        u, p = (urllib.parse.quote(x, safe="") for x in recs[r["rec"]])
        for kind, sub in (("main", 0), ("sub", 1)):
            q = measure(f"rtsp://{u}:{p}@{r['rec']}:554/cam/realmonitor?channel={r['ch']}&subtype={sub}")
            with Db() as c:
                old = c.execute("SELECT ok FROM streams WHERE rec=? AND ch=? AND kind=?", (r["rec"], r["ch"], kind)).fetchone()
                if old and old["ok"] != q["ok"]:
                    log(c, r["device_id"], "stream", f"{r['rec']} channel {r['ch']}: {kind} stream {'works again' if q['ok'] else 'stopped sending video'}")
                c.execute("INSERT OR REPLACE INTO streams VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (r["rec"], r["ch"], kind, q["ok"], q.get("codec"), q.get("w"), q.get("h"), q.get("fps"), q.get("kbps"), q.get("gap"), time.time()))
    _status["last_quality"] = time.time()


# ── Camera logins: each saved password is tried once per camera ───────────────
def rtsp_login(ip, user, pw, timeout=6):
    """True accepted, False refused, None no usable answer. Digest or Basic over RTSP."""
    uri = f"rtsp://{ip}:554/cam/realmonitor?channel=1&subtype=1"

    def ask(sock, n, auth=""):
        sock.sendall(f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: {n}\r\nAccept: application/sdp\r\n{auth}\r\n".encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = sock.recv(4096)
            if not d:
                break
            buf += d
        t = buf.decode("utf-8", "replace")
        m = re.match(r"RTSP/1\.\d (\d+)", t)
        return (int(m.group(1)) if m else 0), t
    try:
        with socket.create_connection((ip, 554), timeout=timeout) as sk:
            sk.settimeout(timeout)
            code, t = ask(sk, 1)
            if code != 401:
                return None
            md5 = lambda x: hashlib.md5(x.encode()).hexdigest()
            m = re.search(r"WWW-Authenticate: *Digest (.*)", t, re.I)
            if m:
                f = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
                ha = md5(":".join((md5(f"{user}:{f.get('realm', '')}:{pw}"), f.get("nonce", ""), md5("DESCRIBE:" + uri))))
                auth = f'Authorization: Digest username="{user}", realm="{f.get("realm", "")}", nonce="{f.get("nonce", "")}", uri="{uri}", response="{ha}"\r\n'
            else:
                import base64
                auth = "Authorization: Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode() + "\r\n"
            code, _ = ask(sk, 2, auth)
            return False if code == 401 else (True if code in (200, 404, 400, 454, 415, 503) else None)
    except OSError:
        return None


def try_logins(s):
    pws = [(i + 1, p) for i, p in enumerate(s["cam_pw"]) if p]
    tag = lambda p: hashlib.sha256(f"{s['cam_user']}\0{p}\0{s['salt']}".encode()).hexdigest()[:10]
    with Db() as c:
        rows = [dict(r) for r in c.execute("SELECT id,ip,login,login_tried FROM devices WHERE online=1 AND kind='camera' AND ip IS NOT NULL")]
    for n, r in enumerate(rows):
        _status["busy"] = f"Trying camera passwords: {n + 1} of {len(rows)}"
        tried = [x for x in r["login_tried"].split(",") if x]
        if r["login"].startswith("ok"):
            slot = int(r["login"][3:] or 0)
            if any(i == slot and tag(p) in tried for i, p in pws):
                continue           # still the password that worked
        result = "refused" if tried else ""
        for slot, p in pws:
            if tag(p) in tried:
                continue           # never repeat a refused password: cameras lock after a few
            ok = rtsp_login(r["ip"], s["cam_user"], p)
            if ok is None:
                result = result or "unknown"
                break
            tried.append(tag(p))
            if ok:
                result = f"ok:{slot}"
                break
            result = "refused"
            time.sleep(2)
        with Db() as c:
            c.execute("UPDATE devices SET login=?, login_tried=? WHERE id=?", (result, ",".join(tried[-12:]), r["id"]))


# ── Main loop ─────────────────────────────────────────────────────────────────
def guarded(name, fn, *a):
    try:
        fn(*a)
        return True
    except Exception as e:
        _status["error"] = f"{name}: {e if isinstance(e, UnifiError) else type(e).__name__}"
        return False


def loop():
    last_rec, feeds = 0, set()
    while True:
        s = load_settings()
        if not s["enabled"]:
            _wake.wait(15)
            _wake.clear()
            continue
        _status["error"] = ""
        recs = recorders()
        for h in set(recs) - feeds:
            feeds.add(h)
            threading.Thread(target=recorder_events, args=(h,), daemon=True).start()
        if time.time() - last_rec > RECORDER_EVERY:
            for h, cred in recs.items():
                try:
                    poll_recorder(h, cred)
                    _status["recorders"][h] = "ok"
                except Exception as e:
                    _status["recorders"][h] = f"no answer ({type(e).__name__})"
            last_rec = time.time()
        for h, cred in recs.items():
            try:
                poll_videoloss(h, cred)
            except Exception:
                pass
        if s["unifi_host"] and s["unifi_key"]:
            try:
                poll_unifi(s)
                _status.update(unifi="Connected", unifi_ok=True)
            except UnifiError as e:
                _status.update(unifi=str(e), unifi_ok=False)
            except Exception as e:
                _status.update(unifi=f"Unexpected UniFi data ({type(e).__name__})", unifi_ok=False)
        else:
            _status.update(unifi="No API key yet. Add it in Settings.", unifi_ok=None)
        guarded("Reachability", poll_reachability)
        _status["last_poll"] = time.time()
        _wake.wait(POLL)
        _wake.clear()


def job_loop():
    """Slow work, one thing at a time, apart from the 60-second checks."""
    start = time.time()
    while True:
        time.sleep(3)
        s = load_settings()
        if not s["enabled"]:
            continue
        if _jobs["scan"] or time.time() - _status["last_scan"] > SCAN_EVERY:
            _jobs["scan"] = False
            _status["busy"] = "Scanning the network for cameras"
            if not guarded("Network scan", scan, s):
                _status["last_scan"] = time.time()
        if _jobs["logins"]:
            _jobs["logins"] = False
            guarded("Camera passwords", try_logins, s)
        if _jobs["quality"] or (time.time() - last_quality() > QUALITY_EVERY and time.time() - start > 120):
            _jobs["quality"] = False
            guarded("Stream check", quality)
            _status["last_quality"] = time.time()
        _status["busy"] = ""


def last_quality():
    if not _status["last_quality"]:
        with Db() as c:
            _status["last_quality"] = c.execute("SELECT MAX(checked) FROM streams").fetchone()[0] or 0
    return _status["last_quality"]


def prune_loop():
    while True:
        with Db() as c:
            c.execute("DELETE FROM history WHERE ts<?", (time.time() - 400 * 86400,))
        time.sleep(86400)


def start():
    init_db()
    for fn in (loop, job_loop, prune_loop):
        threading.Thread(target=fn, daemon=True).start()


def wipe():
    """Factory reset: forget this site's cameras and secrets."""
    for p in (SET_PATH, DB_PATH, DB_PATH + "-wal", DB_PATH + "-shm"):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
    init_db()


# ── What is wrong, in plain words ─────────────────────────────────────────────
def diagnose(d, port, sw, other, streams, loss):
    """(level, sentence) for a device. level: ok, warn, down, unknown."""
    if d["online"] is None:
        return "unknown", "Not checked yet."
    where = f"{sw['name']} port {port['idx']}" if port and sw else ""
    if d["online"]:
        bad = [k for k, ok in streams.items() if not ok]
        if loss:
            return "warn", "On the network, but the recorder reports video loss. Check the camera's login on the recorder."
        if len(bad) == 2:
            return "warn", "On the network, but the recorder gets no video from it."
        if bad == ["sub"]:
            return "warn", "Working, but its small (sub) stream sends no video. Check that stream in the camera's settings."
        if bad == ["main"]:
            return "warn", "Working, but its main stream sends no video."
        return "ok", "Working."
    if not where:
        return "down", "Offline, and its switch port is not known yet. The port is learned from UniFi."
    if not sw["online"]:
        return "down", f"The switch {sw['name']} itself is offline. Check the switch first."
    if other:
        return "down", f"Another device is now on {where}: {other}. This camera was probably unplugged or moved."
    watts = f"{port['poe_w']:.1f} W"
    if port["up"] and port["rx_bps"] > 200000:
        return "down", f"{where} is linked and busy, but the camera does not answer at its address. Its IP address may have changed."
    if port["up"]:
        return "down", f"{where} is linked{f' and giving {watts}' if port['poe_w'] > 0.3 else ''}, but the camera is not answering. It is probably frozen: restarting the port may bring it back."
    if port["poe_w"] > 0.3:
        return "down", f"{where} gives power ({watts}) but has no network link. Suspect the cable, the connector or the camera."
    if port["poe"] and not port["poe_on"]:
        return "down", f"PoE power is switched off on {where}."
    if port["poe"]:
        return "down", f"Nothing is drawing power on {where}. The camera is unplugged, the cable is broken, or the camera is dead."
    return "down", f"No link on {where}. The camera is unplugged or has lost power (this port gives no PoE)."


def inventory():
    with Db() as c:
        devs = [dict(r) for r in c.execute("SELECT * FROM devices")]
        chans = [dict(r) for r in c.execute("SELECT rec,ch,name,ip,device_id,videoloss FROM channels ORDER BY rec,ch")]
        streams = {}
        for r in c.execute("SELECT * FROM streams"):
            streams.setdefault((r["rec"], r["ch"]), {})[r["kind"]] = dict(r)
        sws = {r["mac"]: dict(r) for r in c.execute("SELECT * FROM switches")}
        ports = {(r["sw_mac"], r["idx"]): dict(r) for r in c.execute("SELECT * FROM ports")}
    at_port = {}
    for d in devs:
        if d["sw_mac"]:
            at_port.setdefault((d["sw_mac"], d["sw_port"]), []).append(d)
    by_dev = {}
    for ch in chans:
        by_dev.setdefault(ch["device_id"], []).append(ch)
    out = []
    for d in devs:
        key = (d["sw_mac"], d["sw_port"])
        port, sw = ports.get(key), sws.get(d["sw_mac"])
        mine = by_dev.get(d["id"], [])
        st = {}
        for ch in mine:
            for k, v in streams.get((ch["rec"], ch["ch"]), {}).items():
                st[k] = bool(v["ok"]) or st.get(k, False)
            ch["streams"] = [{k: v[k] for k in ("kind", "ok", "codec", "w", "h", "fps", "kbps", "gap", "checked")}
                             for v in streams.get((ch["rec"], ch["ch"]), {}).values()]
        others = [o for o in at_port.get(key, []) if o["id"] != d["id"]]
        live = next((o for o in others if o["online"]), None)
        level, why = diagnose(d, port, sw, (live["name"] or live["ip"] or live["mac"]) if live else "", st, any(x["videoloss"] for x in mine))
        out.append({k: d[k] for k in ("id", "mac", "ip", "name", "location", "notes", "vendor", "model", "firmware", "kind",
                                      "online", "last_seen", "changed", "first_seen", "login")} |
                   {"channels": mine, "level": level, "why": why, "sw_seen": d["sw_seen"],
                    "port": port and {"switch": sw["name"] if sw else "?", "switch_online": bool(sw and sw["online"]), "shared": port["macs"] > 1,
                                      **{k: port[k] for k in ("idx", "name", "up", "speed", "poe", "poe_on", "poe_w", "rx_bps", "tx_bps", "last_rx", "updated")}}})
    plist = []
    for (m, i), p in sorted(ports.items(), key=lambda x: (sws.get(x[0][0], {}).get("name", ""), x[0][1])):
        plist.append({k: p[k] for k in ("idx", "name", "up", "speed", "poe", "poe_on", "poe_w", "rx_bps", "tx_bps", "last_rx", "uplink", "macs")} |
                     {"switch": sws.get(m, {}).get("name", "?"), "devices": [{"id": d["id"], "name": d["name"] or d["ip"] or d["mac"], "online": d["online"]} for d in at_port.get((m, i), [])]})
    return out, plist


# ── Web ───────────────────────────────────────────────────────────────────────
def public_settings():
    s = load_settings()
    return {"enabled": s["enabled"], "unifi_host": s["unifi_host"], "unifi_site": s["unifi_site"], "has_key": bool(s["unifi_key"]),
            "key_set": s["unifi_key_set"], "cam_user": s["cam_user"], "has_pw": [bool(x) for x in s["cam_pw"]], "subnets": s["subnets"],
            "subnets_auto": ", ".join(scan_nets(dict(s, subnets="")))}


def valid_net(x):
    try:
        n = ipaddress.ip_network(x, strict=False)
    except ValueError:
        return False
    return n.version == 4 and n.is_private and n.prefixlen >= 22


def register(app, login_required):
    bp = Blueprint("camhelper", __name__)

    def json_body():
        # a JSON body cannot be sent by a plain form on another website
        return request.get_json(silent=True) if request.is_json else None

    @bp.route("/cameras")
    @login_required
    def page():
        return render_template("cameras.html", hostname=socket.gethostname())

    @bp.route("/api/cameras")
    @login_required
    def data():
        devs, ports = inventory()
        return jsonify({"now": time.time(), "devices": devs, "ports": ports, "status": _status, "settings": public_settings()})

    @bp.route("/api/cameras/<int:dev>/history")
    @login_required
    def hist(dev):
        with Db() as c:
            return jsonify([dict(r) for r in c.execute("SELECT ts,kind,text FROM history WHERE device_id=? ORDER BY ts DESC LIMIT 100", (dev,))])

    @bp.route("/api/cameras/<int:dev>", methods=["POST"])
    @login_required
    def edit(dev):
        b = json_body()
        if not isinstance(b, dict):
            return jsonify({"ok": False, "msg": "Bad request"}), 400
        with Db() as c:
            for k, n in (("name", 80), ("location", 120), ("notes", 1000)):
                if k in b:
                    c.execute(f"UPDATE devices SET {k}=? WHERE id=?", (str(b[k]).strip()[:n], dev))
        return jsonify({"ok": True})

    @bp.route("/api/cameras/run", methods=["POST"])
    @login_required
    def run():
        b = json_body() or {}
        if b.get("job") not in _jobs:
            return jsonify({"ok": False, "msg": "Unknown job"}), 400
        s = load_settings()
        if not s["enabled"]:
            return jsonify({"ok": False, "msg": "Turn the camera helper on in Settings first."}), 400
        if b["job"] == "logins" and not any(s["cam_pw"]):
            return jsonify({"ok": False, "msg": "Save at least one camera password in Settings first."}), 400
        _jobs[b["job"]] = True
        return jsonify({"ok": True})

    @bp.route("/api/cameras/settings", methods=["POST"])
    @login_required
    def settings():
        b = json_body()
        if not isinstance(b, dict):
            return jsonify({"ok": False, "msg": "Bad request"}), 400
        s = load_settings()
        host = str(b.get("unifi_host", s["unifi_host"])).strip()
        if host and not re.fullmatch(r"(https://)?[A-Za-z0-9.\-]+(:\d+)?/?", host):
            return jsonify({"ok": False, "msg": "The UniFi address should look like 192.168.1.1"}), 400
        nets = str(b.get("subnets", s["subnets"])).strip()
        if not all(valid_net(x) for x in re.split(r"[,\s]+", nets) if x):
            return jsonify({"ok": False, "msg": "Networks should look like 192.168.3.0/24"}), 400
        if host != s["unifi_host"] and s["unifi_host"] and not b.get("unifi_key"):
            s["unifi_key"], s["unifi_key_set"] = "", 0   # a key only ever goes to the address it was saved for
        s.update(unifi_host=host, subnets=nets, enabled=bool(b.get("enabled", s["enabled"])),
                 unifi_site=re.sub(r"[^\w\-]", "", str(b.get("unifi_site") or "default")) or "default",
                 cam_user=str(b.get("cam_user") or "admin").strip()[:60])
        key = str(b.get("unifi_key") or "").strip()
        if key:
            if not re.fullmatch(r"[\x21-\x7e]{16,200}", key):
                return jsonify({"ok": False, "msg": "That does not look like an API key."}), 400
            s["unifi_key"], s["unifi_key_set"] = key, time.time()
        for i, p in enumerate((b.get("cam_pw") or [])[:3]):
            if p:
                s["cam_pw"][i] = str(p)[:120]
        for i in b.get("clear_pw") or []:
            if i in (0, 1, 2):
                s["cam_pw"][i] = ""
        if b.get("clear_key"):
            s["unifi_key"], s["unifi_key_set"] = "", 0
        save_settings(s)
        _wake.set()
        return jsonify({"ok": True, "settings": public_settings()})

    @bp.route("/api/cameras/unifi-test", methods=["POST"])
    @login_required
    def unifi_test():
        s = load_settings()
        if json_body() is None or not s["unifi_host"] or not s["unifi_key"]:
            return jsonify({"ok": False, "msg": "Save the UniFi address and API key first."}), 400
        try:
            d = unifi_get(s, "stat/device")
            return jsonify({"ok": True, "msg": f"Connected. {sum(1 for x in d if x.get('port_table'))} switches found."})
        except UnifiError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400

    app.register_blueprint(bp)
