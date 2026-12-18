#!/usr/bin/env python3
import os, re, io, signal as _signal, subprocess, socket, yaml, psutil, hashlib, hmac, secrets, json, smtplib, threading, shutil
import ssl, urllib.request
from pathlib import Path
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file
from functools import wraps

CONFIG_PATH = "/opt/videowall/config.yml"
SECRET_FILE = "/opt/videowall/.secret"
STATE_FILE  = "/opt/videowall/state.json"
SNAP_DIR    = "/opt/videowall/static/snapshots"
VERSION     = "1.0"
BUILT_BY    = "Jorge Martinez"
COMPANY     = "JJ Smart Solutions"
COMPANY_URL = "https://jjsmartsolutions.com"

app = Flask(__name__, template_folder="/opt/videowall/templates", static_folder="/opt/videowall/static")
app.jinja_env.globals.update(enumerate=enumerate, len=len, VERSION=VERSION,
                              BUILT_BY=BUILT_BY, COMPANY=COMPANY, COMPANY_URL=COMPANY_URL)

Path(SNAP_DIR).mkdir(parents=True, exist_ok=True)

if Path(SECRET_FILE).exists():
    app.secret_key = Path(SECRET_FILE).read_text().strip()
else:
    key = secrets.token_hex(32)
    Path(SECRET_FILE).write_text(key); os.chmod(SECRET_FILE, 0o600)
    app.secret_key = key

# ── Several video walls behind one address ────────────────
# One wall can show another one's pages under a path such as /left (nginx passes them through).
# Those requests carry a shared secret, so the other wall trusts the login done on the main address.
PROXY_SECRET_FILE = "/opt/videowall/.proxy_secret"
# each wall keeps its own login cookie, so two walls on one address never overwrite each other's login
app.config.update(SESSION_COOKIE_NAME="vw_" + (re.sub(r"[^A-Za-z0-9]", "", socket.gethostname()) or "session"),
                  SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=timedelta(days=30))


def proxy_secret():
    try:
        return Path(PROXY_SECRET_FILE).read_text().strip()
    except OSError:
        return ""


class _Passthrough:
    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, env, start):
        got, sec = env.pop("HTTP_X_VW_PROXY", ""), proxy_secret()
        prefix = env.pop("HTTP_X_FORWARDED_PREFIX", "")
        if got and len(sec) >= 32 and hmac.compare_digest(got, sec):
            env["vw.trusted"] = True
            if re.fullmatch(r"/[a-z0-9-]{1,30}", prefix):
                env["SCRIPT_NAME"] = prefix
        return self.wsgi(env, start)


app.wsgi_app = _Passthrough(app.wsgi_app)


def portal():
    """The 'portal' block of config.yml: the main address and the walls shown there. Empty when not used."""
    try:
        p = load_config().get("portal") or {}
    except Exception:
        return {}
    return p if isinstance(p, dict) and p.get("host") else {}


def on_portal(p=None):
    p = p if p is not None else portal()
    return bool(p) and request.host.split(":")[0].lower() == str(p["host"]).lower()

def load_config():
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)

def save_config(cfg):
    with open(CONFIG_PATH,'w') as f:
        yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

def hash_pw(pw): return hashlib.sha256(pw.encode()).hexdigest()

def login_required(f):
    @wraps(f)
    def d(*a,**kw):
        if not (session.get('logged_in') or request.environ.get('vw.trusted')):
            back = request.full_path.rstrip('?') if request.method == 'GET' and not request.path.startswith('/api/') else None
            return redirect(url_for('login', next=back))
        return f(*a,**kw)
    return d

def sysinfo():
    ips = []
    for iface,addrs in psutil.net_if_addrs().items():
        for a in addrs:
            if a.family==socket.AF_INET and not a.address.startswith('127.'):
                ips.append(f"{iface}: {a.address}")
    try:
        r = subprocess.run(["xrandr","--query"],capture_output=True,text=True,env={**os.environ,"DISPLAY":":0"})
        displays = [l for l in r.stdout.splitlines() if ' connected' in l]
    except Exception: displays=[]
    try:
        state = json.loads(Path(STATE_FILE).read_text()) if Path(STATE_FILE).exists() else {}
    except Exception: state={}
    vm = psutil.virtual_memory()
    return {
        'hostname': socket.gethostname(), 'ips': ips,
        'cpu': psutil.cpu_percent(interval=0.5),
        'ram_pct': vm.percent, 'ram_used': f"{vm.used//(1024**2)}MB", 'ram_total': f"{vm.total//(1024**2)}MB",
        'disk_pct': psutil.disk_usage('/').percent,
        'displays': displays, 'rotation_state': state,
        'now': datetime.now().strftime('%a %H:%M'),
    }

def take_snap_bg(cam_id, url):
    out = f"{SNAP_DIR}/{cam_id}.jpg"
    try:
        subprocess.run(["ffmpeg","-rtsp_transport","tcp","-i",url,
                        "-frames:v","1","-update","1","-q:v","3",out,"-y"],
                       capture_output=True, timeout=20)
    except Exception: pass

# ── Auth ──────────────────────────────────────────────────
@app.route('/login', methods=['GET','POST'])
def login():
    if request.environ.get('vw.trusted'):
        return redirect(url_for('layout_page'))     # passed through from the main address: already logged in there
    if request.method == 'POST':
        cfg = load_config()
        if hash_pw(request.form.get('password','')) == cfg.get('system',{}).get('admin_password_hash',''):
            session['logged_in'] = True; session.permanent = True
            nxt = request.args.get('next', '')
            if re.fullmatch(r"/(?![/\\])[^\s]*", nxt):
                return redirect(nxt)
            return redirect(url_for('screens_page') if on_portal() else url_for('layout_page'))
        flash('Invalid password')
    return render_template('login.html')

@app.route('/logout')
def logout():
    if request.environ.get('vw.trusted'):
        return redirect('/logout')                   # log out on the main address, which holds the login
    session.clear(); return redirect(url_for('login'))

# ── Pages ─────────────────────────────────────────────────
def reload_display():
    """Send SIGUSR1 to the supervisor for a live reload (no Xorg restart)."""
    pid = 0
    try:
        r = subprocess.run(
            ['systemctl', 'show', '-p', 'MainPID', '--value', 'videowall-display'],
            capture_output=True, text=True, timeout=5)
        pid = int(r.stdout.strip())
    except Exception as e:
        app.logger.warning(f"reload_display systemctl lookup failed: {e}")

    if pid <= 0:
        try:
            r = subprocess.run(['pgrep', '-f', 'supervisor.py'],
                               capture_output=True, text=True, timeout=5)
            pid = int(r.stdout.strip().split()[0])
        except Exception as e:
            app.logger.warning(f"reload_display pgrep fallback failed: {e}")

    if pid > 0:
        try:
            os.kill(pid, _signal.SIGUSR1)
        except Exception as e:
            app.logger.error(f"reload_display kill({pid}, SIGUSR1) failed: {e}")
    else:
        app.logger.error("reload_display: supervisor PID not found, reload skipped")


@app.route('/')
@app.route('/layout')
@login_required
def layout_page():
    """Landing page: drag-and-drop layout editor."""
    client_ip = request.remote_addr or ''
    if client_ip.startswith('10.42.'):
        return redirect(url_for('wifi_setup_page'))
    if request.path == '/' and not request.environ.get('vw.trusted') and on_portal():
        return redirect(url_for('screens_page'))
    return render_template('layout.html', hostname=socket.gethostname())

@app.route('/dashboard')
@login_required
def dashboard():
    client_ip = request.remote_addr or ''
    if client_ip.startswith('10.42.'):
        return redirect(url_for('wifi_setup_page'))
    return render_template('dashboard.html', cfg=load_config(), sys=sysinfo())

@app.route('/config')
@login_required
def config_page():
    # When the client is connecting via the AP hotspot (10.42.0.x), redirect to the
    # simplified WiFi-setup page — only WiFi + SSH needed, not the full config UI.
    client_ip = request.remote_addr or ''
    if client_ip.startswith('10.42.'):
        return redirect(url_for('wifi_setup_page'))
    return render_template('config.html', cfg=load_config())

@app.route('/wifi-setup')
@login_required
def wifi_setup_page():
    return render_template('wifi_setup.html')

# ── Cameras ───────────────────────────────────────────────
@app.route('/api/camera/add', methods=['POST'])
@login_required
def camera_add():
    cfg = load_config()
    cam_id = request.form.get('cam_id','').strip().replace(' ','_').lower()
    cam = {'id':cam_id,'name':request.form.get('cam_name','').strip(),
           'url':request.form.get('cam_url','').strip(),
           'substream':request.form.get('cam_sub','').strip(),'use_substream':False,
           'fill_mode': request.form.get('cam_fill','stretch')}
    if not cam_id or not cam['url']:
        flash('Camera ID and URL are required')
    elif any(c['id']==cam_id for c in cfg.get('cameras',[])):
        flash(f"ID '{cam_id}' already exists")
    else:
        cfg.setdefault('cameras',[]).append(cam)
        save_config(cfg)
        reload_display()
        threading.Thread(target=take_snap_bg,args=(cam_id,cam['url']),daemon=True).start()
        flash(f"Camera '{cam['name']}' added")
    return redirect(url_for('config_page')+'#cameras')

@app.route('/api/camera/delete', methods=['POST'])
@login_required
def camera_delete():
    cfg = load_config(); cam_id = request.form.get('cam_id','')
    cfg['cameras'] = [c for c in cfg.get('cameras',[]) if c['id']!=cam_id]
    for pl in cfg.get('playlists',[]):
        for step in pl.get('rotation',[]):
            step['cameras'] = [c for c in step.get('cameras',[]) if c!=cam_id]
    save_config(cfg)
    reload_display()
    snap = Path(f"{SNAP_DIR}/{cam_id}.jpg")
    if snap.exists(): snap.unlink()
    flash('Camera removed'); return redirect(url_for('config_page')+'#cameras')

@app.route('/api/camera/toggle-sub', methods=['POST'])
@login_required
def camera_toggle_sub():
    cfg = load_config(); cam_id = request.form.get('cam_id','')
    for c in cfg.get('cameras',[]):
        if c['id']==cam_id: c['use_substream']=not c.get('use_substream',False); break
    save_config(cfg); reload_display(); return redirect(url_for('config_page')+'#cameras')

# ── Playlists ─────────────────────────────────────────────
@app.route('/api/playlist/add', methods=['POST'])
@login_required
def playlist_add():
    cfg = load_config()
    pl_id = request.form.get('pl_id','').strip().replace(' ','_').lower()
    if not pl_id: flash('Playlist ID required'); return redirect(url_for('config_page')+'#playlists')
    if any(p['id']==pl_id for p in cfg.get('playlists',[])):
        flash(f"Playlist '{pl_id}' already exists"); return redirect(url_for('config_page')+'#playlists')
    cfg.setdefault('playlists',[]).append({
        'id': pl_id, 'name': request.form.get('pl_name','New Playlist'), 'rotation':[]
    })
    save_config(cfg); flash('Playlist created.', 'success'); return redirect(url_for('config_page')+'#playlists')

@app.route('/api/playlist/delete', methods=['POST'])
@login_required
def playlist_delete():
    cfg = load_config(); pl_id = request.form.get('pl_id','')
    cfg['playlists'] = [p for p in cfg.get('playlists',[]) if p['id']!=pl_id]
    save_config(cfg); flash('Playlist deleted.', 'success'); return redirect(url_for('config_page')+'#playlists')

@app.route('/api/playlist/step/add', methods=['POST'])
@login_required
def step_add():
    cfg = load_config(); pl_id = request.form.get('pl_id','')
    step = {'name':request.form.get('step_name','New Step'),
            'layout':int(request.form.get('layout',1)),
            'duration':int(request.form.get('duration',10)),'cameras':[]}
    for pl in cfg.get('playlists',[]):
        if pl['id']==pl_id: pl.setdefault('rotation',[]).append(step); break
    save_config(cfg); flash('Step added'); return redirect(url_for('config_page')+'#playlists')

@app.route('/api/playlist/step/update', methods=['POST'])
@login_required
def step_update():
    cfg = load_config()
    pl_id = request.form.get('pl_id',''); step_idx = int(request.form.get('step_idx',0))
    for pl in cfg.get('playlists',[]):
        if pl['id']==pl_id and step_idx < len(pl.get('rotation',[])):
            step = pl['rotation'][step_idx]
            step['name']     = request.form.get('step_name', step['name'])
            lraw = request.form.get('layout', str(step['layout']))
            try: step['layout'] = int(lraw)
            except ValueError: step['layout'] = lraw
            step['duration'] = int(request.form.get('duration', step['duration']))
            step['cameras']  = request.form.getlist('cameras')
            break
    save_config(cfg); flash('Step saved.', 'success')
    reload_display()
    return redirect(url_for('config_page')+'#playlists')

@app.route('/api/playlist/step/delete', methods=['POST'])
@login_required
def step_delete():
    cfg = load_config()
    pl_id = request.form.get('pl_id',''); step_idx = int(request.form.get('step_idx',0))
    for pl in cfg.get('playlists',[]):
        if pl['id']==pl_id:
            try: del pl['rotation'][step_idx]
            except IndexError: pass
            break
    save_config(cfg); flash('Step removed')
    reload_display()
    return redirect(url_for('config_page')+'#playlists')

@app.route('/api/playlist/step/move', methods=['POST'])
@login_required
def step_move():
    cfg = load_config()
    pl_id = request.form.get('pl_id',''); step_idx = int(request.form.get('step_idx',0))
    direction = request.form.get('direction','up')
    for pl in cfg.get('playlists',[]):
        if pl['id']==pl_id:
            rot = pl.get('rotation',[])
            if direction=='up' and step_idx>0:
                rot[step_idx-1],rot[step_idx]=rot[step_idx],rot[step_idx-1]
            elif direction=='down' and step_idx<len(rot)-1:
                rot[step_idx+1],rot[step_idx]=rot[step_idx],rot[step_idx+1]
            break
    save_config(cfg)
    reload_display()
    return redirect(url_for('config_page')+'#playlists')

# ── Schedule ──────────────────────────────────────────────
@app.route('/api/schedule/add', methods=['POST'])
@login_required
def schedule_add():
    cfg = load_config(); mon_idx = int(request.form.get('monitor_id',1))-1
    rule = {
        'name':     request.form.get('rule_name','New Rule'),
        'playlist': request.form.get('playlist',''),
        'days':     request.form.getlist('days'),
        'start':    request.form.get('start','08:00'),
        'end':      request.form.get('end','20:00'),
    }
    try:
        cfg['monitors'][mon_idx].setdefault('schedule',[]).append(rule)
        save_config(cfg); flash('Schedule rule added')
        reload_display()
    except IndexError: flash('Invalid monitor')
    return redirect(url_for('config_page')+'#schedule')

@app.route('/api/schedule/delete', methods=['POST'])
@login_required
def schedule_delete():
    cfg = load_config()
    mon_idx = int(request.form.get('monitor_id',1))-1
    rule_idx = int(request.form.get('rule_idx',0))
    try:
        del cfg['monitors'][mon_idx]['schedule'][rule_idx]
        save_config(cfg); flash('Rule removed')
        reload_display()
    except IndexError: flash('Invalid index')
    return redirect(url_for('config_page')+'#schedule')

@app.route('/api/schedule/set-default', methods=['POST'])
@login_required
def schedule_set_default():
    cfg = load_config(); mon_idx = int(request.form.get('monitor_id',1))-1
    try:
        playlist = request.form.get('playlist','')
        cfg['monitors'][mon_idx]['default_playlist'] = playlist
        if playlist:
            cfg.pop('setup_mode', None)  # exit setup screen when a playlist is assigned
        save_config(cfg); flash('Default playlist updated')
        reload_display()
    except IndexError: flash('Invalid monitor')
    return redirect(url_for('config_page')+'#schedule')

# ── System ────────────────────────────────────────────────
@app.route('/api/system/save', methods=['POST'])
@login_required
def system_save():
    cfg = load_config()
    cfg['system']['alert_email_from']   = request.form.get('email_from','')
    cfg['system']['alert_email_to']     = request.form.get('email_to','')
    cfg['system']['gmail_app_password'] = request.form.get('gmail_pass','')
    cfg['system']['watchdog_interval']  = int(request.form.get('watchdog_interval',30))
    cfg['system']['debug_log']          = request.form.get('debug_log') == '1'
    pw = request.form.get('new_password','')
    if pw: cfg['system']['admin_password_hash'] = hash_pw(pw)
    save_config(cfg)
    reload_display()
    flash('Settings saved.', 'success')
    return redirect(url_for('config_page')+'#system')

@app.route('/api/restart', methods=['POST'])
@login_required
def restart():
    cfg = load_config()
    # If cameras and a playlist are configured, clear setup_mode automatically
    has_pl = any(m.get('default_playlist') for m in cfg.get('monitors', []))
    if cfg.get('cameras') and has_pl and cfg.get('setup_mode'):
        cfg.pop('setup_mode', None)
        save_config(cfg)
    reload_display()
    return jsonify({'ok':True})

@app.route('/api/reboot', methods=['POST'])
@login_required
def reboot():
    subprocess.Popen(['shutdown','-r','now']); return jsonify({'ok':True})

@app.route('/api/status')
@login_required
def status():
    return jsonify(sysinfo())

@app.route('/api/snapshot/<cam_id>', methods=['POST'])
@login_required
def snapshot(cam_id):
    cfg = load_config()
    cams = {c['id']:c for c in cfg.get('cameras',[])}
    if cam_id not in cams: return jsonify({'ok':False,'msg':'Not found'})
    cam = cams[cam_id]
    url = cam.get('substream',cam['url']) if cam.get('use_substream') and cam.get('substream') else cam['url']
    out = f"{SNAP_DIR}/{cam_id}.jpg"
    try:
        r = subprocess.run(["ffmpeg","-rtsp_transport","tcp","-i",url,
                            "-frames:v","1","-update","1","-q:v","3",out,"-y"],
                           capture_output=True, timeout=20)
        if r.returncode==0:
            return jsonify({'ok':True,'url':f"/static/snapshots/{cam_id}.jpg?t={int(os.path.getmtime(out))}"})
        return jsonify({'ok':False,'msg':'ffmpeg failed'})
    except Exception as e:
        return jsonify({'ok':False,'msg':str(e)})

@app.route('/api/test-email', methods=['POST'])
@login_required
def test_email():
    cfg=load_config(); s=cfg.get('system',{})
    try:
        msg=MIMEText('VideoWall email alert test — working correctly.')
        msg['Subject']='[VideoWall] Test Alert'; msg['From']=s['alert_email_from']; msg['To']=s['alert_email_to']
        with smtplib.SMTP_SSL('smtp.gmail.com',465) as srv:
            srv.login(s['alert_email_from'],s['gmail_app_password']); srv.send_message(msg)
        return jsonify({'ok':True,'msg':'Test email sent'})
    except Exception as e:
        return jsonify({'ok':False,'msg':str(e)})

@app.route('/api/camera/update', methods=['POST'])
@login_required
def camera_update():
    cfg = load_config()
    cam_id = request.form.get('cam_id','')
    for cam in cfg.get('cameras',[]):
        if cam['id'] == cam_id:
            cam['name']      = request.form.get('cam_name', cam['name']).strip()
            new_url          = request.form.get('cam_url', cam['url']).strip()
            url_changed      = new_url != cam['url']
            cam['url']       = new_url
            cam['substream'] = request.form.get('cam_sub', cam.get('substream','')).strip()
            cam['fill_mode'] = request.form.get('cam_fill', cam.get('fill_mode','stretch'))
            save_config(cfg)
            if url_changed:
                threading.Thread(target=take_snap_bg, args=(cam_id, new_url), daemon=True).start()
            flash(f"Camera '{cam['name']}' updated")
            reload_display()
            break
    return redirect(url_for('config_page')+'#cameras')

@app.route('/api/schedule/update', methods=['POST'])
@login_required
def schedule_update():
    cfg = load_config()
    mon_idx  = int(request.form.get('monitor_id',1)) - 1
    rule_idx = int(request.form.get('rule_idx',0))
    try:
        rule = cfg['monitors'][mon_idx]['schedule'][rule_idx]
        rule['name']     = request.form.get('rule_name', rule['name'])
        rule['playlist'] = request.form.get('playlist', rule['playlist'])
        rule['days']     = request.form.getlist('days')
        rule['start']    = request.form.get('start', rule['start'])
        rule['end']      = request.form.get('end', rule['end'])
        save_config(cfg)
        flash('Schedule rule updated.', 'success')
        reload_display()
    except IndexError:
        flash('Invalid rule.', 'danger')
    return redirect(url_for('config_page')+'#schedule')

@app.route('/api/screenshot')
@login_required
def screenshot():
    """Capture all connected monitors and return as JPEG."""
    import time as _time
    out = '/tmp/vw_screenshot.jpg'
    env = {**os.environ, 'DISPLAY': ':0'}
    # Remove old file first — scrot silently skips overwriting existing files
    try: os.remove(out)
    except FileNotFoundError: pass
    # scrot -z captures all screens, -q 85 = JPEG quality
    r = subprocess.run(
        ['scrot', '-z', '-q', '85', out],
        env=env, capture_output=True, text=True, timeout=10
    )
    if r.returncode != 0 or not os.path.exists(out):
        return jsonify({'ok': False, 'msg': r.stderr or 'scrot failed'}), 500
    ts = _time.strftime('%Y%m%d_%H%M%S')
    return send_file(out, mimetype='image/jpeg',
                     as_attachment=request.args.get('dl') == '1',
                     download_name=f'videowall_screenshot_{ts}.jpg')


# ─── Backup / Restore / Factory Reset ────────────────────────────────────────
DEFAULT_CONFIG = {
    'system': {
        'admin_password_hash': '',  # filled at runtime
        'alert_email_from': '',
        'alert_email_to': '',
        'gmail_app_password': '',
        'watchdog_interval': 30,
    },
    'cameras': [],
    'playlists': [],
    'monitors': [
        {'id': 1, 'name': 'Monitor 1', 'x': 0, 'y': 0, 'w': 1920, 'h': 1080, 'schedule': []}
    ],
    'setup_mode': True,
}

@app.route('/api/backup')
@login_required
def backup_download():
    import datetime as _dt
    ts   = _dt.datetime.now().strftime('%Y%m%d_%H%M%S')
    data = open(CONFIG_PATH, 'rb').read()
    buf  = io.BytesIO(data)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f'videowall_backup_{ts}.yml',
                     mimetype='application/x-yaml')

@app.route('/api/restore', methods=['POST'])
@login_required
def backup_restore():
    f = request.files.get('backup_file')
    if not f:
        flash('No file selected.', 'danger')
        return redirect(url_for('config_page') + '#system')
    try:
        data = yaml.safe_load(f.read())
        if not isinstance(data, dict) or 'system' not in data:
            flash('Invalid backup file — missing system section.', 'danger')
            return redirect(url_for('config_page') + '#system')
        # Remove setup_mode if present in backup
        data.pop('setup_mode', None)
        save_config(data)
        threading.Timer(1.0, reload_display).start()
        flash('Configuration restored successfully. Display restarting...', 'success')
    except Exception as e:
        flash(f'Restore failed: {e}', 'danger')
    return redirect(url_for('config_page') + '#system')

@app.route('/api/factory-reset', methods=['POST'])
@login_required
def factory_reset():
    confirm = request.form.get('confirm', '')
    if confirm != 'RESET':
        flash('Factory reset cancelled — type RESET to confirm.', 'danger')
        return redirect(url_for('config_page') + '#system')

    # Build fresh config
    cfg = dict(DEFAULT_CONFIG)
    cfg['system'] = dict(DEFAULT_CONFIG['system'])
    cfg['system']['admin_password_hash'] = hash_pw('videowall')

    # Regenerate setup screen (in case AP SSID changed, etc.)
    subprocess.run(['python3', '/opt/videowall/setup_screen_gen.py'], check=False)

    save_config(cfg)
    camhelper.wipe()

    # Start WiFi AP in background
    ap_cmd = (
        'nmcli con delete VideoWall-Hotspot 2>/dev/null; '
        'nmcli dev wifi hotspot '
        f'ifname {WIFI_IFACE or ""} con-name VideoWall-Hotspot '
        'ssid VideoWall-Setup password jjsmart123 band bg'
    )
    subprocess.Popen(['bash', '-c', ap_cmd])

    # Restart display service so supervisor picks up setup_mode
    threading.Timer(1.0, reload_display).start()

    session.clear()
    return redirect(url_for('login') + '?reset=1')


@app.route('/api/logs')
@login_required
def get_logs():
    lines  = min(int(request.args.get('lines', 150)), 1000)
    level  = request.args.get('level', 'all')
    log_file = '/var/log/videowall/supervisor.log'
    try:
        with open(log_file, errors='replace') as f:
            all_lines = f.readlines()
        if level == 'warning':
            all_lines = [l for l in all_lines if any(x in l for x in ('[WARNING]','[ERROR]','[CRITICAL]'))]
        elif level == 'error':
            all_lines = [l for l in all_lines if any(x in l for x in ('[ERROR]','[CRITICAL]'))]
        tail = all_lines[-lines:]
        return jsonify({'ok': True, 'lines': tail, 'total': len(all_lines),
                        'debug': load_config().get('system',{}).get('debug_log', False)})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})

@app.route('/api/logs/download')
@login_required
def download_logs():
    import time as _t
    ts = _t.strftime('%Y%m%d_%H%M%S')
    return send_file('/var/log/videowall/supervisor.log',
                     as_attachment=True,
                     download_name=f'videowall_log_{ts}.txt',
                     mimetype='text/plain')


@app.route('/api/monitor/rename', methods=['POST'])
@login_required
def monitor_rename():
    cfg     = load_config()
    mon_idx = int(request.form.get('monitor_id', 1)) - 1
    name    = request.form.get('name', '').strip()
    if not name:
        flash('Monitor name cannot be empty.', 'danger')
        return redirect(url_for('config_page') + '#schedule')
    try:
        cfg['monitors'][mon_idx]['name'] = name
        save_config(cfg)
        flash(f'Monitor renamed to "{name}".', 'success')
    except IndexError:
        flash('Invalid monitor.', 'danger')
    return redirect(url_for('config_page') + '#schedule')


# ─── Network management ──────────────────────────────────────────────────────
def _detect_ifaces():
    """Return (eth_iface, wifi_iface) — wifi_iface is None if no WiFi adapter."""
    eth, wifi = None, None
    try:
        out = subprocess.check_output(
            ['nmcli', '-t', '-f', 'DEVICE,TYPE', 'dev'],
            text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            parts = line.split(':')
            if len(parts) < 2:
                continue
            dev, typ = parts[0], parts[1]
            if dev == 'lo':
                continue
            if typ == 'ethernet' and not eth:
                eth = dev
            elif typ == 'wifi' and not wifi:
                wifi = dev
    except Exception:
        pass
    if not eth:
        try:
            out = subprocess.check_output(
                ['ip', '-o', 'link'], text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                parts = line.split()
                if len(parts) > 1:
                    dev = parts[1].rstrip(':')
                    if dev != 'lo' and not dev.startswith('wl') and not eth:
                        eth = dev
        except Exception:
            eth = 'eth0'
    return eth or 'eth0', wifi

ETH_IFACE, WIFI_IFACE = _detect_ifaces()
AP_CON = 'VideoWall-Hotspot'

def _setup_ap_active():
    """Return True if the VideoWall hotspot connection is currently active."""
    try:
        out = subprocess.check_output(
            ['nmcli', '-t', '-f', 'NAME,DEVICE', 'con', 'show', '--active'],
            text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            parts = line.split(':')
            if len(parts) >= 2 and parts[0] == AP_CON and parts[1] == WIFI_IFACE:
                return True
    except Exception:
        pass
    return False

# Background WiFi scan state
import time as _time
_wifi_scan_state: dict = {'status': 'idle', 'results': [], 'error': None}

def _wifi_scan_via_vif() -> list:
    """Scan for WiFi networks using a temporary virtual interface.

    Intel iwlwifi supports AP + managed concurrently on the same radio
    (up to 2 channels).  We spin up a short-lived managed interface,
    scan with iw, parse the results, then delete the interface.
    The AP is never interrupted.
    """
    SCAN_IF = 'wlan_scan'
    try:
        subprocess.run(['iw', 'phy', 'phy0', 'interface', 'add', SCAN_IF, 'type', 'managed'],
                       capture_output=True, timeout=5)
        subprocess.run(['ip', 'link', 'set', SCAN_IF, 'up'], capture_output=True, timeout=5)
        # Keep NM away from this temporary interface
        subprocess.run(['nmcli', 'dev', 'set', SCAN_IF, 'managed', 'no'],
                       capture_output=True, timeout=5)
        _time.sleep(0.5)
        out = subprocess.check_output(
            ['iw', 'dev', SCAN_IF, 'scan'],
            text=True, timeout=15, stderr=subprocess.DEVNULL)
        return _parse_iw_scan(out)
    finally:
        subprocess.run(['iw', 'dev', SCAN_IF, 'del'], capture_output=True, timeout=5)

def _parse_iw_scan(raw: str) -> list:
    nets, seen = [], set()
    cur: dict = {}
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith('BSS '):
            if cur.get('ssid') and cur['ssid'] not in seen:
                seen.add(cur['ssid']); nets.append(cur)
            cur = {'ssid': '', 'signal': 0, 'security': '', 'in_use': False, 'freq': 0}
        elif line.startswith('SSID:'):
            cur['ssid'] = line[5:].strip()
        elif line.startswith('signal:'):
            try: cur['signal'] = int(float(line.split(':')[1].strip().split()[0]) + 100)
            except Exception: pass
        elif line.startswith('freq:'):
            try: cur['freq'] = int(line.split(':')[1].strip())
            except Exception: pass
        elif 'WPA' in line or 'RSN' in line or 'Privacy' in line:
            cur['security'] = 'WPA2'
    if cur.get('ssid') and cur['ssid'] not in seen:
        nets.append(cur)
    return sorted([n for n in nets if n['ssid']], key=lambda x: -x['signal'])

def _wifi_scan_bg_vif():
    """Run the virtual-interface scan in a background thread."""
    global _wifi_scan_state
    try:
        nets = _wifi_scan_via_vif()
        _wifi_scan_state = {'status': 'done', 'results': nets, 'error': None}
    except Exception as e:
        _wifi_scan_state = {'status': 'error', 'results': [], 'error': str(e)}

def _iface_ip(iface):
    try:
        out = subprocess.check_output(['ip','addr','show', iface], text=True, stderr=subprocess.DEVNULL)
        m = re.search(r'inet ([\d./]+)', out)
        return m.group(1) if m else None
    except Exception:
        return None

def _eth_config():
    try:
        txt = open('/etc/network/interfaces').read()
        if f'iface {ETH_IFACE} inet static' in txt:
            mode = 'static'
            cfg = {}
            for key, pat in [('address', r'address\s+([\d./]+)'), ('gateway', r'gateway\s+([\d.]+)'), ('dns', r'dns-nameservers\s+(\S+)')]:
                m = re.search(pat, txt)
                if m: cfg[key] = m.group(1)
            return {'mode': mode, **cfg}
    except Exception:
        pass
    return {'mode': 'dhcp'}

@app.route('/api/network/status')
@login_required
def net_status():
    eth = _eth_config()
    eth['ip'] = _iface_ip(ETH_IFACE)
    wifi_ip    = _iface_ip(WIFI_IFACE) if WIFI_IFACE else None
    wifi_ssid  = None
    wifi_state = 'no_adapter' if not WIFI_IFACE else 'unavailable'
    ap_active  = False
    ap_ssid    = None
    try:
        out = subprocess.check_output(
            ['nmcli','-t','-f','DEVICE,STATE,CONNECTION','dev'], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            parts = line.split(':')
            if parts[0] == WIFI_IFACE:
                wifi_state = parts[1]
                wifi_ssid  = parts[2] if len(parts) > 2 and parts[2] != '--' else None
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ['nmcli','-t','-f','NAME,TYPE,DEVICE','con','show','--active'], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            parts = line.split(':')
            if len(parts) >= 2 and '802-11-wireless' in parts[1]:
                name = parts[0]
                mode_out = subprocess.check_output(
                    ['nmcli','-t','-f','802-11-wireless.mode','con','show', name],
                    text=True, stderr=subprocess.DEVNULL)
                if 'ap' in mode_out.lower():
                    ap_active = True
                    ap_ssid   = name
    except Exception:
        pass
    return jsonify({
        'eth':  {'iface': ETH_IFACE,  'ip': eth.pop('ip'), **eth},
        'wifi': {'iface': WIFI_IFACE, 'ip': wifi_ip, 'state': wifi_state, 'ssid': wifi_ssid},
        'ap':   {'active': ap_active, 'ssid': ap_ssid}
    })

@app.route('/api/network/eth', methods=['POST'])
@login_required
def net_eth():
    mode = request.form.get('mode','dhcp')
    try:
        txt = open('/etc/network/interfaces').read()
    except Exception:
        txt = 'source /etc/network/interfaces.d/*\nauto lo\niface lo inet loopback\n'
    block = f'\nallow-hotplug {ETH_IFACE}\n'
    if mode == 'static':
        ip  = request.form.get('ip','')
        mask= request.form.get('mask','24')
        gw  = request.form.get('gateway','')
        dns = request.form.get('dns','8.8.8.8')
        block += f'iface {ETH_IFACE} inet static\n    address {ip}/{mask}\n'
        if gw:  block += f'    gateway {gw}\n'
        block += f'    dns-nameservers {dns}\n'
    else:
        block += f'iface {ETH_IFACE} inet dhcp\niface {ETH_IFACE} inet6 auto\n'
    # Replace existing ETH block
    new_txt = re.sub(
        rf'\nallow-hotplug {ETH_IFACE}.*?(?=\n(?:allow-hotplug|auto (?!lo)|iface (?!lo)|$))',
        block, txt, flags=re.DOTALL)
    if new_txt == txt:
        new_txt = txt.rstrip() + '\n' + block
    with open('/etc/network/interfaces','w') as f:
        f.write(new_txt)
    # Apply in background so the HTTP response returns first
    subprocess.Popen(['bash','-c', f'sleep 2 && ifdown {ETH_IFACE} 2>/dev/null; ifup {ETH_IFACE}'])
    flash('Ethernet settings saved — applying in background. No reboot needed.', 'success')
    return redirect(url_for('config_page')+'#network')

@app.route('/api/network/wifi/scan', methods=['POST'])
@login_required
def wifi_scan():
    global _wifi_scan_state
    if not WIFI_IFACE:
        return jsonify({'ok': False, 'no_wifi': True,
                        'msg': 'No WiFi adapter detected. Connect this device via Ethernet cable.'})

    # Detect if the hotspot is active on the same adapter
    ap_on_wifi = False
    try:
        act = subprocess.check_output(
            ['nmcli', '-t', '-f', 'NAME,DEVICE,STATE', 'con', 'show', '--active'],
            text=True, stderr=subprocess.DEVNULL)
        for line in act.splitlines():
            parts = line.split(':')
            if len(parts) >= 2 and parts[0] == AP_CON and parts[1] == WIFI_IFACE:
                ap_on_wifi = True
    except Exception:
        pass

    if ap_on_wifi and shutil.which('iw'):
        # Intel iwlwifi supports AP + managed concurrently on the same radio.
        # Spin up a temporary virtual interface, scan (~8 s), return results directly.
        # The AP is never interrupted.
        try:
            nets = _wifi_scan_via_vif()
            return jsonify({'ok': True, 'networks': nets})
        except Exception as e:
            return jsonify({'ok': False, 'msg': f'Scan failed: {e}'})

    # Normal scan (no AP active, or iw unavailable)
    try:
        subprocess.run(['nmcli', 'dev', 'wifi', 'rescan', 'ifname', WIFI_IFACE],
                       timeout=8, check=False, stderr=subprocess.DEVNULL)
        out = subprocess.check_output(
            ['nmcli', '--terse', '-f', 'IN-USE,SSID,SIGNAL,SECURITY',
             'dev', 'wifi', 'list', 'ifname', WIFI_IFACE],
            text=True, timeout=10, stderr=subprocess.DEVNULL)
        nets, seen = [], set()
        for line in out.splitlines():
            parts = line.split(':')
            if len(parts) < 3: continue
            ssid = parts[1].strip()
            if not ssid or ssid in seen: continue
            seen.add(ssid)
            nets.append({'in_use': parts[0].strip() == '*', 'ssid': ssid,
                         'signal': int(parts[2]) if parts[2].isdigit() else 0,
                         'security': parts[3].strip() if len(parts) > 3 else ''})
        nets.sort(key=lambda x: -x['signal'])
        return jsonify({'ok': True, 'networks': nets})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})

@app.route('/api/network/wifi/scan_status', methods=['GET'])
@login_required
def wifi_scan_status():
    return jsonify(_wifi_scan_state)

_wifi_connect_status: dict = {'phase': 'idle', 'ip': None, 'error': None}
_wifi_connect_lock = threading.Lock()

def _get_wifi_phy():
    try:
        out = subprocess.check_output(['iw','dev', WIFI_IFACE,'info'],
                                      text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            if 'wiphy' in line:
                return 'phy' + line.split('wiphy')[-1].strip()
    except Exception:
        pass
    return 'phy0'

def _test_wifi_creds(ssid, pwd):
    """Test WPA password on a virtual interface without touching the AP.
    Returns True (correct), False (wrong password), or None (inconclusive/open)."""
    if not shutil.which('wpa_supplicant') or not shutil.which('iw'):
        return None
    vif = 'vwtest0'
    conf = '/tmp/vw_wpa_test.conf'
    proc = None
    try:
        subprocess.run(['iw', 'phy', _get_wifi_phy(), 'interface', 'add', vif, 'type', 'managed'],
                       check=True, timeout=6, capture_output=True)
        subprocess.run(['ip', 'link', 'set', vif, 'up'], timeout=5, capture_output=True)
        with open(conf, 'w') as f:
            f.write(f'ctrl_interface=/tmp/wpa_vwtest\nnetwork={{\n ssid="{ssid}"\n psk="{pwd}"\n key_mgmt=WPA-PSK\n}}\n')
        proc = subprocess.Popen(['wpa_supplicant', '-i', vif, '-c', conf],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        import select as _sel
        start = _time.time()
        while _time.time() - start < 12:
            if _sel.select([proc.stdout], [], [], 0.3)[0]:
                line = proc.stdout.readline()
                app.logger.debug(f'wpa_test: {line.rstrip()}')
                if 'CTRL-EVENT-CONNECTED' in line or 'Key negotiation completed' in line:
                    return True
                if ('CTRL-EVENT-DISCONNECTED' in line or '4-Way Handshake failed' in line or
                        'CTRL-EVENT-AUTH-REJECT' in line or 'pre-shared key may be incorrect' in line or
                        'reason=2' in line or 'reason=15' in line):
                    return False
        return None  # timeout / inconclusive
    except Exception as e:
        app.logger.warning(f'wpa_test error: {e}')
        return None
    finally:
        if proc:
            try: proc.kill()
            except Exception: pass
        subprocess.run(['iw', 'dev', vif, 'del'], capture_output=True, timeout=5)
        try: os.remove(conf)
        except Exception: pass

def _do_connect_bg(ssid, pw):
    global _wifi_connect_status
    def _set(phase, ip=None, error=None):
        with _wifi_connect_lock:
            _wifi_connect_status = {'phase': phase, 'ip': ip, 'error': error}

    # Phase 1: test credentials while AP is still up
    _set('testing')
    result = _test_wifi_creds(ssid, pw)
    if result is False:
        _set('auth_failed', error='Wrong password — check and try again')
        return

    # Phase 2: real connect (tears down AP)
    _set('connecting')
    try:
        cfg = load_config(); cfg['setup_mode'] = False; save_config(cfg)
    except Exception:
        pass
    subprocess.run(['nmcli','con','down',   AP_CON], capture_output=True, timeout=10)
    subprocess.run(['nmcli','con','delete', AP_CON], capture_output=True, timeout=10)
    _time.sleep(2)
    subprocess.run(['nmcli','dev','wifi','rescan','ifname', WIFI_IFACE],
                   timeout=8, check=False, capture_output=True)
    _time.sleep(3)
    subprocess.run(['nmcli','con','delete', ssid], capture_output=True, timeout=5)
    cmd = ['nmcli','dev','wifi','connect', ssid, 'ifname', WIFI_IFACE]
    if pw: cmd += ['password', pw]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
        if r.returncode != 0:
            _set('failed', error=(r.stdout or r.stderr or 'Connection failed').strip())
            return
    except subprocess.TimeoutExpired:
        _set('failed', error='Connection timed out')
        return
    except Exception as e:
        _set('failed', error=str(e))
        return

    # Phase 3: wait for DHCP
    _set('waiting_ip')
    for _ in range(15):
        _time.sleep(2)
        ip = _iface_ip(WIFI_IFACE)
        if ip:
            _set('done', ip=ip)
            return
    _set('done', ip=None)  # connected but no IP yet

@app.route('/api/network/wifi/connect', methods=['POST'])
@login_required
def wifi_connect():
    if not WIFI_IFACE:
        return jsonify({'ok': False, 'msg': 'No WiFi adapter detected on this device.'})
    ssid = request.form.get('ssid','')
    pw   = request.form.get('password','')
    if not ssid:
        return jsonify({'ok': False, 'msg': 'SSID required'})

    if _setup_ap_active():
        # Async path: test creds on virtual interface first, then connect
        with _wifi_connect_lock:
            _wifi_connect_status['phase'] = 'starting'
        threading.Thread(target=_do_connect_bg, args=(ssid, pw), daemon=True).start()
        return jsonify({'ok': True, 'async': True, 'ssid': ssid})

    # Synchronous path — not on AP
    try:
        cfg = load_config(); cfg['setup_mode'] = False; save_config(cfg)
    except Exception:
        pass
    subprocess.run(['nmcli','con','delete', ssid], capture_output=True, timeout=5)
    cmd = ['nmcli','dev','wifi','connect', ssid, 'ifname', WIFI_IFACE]
    if pw: cmd += ['password', pw]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            new_ip = _iface_ip(WIFI_IFACE) or ''
            return jsonify({'ok': True, 'new_ip': new_ip,
                            'msg': f'Connected to "{ssid}"' + (f' — IP: {new_ip}' if new_ip else '')})
        return jsonify({'ok': False, 'msg': (r.stdout or r.stderr).strip()})
    except subprocess.TimeoutExpired:
        return jsonify({'ok': False, 'msg': 'Connection timed out (30 s)'})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})

@app.route('/api/network/wifi/connect_status', methods=['GET'])
@login_required
def wifi_connect_status():
    with _wifi_connect_lock:
        return jsonify(_wifi_connect_status)

@app.route('/api/network/wifi/disconnect', methods=['POST'])
@login_required
def wifi_disconnect():
    if not WIFI_IFACE:
        return jsonify({'ok': False, 'msg': 'No WiFi adapter detected.'})
    try:
        subprocess.run(['nmcli','dev','disconnect', WIFI_IFACE], timeout=10, check=True, capture_output=True)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})

@app.route('/api/network/ap/start', methods=['POST'])
@login_required
def ap_start():
    ssid = request.form.get('ssid', 'VideoWall-Setup')
    pw   = request.form.get('password', 'jjsmart123')
    if len(pw) < 8:
        return jsonify({'ok': False, 'msg': 'Password must be at least 8 characters'})
    subprocess.run(['nmcli','con','delete', AP_CON], capture_output=True)
    try:
        r = subprocess.run([
            'nmcli','dev','wifi','hotspot',
            'ifname', WIFI_IFACE, 'con-name', AP_CON,
            'ssid', ssid, 'password', pw, 'band', 'bg'
        ], capture_output=True, text=True, timeout=20)
        if r.returncode == 0:
            # Disable WPS so phones get a password prompt, not a confusing PIN dialog
            subprocess.run(['nmcli','con','modify', AP_CON,
                            '802-11-wireless-security.wps-method', '0'],
                           capture_output=True)
            subprocess.run(['nmcli','con','up', AP_CON], capture_output=True, timeout=10)
            subprocess.run(['python3', '/opt/videowall/setup_screen_gen.py'], check=False)
            return jsonify({'ok': True, 'msg': f'AP "{ssid}" active — connect at 10.42.0.1'})
        return jsonify({'ok': False, 'msg': (r.stderr or r.stdout).strip()})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})

@app.route('/api/network/ap/stop', methods=['POST'])
@login_required
def ap_stop():
    try:
        subprocess.run(['nmcli','con','down',   AP_CON], capture_output=True, timeout=10)
        subprocess.run(['nmcli','con','delete', AP_CON], capture_output=True, timeout=10)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})



# ─────────────────────────────────────────────────────────────────────────────
# OTA Updates
# ─────────────────────────────────────────────────────────────────────────────

VW_REPO   = 'martinezmp3/videowall'
VW_DIR    = '/opt/videowall'
VW_BRANCH = 'main'

def _current_version():
    vf = os.path.join(VW_DIR, 'VERSION')
    try:
        return open(vf).read().strip()
    except Exception:
        return 'unknown'

@app.route('/api/system/update/check')
@login_required
def update_check():
    cur = _current_version()
    try:
        r = subprocess.run(
            ['curl', '-sf', f'https://api.github.com/repos/{VW_REPO}/commits/{VW_BRANCH}'],
            capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return jsonify({'ok': False, 'current': cur, 'msg': 'Cannot reach GitHub'})
        data = json.loads(r.stdout)
        latest = data['sha'][:7]
        msg    = data['commit']['message'].split('\n')[0]
        return jsonify({'ok': True, 'current': cur, 'latest': latest,
                        'latest_msg': msg, 'has_update': cur != latest})
    except Exception as e:
        return jsonify({'ok': False, 'current': cur, 'msg': str(e)})

@app.route('/api/system/update/apply', methods=['POST'])
@login_required
def update_apply():
    try:
        tarball = '/tmp/vw-update.tar.gz'
        extract = '/tmp/vw-update-src'
        url = f'https://github.com/{VW_REPO}/archive/{VW_BRANCH}.tar.gz'

        r = subprocess.run(['curl', '-sL', url, '-o', tarball],
                           capture_output=True, timeout=120)
        if r.returncode != 0:
            return jsonify({'ok': False, 'msg': 'Download failed'})

        subprocess.run(['rm', '-rf', extract], capture_output=True)
        subprocess.run(['mkdir', '-p', extract], capture_output=True)
        subprocess.run(['tar', 'xz', '-C', extract, '-f', tarball,
                        '--strip-components=1'], check=True)

        PRESERVE = {'config.yml', 'state.json'}
        for item in os.listdir(extract):
            if item in PRESERVE:
                continue
            src = os.path.join(extract, item)
            dst = os.path.join(VW_DIR, item)
            if os.path.isdir(src):
                subprocess.run(['cp', '-r', src, VW_DIR], capture_output=True)
            else:
                subprocess.run(['cp', src, dst], capture_output=True)

        subprocess.run(['rm', '-rf', tarball, extract], capture_output=True)

        def _restart():
            import time
            time.sleep(1)
            # SIGUSR1 → supervisor re-execs itself from the updated file (no Xorg restart)
            reload_display()
            # Restart the web app last so this response is already sent
            time.sleep(8)
            subprocess.run(['systemctl', 'restart', 'videowall-web'], capture_output=True)
        threading.Thread(target=_restart, daemon=True).start()

        new_ver = _current_version()
        return jsonify({'ok': True, 'version': new_ver,
                        'msg': f'Updated to {new_ver} — services restarting…'})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})


# ─────────────────────────────────────────────────────────────────────────────
# SSH Management
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/api/system/ssh/status')
@login_required
def ssh_status():
    installed = os.path.exists('/usr/sbin/sshd')
    enabled   = subprocess.run(['systemctl', 'is-enabled', 'ssh'],
                               capture_output=True).returncode == 0
    active    = subprocess.run(['systemctl', 'is-active',  'ssh'],
                               capture_output=True).returncode == 0
    return jsonify({'installed': installed, 'enabled': enabled, 'active': active})

@app.route('/api/system/ssh/enable', methods=['POST'])
@login_required
def ssh_enable():
    if not os.path.exists('/usr/sbin/sshd'):
        return jsonify({'ok': False, 'msg': 'openssh-server is not installed'})
    subprocess.run(['systemctl', 'enable', '--now', 'ssh'], capture_output=True)
    subprocess.run(['ufw', 'allow', '22/tcp'], capture_output=True)
    return jsonify({'ok': True})

@app.route('/api/system/ssh/disable', methods=['POST'])
@login_required
def ssh_disable():
    subprocess.run(['systemctl', 'disable', '--now', 'ssh'], capture_output=True)
    subprocess.run(['ufw', 'delete', 'allow', '22/tcp'], capture_output=True)
    return jsonify({'ok': True})


# ─────────────────────────────────────────────────────────────────────────────
# Camera Auto-Discovery
# ─────────────────────────────────────────────────────────────────────────────

RTSP_MAIN_PATHS = [
    '/cam/realmonitor?channel=1&subtype=0',          # Dahua main
    '/Streaming/Channels/101',                        # Hikvision main ch1
    '/h264Preview_01_main', '/h265Preview_01_main',   # Reolink
    '/stream1', '/live/main',
    '/h264/ch1/main/av_stream',
    '/stream', '/live', '/ch01/0', '/videoMain', '/live/ch00_0',
    '/1/h264major', '/mpeg4', '/video.mp4',
]
RTSP_SUB_PATHS = [
    '/cam/realmonitor?channel=1&subtype=1',           # Dahua sub
    '/Streaming/Channels/102',                        # Hikvision sub ch1
    '/h264Preview_01_sub',                            # Reolink sub
    '/stream2', '/live/sub',
    '/h264/ch1/sub/av_stream',
    '/cam/realmonitor?channel=1&subtype=2',
    '/1/h264minor', '/ch01/1', '/video2', '/sub',
]

DEFAULT_PROBE_CREDS = [
    ('admin', '12345'),
    ('admin', '123456'),
    ('admin', 'admin'),
    ('admin', ''),
    ('', ''),
]

# ── Brand-specific NVR discovery ──────────────────────────────────────────────

import urllib.request as _ureq, urllib.parse as _uparse, urllib.error as _uerr, hashlib as _hashlib
import http.cookiejar as _cookiejar

def _url_encode_creds(user, pwd):
    return _uparse.quote(user, safe=''), _uparse.quote(pwd, safe='')

def _dahua_cgi_opener(ip, user, pwd, port=80):
    """Try HTTP Digest auth on Dahua CGI endpoint. Returns opener, '__BLOCKED__' (IP filter 403), or None."""
    pm = _ureq.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, f'http://{ip}:{port}/', user, pwd)
    opener = _ureq.build_opener(_ureq.HTTPDigestAuthHandler(pm),
                                _ureq.HTTPBasicAuthHandler(pm))
    try:
        opener.open(f'http://{ip}:{port}/cgi-bin/magicBox.cgi?action=getSystemInfo', timeout=6)
        return opener
    except _uerr.HTTPError as e:
        if e.code == 403:
            return '__BLOCKED__'  # IP filter is rejecting this device's IP
        return None
    except Exception:
        return None

def _rtsp_describe_auth(ip, user, pwd, path, port=554, timeout=6):
    """Manual RTSP Digest auth + DESCRIBE. Returns SDP text or None."""
    uri = f'rtsp://{ip}:{port}{path}'
    try:
        with socket.create_connection((ip, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(f'OPTIONS {uri} RTSP/1.0\r\nCSeq: 1\r\n\r\n'.encode())
            resp = s.recv(2048).decode(errors='replace')
            nonce_m = re.search(r'nonce="([^"]+)"', resp)
            realm_m = re.search(r'realm="([^"]+)"', resp)
            if not nonce_m or not realm_m:
                return None
            nonce = nonce_m.group(1); realm = realm_m.group(1)
            ha1 = _hashlib.md5(f'{user}:{realm}:{pwd}'.encode()).hexdigest()
            ha2 = _hashlib.md5(f'DESCRIBE:{uri}'.encode()).hexdigest()
            response = _hashlib.md5(f'{ha1}:{nonce}:{ha2}'.encode()).hexdigest()
            auth = (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", '
                    f'uri="{uri}", response="{response}"')
            s.sendall((f'DESCRIBE {uri} RTSP/1.0\r\nCSeq: 2\r\n'
                       f'Authorization: {auth}\r\nAccept: application/sdp\r\n\r\n').encode())
            data = b''
            while True:
                chunk = s.recv(4096)
                if not chunk: break
                data += chunk
                if b'\r\n\r\n' in data:
                    hdr = data.split(b'\r\n\r\n')[0].decode(errors='replace')
                    if '200 OK' not in hdr:
                        return None
                    cl = re.search(r'Content-Length:\s*(\d+)', hdr, re.I)
                    if cl:
                        bs = data.index(b'\r\n\r\n') + 4
                        if len(data) - bs >= int(cl.group(1)):
                            break
                    else:
                        break
            return data.decode(errors='replace') if b'200 OK' in data else None
    except Exception:
        return None

def _parse_dahua_sdp(sdp):
    """Extract video codec from Dahua SDP (payload type from m=video line)."""
    video_pt = None
    for line in sdp.splitlines():
        if line.startswith('m=video'):
            parts = line.split()
            if len(parts) >= 4:
                video_pt = parts[3]
        if video_pt and line.startswith(f'a=rtpmap:{video_pt}'):
            m = re.search(r'a=rtpmap:\d+\s+(\S+)/', line)
            if m:
                return m.group(1).upper()
    return 'H264'

def _dahua_login(ip, user, pwd, port=80):
    """Login to Dahua NVR. Tries CGI HTTP Digest (newer firmware) then RPC2 (older).
    Returns (session_or_sentinel, opener) or (None, None)."""
    # Newer Dahua NVR NEXT firmware uses CGI with standard HTTP Digest auth
    opener = _dahua_cgi_opener(ip, user, pwd, port)
    if opener == '__BLOCKED__':
        return '__BLOCKED__', None
    if opener:
        return '__CGI__', opener

    # Older firmware uses RPC2 challenge-response
    cj = _cookiejar.CookieJar()
    opener = _ureq.build_opener(_ureq.HTTPCookieProcessor(cj))
    base = f'http://{ip}:{port}'
    try:
        ch_req = _ureq.Request(f'{base}/RPC2_Login',
            data=json.dumps({"method":"global.login","params":{
                "userName":user,"password":"","clientType":"Web3.0","loginType":"Direct"},
                "id":1}).encode(),
            headers={'Content-Type':'application/json'})
        ch = json.loads(opener.open(ch_req, timeout=8).read())
        p = ch.get('params', {})
        random_val = p.get('random',''); realm = p.get('realm',''); opaque = p.get('opaque','')
        pwd_hash = _hashlib.md5(pwd.encode()).hexdigest().upper()
        login_hash = _hashlib.md5(f"{user}:{random_val}:{pwd_hash}".encode()).hexdigest().upper()
        lo_req = _ureq.Request(f'{base}/RPC2_Login',
            data=json.dumps({"method":"global.login","params":{
                "userName":user,"password":login_hash,"clientType":"Web3.0",
                "random":random_val,"realm":realm,"opaque":opaque,"encryption":"Default"},
                "id":2}).encode(),
            headers={'Content-Type':'application/json'})
        lo = json.loads(opener.open(lo_req, timeout=8).read())
        if lo.get('result'):
            return lo.get('session',''), opener
    except Exception:
        pass
    return None, None

def _dahua_get_channels(ip, session, opener, user, pwd, port=80, max_ch=64):
    """Return Dahua channel list. Uses CGI Digest API for newer firmware, RPC2 for older."""
    if session == '__CGI__':
        return _dahua_get_channels_cgi(ip, opener, user, pwd, port)

    # Older RPC2 path
    base = f'http://{ip}:{port}'
    channels = []
    try:
        req = _ureq.Request(f'{base}/RPC2',
            data=json.dumps({"method":"configManager.getConfig",
                "params":{"name":"ChannelTitle"},"session":session,"id":3}).encode(),
            headers={'Content-Type':'application/json',
                     'Cookie':f'DhWebClientSessionID={session}'})
        data = json.loads(opener.open(req, timeout=8).read())
        titles = data.get('params',{}).get('table',[])
        if isinstance(titles, list) and titles:
            max_ch = min(len(titles), max_ch)
    except Exception:
        pass

    u, p = _url_encode_creds(user, pwd)
    from concurrent.futures import ThreadPoolExecutor
    def _probe_ch(ch):
        main = f'rtsp://{u}:{p}@{ip}:554/cam/realmonitor?channel={ch}&subtype=0'
        sub  = f'rtsp://{u}:{p}@{ip}:554/cam/realmonitor?channel={ch}&subtype=1'
        info = _probe_rtsp_url(main, timeout=4)
        return ch, main, sub, info

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_probe_ch, range(1, max_ch + 1)))

    for ch, main, sub, info in results:
        if info:
            channels.append({'channel': ch, 'main_url': main, 'sub_url': sub,
                              'codec': info['codec'], 'w': info['w'], 'h': info['h']})
    return channels

def _dahua_get_channels_cgi(ip, opener, user, pwd, port=80):
    """Get Dahua channels via CGI HTTP Digest API (newer NVR NEXT firmware).
    Uses RemoteDevice config to identify enabled channels (Enable=true, real IP address).
    Falls back to ChannelTitle if RemoteDevice unavailable. Gets resolution from Encode config."""
    # RemoteDevice: authoritative list of cameras registered to NVR channels
    try:
        r = opener.open(f'http://{ip}:{port}/cgi-bin/configManager.cgi?action=getConfig&name=RemoteDevice', timeout=10)
        remote_body = r.read().decode(errors='replace')
    except Exception:
        remote_body = ''

    # Parse enabled indices: Enable=true AND Address is not a placeholder 0.0.0.0 / 192.168.0.0
    _EMPTY_ADDRS = {'192.168.0.0', '0.0.0.0', ''}
    enabled_indices = set()
    rd_names = {}
    if remote_body:
        for m in re.finditer(r'NETCAMERA_INFO_(\d+)\.Enable=(true|false)', remote_body):
            if m.group(2) != 'true':
                continue
            idx = int(m.group(1))
            addr_m = re.search(rf'NETCAMERA_INFO_{idx}\.Address=(\S+)', remote_body)
            if addr_m and addr_m.group(1) not in _EMPTY_ADDRS:
                enabled_indices.add(idx)
        # VideoInputs[0].Name is the camera's display name (set in NVR channel config)
        for m in re.finditer(r'NETCAMERA_INFO_(\d+)\.VideoInputs\[0\]\.Name=(.*)', remote_body):
            rd_names[int(m.group(1))] = m.group(2).strip()

    # Fall back to ChannelTitle if RemoteDevice gave nothing
    try:
        r = opener.open(f'http://{ip}:{port}/cgi-bin/configManager.cgi?action=getConfig&name=ChannelTitle', timeout=8)
        title_body = r.read().decode(errors='replace')
    except Exception:
        title_body = ''
    ct_names = {int(m[0]): m[1].strip()
                for m in re.findall(r'table\.ChannelTitle\[(\d+)\]\.Name=(.+)', title_body)}

    if not enabled_indices:
        # No RemoteDevice data — use any channel that has a non-IPC, non-empty name
        enabled_indices = {idx for idx, name in ct_names.items() if name and name != 'IPC'}

    try:
        r = opener.open(f'http://{ip}:{port}/cgi-bin/configManager.cgi?action=getConfig&name=Encode', timeout=10)
        encode_body = r.read().decode(errors='replace')
    except Exception:
        encode_body = ''

    u, p = _url_encode_creds(user, pwd)
    channels = []

    for idx in sorted(enabled_indices):
        ch = idx + 1
        # Best display name: RemoteDevice VideoInputs name, then ChannelTitle, then Channel N
        name = rd_names.get(idx) or ct_names.get(idx) or ''
        if not name or name == 'IPC':
            name = f'Channel {ch}'

        w, h, codec = 0, 0, 'H264'
        wm = re.search(rf'Encode\[{idx}\]\.MainFormat\[0\]\.Video\.Width=(\d+)', encode_body)
        hm = re.search(rf'Encode\[{idx}\]\.MainFormat\[0\]\.Video\.Height=(\d+)', encode_body)
        cm = re.search(rf'Encode\[{idx}\]\.MainFormat\[0\]\.Video\.Compression=(\S+)', encode_body)
        if wm and hm:
            w, h = int(wm.group(1)), int(hm.group(1))
        if cm:
            codec = cm.group(1).upper().replace('.', '')

        channels.append({
            'channel': ch,
            'name': name,
            'main_url': f'rtsp://{u}:{p}@{ip}:554/cam/realmonitor?channel={ch}&subtype=0',
            'sub_url':  f'rtsp://{u}:{p}@{ip}:554/cam/realmonitor?channel={ch}&subtype=1',
            'codec': codec, 'w': w, 'h': h
        })

    return channels

def _hikvision_get_channels(ip, user, pwd, port=80):
    """Query Hikvision ISAPI for channel list; return list of channel RTSP dicts."""
    pm = _ureq.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, f'http://{ip}:{port}/', user, pwd)
    opener = _ureq.build_opener(_ureq.HTTPDigestAuthHandler(pm),
                                _ureq.HTTPBasicAuthHandler(pm))
    try:
        resp = opener.open(f'http://{ip}:{port}/ISAPI/Streaming/channels', timeout=8)
        body = resp.read().decode(errors='replace')
    except Exception:
        return None

    channels = []
    u, p = _url_encode_creds(user, pwd)

    # Parse channel IDs from XML  e.g. <id>101</id>
    ch_ids = [int(m) for m in re.findall(r'<id>(\d+)</id>', body) if int(m) % 100 == 1]
    if not ch_ids:
        return None

    for ch_id in ch_ids:
        ch_num = ch_id // 100
        main = f'rtsp://{u}:{p}@{ip}:554/Streaming/Channels/{ch_id}'
        sub  = f'rtsp://{u}:{p}@{ip}:554/Streaming/Channels/{ch_id + 1}'
        info = _probe_rtsp_url(main, timeout=6)
        if info:
            channels.append({'channel': ch_num, 'main_url': main, 'sub_url': sub,
                              'codec': info['codec'], 'w': info['w'], 'h': info['h']})
    return channels or None

def _detect_brand(ip):
    """Detect NVR brand from HTTP responses. Returns 'dahua','hikvision','reolink','generic'."""
    checks = [
        (f'http://{ip}/ISAPI/System/deviceInfo', 'hikvision'),
        (f'http://{ip}/cgi-bin/magicBox.cgi?action=getSystemInfo', 'dahua'),
        (f'http://{ip}/api.cgi?cmd=GetChannelStatus', 'reolink'),
    ]
    for url, brand in checks:
        try:
            with _ureq.urlopen(_ureq.Request(url, headers={'User-Agent':'VideoWall/1.0'}), timeout=3) as r:
                if r.status == 200:
                    return brand
        except _uerr.HTTPError as e:
            if e.code in (200, 401, 403):  # endpoint exists, auth required
                return brand
        except Exception:
            pass
    # Port 37777 is Dahua SDK
    if _tcp_reachable(ip, port=37777, timeout=2) is True:
        return 'dahua'
    return 'generic'

_disc = {'status': 'idle', 'results': []}
_disc_lock = threading.Lock()

def _local_subnet():
    try:
        r = subprocess.run(['ip', 'route'], capture_output=True, text=True)
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 1 and '/' in parts[0] and 'src' in line and 'via' not in line:
                return parts[0]
    except Exception:
        pass
    return '192.168.1.0/24'

def _known_ips():
    try:
        cfg = load_config()
        ips = set()
        for c in cfg.get('cameras', []):
            for key in ('url', 'substream'):
                u = c.get(key, '')
                m = re.search(r'@([\d.]+)', u)
                if m:
                    ips.add(m.group(1))
        return ips
    except Exception:
        return set()

def _tcp_reachable(ip, port=554, timeout=3):
    """Return True if port open, None if actively refused, False if timed out."""
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except ConnectionRefusedError:
        return None  # device is up, just no listener on this port
    except OSError:
        return False  # timed out or truly unreachable

def _probe_rtsp(ip, username, password, paths, timeout=5):
    """Try RTSP paths in parallel; return first (url, info) found or (None, None)."""
    from concurrent.futures import ThreadPoolExecutor, as_completed as _asc

    def _try(path):
        url = f'rtsp://{username}:{password}@{ip}:554{path}'
        try:
            r = subprocess.run(
                ['ffprobe', '-v', 'quiet', '-rtsp_transport', 'tcp',
                 '-show_entries', 'stream=codec_name,width,height',
                 '-select_streams', 'v:0', '-of', 'csv=p=0', url],
                capture_output=True, timeout=timeout)
            if r.returncode == 0 and r.stdout.strip():
                parts = r.stdout.decode().strip().split(',')
                if len(parts) >= 3:
                    return url, {'codec': parts[0], 'w': int(parts[1]), 'h': int(parts[2])}
        except Exception:
            pass
        return None, None

    ex = ThreadPoolExecutor(max_workers=min(len(paths), 5))
    futures = {ex.submit(_try, p): p for p in paths}
    result = (None, None)
    try:
        for f in _asc(futures, timeout=timeout + 3):
            url, info = f.result()
            if url:
                result = (url, info)
                break
    except Exception:
        pass
    ex.shutdown(wait=False)
    return result

def _probe_rtsp_url(url, timeout=4):
    """Probe a full RTSP URL directly. Returns info dict or None."""
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-rtsp_transport', 'tcp',
             '-show_entries', 'stream=codec_name,width,height',
             '-select_streams', 'v:0', '-of', 'csv=p=0', url],
            capture_output=True, timeout=timeout)
        if r.returncode == 0 and r.stdout.strip():
            parts = r.stdout.decode().strip().split(',')
            if len(parts) >= 3:
                return {'codec': parts[0].upper(), 'w': int(parts[1]), 'h': int(parts[2])}
    except Exception:
        pass
    return None

def _build_channel_url(base_url, channel):
    """Given a channel-1 RTSP URL, return the equivalent URL for another channel number."""
    if not base_url:
        return None
    # Reolink: /h264Preview_01_main or /h265Preview_01_sub
    m = re.search(r'/(h26[45]Preview_)(\d{2})_(main|sub)', base_url)
    if m:
        return base_url[:m.start()] + f'/{m.group(1)}{channel:02d}_{m.group(3)}' + base_url[m.end():]
    # Dahua: channel=1& or channel=1 at end of string
    if re.search(r'channel=1(&|$)', base_url):
        return re.sub(r'(?<=channel=)1(?=&|$)', str(channel), base_url)
    # Hikvision: /Streaming/Channels/101 (stream_type in ones digit: 1=main, 2=sub)
    m = re.search(r'/Streaming/Channels/(\d)0(\d)', base_url)
    if m:
        return re.sub(r'/Streaming/Channels/\d0\d',
                      f'/Streaming/Channels/{channel}0{m.group(2)}', base_url)
    return None

def _detect_nvr_brand(ip):
    """Quick HTTP check to identify NVR brand."""
    import urllib.request, urllib.error
    checks = [
        (f'http://{ip}/api.cgi?cmd=GetChannelStatus', 'reolink'),
        (f'http://{ip}/cgi-bin/magicBox.cgi?action=getSystemInfo', 'dahua'),
    ]
    for url, brand in checks:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'VideoWall/1.0'})
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status == 200:
                    return brand
        except Exception:
            pass
    return 'generic'

def _probe_nvr_channels(usr, pwd, main_url, sub_url):
    """
    If the device has multiple RTSP channels, return a list of all channel dicts.
    Returns None if it's a single-stream camera.
    """
    ch2_main = _build_channel_url(main_url, 2)
    if not ch2_main:
        return None  # URL pattern not recognized as multi-channel NVR
    info2 = _probe_rtsp_url(ch2_main, timeout=3)
    if not info2:
        return None  # Channel 2 doesn't exist — single camera
    channels = [
        {'channel': 1, 'main_url': main_url, 'sub_url': sub_url or ''},
        {'channel': 2, 'main_url': ch2_main,
         'sub_url': _build_channel_url(sub_url, 2) or '' if sub_url else ''},
    ]
    # Probe channels 3-64 in parallel (8 workers, 2s each) — far faster than sequential
    from concurrent.futures import ThreadPoolExecutor
    def _check_ch(ch):
        ch_main = _build_channel_url(main_url, ch)
        if not ch_main:
            return ch, None
        return ch, ch_main if _probe_rtsp_url(ch_main, timeout=2) else None
    with ThreadPoolExecutor(max_workers=8) as ex:
        ch_results = dict(ex.map(_check_ch, range(3, 65)))
    for ch in range(3, 65):
        if not ch_results.get(ch):
            break
        channels.append({'channel': ch, 'main_url': ch_results[ch],
                         'sub_url': _build_channel_url(sub_url, ch) or '' if sub_url else ''})
    return channels

def _auto_probe(ip):
    """Try default credentials on a camera IP; return enriched result dict."""
    for usr, pwd in DEFAULT_PROBE_CREDS:
        main_url, info = _probe_rtsp(ip, usr, pwd, RTSP_MAIN_PATHS, timeout=5)
        if main_url and info:
            sub_url, _ = _probe_rtsp(ip, usr, pwd, RTSP_SUB_PATHS, timeout=4)
            channels = _probe_nvr_channels(usr, pwd, main_url, sub_url or '')
            if channels:
                return {
                    'ip': ip, 'state': 'nvr',
                    'nvr_type': _detect_nvr_brand(ip),
                    'channels': channels,
                    'auto_user': usr, 'auto_pass': pwd,
                }
            return {
                'ip': ip, 'state': 'auto',
                'main_url': main_url, 'sub_url': sub_url or '',
                'codec': info['codec'].upper(), 'width': info['w'], 'height': info['h'],
                'auto_user': usr, 'auto_pass': pwd,
            }
    return {'ip': ip, 'state': 'pending'}

def _scan_worker(subnet=None):
    if not subnet:
        subnet = _local_subnet()
    with _disc_lock:
        _disc.update({'status': 'scanning', 'subnet': subnet, 'results': []})
    try:
        r = subprocess.run(
            ['nmap', '-p', '554', '-Pn', '--open', '-T4', '--max-retries', '1', subnet],
            capture_output=True, text=True, timeout=120)
        known = _known_ips()
        ips, cur = [], None
        for line in r.stdout.splitlines():
            if 'Nmap scan report for' in line:
                cur = line.split()[-1].strip('()')
            elif '554/tcp' in line and 'open' in line and cur:
                if cur not in known:
                    ips.append(cur)
                cur = None
        with _disc_lock:
            _disc.update({'status': 'probing', 'results': [{'ip': ip, 'state': 'pending'} for ip in ips]})
        found = []
        for ip in ips:
            result = _auto_probe(ip)
            found.append(result)
            with _disc_lock:
                _disc['results'] = found[:]
        with _disc_lock:
            _disc.update({'status': 'done', 'results': found})
    except Exception as e:
        with _disc_lock:
            _disc.update({'status': 'error', 'error': str(e)})

@app.route('/api/discovery/scan', methods=['POST'])
@login_required
def discovery_scan():
    subnet = request.form.get('subnet', '').strip() or None
    threading.Thread(target=_scan_worker, args=(subnet,), daemon=True).start()
    return jsonify({'ok': True})

@app.route('/api/discovery/status')
@login_required
def discovery_status():
    with _disc_lock:
        return jsonify(dict(_disc))

@app.route('/api/discovery/probe', methods=['POST'])
@login_required
def discovery_probe():
    ip  = request.form.get('ip', '').strip()
    usr = request.form.get('username', '').strip()
    pwd = request.form.get('password', '')
    if not ip:
        return jsonify({'ok': False, 'error': 'IP required'})

    # Quick reachability: if both 554 and 80 time out, device is unreachable
    r554 = _tcp_reachable(ip, port=554, timeout=3)
    r80  = _tcp_reachable(ip, port=80,  timeout=2)
    if r554 is False and r80 is False:
        return jsonify({'ok': False, 'error': f'{ip} is not reachable — check the IP and that the device is powered on'})

    # ── 1. Dahua NVR (HTTP API on port 80/37777 + RTSP on 554) ───────────────
    brand = _detect_brand(ip)
    if brand == 'dahua' and usr:
        session, opener = _dahua_login(ip, usr, pwd)
        if session == '__BLOCKED__':
            return jsonify({'ok': False, 'error':
                f'Dahua NVR at {ip} is blocking access from this device (HTTP 403 — IP filter). '
                'In the NVR web UI go to: Setup → System → Security → Firewall, '
                'then add the VideoWall device IP to the trusted/allow list.'})
        if session:
            channels = _dahua_get_channels(ip, session, opener, usr, pwd)
            if channels:
                return jsonify({'ok': True, 'nvr': True, 'nvr_type': 'dahua',
                                'channels': channels, 'auto_user': usr, 'auto_pass': pwd})
        else:
            # Login failed — give a clear message instead of silently falling through
            return jsonify({'ok': False, 'error':
                'Dahua login failed — check username/password. '
                'Also verify CGI access is enabled under: Setup → System → Security → System Service'})

    # ── 2. Hikvision NVR (ISAPI on port 80) ──────────────────────────────────
    if brand == 'hikvision' and usr:
        channels = _hikvision_get_channels(ip, usr, pwd)
        if channels:
            return jsonify({'ok': True, 'nvr': True, 'nvr_type': 'hikvision',
                            'channels': channels, 'auto_user': usr, 'auto_pass': pwd})
        if r80 is True:
            return jsonify({'ok': False, 'error':
                'Hikvision auth failed — check username/password. '
                'Also enable RTSP in: Configuration → Network → Advanced → Integration Protocol'})

    # ── 3. Generic / Reolink — RTSP probe with parallel path testing ─────────
    if r554 is False:
        return jsonify({'ok': False, 'error':
            f'Port 554 (RTSP) is not open on {ip}. '
            f'Detected brand: {brand}. Check camera RTSP settings.'})

    main_url, info = _probe_rtsp(ip, usr, pwd, RTSP_MAIN_PATHS)
    auto_creds = None
    if not main_url:
        for au, ap in DEFAULT_PROBE_CREDS:
            if au == usr and ap == pwd:
                continue
            main_url, info = _probe_rtsp(ip, au, ap, RTSP_MAIN_PATHS, timeout=5)
            if main_url:
                usr, pwd, auto_creds = au, ap, f'{au}/{ap}' if au else ap
                break
    if not main_url:
        return jsonify({'ok': False, 'error':
            'Cannot connect via RTSP — check credentials and that RTSP is enabled on the camera'})

    sub_url, _ = _probe_rtsp(ip, usr, pwd, RTSP_SUB_PATHS, timeout=5)
    channels = _probe_nvr_channels(usr, pwd, main_url, sub_url or '')
    if channels:
        return jsonify({'ok': True, 'nvr': True, 'nvr_type': brand,
                        'channels': channels, 'auto_user': usr, 'auto_pass': pwd,
                        'auto_creds': auto_creds})

    # Single camera — take a snapshot
    snap_name = f'disc_{ip.replace(".", "_")}.jpg'
    snap_path = f'{SNAP_DIR}/{snap_name}'
    snap_url  = None
    try:
        subprocess.run(
            ['ffmpeg', '-y', '-rtsp_transport', 'tcp', '-i', main_url,
             '-vframes', '1', '-q:v', '3', '-vf', 'scale=640:-1', snap_path],
            capture_output=True, timeout=12)
        if os.path.exists(snap_path):
            snap_url = f'/static/snapshots/{snap_name}'
    except Exception:
        pass
    return jsonify({'ok': True, 'main_url': main_url, 'sub_url': sub_url or '',
                    'snapshot': snap_url, 'codec': info['codec'].upper(),
                    'width': info['w'], 'height': info['h'], 'auto_creds': auto_creds})

@app.route('/api/discovery/add', methods=['POST'])
@login_required
def discovery_add():
    ip       = request.form.get('ip', '').strip()
    name     = request.form.get('name', '').strip() or f'camera-{ip}'
    main_url = request.form.get('main_url', '').strip()
    sub_url  = request.form.get('sub_url', '').strip()
    if not ip or not main_url:
        return jsonify({'ok': False, 'error': 'Missing data'})
    cfg = load_config()
    for c in cfg.get('cameras', []):
        if ip in c.get('url', '') or ip in c.get('substream', ''):
            return jsonify({'ok': False, 'error': f'Camera at {ip} already exists as "{c["name"]}"'})
    cam = {
        'id':            'cam_' + ip.replace('.', '_'),
        'name':          name,
        'url':           main_url,
        'use_substream': False,
        'fill_mode':     'stretch',
    }
    if sub_url:
        cam['substream'] = sub_url
    cfg.setdefault('cameras', []).append(cam)
    save_config(cfg)
    reload_display()
    return jsonify({'ok': True, 'cam_id': cam['id'], 'name': name})

@app.route('/api/discovery/add_nvr', methods=['POST'])
@login_required
def discovery_add_nvr():
    """Add one or all channels from a discovered NVR."""
    import json as _json
    ip       = request.form.get('ip', '').strip()
    channels = _json.loads(request.form.get('channels', '[]'))
    if not ip or not channels:
        return jsonify({'ok': False, 'error': 'Missing data'})
    cfg = load_config()
    known = _known_ips()
    added = []
    for ch in channels:
        ch_num   = ch.get('channel', 1)
        main_url = ch.get('main_url', '')
        sub_url  = ch.get('sub_url', '')
        name     = ch.get('name', '').strip() or f'{ip} Ch{ch_num}'
        if not main_url:
            continue
        cam_id = f'cam_{ip.replace(".", "_")}_ch{ch_num}'
        if any(c.get('id') == cam_id for c in cfg.get('cameras', [])):
            continue
        cam = {'id': cam_id, 'name': name, 'url': main_url,
               'use_substream': bool(sub_url), 'fill_mode': 'stretch'}
        if sub_url:
            cam['substream'] = sub_url
        cfg.setdefault('cameras', []).append(cam)
        added.append(name)
    if added:
        save_config(cfg)
        reload_display()
    return jsonify({'ok': True, 'added': added})

@app.route('/api/discovery/unifi', methods=['POST'])
@login_required
def discovery_unifi():
    """Query a UniFi Protect NVR and return its camera list with RTSP URLs."""
    import json as _json, ssl, urllib.request, urllib.error, urllib.parse, http.cookiejar
    ip  = request.form.get('ip', '').strip()
    usr = request.form.get('username', '').strip()
    pwd = request.form.get('password', '')
    if not ip or not usr:
        return jsonify({'ok': False, 'error': 'IP and username required'})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        urllib.request.HTTPCookieProcessor(jar))
    try:
        login_data = _json.dumps({'username': usr, 'password': pwd, 'rememberMe': False}).encode()
        req = urllib.request.Request(
            f'https://{ip}/api/auth/login',
            data=login_data,
            headers={'Content-Type': 'application/json', 'User-Agent': 'VideoWall/1.0'})
        with opener.open(req, timeout=10) as resp:
            if resp.status not in (200, 204):
                return jsonify({'ok': False, 'error': f'Login failed ({resp.status})'})
        token = next((c.value for c in jar if c.name in ('TOKEN', 'unifises')), None)
        headers = {'User-Agent': 'VideoWall/1.0'}
        if token:
            headers['Cookie'] = f'TOKEN={token}'
        cam_req = urllib.request.Request(
            f'https://{ip}/proxy/protect/api/cameras', headers=headers)
        with opener.open(cam_req, timeout=10) as resp:
            cams_raw = _json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return jsonify({'ok': False, 'error': f'HTTP {e.code}: {e.reason}'})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    cameras = []
    for cam in cams_raw:
        state = cam.get('state', '')
        rtsp_url = None
        for ch in cam.get('channels', []):
            if ch.get('isRtspEnabled') and ch.get('rtspAlias'):
                rtsp_url = f'rtsp://{ip}:7447/{ch["rtspAlias"]}'
                break
        cameras.append({
            'id':      cam.get('id', ''),
            'name':    cam.get('name', 'UniFi Camera'),
            'state':   state,
            'rtsp':    rtsp_url,
            'online':  state == 'CONNECTED',
        })
    return jsonify({'ok': True, 'cameras': cameras, 'nvr_ip': ip})

@app.route('/api/discovery/add_unifi', methods=['POST'])
@login_required
def discovery_add_unifi():
    """Add selected UniFi Protect cameras to config."""
    import json as _json
    cameras = _json.loads(request.form.get('cameras', '[]'))
    nvr_ip  = request.form.get('nvr_ip', '').strip()
    if not cameras:
        return jsonify({'ok': False, 'error': 'No cameras provided'})
    cfg = load_config()
    added = []
    for cam in cameras:
        rtsp = cam.get('rtsp', '')
        name = cam.get('name', 'UniFi Camera').strip()
        cam_id = 'unifi_' + cam.get('id', name.replace(' ', '_'))[:24]
        if not rtsp:
            continue
        if any(c.get('id') == cam_id for c in cfg.get('cameras', [])):
            continue
        cfg.setdefault('cameras', []).append({
            'id': cam_id, 'name': name, 'url': rtsp,
            'use_substream': False, 'fill_mode': 'stretch',
        })
        added.append(name)
    if added:
        save_config(cfg)
        reload_display()
    return jsonify({'ok': True, 'added': added})

# ── Layout editor (drag and drop) ─────────────────────────
LAYOUT_GRIDS = {1: (1, 1), 2: (2, 1), 4: (2, 2), 6: (3, 2), 9: (3, 3), 16: (4, 4)}
_snap_job = {'running': False, 'done': 0, 'total': 0, 'started': 0}
_snap_lock = threading.Lock()

def _cam_group(cam):
    """Recorder/host the camera comes from, without credentials."""
    m = re.search(r'@([^:/?]+)', cam.get('url', '')) or re.search(r'://([^:/?@]+)', cam.get('url', ''))
    return m.group(1) if m else ''

def _snap_info(cam_id):
    p = f"{SNAP_DIR}/{cam_id}.jpg"
    try:
        return f"/static/snapshots/{cam_id}.jpg?t={int(os.path.getmtime(p))}"
    except OSError:
        return ''

def _layout_state():
    cfg = load_config()
    pls = {p['id']: p for p in cfg.get('playlists', []) or []}
    try:
        with open(STATE_FILE) as f: state = json.load(f)
    except Exception: state = {}
    mons = []
    for m in cfg.get('monitors', []) or []:
        pl = pls.get(m.get('default_playlist') or '')
        steps = []
        for st in (pl or {}).get('rotation', []) or []:
            lay = st.get('layout', 4)
            lay = int(lay) if str(lay).isdigit() else lay
            steps.append({'name': st.get('name', ''), 'layout': lay,
                          'editable': lay in LAYOUT_GRIDS,
                          'cameras': [c or '' for c in (st.get('cameras', []) or [])]})
        if not steps:
            steps = [{'name': m.get('name', ''), 'layout': 4, 'editable': True, 'cameras': []}]
        mons.append({'id': m['id'], 'name': m.get('name', f"Monitor {m['id']}"),
                     'playlist': (pl or {}).get('name', ''), 'steps': steps,
                     'active_step': (state.get(str(m['id'])) or {}).get('step_idx', 0)})
    cams = [{'id': c['id'], 'name': c.get('name', c['id']), 'group': _cam_group(c),
             'snap': _snap_info(c['id'])} for c in cfg.get('cameras', []) or []]
    return {'monitors': mons, 'cameras': cams, 'grids': {str(k): v for k, v in LAYOUT_GRIDS.items()}}

@app.route('/api/layout')
@login_required
def layout_get():
    return jsonify(_layout_state())

@app.route('/api/layout/save', methods=['POST'])
@login_required
def layout_save():
    data = request.get_json(silent=True) or {}
    cfg = load_config()
    known = {c['id'] for c in cfg.get('cameras', []) or []}
    pls = {p['id']: p for p in cfg.setdefault('playlists', [])}
    mons = {m['id']: m for m in cfg.get('monitors', []) or []}
    changed = False
    for item in data.get('monitors', []):
        mon = mons.get(item.get('id'))
        if not mon:
            return jsonify({'ok': False, 'msg': 'Unknown screen'}), 400
        try:
            layout = int(item.get('layout'))
            step_idx = int(item.get('step', 0))
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'msg': 'Bad layout'}), 400
        if layout not in LAYOUT_GRIDS:
            return jsonify({'ok': False, 'msg': 'Bad layout'}), 400
        cols, rows = LAYOUT_GRIDS[layout]
        slots = [(c if c in known else '') for c in (item.get('cameras') or [])][:cols * rows]
        while slots and not slots[-1]:
            slots.pop()
        pl = pls.get(mon.get('default_playlist') or '')
        if pl is None:
            pl = {'id': f"pl_mon{mon['id']}", 'name': mon.get('name', f"Monitor {mon['id']}"), 'rotation': []}
            cfg['playlists'].append(pl); pls[pl['id']] = pl
            mon['default_playlist'] = pl['id']
        rot = pl.setdefault('rotation', [])
        if not rot:
            rot.append({'name': mon.get('name', ''), 'cameras': [], 'layout': layout, 'duration': 0})
        if not 0 <= step_idx < len(rot):
            return jsonify({'ok': False, 'msg': 'Bad step'}), 400
        st = rot[step_idx]
        if st.get('cameras') != slots or st.get('layout') != layout:
            st['cameras'] = slots; st['layout'] = layout; changed = True
    if changed:
        if cfg.get('cameras') and cfg.get('setup_mode'):
            cfg.pop('setup_mode', None)
        save_config(cfg)
        reload_display()
    return jsonify({'ok': True, 'changed': changed})

def _snap_one(cam):
    """Thumbnail from the sub stream, or from the main stream if the sub stream is dead."""
    out = f"{SNAP_DIR}/{cam['id']}.jpg"
    tmp = f"{SNAP_DIR}/.{cam['id']}.tmp.jpg"
    try:
        for url in dict.fromkeys(u for u in (cam.get('substream'), cam.get('url')) if u):
            try:
                r = subprocess.run(["ffmpeg", "-v", "quiet", "-y", "-rtsp_transport", "tcp", "-i", url,
                                    "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5", tmp],
                                   capture_output=True, timeout=20)
            except subprocess.TimeoutExpired:
                continue
            if r.returncode == 0 and os.path.exists(tmp):
                os.replace(tmp, out)
                break
    except Exception:
        pass
    finally:
        try: os.remove(tmp)
        except OSError: pass
        with _snap_lock: _snap_job['done'] += 1

def _snap_all(cams):
    from concurrent.futures import ThreadPoolExecutor
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(_snap_one, cams))
    finally:
        with _snap_lock: _snap_job['running'] = False

@app.route('/api/layout/snapshots', methods=['GET', 'POST'])
@login_required
def layout_snapshots():
    """POST starts a refresh of every camera thumbnail (skipped if one ran in the last
    max_age seconds); GET reports progress and the current thumbnail URLs."""
    import time as _time
    if request.method == 'POST':
        max_age = int(request.args.get('max_age', 0) or 0)
        with _snap_lock:
            fresh = _time.time() - _snap_job['started'] < max_age
            if not _snap_job['running'] and not fresh:
                cams = load_config().get('cameras', []) or []
                _snap_job.update(running=True, done=0, total=len(cams), started=_time.time())
                threading.Thread(target=_snap_all, args=(cams,), daemon=True).start()
    with _snap_lock: job = dict(_snap_job)
    snaps = {c['id']: _snap_info(c['id']) for c in load_config().get('cameras', []) or []}
    return jsonify({'running': job['running'], 'done': job['done'], 'total': job['total'], 'snaps': snaps})

@app.route('/api/layout/reload', methods=['POST'])
@login_required
def layout_reload():
    """Restart the players on the TVs with the saved layout (the "Reload TVs" button)."""
    reload_display()
    return jsonify({'ok': True})

@app.route('/api/layout/live')
@login_required
def layout_live():
    """Small JPEG of what the TVs show right now."""
    raw, out = '/tmp/vw_live_raw.jpg', '/tmp/vw_live.jpg'
    env = {**os.environ, 'DISPLAY': ':0'}
    try: os.remove(raw)
    except FileNotFoundError: pass
    try:
        r = subprocess.run(['scrot', '-z', '-q', '80', raw], env=env, capture_output=True, timeout=10)
        if r.returncode != 0 or not os.path.exists(raw):
            return jsonify({'ok': False, 'msg': 'capture failed'}), 500
        subprocess.run(['ffmpeg', '-v', 'quiet', '-y', '-i', raw, '-vf', 'scale=1600:-2', '-q:v', '5', out],
                       capture_output=True, timeout=10)
        resp = send_file(out if os.path.exists(out) else raw, mimetype='image/jpeg')
        resp.headers['Cache-Control'] = 'no-store'
        return resp
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)}), 500


# ── Main page for several walls (the "portal") ────────────
@app.context_processor
def _nav_context():
    """The bar at the top of every page that links the walls together."""
    p = portal()
    if not p:
        return {"vw_nav": []}
    base = "" if on_portal(p) else f"https://{p['host']}"
    items = [("Home", "/screens")]
    for w in p.get("walls") or []:
        items.append((str(w.get("name") or "Wall"), (str(w.get("path") or "") + "/") if w.get("path") else "/layout"))
    items.append(("Cameras", "/cameras"))
    root = request.script_root
    cur = None if base else (root + "/") if root else "/screens" if request.path == "/screens" else \
        "/cameras" if request.path.startswith("/cameras") else "/layout" if request.path in ("/", "/layout") else None
    return {"vw_nav": [{"name": n, "url": base + u, "current": u == cur} for n, u in items]}


@app.route('/screens')
@login_required
def screens_page():
    p = portal()
    if not p:
        return redirect(url_for('layout_page'))
    return render_template('screens.html', title=p.get("title") or "Video walls", hostname=socket.gethostname())


@app.route('/api/portal/auth')
def portal_auth():
    """For nginx: may this browser see the other walls? 204 yes, 401 no."""
    return ('', 204) if session.get('logged_in') else ('', 401)


@app.route('/api/portal/walls')
@login_required
def portal_walls():
    p = portal()
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE      # the walls use their own certificates
    out = []
    for w in p.get("walls") or []:
        check, ok = str(w.get("check") or ""), True
        if re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d+)?", check):
            try:
                op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
                with op.open(check + "/login", timeout=4) as r:
                    ok = r.status == 200
            except Exception:
                ok = False
        out.append({"name": str(w.get("name") or "Wall"), "url": (str(w.get("path")) + "/") if w.get("path") else "/layout",
                    "note": str(w.get("note") or ""), "online": ok, "here": not w.get("path")})
    cams = None
    try:
        if camhelper.load_settings()["enabled"]:
            devs = [d for d in camhelper.inventory()[0] if d["kind"] == "camera"]
            cams = {"total": len(devs), "down": sum(d["level"] == "down" for d in devs), "warn": sum(d["level"] == "warn" for d in devs)}
    except Exception:
        cams = None
    return jsonify({"walls": out, "cameras": cams})


# ── Camera helper (cameras.db, /cameras) ──────────────────
import camhelper
camhelper.register(app, login_required, load_config, save_config)

if __name__=='__main__':
    camhelper.start()
    app.run(host='0.0.0.0', port=5000, debug=False)
