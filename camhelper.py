#!/usr/bin/env python3
"""Camera helper: one database of cameras, recorder channels and switch ports.

Runs as background threads inside the web admin when it is switched on in the
Cameras page. It only reads, except when a person presses Restart camera or
Add to video wall.

  cameras.db    what was found, plus history (SQLite)
  helper.json   settings and secrets, mode 600, never sent to the browser
"""
import base64, hashlib, json, os, re, socket, sqlite3, ssl, subprocess, threading, time
import urllib.error, urllib.parse, urllib.request
import ipaddress
from concurrent.futures import ThreadPoolExecutor
import yaml
from flask import Blueprint, Response, jsonify, render_template, request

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
CREATE TABLE IF NOT EXISTS recorders(
  rec TEXT PRIMARY KEY, ok INTEGER, fails INTEGER DEFAULT 0, err TEXT DEFAULT '', model TEXT DEFAULT '', firmware TEXT DEFAULT '',
  clock_off REAL, disks TEXT DEFAULT '[]', feed INTEGER DEFAULT 0, checked REAL);
CREATE TABLE IF NOT EXISTS history(ts REAL, device_id INTEGER, kind TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS history_dev ON history(device_id, ts);
CREATE TABLE IF NOT EXISTS heal(key TEXT PRIMARY KEY, since REAL, tries INTEGER, last REAL, alerted INTEGER, day TEXT,
  daytries INTEGER, times TEXT);
CREATE TABLE IF NOT EXISTS push_subs(id INTEGER PRIMARY KEY, endpoint TEXT UNIQUE, p256dh TEXT, auth TEXT, name TEXT,
  added REAL, last_ok REAL, fails INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, device_id INTEGER, title TEXT, text TEXT, result TEXT);
"""

_db_lock = threading.RLock()
_set_lock = threading.Lock()
_wake = threading.Event()
_jobs = {"scan": False, "quality": False, "logins": False}
_status = {"unifi": "", "unifi_ok": None, "protect": "", "protect_ok": None, "recorders": {}, "last_poll": 0, "last_scan": 0,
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
        for table, col, kind in (("channels", "state", "TEXT DEFAULT ''"), ("devices", "protect_id", "TEXT DEFAULT ''"),
                                 ("devices", "protect_state", "TEXT DEFAULT ''"), ("devices", "wifi", "TEXT DEFAULT ''"),
                                 ("devices", "hostname", "TEXT DEFAULT ''"), ("recorders", "type", "TEXT DEFAULT 'dahua'")):
            if col not in [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    os.chmod(DB_PATH, 0o600)


DEFAULTS = {"enabled": False, "unifi_host": "", "unifi_site": "default", "unifi_key": "", "unifi_key_set": 0,
            "protect_key": "", "protect_key_set": 0, "access_key": "", "access_key_set": 0,
            "cam_user": "admin", "cam_pw": ["", "", ""], "subnets": "", "salt": "",
            "auto_restart": False, "site_name": "", "alert_webhook": "", "protect_alarm": "",
            "mqtt_host": "", "mqtt_port": 1883, "mqtt_user": "", "mqtt_pw": "", "mqtt_topic": "videowall/alerts", "mqtt_tls": False}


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


def dahua_post(host, cred, path, body):
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, f"http://{host}/", *cred)
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPDigestAuthHandler(pm))
    req = urllib.request.Request(f"http://{host}/cgi-bin/{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with op.open(req, timeout=15) as r:
        return json.loads(r.read())


def parse_disks(text):
    """[{name, ok, total}] from getDeviceAllInfo. A full disk is normal: recorders overwrite the oldest video."""
    d = {}
    for line in text.splitlines():
        m = re.match(r"list\.info\[(\d+)\]\.(?:Detail\[\d+\]\.)?(Name|State|IsError|TotalBytes)=(.*)", line.strip())
        if not m:
            continue
        x = d.setdefault(int(m.group(1)), {"name": "", "ok": True, "total": 0})
        k, v = m.group(2), m.group(3).strip()
        if k == "Name":
            x["name"] = v
        elif k == "State" and v != "Success":
            x["ok"] = False
        elif k == "IsError" and v == "true":
            x["ok"] = False
        elif k == "TotalBytes":
            x["total"] += int(float(v))
    return [d[k] for k in sorted(d)]


def rec_set(c, host, **kv):
    c.execute("INSERT OR IGNORE INTO recorders(rec) VALUES(?)", (host,))
    for k, v in kv.items():
        c.execute(f"UPDATE recorders SET {k}=? WHERE rec=?", (v, host))


def rec_dev(c, host):
    r = c.execute("SELECT id FROM devices WHERE ip=?", (host,)).fetchone()
    return r["id"] if r else None


def poll_rec_info(host, cred):
    """Slow facts: model, firmware and disks."""
    g = lambda p: dahua_get(host, cred, p)
    model = re.search(r"type=(.*)", g("magicBox.cgi?action=getDeviceType"))
    fw = re.search(r"version=([^,\r\n]*)", g("magicBox.cgi?action=getSoftwareVersion"))
    disks = parse_disks(g("storageDevice.cgi?action=getDeviceAllInfo"))
    with Db() as c:
        old = c.execute("SELECT disks FROM recorders WHERE rec=?", (host,)).fetchone()
        was = {x["name"]: x["ok"] for x in json.loads(old["disks"])} if old else {}
        for x in disks:
            if was.get(x["name"], True) != x["ok"]:
                log(c, rec_dev(c, host), "disk", f"Disk {x['name']} {'is healthy again' if x['ok'] else 'reports an error'}")
        for n in set(was) - {x["name"] for x in disks}:
            log(c, rec_dev(c, host), "disk", f"Disk {n} is no longer reported")
        rec_set(c, host, model=model.group(1).strip() if model else "", firmware=fw.group(1).strip() if fw else "", disks=json.dumps(disks))
        c.execute("UPDATE devices SET model=?, firmware=? WHERE ip=? AND kind='recorder'",
                  (model.group(1).strip() if model else "", fw.group(1).strip() if fw else "", host))


def poll_rec_state(host, cred):
    """Every minute: is each camera connected to the recorder, and is the recorder's clock right?"""
    states = dahua_post(host, cred, "api/LogicDeviceManager/getCameraState", {"uniqueChannels": [-1]})["states"]
    store_rec_state(host, {int(x["channel"]) + 1: x.get("connectionState", "") for x in states})
    m = re.search(r"result=([\d\- :]+)", dahua_get(host, cred, "global.cgi?action=getCurrentTime"))
    if m:
        off = time.mktime(time.strptime(m.group(1).strip(), "%Y-%m-%d %H:%M:%S")) - time.time()
        with Db() as c:
            rec_set(c, host, clock_off=round(off))


def store_rec_state(host, states):
    with Db() as c:
        for r in c.execute("SELECT ch,state,device_id FROM channels WHERE rec=?", (host,)).fetchall():
            new = states.get(r["ch"], "")
            if new and new != r["state"]:
                c.execute("UPDATE channels SET state=? WHERE rec=? AND ch=?", (new, host, r["ch"]))
                if r["state"]:
                    up = new == "Connected"
                    log(c, r["device_id"], "recup" if up else "recdrop",
                        f"Recorder {host} {'reconnected to' if up else 'lost its connection to'} channel {r['ch']}")


def note_recorder(host, err):
    """Remember whether the recorder answered; three misses in a row count as down."""
    with Db() as c:
        c.execute("INSERT OR IGNORE INTO recorders(rec) VALUES(?)", (host,))
        r = c.execute("SELECT * FROM recorders WHERE rec=?", (host,)).fetchone()
        if not err:
            if r["ok"] == 0:
                log(c, rec_dev(c, host), "online", "Recorder answers again")
            rec_set(c, host, ok=1, fails=0, err="", checked=time.time())
        else:
            f = r["fails"] + 1
            rec_set(c, host, fails=f, err=err)
            if f >= FAILS_TO_OFFLINE and r["ok"] != 0:
                rec_set(c, host, ok=0)
                log(c, rec_dev(c, host), "offline", f"Recorder problem: {err}")


# ── Recorders (Reolink) ───────────────────────────────────────────────────────
class ReolinkRefused(Exception):
    pass


_reo_tok = {}              # host -> (scheme, token, expires)
_reo_bad = {}              # host -> (time, password hash): do not hammer a recorder that refuses the login
_reo_lock = threading.RLock()


def _reo_http(scheme, host, query, body=None, raw=False):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False          # recorders use their own certificate
    ctx.verify_mode = ssl.CERT_NONE
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx), _NoRedirect)
    req = urllib.request.Request(f"{scheme}://{host}/cgi-bin/api.cgi?{query}", data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with op.open(req, timeout=15) as r:
        data = r.read()
    return data if raw else json.loads(data)


def reo_login(host, cred):
    """(scheme, token). One login is kept for most of an hour instead of logging in every minute."""
    with _reo_lock:
        t = _reo_tok.get(host)
        if t and t[2] > time.time():
            return t[0], t[1]
        mark = hashlib.sha256("\0".join(cred).encode()).hexdigest()
        bad = _reo_bad.get(host)
        if bad and bad[1] == mark and time.time() - bad[0] < 3600:
            raise ReolinkRefused()
        body = [{"cmd": "Login", "param": {"User": {"Version": "0", "userName": cred[0], "password": cred[1]}}}]
        try:
            scheme, r = "https", _reo_http("https", host, "cmd=Login", body)
        except OSError:
            scheme, r = "http", _reo_http("http", host, "cmd=Login", body)
        tok = (r[0].get("value") or {}).get("Token") or {}
        if not tok.get("name"):
            _reo_bad[host] = (time.time(), mark)
            raise ReolinkRefused()
        _reo_bad.pop(host, None)
        _reo_tok[host] = (scheme, tok["name"], time.time() + max(60, int(tok.get("leaseTime") or 3600) - 600))
        return scheme, tok["name"]


def reo_get(host, cred, *cmds):
    """Values for the commands, None where the recorder does not offer one."""
    body = [{"cmd": c, "action": 0, "param": p} for c, p in cmds]
    for again in (True, False):
        scheme, tok = reo_login(host, cred)
        r = _reo_http(scheme, host, f"cmd={cmds[0][0]}&token={tok}", body)
        if again and any((x.get("error") or {}).get("rspCode") == -6 for x in r):
            _reo_tok.pop(host, None)        # "please login first": the session was closed
            continue
        return [x.get("value") for x in r]


def reo_picture(host, cred, ch):
    scheme, tok = reo_login(host, cred)
    data = _reo_http(scheme, host, f"cmd=Snap&channel={ch - 1}&rs={os.urandom(6).hex()}&token={tok}", raw=True)
    if data[:2] != b"\xff\xd8":
        _reo_tok.pop(host, None)
        return None
    small = subprocess.run(["ffmpeg", "-v", "quiet", "-i", "-", "-vf", "scale=960:-2", "-q:v", "5", "-f", "mjpeg", "-"],
                           input=data, capture_output=True, timeout=20).stdout
    return small or data


def slot_cred(s, login):
    """The saved password that a device accepted."""
    m = re.fullmatch(r"ok:(\d)", login or "")
    pw = s["cam_pw"][int(m.group(1)) - 1] if m else ""
    return (s["cam_user"], pw) if pw else None


def reolinks(s):
    """{host: login} of the Reolink recorders found on the network."""
    with Db() as c:
        rows = c.execute("SELECT r.rec, d.login FROM recorders r JOIN devices d ON d.ip=r.rec WHERE r.type='reolink' AND d.kind='recorder'").fetchall()
    return {r["rec"]: slot_cred(s, r["login"]) for r in rows}


def find_reolinks(s):
    """Ask new Reolink devices what they are: a camera or a recorder."""
    with Db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM devices WHERE kind='camera' AND online=1 AND ip IS NOT NULL AND model='' "
                                           "AND (mac LIKE 'ec:71:db:%' OR vendor LIKE 'Reolink%')")]
    for d in rows:
        ports, cred = set(d["ports"].split(",")), slot_cred(s, d["login"])
        if not cred or not ports & {"80", "443"}:
            continue
        try:
            info = (reo_get(d["ip"], cred, ("GetDevInfo", {}))[0] or {}).get("DevInfo") or {}
        except (ReolinkRefused, OSError, ValueError, LookupError):
            continue
        with Db() as c:
            c.execute("UPDATE devices SET vendor='Reolink', model=?, firmware=? WHERE id=?", (info.get("model") or "", info.get("firmVer") or "", d["id"]))
            if info.get("type") == "NVR" or int(info.get("channelNum") or 1) > 1:
                c.execute("UPDATE devices SET kind='recorder', name=CASE WHEN name='' THEN ? ELSE name END WHERE id=?",
                          (f"Reolink recorder {d['ip']}", d["id"]))
                c.execute("INSERT OR IGNORE INTO recorders(rec) VALUES(?)", (d["ip"],))
                rec_set(c, d["ip"], type="reolink", model=info.get("model") or "", firmware=info.get("firmVer") or "")


def poll_reolink(host, cred):
    st, hdd, tm = reo_get(host, cred, ("GetChannelstatus", {}), ("GetHddInfo", {}), ("GetTime", {}))
    chans = (st or {}).get("status") or []
    up = [x["channel"] for x in chans if x.get("online")]
    names = {x["channel"]: x.get("name") or "" for x in chans}
    blank = [n for n in up if not names.get(n)]
    if blank:                               # older models keep the names with the text on the picture
        got = reo_get(host, cred, *[("GetOsd", {"channel": n}) for n in blank])
        for n, v in zip(blank, got):
            names[n] = (((v or {}).get("Osd") or {}).get("osdChannel") or {}).get("name") or ""
    disks = [{"name": f"disk {i + 1}", "ok": bool(x.get("mount") and x.get("format")), "total": int(x.get("capacity") or 0) * 10**6}
             for i, x in enumerate((hdd or {}).get("HddInfo") or [])]
    t = (tm or {}).get("Time")
    off = round(time.mktime((t["year"], t["mon"], t["day"], t["hour"], t["min"], t["sec"], 0, 0, -1)) - time.time()) if t else None
    store_reolink(host, [{"ch": x["channel"] + 1, "up": bool(x.get("online")), "name": names.get(x["channel"], ""), "model": x.get("typeInfo") or ""} for x in chans],
                  disks, off)


def store_reolink(host, chans, disks, clock_off):
    now, seen, states = time.time(), [], {}
    with Db() as c:
        for x in chans:
            old = c.execute("SELECT * FROM channels WHERE rec=? AND ch=?", (host, x["ch"])).fetchone()
            if not old and not x["up"] and not x["name"]:
                continue                    # an empty channel
            title = x["name"] or (old["name"] if old else "")
            dev = old["device_id"] if old else None
            if dev is None or c.execute("SELECT 1 FROM devices WHERE id=?", (dev,)).fetchone() is None:
                # its own address is hidden behind the recorder, so it is kept without one
                dev = c.execute("INSERT INTO devices(vendor,name,first_seen) VALUES('Reolink',?,?)", (title, now)).lastrowid
                log(c, dev, "new", f"First seen on recorder {host} channel {x['ch']}")
            c.execute("INSERT INTO channels(rec,ch,name,model,vendor,enabled,device_id,updated) VALUES(?,?,?,?,'Reolink',1,?,?) "
                      "ON CONFLICT(rec,ch) DO UPDATE SET name=excluded.name, model=excluded.model, device_id=excluded.device_id, updated=excluded.updated",
                      (host, x["ch"], title, x["model"], dev, now))
            if x["model"]:
                c.execute("UPDATE devices SET model=? WHERE id=?", (x["model"], dev))
            if c.execute("SELECT ip FROM devices WHERE id=?", (dev,)).fetchone()["ip"] is None:
                seen.append((dev, x["up"]))
            states[x["ch"]] = "Connected" if x["up"] else "Unconnect"
        was = {k["name"]: k["ok"] for k in json.loads(c.execute("SELECT disks FROM recorders WHERE rec=?", (host,)).fetchone()["disks"])}
        for k in disks:
            if was.get(k["name"], True) != k["ok"]:
                log(c, rec_dev(c, host), "disk", f"{k['name'].capitalize()} {'is healthy again' if k['ok'] else 'reports an error'}")
        rec_set(c, host, disks=json.dumps(disks), clock_off=clock_off)
    store_rec_state(host, states)
    store_reachability(seen)


GENERIC = re.compile(r"(ipc|nvr|channel ?\d*|cam(era)? ?\d*|)", re.I)


def match_reolink():
    """A camera that is also visible on the network tells UniFi its own name. When a real name (not
    "Camera1") fits exactly one channel and one camera, they are the same camera."""
    low = lambda x: (x or "").strip().lower()
    with Db() as c:
        free = [dict(r) for r in c.execute("SELECT * FROM devices WHERE ip IS NOT NULL AND kind='camera' AND mac LIKE 'ec:71:db:%' "
                                           "AND id NOT IN (SELECT device_id FROM channels WHERE device_id IS NOT NULL)")]
        hidden = [dict(r) for r in c.execute("SELECT ch.rec, ch.ch, ch.name, ch.device_id FROM channels ch JOIN devices d ON d.id=ch.device_id "
                                             "JOIN recorders r ON r.rec=ch.rec WHERE r.type='reolink' AND d.ip IS NULL AND d.mac IS NULL")]
        for d in free:
            me = low(d["hostname"])
            hit = [h for h in hidden if low(h["name"]) == me]
            if GENERIC.fullmatch(me) or len(hit) != 1 or sum(low(x["hostname"]) == me for x in free) != 1:
                continue
            h = hit[0]
            old = c.execute("SELECT * FROM devices WHERE id=?", (h["device_id"],)).fetchone()
            for k in ("name", "location", "notes", "model"):
                if old[k] and not d[k]:
                    c.execute(f"UPDATE devices SET {k}=? WHERE id=?", (old[k], d["id"]))
            c.execute("UPDATE channels SET device_id=? WHERE rec=? AND ch=?", (d["id"], h["rec"], h["ch"]))
            c.execute("UPDATE history SET device_id=? WHERE device_id=?", (d["id"], old["id"]))
            c.execute("DELETE FROM devices WHERE id=?", (old["id"],))
            log(c, d["id"], "recorder", f"Recognised by its name as recorder {h['rec']} channel {h['ch']}")


def why_failed(e):
    if isinstance(e, ReolinkRefused):
        return "It refuses the saved login"
    if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
        return "It refuses the saved login"
    if isinstance(e, OSError):
        return "It does not answer"
    return f"It gives an unexpected answer ({type(e).__name__})"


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
                with Db() as c:
                    rec_set(c, host, feed=1)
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
        except Exception:
            pass
        with Db() as c:
            rec_set(c, host, feed=0)
        time.sleep(30)


# ── UniFi ─────────────────────────────────────────────────────────────────────
class UnifiError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None                     # never carry a key to another address


def unifi_req(s, path, key, method="GET", body=None, app="UniFi", raw=False, port=None, bearer=False):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False          # UniFi gateways use their own certificate
    ctx.verify_mode = ssl.CERT_NONE
    base = s["unifi_host"].rstrip("/")
    base = base if base.startswith("http") else "https://" + base
    if port:
        base = f"https://{urllib.parse.urlsplit(base).hostname}:{port}"
    head = {"Authorization": f"Bearer {key}"} if bearer else {"X-API-KEY": key}
    req = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={**head, "Accept": "*/*" if raw else "application/json", "Content-Type": "application/json"})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx), _NoRedirect)
    try:
        with op.open(req, timeout=20) as r:
            data = r.read()
            return data if raw else (json.loads(data) if data.strip() else {})
    except urllib.error.HTTPError as e:
        if e.code == 422 and b"not-supplying-power" in e.read(2000):
            raise UnifiError("UniFi cannot switch the port off and on because it is not giving any power right now: "
                             "nothing on it is drawing power.")
        if e.code in (401, 403):
            raise UnifiError(f"{app} refused the API key. Create a fresh one and paste it in Settings.")
        if e.code == 429:
            raise UnifiError(f"{app} is busy. Try again in a few seconds.")
        raise UnifiError(f"{app} answered with error {e.code}.")
    except ValueError:
        raise UnifiError(f"{app} sent an answer this app does not understand.")
    except OSError as e:
        raise UnifiError(f"Cannot reach {app} at {s['unifi_host']} ({getattr(e, 'reason', e)}).")


def unifi_get(s, path):
    d = unifi_req(s, f"/proxy/network/api/s/{urllib.parse.quote(s['unifi_site'] or 'default')}/{path}", s["unifi_key"])
    if not isinstance(d, dict) or "data" not in d:
        raise UnifiError("UniFi sent an answer this app does not understand.")
    return d["data"]


NET = "/proxy/network/integration/v1"
PROTECT = "/proxy/protect/integration/v1"


def power_cycle(s, sw_mac, idx):
    """Switch one PoE port off and on again, with UniFi's own port action."""
    sites = unifi_req(s, f"{NET}/sites?limit=200", s["unifi_key"])["data"]
    site = next((x for x in sites if x.get("internalReference") == (s["unifi_site"] or "default")), None)
    if site is None:
        raise UnifiError("The UniFi site in Settings was not found.")
    devs = unifi_req(s, f"{NET}/sites/{site['id']}/devices?limit=200", s["unifi_key"])["data"]
    dev = next((x for x in devs if norm_mac(x.get("macAddress")) == sw_mac), None)
    if dev is None:
        raise UnifiError("UniFi does not list that switch any more.")
    unifi_req(s, f"{NET}/sites/{site['id']}/devices/{dev['id']}/interfaces/ports/{int(idx)}/actions", s["unifi_key"],
              "POST", {"action": "POWER_CYCLE"})


def protect_key(s):
    return s["protect_key"] or s["unifi_key"]


def protect(s, path, method="GET", body=None, raw=False):
    return unifi_req(s, PROTECT + path, protect_key(s), method, body, "UniFi Protect", raw)


def protect_streams(s, pid):
    """(main, sub) addresses, asking Protect to create the ones that are missing. Both stay on the local network."""
    path = f"/cameras/{urllib.parse.quote(pid)}/rtsps-stream"
    have = protect(s, path)
    need = [q for q in ("high", "low") if not have.get(q)]
    if need:
        have.update({k: v for k, v in protect(s, path, "POST", {"qualities": need}).items() if v})
    out = []
    for q in ("high", "low"):
        m = re.match(r"rtsps://([^:/]+)(?::\d+)?/(\w+)", have.get(q) or "")
        if not m:
            raise UnifiError("UniFi Protect did not give a stream for this camera.")
        out.append(f"rtsp://{m.group(1)}:7447/{m.group(2)}")
    return out


def store_protect(cams):
    """Ubiquiti's own cameras and door readers. Other brands that Protect once adopted are
    left out unless Protect is really using them, because they are already on a recorder."""
    seen = []
    with Db() as c:
        for x in cams:
            mac, up = norm_mac(x.get("mac")), x.get("state") == "CONNECTED"
            own = re.match(r"(UVC|UA|AI|UP)\b", str(x.get("type") or ""), re.I)
            if not mac or not x.get("id") or not (up or own):
                continue
            row = c.execute("SELECT * FROM devices WHERE mac=?", (mac,)).fetchone()
            dev = row["id"] if row else upsert(c, None, mac)
            if not row or not row["name"]:
                c.execute("UPDATE devices SET name=? WHERE id=?", (str(x.get("name") or ""), dev))
            if own:
                c.execute("UPDATE devices SET vendor='Ubiquiti', model=? WHERE id=?", (x.get("type"), dev))
            old = row["protect_state"] if row else ""
            if old and old != x.get("state"):
                log(c, dev, "protect", "UniFi Protect reconnected" if up else "UniFi Protect lost the connection")
            c.execute("UPDATE devices SET protect_id=?, protect_state=? WHERE id=?", (x["id"], x.get("state") or "", dev))
            if not c.execute("SELECT ip FROM devices WHERE id=?", (dev,)).fetchone()["ip"]:
                seen.append((dev, up))
        ids = [x.get("id") for x in cams]
        for r in c.execute("SELECT id,protect_id FROM devices WHERE protect_id!=''").fetchall():
            if r["protect_id"] not in ids:
                c.execute("UPDATE devices SET protect_id='', protect_state='' WHERE id=?", (r["id"],))
    store_reachability(seen)


_site = {"nets": [], "clients": {}, "infra": set()}     # what UniFi knows about the networks
CAM_BRANDS = re.compile(r"reolink|dahua|hikvision|uniview|amcrest|lorex|ezviz|axis comm|hanwha|vivotek|foscam", re.I)


def poll_unifi(s):
    devs = unifi_get(s, "stat/device")
    active = unifi_get(s, "stat/sta")
    try:
        known = unifi_get(s, "stat/alluser?type=all&within=8760")
    except UnifiError:
        known = []
    store_unifi(devs, active, known)
    try:
        _site.update(nets=[n["ip_subnet"] for n in unifi_get(s, "rest/networkconf")
                           if n.get("purpose") in ("corporate", "guest") and n.get("enabled", True) and n.get("ip_subnet")])
    except UnifiError:
        pass
    _site.update(clients={u["ip"]: u for u in active if u.get("ip")}, infra={d.get("ip") for d in devs})


def store_unifi(devs, active, known):
    now = time.time()
    with Db() as c:
        infra = {norm_mac(d.get("mac")) for d in devs}
        # UniFi marks a link between its devices at one end only; collect the other ends too
        feeds = set()
        for d in devs:
            up = d.get("uplink") or {}
            if norm_mac(up.get("uplink_mac")) and up.get("uplink_remote_port"):
                feeds.add((norm_mac(up["uplink_mac"]), int(up["uplink_remote_port"])))
            for n in d.get("lldp_table") or []:
                if norm_mac(n.get("chassis_id")) in infra and n.get("local_port_idx"):
                    feeds.add((norm_mac(d.get("mac")), int(n["local_port_idx"])))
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
                           rx, tx, rxb, txb, last_rx, last_mac, int(bool(p.get("is_uplink")) or (sw, idx) in feeds),
                           max(len(wired.get((sw, idx), ())), int(p.get("mac_table_count") or 0)), now))
        # a camera is never plugged into a link between switches: forget such places
        c.execute("UPDATE devices SET sw_mac=NULL, sw_port=NULL WHERE EXISTS "
                  "(SELECT 1 FROM ports p WHERE p.sw_mac=devices.sw_mac AND p.idx=devices.sw_port AND p.uplink=1)")
        for u in active:
            mac, ip = norm_mac(u.get("mac")), u.get("ip") or u.get("last_ip")
            if not mac or mac in infra or not ip:
                continue
            # only cameras we already know, by address or MAC; other clients are not our business
            if c.execute("SELECT 1 FROM devices WHERE mac=? OR (ip=? AND mac IS NULL)", (mac, ip)).fetchone() is None \
                    and not c.execute("SELECT 1 FROM channels WHERE ip=?", (ip,)).fetchone() \
                    and not c.execute("SELECT 1 FROM devices WHERE ip=?", (ip,)).fetchone() \
                    and not CAM_BRANDS.search(str(u.get("oui") or "")):
                continue
            dev = upsert(c, ip, mac)
            _fill_unifi(c, dev, u)
            if u.get("is_wired") is False:
                ap = next((d.get("name") for d in devs if norm_mac(d.get("mac")) == norm_mac(u.get("ap_mac"))), "") or "access point"
                c.execute("UPDATE devices SET wifi=? WHERE id=?", (f"{ap}, signal {u['signal']} dBm" if u.get("signal") else ap, dev))
            if u.get("is_wired"):
                c.execute("UPDATE devices SET wifi='' WHERE id=?", (dev,))
                set_port(c, dev, real_switch(u, devs), u.get("sw_port"), now)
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


def real_switch(u, devs):
    """UniFi reports a door hub as the 'switch' of its reader, with the real switch only by name."""
    sw = norm_mac(u.get("sw_mac"))
    with_ports = {norm_mac(d.get("mac")): d.get("name") for d in devs if d.get("port_table")}
    if sw in with_ports:
        return sw
    same = [m for m, n in with_ports.items() if n and n == u.get("last_uplink_name")]
    return same[0] if len(same) == 1 else None


def _fill_unifi(c, dev, u):
    r = c.execute("SELECT name,vendor FROM devices WHERE id=?", (dev,)).fetchone()
    if not r["name"] and u.get("name"):
        c.execute("UPDATE devices SET name=? WHERE id=?", (u["name"], dev))
    if u.get("hostname"):
        c.execute("UPDATE devices SET hostname=? WHERE id=?", (str(u["hostname"])[:80], dev))
    if not r["vendor"] and u.get("oui"):
        c.execute("UPDATE devices SET vendor=? WHERE id=?", (u["oui"], dev))


def set_port(c, dev, sw, port, seen):
    if not sw or not port or not c.execute("SELECT 1 FROM switches WHERE mac=?", (sw,)).fetchone():
        return
    port = int(port)
    if c.execute("SELECT 1 FROM ports WHERE sw_mac=? AND idx=? AND uplink=1", (sw, port)).fetchone():
        return                          # only seen through another switch: its own port is not known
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


def auto_nets():
    """The recorders' networks and every local network UniFi knows."""
    found = [h + "/24" for h in recorders() if re.match(r"^[\d.]+$", h)] + _site["nets"]
    return sorted({str(ipaddress.ip_network(n, strict=False)) for n in found if valid_net(n)}, key=ipaddress.ip_network)


def scan_nets(s):
    extra = [str(ipaddress.ip_network(x, strict=False)) for x in re.split(r"[,\s]+", s.get("subnets", "")) if x]
    return list(dict.fromkeys(auto_nets() + extra))


def speaks_rtsp(ip):
    try:
        with socket.create_connection((ip, 554), timeout=4) as k:
            k.settimeout(4)
            k.sendall(f"OPTIONS rtsp://{ip}:554/ RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            return k.recv(200).startswith(b"RTSP/1.")
    except OSError:
        return False


def looks_like_camera(ip, ports):
    ports = set(ports)
    if ports & {37777, 34567}:
        return True
    if 554 in ports and speaks_rtsp(ip):
        return True
    client = _site["clients"].get(ip)       # port 9000 alone is also used by other software
    return 9000 in ports and (client is None or bool(CAM_BRANDS.search(str(client.get("oui") or ""))))


def guess_vendor(ports):
    if 37777 in ports:
        return "Dahua"
    if 9000 in ports and 554 in ports:
        return "Reolink"
    return ""


def scan(s):
    if s["unifi_host"] and s["unifi_key"] and not _site["nets"]:
        try:
            poll_unifi(s)
        except UnifiError:
            pass
    for net in scan_nets(s):
        _status["busy"] = f"Scanning {net} for cameras"
        out = subprocess.run(["nmap", "-n", "-T3", "--open", "-p", ",".join(map(str, CAM_PORTS)), "-oG", "-", net],
                             capture_output=True, text=True, timeout=900).stdout
        for line in out.splitlines():
            m = re.match(r"Host: ([\d.]+) .*Ports: (.*)", line)
            if not m or m.group(1) in _site["infra"]:
                continue
            ip, ports = m.group(1), [int(x) for x in re.findall(r"(\d+)/open/", m.group(2))]
            with Db() as c:
                known = c.execute("SELECT * FROM devices WHERE ip=?", (ip,)).fetchone()
            if not known and not looks_like_camera(ip, ports):
                continue           # printers, computers and so on
            with Db() as c:
                client = _site["clients"].get(ip) or {}
                dev = upsert(c, ip, client.get("mac"))
                if client:
                    _fill_unifi(c, dev, client)
                c.execute("UPDATE devices SET ports=? WHERE id=?", (",".join(map(str, ports)), dev))
                c.execute("UPDATE devices SET vendor=? WHERE id=? AND vendor=''", (guess_vendor(ports), dev))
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


def reo_setting(r, cred):
    """Older Reolink recorders send a main stream that standard players cannot read. While the camera is
    connected, show what the recorder is set to instead of reporting a fault. ok=2 means not measured."""
    try:
        st, enc = reo_get(r["rec"], cred, ("GetChannelstatus", {}), ("GetEnc", {"channel": r["ch"] - 1}))
        if not any(x["channel"] == r["ch"] - 1 and x.get("online") for x in st["status"]):
            return None
        m = enc["Enc"]["mainStream"]
        w, h = (int(x) for x in re.findall(r"\d+", m["size"])[:2])
        return {"ok": 2, "codec": m.get("vType") or "", "w": w, "h": h, "fps": m.get("frameRate"), "kbps": m.get("bitRate")}
    except (ReolinkRefused, OSError, ValueError, LookupError, TypeError):
        return None


def check_channel(r, cred):
    u, p = (urllib.parse.quote(x, safe="") for x in cred)
    out = {}
    for kind, sub in (("main", 0), ("sub", 1)):
        base = f"rtsp://{u}:{p}@{r['rec']}:554/"
        if r.get("type") == "reolink":
            for codec in ("h264", "h265"):
                q = measure(f"{base}{codec}Preview_{r['ch']:02d}_{kind}")
                if q["ok"]:
                    break
            if not q["ok"] and kind == "main":
                q = reo_setting(r, cred) or q
        else:
            q = measure(f"{base}cam/realmonitor?channel={r['ch']}&subtype={sub}")
        out[kind] = bool(q["ok"])
        with Db() as c:
            old = c.execute("SELECT ok FROM streams WHERE rec=? AND ch=? AND kind=?", (r["rec"], r["ch"], kind)).fetchone()
            if old and bool(old["ok"]) != bool(q["ok"]):
                log(c, r["device_id"], "stream", f"{r['rec']} channel {r['ch']}: {kind} stream {'works again' if q['ok'] else 'stopped sending video'}")
            c.execute("INSERT OR REPLACE INTO streams VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (r["rec"], r["ch"], kind, q["ok"], q.get("codec"), q.get("w"), q.get("h"), q.get("fps"), q.get("kbps"), q.get("gap"), time.time()))
    return out


UNMEASURED = "WHERE ch.state='Connected' AND r.ok=1 AND NOT EXISTS (SELECT 1 FROM streams s WHERE s.rec=ch.rec AND s.ch=ch.ch)"


def quality(missing=False):
    recs = {**{h: v for h, v in reolinks(load_settings()).items() if v}, **recorders()}
    with Db() as c:
        rows = [dict(r) for r in c.execute("SELECT ch.rec,ch.ch,ch.device_id,r.type FROM channels ch LEFT JOIN recorders r ON r.rec=ch.rec "
                                           + (UNMEASURED if missing else "") + " ORDER BY ch.rec,ch.ch")]
    for n, r in enumerate(rows):
        if r["rec"] not in recs or not load_settings()["enabled"]:
            continue
        _status["busy"] = f"Measuring streams: {n + 1} of {len(rows)}"
        check_channel(r, recs[r["rec"]])
    if not missing:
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


def reolink_try(ip, cred):
    try:
        reo_login(ip, cred)
        return True
    except ReolinkRefused:
        return False
    except (OSError, ValueError, LookupError, AttributeError):
        return None


def try_logins(s):
    pws = [(i + 1, p) for i, p in enumerate(s["cam_pw"]) if p]
    tag = lambda p: hashlib.sha256(f"{s['cam_user']}\0{p}\0{s['salt']}".encode()).hexdigest()[:10]
    with Db() as c:
        rows = [dict(r) for r in c.execute("SELECT id,ip,login,login_tried,ports,mac FROM devices WHERE online=1 AND ip IS NOT NULL AND "
                                           "(kind='camera' OR ip IN (SELECT rec FROM recorders WHERE type='reolink'))")]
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
            have = set(r["ports"].split(","))
            if "554" not in have and "9000" in have and have & {"80", "443"}:
                ok = reolink_try(r["ip"], (s["cam_user"], p))
            else:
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


# ── Restart one camera, only when a person asks ───────────────────────────────
_reboots = {}              # device id -> {"ts", "state": restarting|back|failed, "text"}
_reboot_lock = threading.Lock()
REBOOT_WAIT = 240          # seconds a camera gets to come back
REBOOT_PAUSE = 120         # seconds before the same camera can be restarted again


def reboot_plan(d, port, sw, others, now=None):
    """(how, sentence). how: 'poe', 'network' or '' when a restart is not safe or not possible."""
    now = now or time.time()
    if d["kind"] != "camera":
        return "", "Recorders are not restarted from here."
    if not d["ip"] and not d["mac"]:
        return "", "It is only reachable through its recorder, so its power cannot be switched from here."
    no = "It is on Wi-Fi, so it cannot be restarted from a switch port." if d.get("wifi") else "Its switch port is not known, so its power cannot be switched off and on."
    if port and sw:
        where = f"{sw['name']} port {port['idx']}"
        if port["uplink"]:
            no = f"{where} connects to another switch or access point, so it is never restarted."
        elif port["macs"] > 1 or any(o["online"] for o in others):
            no = f"More than one device is on {where}. Restarting it would cut them off too."
        elif not port["poe"] or not port["poe_on"] or (port["poe_w"] <= 0.3 and d["online"]):
            no = f"It does not get its power from {where}, so it has to be restarted by hand."
        elif not sw["online"] or now - port["updated"] >= 300:
            no = f"There is no fresh information about {where}."
        else:
            return "poe", f"Power on {where} is switched off and on again. Only this camera is on that port."
    if d["online"] and d["vendor"] == "Dahua" and d["login"].startswith("ok:"):
        return "network", "The camera is told to restart over the network, with its saved password."
    return "", no


def find_plan(dev):
    with Db() as c:
        d = c.execute("SELECT * FROM devices WHERE id=?", (dev,)).fetchone()
        if d is None:
            return None, "", "Camera not found."
        port = c.execute("SELECT * FROM ports WHERE sw_mac=? AND idx=?", (d["sw_mac"], d["sw_port"])).fetchone()
        sw = c.execute("SELECT * FROM switches WHERE mac=?", (d["sw_mac"],)).fetchone()
        others = c.execute("SELECT * FROM devices WHERE sw_mac=? AND sw_port=? AND id!=?", (d["sw_mac"], d["sw_port"], dev)).fetchall()
        return (dict(d), *reboot_plan(dict(d), port and dict(port), sw and dict(sw), [dict(o) for o in others]))


def reboot(dev, auto=False):
    """Returns a sentence for the person who pressed the button. Raises UnifiError when it did not happen."""
    s = load_settings()
    with _reboot_lock:
        last = _reboots.get(dev)
        if last and (last["state"] == "restarting" or time.time() - last["ts"] < REBOOT_PAUSE):
            raise UnifiError("This camera was just restarted. Give it a few minutes.")
        if s["unifi_key"] and s["unifi_host"]:
            poll_unifi(s)          # decide on the port as it is now, not a minute ago
        d, how, text = find_plan(dev)
        if not how:
            raise UnifiError(text)
        if how == "poe":
            power_cycle(s, d["sw_mac"], d["sw_port"])
        else:
            try:
                dahua_get(d["ip"], (s["cam_user"], s["cam_pw"][int(d["login"][3:]) - 1]), "magicBox.cgi?action=reboot")
            except Exception as e:
                raise UnifiError(f"The camera did not accept the restart. {why_failed(e)}.")
        _reboots[dev] = {"ts": time.time(), "state": "restarting", "text": "Restarting now."}
        with Db() as c:
            log(c, dev, "reboot", ("Restarted automatically because it stayed down, " if auto else "Restarted by hand, ") + ("by switching its port power off and on" if how == "poe" else "over the network"))
    threading.Thread(target=watch_reboot, args=(d,), daemon=True).start()
    return "Restart sent. It usually takes one to two minutes."


def watch_reboot(d, sleep=time.sleep):
    dev, t0, dropped = d["id"], time.time(), False
    up = lambda: bool(d["ip"]) and subprocess.run(["ping", "-c1", "-W1", d["ip"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    state, text = "failed", f"It did not answer within {REBOOT_WAIT // 60} minutes after the restart."
    while time.time() - t0 < REBOOT_WAIT:
        ok = up()
        if not ok:
            dropped = True
        elif dropped:
            state, text = "back", f"Answered again {int(time.time() - t0)} seconds after the restart."
            break
        elif time.time() - t0 > 60:
            state, text = "back", "It kept answering, so it may not have restarted."
            break
        sleep(2)
    with Db() as c:
        log(c, dev, "reboot", text)
        rows = [dict(r) for r in c.execute("SELECT rec,ch,device_id FROM channels WHERE device_id=?", (dev,))]
    if state == "back" and rows:
        _reboots[dev].update(text=text + " Checking its video.")
        sleep(45)                  # the recorder needs a moment to reconnect
        recs = recorders()
        for r in rows:
            if r["rec"] in recs:
                got = check_channel(r, recs[r["rec"]])
                bad = [k for k, v in got.items() if not v]
                text += f" Video check: {'both streams work' if not bad else ' and '.join(bad) + ' stream still gives no video'}."
        with Db() as c:
            log(c, dev, "reboot", text)
    _reboots[dev].update(state=state, text=text, done=time.time())
    _wake.set()


# ── Self-healing and alerts ───────────────────────────────────────────────────
# A camera that stays down is restarted at most HEAL_MAX times a day, only through the same safe plan
# as the Restart button. If it does not come back, or cannot be restarted, the admins get one alert.
HEAL_AFTER = 120           # seconds a camera is down (after being marked offline) before anything is done
HEAL_LOSS_AFTER = 300      # seconds of video loss reported by its recorder
HEAL_RETRY = 600           # seconds between the first and the second restart
HEAL_MAX = 2               # restarts per camera per day
REC_ALERT_AFTER = 900      # seconds a recorder is down before an alert
MASS = 3                   # more cameras than this going down within MASS_WINDOW: no restarts, one alert
MASS_WINDOW = 600
_alert_lock = threading.Lock()


def fmt_time(t):
    return time.strftime("%b %d, %I:%M %p", time.localtime(t)).replace(" 0", " ")


def page_url():
    """This video wall's camera page, as seen from the store's network."""
    host = load_settings()["unifi_host"] or "192.168.1.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.connect((urllib.parse.urlsplit(host if "//" in host else "//" + host).hostname, 9))
            return f"http://{u.getsockname()[0]}/cameras"
    except OSError:
        return f"http://{socket.gethostname()}/cameras"


def mqtt_publish(host, port, user, pw, topic, payload, tls=False, timeout=10):
    """Publish one message (MQTT 3.1.1, QoS 0). Small on purpose: no extra package on the video wall."""
    def s(b):
        b = b.encode() if isinstance(b, str) else b
        return len(b).to_bytes(2, "big") + b

    def length(n):
        out = b""
        while True:
            d, n = n % 128, n // 128
            out += bytes([d | (0x80 if n else 0)])
            if not n:
                return out
    flags = 0x02 | (0x80 if user else 0) | (0x40 if user and pw else 0)
    var = s("MQTT") + bytes([4, flags]) + (30).to_bytes(2, "big")
    body = s(f"videowall-{socket.gethostname()}-{os.getpid()}") + (s(user) if user else b"") + (s(pw) if user and pw else b"")
    sock = socket.create_connection((host, int(port)), timeout)
    try:
        if tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # brokers on a store network use their own certificate
            sock = ctx.wrap_socket(sock, server_hostname=host)
        sock.sendall(bytes([0x10]) + length(len(var + body)) + var + body)
        ack = b""
        while len(ack) < 4:
            got = sock.recv(4 - len(ack))
            if not got:
                raise OSError("the broker closed the connection")
            ack += got
        if ack[0] != 0x20:
            raise OSError("the broker gave an unexpected answer")
        if ack[3]:
            raise OSError({4: "the broker refused the user name or password", 5: "the broker refused the login"}.get(ack[3], f"the broker refused the connection (code {ack[3]})"))
        msg = s(topic) + payload
        sock.sendall(bytes([0x30]) + length(len(msg)) + msg + b"\xe0\x00")
    finally:
        sock.close()


def post_json(url, data, timeout=15):
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "videowall-camera-helper"})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    with op.open(req, timeout=timeout) as r:
        r.read(2000)


def deliver(s, payload):
    """Send to every channel that is set up. Returns {channel: 'sent' or the reason it failed}."""
    out = {}
    if s["alert_webhook"]:
        try:
            post_json(s["alert_webhook"], payload)
            out["app"] = "sent"
        except urllib.error.HTTPError as e:
            out["app"] = f"the address answered with error {e.code}"
        except Exception as e:
            out["app"] = f"not sent ({getattr(e, 'reason', None) or type(e).__name__})"
    if s["mqtt_host"]:
        try:
            mqtt_publish(s["mqtt_host"], s["mqtt_port"], s["mqtt_user"], s["mqtt_pw"], s["mqtt_topic"] or "videowall/alerts",
                         json.dumps(payload).encode(), s["mqtt_tls"])
            out["mqtt"] = "sent"
        except Exception as e:
            out["mqtt"] = f"not sent ({e if isinstance(e, OSError) and str(e) else type(e).__name__})"
    phones = push_phones(payload)
    if phones:
        out["phones"] = phones
    if s["protect_alarm"]:
        try:
            protect(s, f"/alarm-manager/webhook/{urllib.parse.quote(s['protect_alarm'])}", "POST", raw=True)
            out["unifi"] = "sent"
        except Exception as e:
            out["unifi"] = f"not sent ({e})"
    return out


def alert(kind, title, text, dev=None, extra=None, wait=False):
    """Store the alert for the page and the app, and send it out. kind: down, back, mass, recorder, test."""
    s = load_settings()
    site = s["site_name"].strip()
    now = time.time()
    payload = {"site": site, "kind": kind, "title": (site + ": " if site else "") + title, "message": text,
               "time": int(now), "time_text": fmt_time(now), "url": page_url(), **(extra or {})}
    with Db() as c:
        cur = c.execute("INSERT INTO alerts(ts,kind,device_id,title,text,result) VALUES(?,?,?,?,?,?)", (now, kind, dev, payload["title"], text, "{}"))
        aid = cur.lastrowid
        if dev:
            log(c, dev, "alert", "Alert sent to the admins: " + title)

    def send():
        with _alert_lock:
            res = deliver(s, payload)
        with Db() as c:
            c.execute("UPDATE alerts SET result=? WHERE id=?", (json.dumps(res), aid))
        return res
    if wait:
        return send()
    threading.Thread(target=send, daemon=True).start()
    return None


def cam_title(d):
    ch = d["channels"][0] if d["channels"] else None
    name = d["name"] or (ch and ch["name"]) or d["ip"] or "Camera"
    bits = [x for x in (d["ip"] if d["ip"] != name else "", ch and f"recorder {ch['rec']}, channel {ch['ch']}") if x]
    return name, f"{name} ({'; '.join(bits)})" if bits else name


def cam_extra(d):
    ch = d["channels"][0] if d["channels"] else None
    return {"camera": {"name": d["name"], "ip": d["ip"], "mac": d["mac"], "recorder": ch and ch["rec"], "channel": ch and ch["ch"],
                       "switch": d["port"] and d["port"]["switch"], "port": d["port"] and d["port"]["idx"]}}


def heal_rows():
    with Db() as c:
        return {r["key"]: dict(r) for r in c.execute("SELECT * FROM heal")}


def heal_save(row):
    with Db() as c:
        c.execute("INSERT OR REPLACE INTO heal(key,since,tries,last,alerted,day,daytries,times) VALUES(?,?,?,?,?,?,?,?)",
                  tuple(row[k] for k in ("key", "since", "tries", "last", "alerted", "day", "daytries", "times")))


def heal_drop(key):
    with Db() as c:
        c.execute("DELETE FROM heal WHERE key=?", (key,))


def heal(s, now=None, restart=None):
    """One pass: restart cameras that stay down, alert when that does not help. Called every minute."""
    now = now or time.time()
    restart = restart or (lambda dev: reboot(dev, auto=True))
    devs, _, recs = inventory()
    rows = heal_rows()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    seen = set()
    bad = {}
    for d in devs:
        if d["kind"] != "camera":
            continue
        loss = d["online"] and any(ch.get("videoloss") for ch in d["channels"])
        if d["level"] == "down" or loss:
            bad[f"cam:{d['id']}"] = (d, "loss" if loss and d["level"] != "down" else "down")
    # cameras that went down together point to a switch, power or network problem
    fresh = [k for k, (d, _) in bad.items() if (rows.get(k) or {}).get("since", (d["changed"] or now) if d["level"] == "down" else now) > now - MASS_WINDOW]
    group = [k for k in (rows.get("mass") or {}).get("times", "").split(",") if k]
    mass = len(fresh) > MASS or sum(k in bad for k in group) > MASS    # stays on while most of that group is still down
    if mass and not rows.get("mass"):
        names = ", ".join(cam_title(bad[k][0])[0] for k in fresh[:12])
        alert("mass", f"{len(fresh)} cameras went down at the same time",
              f"{len(fresh)} cameras stopped working within {MASS_WINDOW // 60} minutes: {names}. "
              "This looks like a switch, power or network problem, so no camera was restarted automatically. "
              "Check the switches and the power first.", extra={"cameras": len(fresh)})
        heal_save({"key": "mass", "since": now, "tries": 0, "last": 0, "alerted": 1, "day": today, "daytries": 0, "times": ",".join(fresh)})
    if mass:
        seen.add("mass")
    for key, (d, why_kind) in bad.items():
        seen.add(key)
        row = rows.get(key)
        if not row or not row["since"]:      # a new problem; a row with since=0 only keeps today's restart count
            row = {"key": key, "since": min(now, d["changed"] or now) if why_kind == "down" else now, "tries": 0, "last": 0,
                   "alerted": 0, "day": today, "daytries": row["daytries"] if row and row["day"] == today else 0, "times": ""}
        if row["day"] != today:
            row.update(day=today, daytries=0)
        wait = HEAL_AFTER if why_kind == "down" else HEAL_LOSS_AFTER
        if now - row["since"] < wait or row["alerted"]:
            heal_save(row)
            continue
        busy = (d.get("rebooting") or {}).get("state") == "restarting"
        can = d["reboot"] and s["auto_restart"] and not mass and row["daytries"] < HEAL_MAX
        if busy:
            pass
        elif can and (row["tries"] == 0 or now - row["last"] >= HEAL_RETRY):
            try:
                restart(d["id"])
                row.update(tries=row["tries"] + 1, daytries=row["daytries"] + 1, last=now,
                           times=", ".join(x for x in (row["times"], fmt_time(now).split(", ")[1]) if x))
            except Exception as e:
                row["error"] = str(e)
                can = False
        if not busy and not can and (row["tries"] == 0 or now - row["last"] >= HEAL_RETRY) and not (mass and not row["tries"]):
            name, full = cam_title(d)
            what = "stopped answering" if why_kind == "down" else "sends no video (its recorder reports video loss)"
            lines = [f"Camera: {full}"]
            if d["port"]:
                lines.append(f"Location: {d['port']['switch']}, port {d['port']['idx']}")
            lines.append(f"Problem: it {what} since {fmt_time(row['since'])}.")
            if row["tries"]:
                lines.append(f"Done automatically: port power turned off and on {row['tries']} time{'s' if row['tries'] > 1 else ''} "
                             f"({row['times']}). It did not come back.")
            elif not s["auto_restart"]:
                lines.append("Not restarted: automatic restart is turned off in Settings.")
            elif row["daytries"] >= HEAL_MAX:
                lines.append(f"Not restarted: it was already restarted {HEAL_MAX} times today.")
            else:
                lines.append("Not restarted: " + (row.get("error") or d["reboot_text"]))
            lines.append(f"What to check: {d['why']}")
            alert("down", f"Camera not recovered: {name}", "\n".join(lines), d["id"],
                  {**cam_extra(d), "since": int(row["since"]), "tries": row["tries"]})
            row["alerted"] = 1
        row.pop("error", None)
        heal_save(row)
    for r in recs:
        if r["level"] != "down":
            continue
        key = f"rec:{r['rec']}"
        seen.add(key)
        row = rows.get(key) or {"key": key, "since": now, "tries": 0, "last": 0, "alerted": 0, "day": today, "daytries": 0, "times": ""}
        if not row["alerted"] and now - row["since"] >= REC_ALERT_AFTER:
            alert("recorder", f"Recorder not answering: {r['rec']}",
                  f"Recorder: {r['name']} ({r['rec']}, {r['model'] or 'model unknown'})\n"
                  f"Problem: not answering since {fmt_time(row['since'])}.\n"
                  f"Its {len(r['channels'])} cameras may not be recording. Recorders are never restarted automatically.\n"
                  f"What to check: {r['why']}", r["id"], {"recorder": r["rec"], "since": int(row["since"])})
            row["alerted"] = 1
        heal_save(row)
    byid = {f"cam:{d['id']}": d for d in devs}
    for key, row in rows.items():
        if key in seen:
            continue
        d = byid.get(key)
        if row["alerted"] and key == "mass":
            alert("back", "Cameras are working again", "The group of cameras that went down together is working again.")
        elif row["alerted"] and d:
            name, full = cam_title(d)
            alert("back", f"Camera back online: {name}",
                  f"Camera: {full}\nWorking again since {fmt_time(now)}, after {span(now - row['since'])}.", d["id"], cam_extra(d))
        elif row["alerted"] and key.startswith("rec:"):
            alert("back", f"Recorder answering again: {key[4:]}", f"Recorder {key[4:]} answers again, after {span(now - row['since'])}.")
        elif row["tries"] and d:
            with Db() as c:
                log(c, d["id"], "reboot", f"Working again after the automatic restart (down {span(now - row['since'])}).")
        if key.startswith("cam:") and row["day"] == time.strftime("%Y-%m-%d", time.localtime(now)) and row["daytries"]:
            heal_save({**row, "since": 0, "tries": 0, "alerted": 0, "times": "", "last": row["last"]})   # keep today's count
            continue
        heal_drop(key)


# ── Alerts on phones (Web Push: the cameras page added to the Home Screen) ────
# iPhone (iOS 16.4+) and Android accept push messages for a web page that was added to the Home Screen.
# Messages are encrypted for each phone (RFC 8291) and signed with this video wall's own key (VAPID, RFC 8292).
PUSH_HOSTS = re.compile(r"^(web\.push\.apple\.com|fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com|[\w-]+\.notify\.windows\.com)$")


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s):
    return base64.urlsafe_b64decode(str(s) + "=" * (-len(str(s)) % 4))


def vapid_keys():
    """(private key PEM, public key) for signing push messages, made once per video wall."""
    with _set_lock:
        s = load_settings()
        if s.get("vapid_priv"):
            return s["vapid_priv"], s["vapid_pub"]
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    priv = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    pub = b64u(k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    s = load_settings()
    if not s.get("vapid_priv"):
        s.update(vapid_priv=priv, vapid_pub=pub)
        save_settings(s)
    return s["vapid_priv"], s["vapid_pub"]


def push_ready():
    import importlib.util
    return importlib.util.find_spec("cryptography") is not None


def webpush_body(p256dh, auth, data, salt=None, eph=None):
    """Encrypt one message for one phone (aes128gcm, RFC 8291)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    peer = b64d(p256dh)
    peer_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer)
    eph = eph or ec.generate_private_key(ec.SECP256R1())
    eph_pub = eph.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    hk = lambda salt_, info, n, key: HKDF(hashes.SHA256(), n, salt_, info).derive(key)
    ikm = hk(b64d(auth), b"WebPush: info\x00" + peer + eph_pub, 32, eph.exchange(ec.ECDH(), peer_key))
    salt = salt or os.urandom(16)
    cek = hk(salt, b"Content-Encoding: aes128gcm\x00", 16, ikm)
    nonce = hk(salt, b"Content-Encoding: nonce\x00", 12, ikm)
    return salt + (4096).to_bytes(4, "big") + bytes([len(eph_pub)]) + eph_pub + AESGCM(cek).encrypt(nonce, data + b"\x02", None)


def vapid_header(endpoint):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    priv, pub = vapid_keys()
    u = urllib.parse.urlsplit(endpoint)
    claims = {"aud": f"https://{u.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": "https://github.com/martinezmp3/videowall"}
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode()) + "." + b64u(json.dumps(claims).encode())
    key = serialization.load_pem_private_key(priv.encode(), None)
    r, s = decode_dss_signature(key.sign(head.encode(), ec.ECDSA(hashes.SHA256())))
    return f"vapid t={head}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}, k={pub}"


def push_endpoint_ok(url):
    u = urllib.parse.urlsplit(str(url))
    return u.scheme == "https" and bool(PUSH_HOSTS.match(u.hostname or "")) and len(str(url)) < 1000


def webpush(sub, data, ttl=86400):
    """Send one message to one phone. Raises urllib.error.HTTPError when the push service refuses it."""
    if not push_endpoint_ok(sub["endpoint"]):
        raise ValueError("not a known push service")
    req = urllib.request.Request(sub["endpoint"], data=webpush_body(sub["p256dh"], sub["auth"], data), method="POST",
                                 headers={"Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                                          "TTL": str(ttl), "Urgency": "high", "Authorization": vapid_header(sub["endpoint"])})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    with op.open(req, timeout=15) as r:
        r.read(1000)


def push_phones(payload):
    """Send an alert to every phone that turned alerts on. Returns '' when there is none, else 'sent' or what went wrong."""
    with Db() as c:
        subs = [dict(r) for r in c.execute("SELECT * FROM push_subs")]
    if not subs:
        return ""
    if not push_ready():
        return "not sent (this video wall is missing python3-cryptography)"
    data = json.dumps({"title": payload["title"], "body": payload["message"][:1500], "url": "/cameras"}).encode()
    ok, bad = 0, []
    for sub in subs:
        try:
            webpush(sub, data)
            ok += 1
            with Db() as c:
                c.execute("UPDATE push_subs SET last_ok=?, fails=0 WHERE id=?", (time.time(), sub["id"]))
            continue
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                with Db() as c:
                    c.execute("DELETE FROM push_subs WHERE id=?", (sub["id"],))
                bad.append(f"{sub['name']}: alerts were turned off on that phone, so it was removed")
                continue
            why = f"error {e.code}"
        except Exception as e:
            why = getattr(e, "reason", None) or type(e).__name__
        bad.append(f"{sub['name']}: not sent ({why})")
        with Db() as c:
            c.execute("UPDATE push_subs SET fails=fails+1 WHERE id=?", (sub["id"],))
    return "sent" if not bad else f"sent to {ok} of {len(subs)}; " + "; ".join(bad)


def app_icon(size):
    """A plain Home Screen icon (camera on dark blue), drawn without extra packages."""
    import struct
    import zlib
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            fx, fy = x / size, y / size
            body = 0.2 < fx < 0.66 and 0.33 < fy < 0.67
            lens = 0.66 <= fx < 0.8 and abs(fy - 0.5) < 0.06 + (fx - 0.66) * 0.8
            dot = (fx - 0.31) ** 2 + (fy - 0.45) ** 2 < 0.0018
            row += bytes((248, 81, 73)) if dot else bytes((88, 166, 255)) if body or lens else bytes((13, 17, 23))
        rows.append(bytes(row))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


SERVICE_WORKER = """self.addEventListener("install", function () { self.skipWaiting(); });
self.addEventListener("activate", function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener("push", function (e) {
  var d = {};
  try { d = e.data ? e.data.json() : {}; } catch (x) { d = { body: e.data ? e.data.text() : "" }; }
  e.waitUntil(self.registration.showNotification(d.title || "Video wall", { body: d.body || "", data: { url: d.url || "/cameras" } }));
});
self.addEventListener("notificationclick", function (e) {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || "/cameras";
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (list) {
    for (var i = 0; i < list.length; i++) { if ("focus" in list[i]) { return list[i].focus(); } }
    return self.clients.openWindow(url);
  }));
});
"""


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
        slow = time.time() - last_rec > RECORDER_EVERY
        if slow:
            last_rec = time.time()
        for h, cred in recs.items():
            err = ""
            for step in ((poll_recorder, poll_rec_info) if slow else ()) + (poll_rec_state, poll_videoloss):
                try:
                    step(h, cred)
                except Exception as e:
                    if isinstance(e, urllib.error.HTTPError) and e.code not in (401, 403):
                        continue       # this model does not offer that information
                    err = why_failed(e)
                    break
            note_recorder(h, err)
            _status["recorders"][h] = err
        if slow:
            guarded("Reolink devices", find_reolinks, s)
        for h, cred in reolinks(s).items():
            try:
                if cred is None:
                    raise ReolinkRefused()
                poll_reolink(h, cred)
                err = ""
            except Exception as e:
                err = why_failed(e)
            note_recorder(h, err)
            _status["recorders"][h] = err
        guarded("Matching cameras", match_reolink)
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
        if s["unifi_host"] and protect_key(s):
            try:
                store_protect(protect(s, "/cameras"))
                _status.update(protect="Connected", protect_ok=True)
            except UnifiError as e:
                _status.update(protect=str(e), protect_ok=False)
            except Exception as e:
                _status.update(protect=f"Unexpected Protect data ({type(e).__name__})", protect_ok=False)
        else:
            _status.update(protect="", protect_ok=None)
        guarded("Reachability", poll_reachability)
        guarded("Automatic restart and alerts", heal, s)
        _status["last_poll"] = time.time()
        _wake.wait(POLL)
        _wake.clear()


def job_loop():
    """Slow work, one thing at a time, apart from the 60-second checks."""
    start, last_new = time.time(), 0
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
        elif time.time() - start > 120 and time.time() - last_new > 900:
            last_new = time.time()
            guarded("Stream check", quality, True)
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
            c.execute("DELETE FROM alerts WHERE ts<?", (time.time() - 400 * 86400,))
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
def diagnose(d, port, sw, other, streams, loss, unlinked=()):
    """(level, sentence) for a device. level: ok, warn, down, unknown."""
    if d["online"] is None:
        return "unknown", "Not checked yet."
    where = f"{sw['name']} port {port['idx']}" if port and sw else ""
    if d["online"]:
        bad = [k for k, ok in streams.items() if not ok]
        if unlinked:
            return "warn", f"On the network, but recorder {unlinked[0]} is not connected to it. Check the camera's address and login on the recorder."
        if d["protect_state"] and d["protect_state"] != "CONNECTED" and d["vendor"] == "Ubiquiti":
            return "warn", "On the network, but UniFi Protect is not connected to it."
        if loss:
            return "warn", "On the network, but the recorder reports video loss. Check the camera's login on the recorder."
        if len(bad) == 2:
            return "warn", "On the network, but the recorder gets no video from it."
        if bad == ["sub"]:
            return "warn", "Working, but its small (sub) stream sends no video. A restart may fix it. If not, check that stream in the camera's settings."
        if bad == ["main"]:
            return "warn", "Working, but its main stream sends no video."
        return "ok", "Working."
    if not d["ip"] and not d["mac"]:
        return "down", "Offline. The recorder lost this camera. We only see it through the recorder, so check its cable and power by hand."
    if not where and d["wifi"]:
        return "down", f"Offline. It is a Wi-Fi camera, last on {d['wifi']}. Check its power and the Wi-Fi signal."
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
        chans = [dict(r) for r in c.execute("SELECT rec,ch,name,ip,device_id,videoloss,state FROM channels ORDER BY rec,ch")]
        streams = {}
        for r in c.execute("SELECT * FROM streams"):
            streams.setdefault((r["rec"], r["ch"]), {})[r["kind"]] = dict(r)
        sws = {r["mac"]: dict(r) for r in c.execute("SELECT * FROM switches")}
        ports = {(r["sw_mac"], r["idx"]): dict(r) for r in c.execute("SELECT * FROM ports")}
        recrows = {r["rec"]: dict(r) for r in c.execute("SELECT * FROM recorders")}
        week = time.time() - 7 * 86400
        drops = {r[0]: r[1] for r in c.execute("SELECT device_id,count(*) FROM history WHERE ts>? AND kind='offline' GROUP BY device_id", (week,))}
        recdrops = {r[0]: r[1] for r in c.execute("SELECT device_id,count(*) FROM history WHERE ts>? AND kind='recdrop' GROUP BY device_id", (week,))}
    wall = wall_cameras()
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
        others = [o for o in at_port.get(key, []) if o["id"] != d["id"]] if d["sw_mac"] else []
        how, plan = reboot_plan(d, port, sw, others)
        cam_id = next((wall[(x["rec"], x["ch"])] for x in mine if (x["rec"], x["ch"]) in wall), "") or wall.get(d["protect_id"] or None, "")
        live = next((o for o in others if o["online"]), None)
        level, why = diagnose(d, port, sw, (live["name"] or live["ip"] or live["mac"]) if live else "", st, any(x["videoloss"] for x in mine),
                              [x["rec"] for x in mine if x["state"] and x["state"] != "Connected"] if recs_up(recrows, mine) else ())
        out.append({k: d[k] for k in ("id", "mac", "ip", "name", "location", "notes", "vendor", "model", "firmware", "kind",
                                      "online", "last_seen", "changed", "first_seen", "login", "wifi", "protect_state")} |
                   {"drops": drops.get(d["id"], 0), "recdrops": recdrops.get(d["id"], 0), "reboot": how, "reboot_text": plan,
                    "rebooting": _reboots.get(d["id"]), "snap": snap_url(cam_id, d, mine, recrows), "hostname": d["hostname"],
                    "via": mine[0]["rec"] if mine and not d["ip"] and not d["mac"] else "", "on_wall": bool(cam_id), "protect": bool(d["protect_id"]),
                    "web": f"http://{d['ip']}" if d["ip"] and "80" in d["ports"].split(",") else ""} |
                   {"channels": mine, "level": level, "why": why, "sw_seen": d["sw_seen"],
                    "port": port and {"switch": sw["name"] if sw else "?", "switch_online": bool(sw and sw["online"]), "shared": port["macs"] > 1,
                                      **{k: port[k] for k in ("idx", "name", "up", "speed", "poe", "poe_on", "poe_w", "rx_bps", "tx_bps", "last_rx", "updated")}}})
    plist = []
    for (m, i), p in sorted(ports.items(), key=lambda x: (sws.get(x[0][0], {}).get("name", ""), x[0][1])):
        plist.append({k: p[k] for k in ("idx", "name", "up", "speed", "poe", "poe_on", "poe_w", "rx_bps", "tx_bps", "last_rx", "uplink", "macs")} |
                     {"switch": sws.get(m, {}).get("name", "?"), "devices": [{"id": d["id"], "name": d["name"] or d["ip"] or d["mac"], "online": d["online"]} for d in at_port.get((m, i), [])]})
    recout = []
    for h in sorted(recrows):
        r, d = recrows[h], next((x for x in out if x["ip"] == h), None)
        mine = [x for x in chans if x["rec"] == h]
        disks = json.loads(r["disks"])
        names = {x["id"]: x["name"] for x in out}
        off = [x for x in mine if x["state"] and x["state"] != "Connected"]
        if d and d["online"] == 0:
            level, why = "down", d["why"].replace("This camera", "The recorder").replace("the camera", "the recorder").replace("The camera", "The recorder")
        elif r["ok"] == 0:
            level, why = "down", f"{r['err']}. The recorder cannot be monitored until this is fixed."
        elif any(not x["ok"] for x in disks):
            level, why = "warn", "A disk reports an error. Recordings may be lost: check or replace it."
        elif r["checked"] and not disks:
            level, why = "warn", "No disk is reported, so nothing may be recording."
        elif abs(r["clock_off"] or 0) > 120:
            level, why = "warn", f"Its clock is off by {span(abs(r['clock_off']))}. Recording times will be wrong."
        elif off:
            level, why = "warn", f"{len(off)} of {len(mine)} cameras are not connected to it."
        else:
            level, why = ("ok", "Working.") if r["checked"] else ("unknown", "Not checked yet.")
        recout.append({k: r[k] for k in ("rec", "type", "ok", "model", "firmware", "clock_off", "feed", "checked")} |
                      {"level": level, "why": why, "disks": disks, "id": d and d["id"], "name": d["name"] if d else h, "mac": d and d["mac"],
                       "port": d and d["port"], "drops": d["drops"] if d else 0, "connected": len(mine) - len(off),
                       "channels": [{"ch": x["ch"], "name": names.get(x["device_id"]) or x["name"], "ip": x["ip"], "id": x["device_id"], "state": x["state"],
                                     "streams": x.get("streams", [])} for x in mine]})
    return out, plist, recout


def recs_up(recrows, mine):
    """Only trust 'not connected' from a recorder that answers."""
    return any(recrows.get(x["rec"], {}).get("ok") for x in mine)


def wall_cameras():
    """(recorder, channel) or Protect id -> camera id on this video wall."""
    out = {}
    for cam in load_wall_config().get("cameras") or []:
        if str(cam.get("id", "")).startswith("unifi_"):
            out[cam["id"][6:]] = cam["id"]
            continue
        u = urllib.parse.urlsplit(cam.get("url", ""))
        m = re.search(r"channel=(\d+)", u.query)
        if u.hostname and m:
            out[(u.hostname, int(m.group(1)))] = cam["id"]
    return out


def snap_url(cam_id, d, mine, recrows):
    if cam_id:
        try:
            return f"/static/snapshots/{cam_id}.jpg?t={int(os.path.getmtime(f'{BASE}/static/snapshots/{cam_id}.jpg'))}"
        except OSError:
            pass
    live = any(x["state"] == "Connected" and recrows.get(x["rec"], {}).get("type") == "reolink" for x in mine)
    return f"/api/cameras/{d['id']}/picture?t={int(time.time() // 300)}" if live or d["protect_id"] and d["protect_state"] == "CONNECTED" else ""


# ── Web ───────────────────────────────────────────────────────────────────────
def public_settings():
    s = load_settings()
    return {"enabled": s["enabled"], "unifi_host": s["unifi_host"], "unifi_site": s["unifi_site"], "has_key": bool(s["unifi_key"]),
            "key_set": s["unifi_key_set"],
            "has_protect_key": bool(s["protect_key"]), "protect_key_set": s["protect_key_set"],
            "has_access_key": bool(s["access_key"]), "access_key_set": s["access_key_set"], "cam_user": s["cam_user"], "has_pw": [bool(x) for x in s["cam_pw"]], "subnets": s["subnets"],
            "subnets_auto": ", ".join(auto_nets()),
            "auto_restart": s["auto_restart"], "site_name": s["site_name"], "protect_alarm": s["protect_alarm"],
            "has_webhook": bool(s["alert_webhook"]), "webhook_host": urllib.parse.urlsplit(s["alert_webhook"]).netloc if s["alert_webhook"] else "",
            "mqtt_host": s["mqtt_host"], "mqtt_port": s["mqtt_port"], "mqtt_user": s["mqtt_user"], "has_mqtt_pw": bool(s["mqtt_pw"]),
            "mqtt_topic": s["mqtt_topic"], "mqtt_tls": s["mqtt_tls"]}


def valid_net(x):
    try:
        n = ipaddress.ip_network(x, strict=False)
    except ValueError:
        return False
    return n.version == 4 and n.is_private and n.prefixlen >= 22


def alert_settings(s, b):
    """Check and copy the alert settings. Returns an error sentence, or ''."""
    url = str(b.get("alert_webhook") or "").strip()
    if url and not re.fullmatch(r"https?://[^\s/]+(/\S*)?", url):
        return "The app address should start with http:// or https://"
    alarm = str(b.get("protect_alarm") or "").strip()
    if alarm and not re.fullmatch(r"[A-Za-z0-9_\-]{4,120}", alarm):
        return "The UniFi alarm webhook ID should be letters, numbers and dashes only (the last part of its trigger address)."
    host = str(b.get("mqtt_host") or "").strip()
    if host and not re.fullmatch(r"[A-Za-z0-9.\-]{1,200}", host):
        return "The MQTT broker should be an address like 192.168.1.10"
    try:
        port = int(b.get("mqtt_port") or 1883)
        assert 0 < port < 65536
    except (ValueError, AssertionError):
        return "The MQTT port should be a number like 1883"
    topic = str(b.get("mqtt_topic") or "videowall/alerts").strip()
    if not re.fullmatch(r"[^#+\s]{1,200}", topic):
        return "The MQTT topic cannot contain spaces, # or +"
    if url:
        s["alert_webhook"] = url
    elif b.get("clear_webhook"):
        s["alert_webhook"] = ""
    if b.get("alarm_from_form"):
        s["protect_alarm"] = alarm
    s.update(auto_restart=bool(b.get("auto_restart")), site_name=str(b.get("site_name") or "").strip()[:80], mqtt_host=host,
             mqtt_port=port, mqtt_user=str(b.get("mqtt_user") or "").strip()[:120], mqtt_topic=topic, mqtt_tls=bool(b.get("mqtt_tls")))
    if b.get("mqtt_pw"):
        s["mqtt_pw"] = str(b["mqtt_pw"])[:200]
    elif b.get("clear_mqtt_pw") or not s["mqtt_user"]:
        s["mqtt_pw"] = ""
    return ""


def register(app, login_required, load_config, save_config):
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
        devs, ports, recs = inventory()
        return jsonify({"now": time.time(), "devices": devs, "ports": ports, "recorders": recs, "status": _status, "settings": public_settings()})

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
        if host != s["unifi_host"]:
            s.update(protect_key="", protect_key_set=0, access_key="", access_key_set=0)
        s.update(unifi_host=host, subnets=nets, enabled=bool(b.get("enabled", s["enabled"])),
                 unifi_site=re.sub(r"[^\w\-]", "", str(b.get("unifi_site") or "default")) or "default",
                 cam_user=str(b.get("cam_user") or "admin").strip()[:60])
        for name in ("unifi_key", "protect_key", "access_key"):
            key = str(b.get(name) or "").strip()
            if key and not re.fullmatch(r"[\x21-\x7e]{16,300}", key):
                return jsonify({"ok": False, "msg": "That does not look like an API key."}), 400
            if key:
                s[name], s[name + "_set"] = key, time.time()
            elif name in (b.get("clear_keys") or []):
                s[name], s[name + "_set"] = "", 0
        if "auto_restart" in b:
            err = alert_settings(s, b)
            if err:
                return jsonify({"ok": False, "msg": err}), 400
        for i, p in enumerate((b.get("cam_pw") or [])[:3]):
            if p:
                s["cam_pw"][i] = str(p)[:120]
        for i in b.get("clear_pw") or []:
            if i in (0, 1, 2):
                s["cam_pw"][i] = ""
        save_settings(s)
        _wake.set()
        return jsonify({"ok": True, "settings": public_settings()})

    @bp.route("/api/cameras/unifi-test", methods=["POST"])
    @login_required
    def unifi_test():
        s, b = load_settings(), json_body()
        if b is None or not s["unifi_host"]:
            return jsonify({"ok": False, "msg": "Save the UniFi address first."}), 400
        what = b.get("app", "network")
        try:
            if what == "protect":
                if not protect_key(s):
                    raise UnifiError("Save an API key first.")
                own = [x for x in protect(s, "/cameras") if x.get("state") == "CONNECTED"]
                return jsonify({"ok": True, "msg": f"Protect connected. {len(own)} cameras online there."})
            if what == "access":
                if not s["access_key"]:
                    raise UnifiError("Save an Access API key first.")
                unifi_req(s, "/api/v1/developer/devices", s["access_key"], app="UniFi Access", port=12445, bearer=True)
                return jsonify({"ok": True, "msg": "Access accepted the key."})
            if not s["unifi_key"]:
                raise UnifiError("Save the UniFi API key first.")
            d = unifi_get(s, "stat/device")
            return jsonify({"ok": True, "msg": f"Connected. {sum(1 for x in d if x.get('port_table'))} switches found."})
        except UnifiError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400

    @bp.route("/sw.js")
    def service_worker():
        return Response(SERVICE_WORKER, mimetype="application/javascript", headers={"Cache-Control": "no-cache"})

    @bp.route("/manifest.webmanifest")
    def manifest():
        p = (load_config() or {}).get("portal") or {}
        main = isinstance(p, dict) and p.get("host") and request.host.split(":")[0].lower() == str(p["host"]).lower()
        title = str(p.get("title") or "Video walls") if main else f"Cameras {socket.gethostname()}"
        return Response(json.dumps({"name": title, "short_name": "Screens" if main else "Cameras", "start_url": "/screens" if main else "/cameras",
                                    "scope": "/", "display": "standalone", "background_color": "#0d1117", "theme_color": "#161b22",
                                    "icons": [{"src": f"/cameras-icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png"} for n in (180, 192, 512)]}),
                        mimetype="application/manifest+json")

    icons = {}

    @bp.route("/cameras-icon-<int:size>.png")
    def icon(size):
        if size not in (180, 192, 512):
            return "", 404
        if size not in icons:
            icons[size] = app_icon(size)
        return Response(icons[size], mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @bp.route("/api/cameras/push")
    @login_required
    def push_list():
        with Db() as c:
            phones = [dict(r) for r in c.execute("SELECT id,name,added,last_ok,fails FROM push_subs ORDER BY added")]
        if not push_ready():
            return jsonify({"ready": False, "phones": phones, "msg": "This video wall is missing the python3-cryptography package."})
        return jsonify({"ready": True, "key": vapid_keys()[1], "phones": phones})

    @bp.route("/api/cameras/push", methods=["POST"])
    @login_required
    def push_add():
        b = json_body()
        sub = isinstance(b, dict) and b.get("subscription")
        keys = isinstance(sub, dict) and sub.get("keys")
        if not (isinstance(keys, dict) and push_endpoint_ok(sub.get("endpoint", "")) and
                re.fullmatch(r"[\w-]{80,100}", str(keys.get("p256dh", ""))) and re.fullmatch(r"[\w-]{16,30}", str(keys.get("auth", "")))):
            return jsonify({"ok": False, "msg": "This phone gave an unexpected answer. Alerts were not turned on."}), 400
        name = str(b.get("name") or "").strip()[:60] or "Phone"
        with Db() as c:
            c.execute("INSERT INTO push_subs(endpoint,p256dh,auth,name,added) VALUES(?,?,?,?,?) "
                      "ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth, name=excluded.name, fails=0",
                      (sub["endpoint"], keys["p256dh"], keys["auth"], name, time.time()))
        return jsonify({"ok": True, "msg": f"Alerts are on for {name}."})

    @bp.route("/api/cameras/push/<int:pid>/delete", methods=["POST"])
    @login_required
    def push_delete(pid):
        if json_body() is None:
            return jsonify({"ok": False, "msg": "Bad request"}), 400
        with Db() as c:
            c.execute("DELETE FROM push_subs WHERE id=?", (pid,))
        return jsonify({"ok": True})

    @bp.route("/api/cameras/alerts")
    @login_required
    def alerts():
        """Recent alerts, newest first. ?since=<unix time> gives only newer ones (for the phone app)."""
        try:
            since = float(request.args.get("since") or 0)
        except ValueError:
            since = 0
        with Db() as c:
            rows = [dict(r) for r in c.execute("SELECT id,ts,kind,device_id,title,text,result FROM alerts WHERE ts>? ORDER BY ts DESC LIMIT 50", (since,))]
            open_ = [dict(r) for r in c.execute("SELECT key,since,tries,alerted FROM heal WHERE since>0")]
        for r in rows:
            r["result"] = json.loads(r["result"] or "{}")
        return jsonify({"alerts": rows, "open": open_, "auto_restart": load_settings()["auto_restart"]})

    @bp.route("/api/cameras/alert-test", methods=["POST"])
    @login_required
    def alert_test():
        if json_body() is None:
            return jsonify({"ok": False, "msg": "Bad request"}), 400
        s = load_settings()
        with Db() as c:
            phones = c.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0]
        if not (s["alert_webhook"] or s["mqtt_host"] or s["protect_alarm"] or phones):
            return jsonify({"ok": False, "msg": "Turn on alerts on a phone, or save another place to send alerts, first."}), 400
        res = alert("test", "Test alert", "This is a test from the video wall camera helper. Alerts reach you here.", wait=True)
        names = {"app": "App address", "mqtt": "MQTT", "unifi": "UniFi Protect", "phones": "Phones"}
        msg = ". ".join(f"{names[k]}: {v}" for k, v in res.items())
        return jsonify({"ok": all(v == "sent" for v in res.values()), "msg": msg}), 200

    @bp.route("/api/cameras/<int:dev>/reboot", methods=["POST"])
    @login_required
    def do_reboot(dev):
        b = json_body()
        if not isinstance(b, dict) or b.get("confirm") is not True:
            return jsonify({"ok": False, "msg": "Please confirm the restart."}), 400
        if not load_settings()["enabled"]:
            return jsonify({"ok": False, "msg": "Turn the camera helper on in Settings first."}), 400
        try:
            return jsonify({"ok": True, "msg": reboot(dev)})
        except UnifiError as e:
            return jsonify({"ok": False, "msg": str(e)}), 409

    pictures, picture_lock = {}, threading.Lock()

    @bp.route("/api/cameras/<int:dev>/hide", methods=["POST"])
    @login_required
    def hide(dev):
        b = json_body()
        if not isinstance(b, dict) or not isinstance(b.get("hide"), bool):
            return jsonify({"ok": False, "msg": "Bad request"}), 400
        with Db() as c:
            n = c.execute("UPDATE devices SET kind=? WHERE id=? AND kind=?", (*(("hidden", dev, "camera") if b["hide"] else ("camera", dev, "hidden")),)).rowcount
        return jsonify({"ok": True}) if n else (jsonify({"ok": False, "msg": "That device cannot be changed."}), 400)

    @bp.route("/api/cameras/<int:dev>/picture")
    @login_required
    def picture(dev):
        with Db() as c:
            r = c.execute("SELECT protect_id FROM devices WHERE id=?", (dev,)).fetchone()
            reo = c.execute("SELECT ch.rec,ch.ch FROM channels ch JOIN recorders r ON r.rec=ch.rec WHERE r.type='reolink' AND ch.device_id=?", (dev,)).fetchone()
        if not r or not (r["protect_id"] or reo):
            return "", 404
        if dev not in pictures or time.time() - pictures[dev][0] > 240:
            s, data = load_settings(), None
            try:
                if reo:
                    cred = reolinks(s).get(reo["rec"])
                    with picture_lock:      # one at a time: recorders are slow at this
                        data = reo_picture(reo["rec"], cred, reo["ch"]) if cred else None
                else:
                    data = protect(s, f"/cameras/{urllib.parse.quote(r['protect_id'])}/snapshot", raw=True)
            except (UnifiError, ReolinkRefused, OSError, ValueError, subprocess.SubprocessError):
                pass
            if not data:
                return "", 502
            pictures[dev] = (time.time(), data)
        return Response(pictures[dev][1], mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=240"})

    @bp.route("/api/cameras/<int:dev>/add-to-wall", methods=["POST"])
    @login_required
    def add_to_wall(dev):
        if json_body() is None:
            return jsonify({"ok": False, "msg": "Bad request"}), 400
        with Db() as c:
            r = c.execute("SELECT * FROM devices WHERE id=?", (dev,)).fetchone()
        if not r or not r["protect_id"]:
            return jsonify({"ok": False, "msg": "Only UniFi Protect cameras are added from here."}), 400
        try:
            url, sub = protect_streams(load_settings(), r["protect_id"])
        except UnifiError as e:
            return jsonify({"ok": False, "msg": str(e)}), 409
        cfg, cid = load_config(), "unifi_" + r["protect_id"]
        cams = cfg.get("cameras") or []
        cam = next((x for x in cams if x.get("id") == cid), None)
        if cam is None:
            cam = {"id": cid, "name": r["name"] or "UniFi camera"}
            cams.append(cam)
        # "fit" keeps the shape: door readers send a tall picture
        cam.update(url=url, substream=sub, use_substream=True, fill_mode=cam.get("fill_mode", "fit"))
        cfg["cameras"] = cams
        save_config(cfg)
        with Db() as c:
            log(c, dev, "wall", "Added to this video wall's camera list")
        return jsonify({"ok": True, "msg": "Added. Open Video wall and drag it onto a TV."})

    app.register_blueprint(bp)
