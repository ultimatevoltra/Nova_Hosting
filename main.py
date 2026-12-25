# -*- coding: utf-8 -*-
"""Nova Host v2.0 — Secure + Beautiful"""
import telebot
import subprocess, os, zipfile, tempfile, shutil
from telebot import types
import time, psutil, sqlite3, json, logging, signal, threading, re, sys, atexit, requests
from datetime import datetime, timedelta
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import socket
from flask import Flask
from threading import Thread

try:
    from security_scanner import scan_file as _scan_file
    _SCANNER_AVAILABLE = True
except ImportError:
    _SCANNER_AVAILABLE = False
    def _scan_file(path):
        return {'verdict': 'UNKNOWN', 'risk_score': 0, 'summary': 'scanner missing',
                'recommendation': 'ALLOW', 'all_threats': []}

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def _env_str(name, default=""):
    v = os.environ.get(name)
    if v is None: return default
    v = v.strip()
    return v if v else default


def _env_int(name, default=None):
    v = os.environ.get(name)
    if v is None or not v.strip(): return default
    try: return int(v.strip())
    except ValueError: return default


TOKEN = _env_str("NOVA_BOT_CODE_TOKEN") or _env_str("BOT_TOKEN") or ""
OWNER_ID = _env_int("NOVA_OWNER_ID") or _env_int("OWNER_ID") or 6097891113
ADMIN_ID = _env_int("NOVA_ADMIN_ID") or _env_int("ADMIN_ID") or OWNER_ID
YOUR_USERNAME = _env_str("YOUR_USERNAME") or "@ProRayhan"
UPDATE_CHANNEL = _env_str("UPDATE_CHANNEL") or "https://t.me/Ultra1Net"

if not TOKEN or ':' not in TOKEN:
    logger.error("❌ NOVA_BOT_CODE_TOKEN missing/invalid"); sys.exit(1)
if not OWNER_ID:
    logger.error("❌ NOVA_OWNER_ID missing/invalid"); sys.exit(1)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_BOTS_DIR = os.path.join(BASE_DIR, 'upload_bots')
IROTECH_DIR = os.path.join(BASE_DIR, 'inf')
DATABASE_PATH = os.path.join(IROTECH_DIR, 'bot_data.db')
STATE_FILE = os.path.join(BASE_DIR, 'bot_state.json')
KILLSWITCH_FILE = os.path.join(BASE_DIR, '.killswitch')
BAN_FILE = os.path.join(BASE_DIR, '.bans.json')

os.makedirs(UPLOAD_BOTS_DIR, exist_ok=True)
os.makedirs(IROTECH_DIR, exist_ok=True)

PY_BIN = sys.executable
FREE_USER_LIMIT = 3
SUBSCRIBED_USER_LIMIT = 15
ADMIN_LIMIT = 999
OWNER_LIMIT = float('inf')

# Resource limits for child processes
CHILD_MEM_MB = int(os.environ.get("CHILD_MEM_MB", "512"))
CHILD_CPU_SEC = int(os.environ.get("CHILD_CPU_SEC", "3600"))
CHILD_FSIZE_MB = int(os.environ.get("CHILD_FSIZE_MB", "100"))
MAX_USER_DISK_MB = int(os.environ.get("MAX_USER_DISK_MB", "500"))
MAX_LOG_SIZE = 2 * 1024 * 1024   # 2 MB before rotation
MAX_LOG_FILES = 3

BLOCKED_ENV_KEYS = {
    'LD_PRELOAD', 'LD_LIBRARY_PATH', 'PYTHONPATH', 'PYTHONSTARTUP',
    'PYTHONHOME', 'NODE_OPTIONS', 'NODE_PATH', 'PATH',
    'NOVA_BOT_CODE_TOKEN', 'NOVA_OWNER_ID', 'NOVA_ADMIN_ID',
}

bot = telebot.TeleBot(TOKEN)
bot_start_time = time.time()

_orig_getaddrinfo = socket.getaddrinfo
def _v4_getaddrinfo(host, port, *args, **kwargs):
    try:
        r = _orig_getaddrinfo(host, port, *args, **kwargs)
        v4 = [x for x in r if x[0] == socket.AF_INET]
        return v4 if v4 else r
    except Exception:
        return _orig_getaddrinfo(host, port, *args, **kwargs)
socket.getaddrinfo = _v4_getaddrinfo

def _make_session():
    s = requests.Session()
    retry = Retry(total=5, connect=5, read=5, backoff_factor=1.5,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=None, raise_on_status=False)
    ad = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8, pool_block=False)
    s.mount("https://", ad); s.mount("http://", ad)
    s.headers.update({"Connection": "close"})
    return s

SHARED_SESSION = _make_session()
try:
    import telebot.apihelper as apihelper
    apihelper.session = SHARED_SESSION
except Exception: pass

app = Flask('')

@app.route('/')
def home(): return "🌟 Nova Host v2.0 — Running"

def _run_flask():
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 8080)))

def keep_alive():
    t = Thread(target=_run_flask, daemon=True); t.start()

# ─── Global state ────────────────────────────────────────────────
running_procs = {}
procs_lock = threading.Lock()
manually_stopped = set()        # NEW: prevents race-condition restart
supervising = set()
supervising_lock = threading.Lock()
AUTO_RESTART_DELAY = 5
AUTO_RESTART_MAX = 5
bot_scripts = {}
user_subscriptions = {}
user_files = {}
active_users = set()
admin_ids = {ADMIN_ID, OWNER_ID}
bot_locked = False
_rate_buckets = {}
_last_rate_cleanup = [0]


def _is_admin(uid): return uid in admin_ids or uid == OWNER_ID
def _killswitch_on(): return os.path.exists(KILLSWITCH_FILE)

def _load_bans():
    try:
        with open(BAN_FILE) as f: return json.load(f)
    except Exception: return {}

def _save_bans(b):
    try:
        with open(BAN_FILE, 'w') as f: json.dump(b, f, indent=2)
    except Exception: pass

def _is_banned(uid): return str(uid) in _load_bans()

def _rate_ok(uid, limit=15, window=10):
    now = time.time()
    if now - _last_rate_cleanup[0] > 300:
        for k in list(_rate_buckets.keys()):
            if not _rate_buckets[k] or now - _rate_buckets[k][-1] > window:
                _rate_buckets.pop(k, None)
        _last_rate_cleanup[0] = now
    b = _rate_buckets.setdefault(uid, [])
    b[:] = [t for t in b if now - t < window]
    if len(b) >= limit: return False
    b.append(now); return True

_TOKEN_RE = re.compile(r'\b\d{6,12}:[A-Za-z0-9_-]{20,}\b')
_PATH_RE = re.compile(r'/(?:home|root|etc|var|tmp|usr|data|opt)[\w\-./]*')

def _sanitize(text, viewer_id):
    if viewer_id is not None and _is_admin(viewer_id): return text
    text = _TOKEN_RE.sub('[REDACTED]', text)
    text = _PATH_RE.sub('[PATH]', text)
    return text

def _safe_reply(bot_obj, msg, text, parse_mode=None, reply_markup=None, viewer_id=None):
    try:
        if viewer_id is None:
            viewer_id = msg.from_user.id if hasattr(msg, 'from_user') else None
        if viewer_id is not None: text = _sanitize(text, viewer_id)
    except Exception: pass
    for pm in ([parse_mode] if parse_mode else []) + [None]:
        try:
            kw = {}
            if pm: kw['parse_mode'] = pm
            if reply_markup is not None: kw['reply_markup'] = reply_markup
            return bot_obj.reply_to(msg, text, **kw)
        except Exception: pass
    return None

def _safe_send(bot_obj, chat_id, text, parse_mode=None, reply_markup=None, viewer_id=None):
    try:
        if viewer_id is not None: text = _sanitize(text, viewer_id)
    except Exception: pass
    for pm in ([parse_mode] if parse_mode else []) + [None]:
        try:
            kw = {}
            if pm: kw['parse_mode'] = pm
            if reply_markup is not None: kw['reply_markup'] = reply_markup
            return bot_obj.send_message(chat_id, text, **kw)
        except Exception: pass
    return None

def _safe_notify(chat_id, text, message_obj=None, parse_mode=None):
    try:
        text = _sanitize(text, OWNER_ID)   # owners always sanitize
        if message_obj is not None and getattr(message_obj, "message_id", None):
            bot.reply_to(message_obj, text, parse_mode=parse_mode)
        else:
            bot.send_message(chat_id, text, parse_mode=parse_mode)
    except Exception: pass

def _human_size(size):
    for u in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size < 1024: return f"{size:.1f} {u}"
        size /= 1024
    return f"{size:.1f} TB"

# ─── .env parsing ────────────────────────────────────────────────
def _parse_env_line(line):
    line = line.strip()
    if not line or line.startswith('#'): return None, None
    if '=' not in line: return None, None
    key, _, val = line.partition('=')
    key = key.strip()
    if not key or not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', key): return None, None
    val = val.strip()
    if val and val[0] in ('"', "'"):
        q = val[0]; end = val.rfind(q)
        if end > 0: val = val[1:end]
    else:
        hi = val.find('#')
        if hi != -1: val = val[:hi].strip()
    return key, val


def _clean_child_env(user_folder=None):
    env = os.environ.copy()
    for k in ("BOT_TOKEN", "OWNER_ID", "ADMIN_ID",
              "YOUR_USERNAME", "UPDATE_CHANNEL",
              "NOVA_BOT_CODE_TOKEN", "NOVA_OWNER_ID", "NOVA_ADMIN_ID",
              "HOST_BOT_TOKEN", "HOST_OWNER_ID", "HOST_ADMIN_ID"):
        env.pop(k, None)
    if user_folder:
        # Load user .env
        dotenv_path = os.path.join(user_folder, ".env")
        if os.path.exists(dotenv_path):
            try:
                with open(dotenv_path, 'r', encoding='utf-8', errors='ignore') as f:
                    for line in f:
                        k, v = _parse_env_line(line)
                        if k and k not in BLOCKED_ENV_KEYS:
                            env[k] = v
            except Exception: pass
        ut = os.path.join(user_folder, ".tmp")
        try: os.makedirs(ut, exist_ok=True)
        except Exception: pass
        env["TMPDIR"] = env["TEMP"] = env["TMP"] = ut
        try:
            uid = int(os.path.basename(user_folder))
            env["PORT"] = str(8100 + (uid % 800))
        except Exception: env["PORT"] = "8080"
    return env


def _preexec_child():
    """Run in child before exec — setsid + resource limits."""
    try: os.setsid()
    except Exception: pass
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (CHILD_MEM_MB*1024*1024,)*2)
    except Exception: pass
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (CHILD_CPU_SEC, CHILD_CPU_SEC))
    except Exception: pass
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_FSIZE, (CHILD_FSIZE_MB*1024*1024,)*2)
    except Exception: pass


def _save_state():
    try:
        data = {k: {"file": v["file"], "owner": v["owner"], "cmd": v.get("cmd", [])}
                for k, v in running_procs.items()}
        with open(STATE_FILE, "w") as f: json.dump(data, f, indent=2)
    except Exception: pass

def _load_state():
    try:
        with open(STATE_FILE) as f: return json.load(f)
    except Exception: return {}

def _get_custom_cmd(uid, fname):
    s = _load_state()
    return s.get(f"{uid}_{fname}", {}).get('cmd') or None

def _set_custom_cmd(uid, fname, cmd_parts):
    s = _load_state()
    key = f"{uid}_{fname}"
    s.setdefault(key, {"file": os.path.join(get_user_folder(uid), fname), "owner": uid})
    s[key]['cmd'] = cmd_parts
    with open(STATE_FILE, 'w') as f: json.dump(s, f, indent=2)

def _reset_custom_cmd(uid, fname):
    s = _load_state()
    key = f"{uid}_{fname}"
    if key in s and 'cmd' in s[key]:
        del s[key]['cmd']
        with open(STATE_FILE, 'w') as f: json.dump(s, f, indent=2)
        return True
    return False


def _ensure_supervise(key, owner_id, file_path):
    with supervising_lock:
        if key in supervising: return
        supervising.add(key)
    def run():
        try: supervise(owner_id, file_path)
        finally:
            with supervising_lock:
                supervising.discard(key)
    threading.Thread(target=run, daemon=True).start()


def start_script(owner_id, file_path, message_obj=None, notify=True):
    key = f"{owner_id}_{os.path.basename(file_path)}"
    with procs_lock:
        existing = running_procs.get(key)
        if existing and existing["proc"].poll() is None:
            return None
        if not os.path.exists(file_path):
            if notify: _safe_notify(owner_id, "❌ File not found.", message_obj)
            return None
        manually_stopped.discard(key)   # clear stop flag
        try:
            r = _scan_file(file_path)
            if r['verdict'] == 'DANGEROUS':
                if notify:
                    _safe_notify(owner_id,
                        f"🚫 Security block!\n{os.path.basename(file_path)}\n"
                        f"Risk: {r['risk_score']}/100\n\n" +
                        "\n".join(r['all_threats'][:5]), message_obj)
                return None
        except Exception: pass
        user_folder = os.path.dirname(os.path.abspath(file_path))
        log_path = os.path.join(user_folder,
                                f"{os.path.splitext(os.path.basename(file_path))[0]}.log")
        _rotate_log(log_path)
        try: log_file = open(log_path, 'a', encoding='utf-8', errors='ignore')
        except Exception:
            if notify: _safe_notify(owner_id, "❌ Cannot open log.", message_obj)
            return None
        try:
            custom = _get_custom_cmd(owner_id, os.path.basename(file_path))
            cmd_list = custom if custom else [PY_BIN, file_path]
            proc = subprocess.Popen(cmd_list,
                stdout=log_file, stderr=log_file, stdin=subprocess.DEVNULL,
                cwd=user_folder, preexec_fn=_preexec_child,
                env=_clean_child_env(user_folder))
        except Exception as e:
            try: log_file.close()
            except Exception: pass
            if notify: _safe_notify(owner_id, f"❌ Failed: {e}", message_obj)
            return None
        running_procs[key] = {"proc": proc, "file": file_path, "owner": owner_id,
                              "cmd": cmd_list, "log_file": log_file, "log_path": log_path}
        bot_scripts[key] = {'process': proc, 'log_file': log_file,
            'file_name': os.path.basename(file_path), 'chat_id': owner_id,
            'script_owner_id': owner_id, 'start_time': datetime.now(),
            'user_folder': user_folder, 'type': 'py', 'script_key': key}
        _save_state()
    _ensure_supervise(key, owner_id, file_path)
    if notify: _safe_notify(owner_id, f"✅ '{os.path.basename(file_path)}' started", message_obj)
    return proc


def stop_script(owner_id, file_path, message_obj=None):
    key = f"{owner_id}_{os.path.basename(file_path)}"
    manually_stopped.add(key)
    with procs_lock:
        entry = running_procs.get(key)
        if not entry:
            _safe_notify(owner_id, "ℹ️ Not running.", message_obj); return
        try:
            os.killpg(os.getpgid(entry["proc"].pid), signal.SIGTERM)
            entry["proc"].wait(timeout=5)
        except Exception:
            try: os.killpg(os.getpgid(entry["proc"].pid), signal.SIGKILL)
            except Exception: pass
        try:
            if entry.get("log_file") and not entry["log_file"].closed: entry["log_file"].close()
        except Exception: pass
        running_procs.pop(key, None); bot_scripts.pop(key, None); _save_state()
    _safe_notify(owner_id, "🛑 stopped.", message_obj)


def auto_start_all():
    for key, info in _load_state().items():
        try:
            proc = start_script(info["owner"], info["file"], notify=False)
            if proc: _ensure_supervise(key, info["owner"], info["file"])
        except Exception as e: logger.error(f"[autostart] {e}")


def supervise(owner_id, file_path):
    name = os.path.basename(file_path)
    key = f"{owner_id}_{name}"
    restarts = 0
    while True:
        with procs_lock:
            entry = running_procs.get(key)
            if not entry: return
            proc = entry["proc"]
        proc.wait()
        with procs_lock:
            still = running_procs.get(key)
            if not still or still["proc"] is not proc: return
            running_procs.pop(key, None); bot_scripts.pop(key, None)
        if key in manually_stopped:
            manually_stopped.discard(key); return
        if restarts >= AUTO_RESTART_MAX: return
        restarts += 1
        time.sleep(AUTO_RESTART_DELAY)
        if key in manually_stopped:
            manually_stopped.discard(key); return
        if not start_script(owner_id, file_path, notify=False): return


# ─── Database ────────────────────────────────────────────────────
def init_db():
    try:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        c = conn.cursor()
        c.execute('CREATE TABLE IF NOT EXISTS subscriptions (user_id INTEGER PRIMARY KEY, expiry TEXT)')
        c.execute('CREATE TABLE IF NOT EXISTS user_files (user_id INTEGER, file_name TEXT, file_type TEXT, PRIMARY KEY (user_id, file_name))')
        c.execute('CREATE TABLE IF NOT EXISTS active_users (user_id INTEGER PRIMARY KEY)')
        c.execute('CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)')
        c.execute('INSERT OR IGNORE INTO admins (user_id) VALUES (?)', (OWNER_ID,))
        if ADMIN_ID != OWNER_ID:
            c.execute('INSERT OR IGNORE INTO admins (user_id) VALUES (?)', (ADMIN_ID,))
        conn.commit(); conn.close()
    except Exception as e: logger.error(f"DB init: {e}", exc_info=True)


def load_data():
    try:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False); c = conn.cursor()
        c.execute('SELECT user_id, expiry FROM subscriptions')
        for uid, exp in c.fetchall():
            try: user_subscriptions[uid] = {'expiry': datetime.fromisoformat(exp)}
            except ValueError: pass
        c.execute('SELECT user_id, file_name, file_type FROM user_files')
        for uid, fn, ft in c.fetchall():
            user_files.setdefault(uid, []).append((fn, ft))
        c.execute('SELECT user_id FROM active_users')
        active_users.update(uid for (uid,) in c.fetchall())
        c.execute('SELECT user_id FROM admins')
        admin_ids.update(uid for (uid,) in c.fetchall())
        conn.close()
    except Exception as e: logger.error(f"Load: {e}", exc_info=True)

init_db(); load_data()
DB_LOCK = threading.Lock()

def save_user_file(uid, fn, ft='py'):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('INSERT OR REPLACE INTO user_files VALUES (?,?,?)', (uid, fn, ft))
            conn.commit()
            lst = user_files.setdefault(uid, [])
            lst[:] = [(f, t) for f, t in lst if f != fn]
            lst.append((fn, ft))
        finally: conn.close()

def remove_user_file_db(uid, fn):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('DELETE FROM user_files WHERE user_id=? AND file_name=?', (uid, fn))
            conn.commit()
            if uid in user_files:
                user_files[uid] = [(f, t) for f, t in user_files[uid] if f != fn]
                if not user_files[uid]: del user_files[uid]
        finally: conn.close()

def add_active_user(uid):
    active_users.add(uid)
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('INSERT OR IGNORE INTO active_users VALUES (?)', (uid,)); conn.commit()
        finally: conn.close()

def save_subscription(uid, expiry):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('INSERT OR REPLACE INTO subscriptions VALUES (?,?)',
                        (uid, expiry.isoformat()))
            conn.commit(); user_subscriptions[uid] = {'expiry': expiry}
        finally: conn.close()

def remove_subscription_db(uid):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('DELETE FROM subscriptions WHERE user_id=?', (uid,)); conn.commit()
            user_subscriptions.pop(uid, None)
        finally: conn.close()

def add_admin_db(aid):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('INSERT OR IGNORE INTO admins VALUES (?)', (aid,)); conn.commit()
            admin_ids.add(aid)
        finally: conn.close()

def remove_admin_db(aid):
    if aid == OWNER_ID: return False
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            c = conn.cursor(); c.execute('DELETE FROM admins WHERE user_id=?', (aid,)); conn.commit()
            removed = c.rowcount > 0
            if removed: admin_ids.discard(aid)
            return removed
        finally: conn.close()


def get_user_folder(uid):
    p = os.path.join(UPLOAD_BOTS_DIR, str(uid)); os.makedirs(p, exist_ok=True); return p

def get_user_file_limit(uid):
    if uid == OWNER_ID: return OWNER_LIMIT
    if uid in admin_ids: return ADMIN_LIMIT
    if uid in user_subscriptions and user_subscriptions[uid]['expiry'] > datetime.now():
        return SUBSCRIBED_USER_LIMIT
    return FREE_USER_LIMIT

def get_user_file_count(uid): return len(user_files.get(uid, []))

def _user_disk_usage(folder):
    total = 0
    for dp, _, fns in os.walk(folder):
        for f in fns:
            try: total += os.path.getsize(os.path.join(dp, f))
            except Exception: pass
    return total

def is_bot_running(owner_id, file_name):
    key = f"{owner_id}_{file_name}"
    info = bot_scripts.get(key) or running_procs.get(key)
    if info:
        proc = info.get('process') or info.get('proc')
        if proc:
            try:
                p = psutil.Process(proc.pid)
                running = p.is_running() and p.status() != psutil.STATUS_ZOMBIE
                if not running:
                    bot_scripts.pop(key, None); running_procs.pop(key, None)
                return running
            except psutil.NoSuchProcess:
                bot_scripts.pop(key, None); running_procs.pop(key, None); return False
            except Exception: return False
    return False

def kill_process_tree(info):
    try:
        if 'log_file' in info and hasattr(info['log_file'], 'close') and not info['log_file'].closed:
            try: info['log_file'].close()
            except Exception: pass
        process = info.get('process') or info.get('proc')
        if process and hasattr(process, 'pid') and process.pid:
            try:
                parent = psutil.Process(process.pid)
                children = parent.children(recursive=True)
                for c in children:
                    try: c.terminate()
                    except Exception: pass
                _, alive = psutil.wait_procs(children, timeout=1)
                for p in alive:
                    try: p.kill()
                    except Exception: pass
                try: parent.terminate(); parent.wait(timeout=1)
                except Exception:
                    try: parent.kill()
                    except Exception: pass
            except psutil.NoSuchProcess: pass
    except Exception as e: logger.error(f"kill: {e}", exc_info=True)


def _rotate_log(log_path):
    if not os.path.exists(log_path): return
    try:
        if os.path.getsize(log_path) < MAX_LOG_SIZE: return
        for i in range(MAX_LOG_FILES - 1, 0, -1):
            src, dst = f"{log_path}.{i}", f"{log_path}.{i+1}"
            if os.path.exists(src):
                if os.path.exists(dst): os.remove(dst)
                os.rename(src, dst)
        os.rename(log_path, f"{log_path}.1")
    except Exception: pass


TELEGRAM_MODULES = {'telebot':'pyTelegramBotAPI','telegram':'python-telegram-bot','aiogram':'aiogram',
    'pyrogram':'pyrogram','telethon':'telethon','tgcrypto':'tgcrypto','bs4':'beautifulsoup4',
    'requests':'requests','pillow':'Pillow','cv2':'opencv-python','yaml':'PyYAML','dotenv':'python-dotenv',
    'dateutil':'python-dateutil','pandas':'pandas','numpy':'numpy','flask':'Flask','django':'Django',
    'sqlalchemy':'SQLAlchemy','psutil':'psutil'}

def attempt_install_pip(module_name, message):
    pkg = TELEGRAM_MODULES.get(module_name.lower(), module_name)
    if pkg is None: return False
    try:
        _safe_reply(bot, message, f"🐍 Installing `{pkg}`...", parse_mode='Markdown')
        r = subprocess.run([sys.executable, '-m', 'pip', 'install', pkg],
                          capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            _safe_reply(bot, message, f"✅ Installed `{pkg}`.", parse_mode='Markdown'); return True
        _safe_reply(bot, message, f"❌ Failed: {(r.stderr or '')[:400]}"); return False
    except Exception as e:
        _safe_reply(bot, message, f"❌ Error: {e}"); return False

def attempt_install_npm(module_name, user_folder, message):
    try:
        _safe_reply(bot, message, f"🟠 Installing `{module_name}`...", parse_mode='Markdown')
        r = subprocess.run(['npm', 'install', module_name], capture_output=True,
                          text=True, cwd=user_folder, timeout=120)
        if r.returncode == 0:
            _safe_reply(bot, message, f"✅ Installed `{module_name}`.", parse_mode='Markdown'); return True
        _safe_reply(bot, message, f"❌ Failed: {(r.stderr or '')[:400]}"); return False
    except FileNotFoundError:
        _safe_reply(bot, message, "❌ npm not found."); return False
    except Exception as e:
        _safe_reply(bot, message, f"❌ Error: {e}"); return False


def run_script(script_path, owner_id, user_folder, file_name, message_obj, attempt=1):
    if attempt > 2: return
    if not os.path.exists(script_path):
        _safe_reply(bot, message_obj, f"❌ '{file_name}' not found."); return
    if attempt == 1:
        try:
            chk = subprocess.Popen([sys.executable, script_path], cwd=user_folder,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, text=True, encoding='utf-8',
                                   errors='ignore', env=_clean_child_env(user_folder))
            _, stderr = chk.communicate(timeout=5)
            if chk.returncode != 0 and stderr:
                m = re.search(r"ModuleNotFoundError: No module named '(.+?)'", stderr)
                if m:
                    mod = m.group(1).strip().strip("'\"")
                    if attempt_install_pip(mod, message_obj):
                        threading.Thread(target=run_script,
                            args=(script_path, owner_id, user_folder, file_name, message_obj, attempt+1)).start()
                        return
                _safe_reply(bot, message_obj, f"❌ Error:\n\n{(stderr or '')[:800]}"); return
        except subprocess.TimeoutExpired: pass
        except Exception as e:
            _safe_reply(bot, message_obj, f"❌ Error: {e}"); return
    key = f"{owner_id}_{file_name}"
    manually_stopped.discard(key)
    log_path = os.path.join(user_folder, f"{os.path.splitext(file_name)[0]}.log")
    _rotate_log(log_path)
    try: log_file = open(log_path, 'a', encoding='utf-8', errors='ignore')
    except Exception: _safe_reply(bot, message_obj, "❌ Cannot open log."); return
    try:
        custom = _get_custom_cmd(owner_id, file_name)
        cmd_list = custom if custom else [sys.executable, script_path]
        process = subprocess.Popen(cmd_list, cwd=user_folder,
                                   stdout=log_file, stderr=log_file,
                                   stdin=subprocess.DEVNULL,
                                   preexec_fn=_preexec_child,
                                   env=_clean_child_env(user_folder))
        bot_scripts[key] = {'process': process, 'log_file': log_file, 'file_name': file_name,
            'chat_id': message_obj.chat.id, 'script_owner_id': owner_id,
            'start_time': datetime.now(), 'user_folder': user_folder, 'type': 'py', 'script_key': key}
        running_procs[key] = {"proc": process, "file": script_path, "owner": owner_id,
                              "cmd": cmd_list, "log_file": log_file, "log_path": log_path}
        _safe_reply(bot, message_obj, f"✅ '{file_name}' started")
        _ensure_supervise(key, owner_id, script_path)
    except Exception as e:
        try: log_file.close()
        except Exception: pass
        _safe_reply(bot, message_obj, f"❌ Error: {e}")


def run_js_script(script_path, owner_id, user_folder, file_name, message_obj, attempt=1):
    if attempt > 2: return
    if not os.path.exists(script_path):
        _safe_reply(bot, message_obj, f"❌ '{file_name}' not found."); return
    if attempt == 1:
        try:
            chk = subprocess.Popen(['node', script_path], cwd=user_folder,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, text=True, encoding='utf-8',
                                   errors='ignore', env=_clean_child_env(user_folder))
            _, stderr = chk.communicate(timeout=5)
            if chk.returncode != 0 and stderr:
                m = re.search(r"Cannot find module '(.+?)'", stderr)
                if m:
                    mod = m.group(1).strip().strip("'\"")
                    if not mod.startswith('.') and not mod.startswith('/'):
                        if attempt_install_npm(mod, user_folder, message_obj):
                            threading.Thread(target=run_js_script,
                                args=(script_path, owner_id, user_folder, file_name, message_obj, attempt+1)).start()
                            return
                _safe_reply(bot, message_obj, f"❌ Error:\n\n{(stderr or '')[:800]}"); return
        except subprocess.TimeoutExpired: pass
        except FileNotFoundError:
            _safe_reply(bot, message_obj, "❌ 'node' not found."); return
        except Exception as e:
            _safe_reply(bot, message_obj, f"❌ Error: {e}"); return
    key = f"{owner_id}_{file_name}"
    manually_stopped.discard(key)
    log_path = os.path.join(user_folder, f"{os.path.splitext(file_name)[0]}.log")
    _rotate_log(log_path)
    try: log_file = open(log_path, 'a', encoding='utf-8', errors='ignore')
    except Exception: _safe_reply(bot, message_obj, "❌ Cannot open log."); return
    try:
        custom = _get_custom_cmd(owner_id, file_name)
        cmd_list = custom if custom else ['node', script_path]
        process = subprocess.Popen(cmd_list, cwd=user_folder,
                                   stdout=log_file, stderr=log_file,
                                   stdin=subprocess.DEVNULL,
                                   preexec_fn=_preexec_child,
                                   env=_clean_child_env(user_folder))
        bot_scripts[key] = {'process': process, 'log_file': log_file, 'file_name': file_name,
            'chat_id': message_obj.chat.id, 'script_owner_id': owner_id,
            'start_time': datetime.now(), 'user_folder': user_folder, 'type': 'js', 'script_key': key}
        running_procs[key] = {"proc": process, "file": script_path, "owner": owner_id,
                              "cmd": cmd_list, "log_file": log_file, "log_path": log_path}
        _safe_reply(bot, message_obj, f"✅ '{file_name}' started")
        _ensure_supervise(key, owner_id, script_path)
    except FileNotFoundError:
        try: log_file.close()
        except Exception: pass
        _safe_reply(bot, message_obj, "❌ 'node' not found.")
    except Exception as e:
        try: log_file.close()
        except Exception: pass
        _safe_reply(bot, message_obj, f"❌ Error: {e}")


# ─── Menus ───────────────────────────────────────────────────────
def create_main_menu_inline(uid):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(types.InlineKeyboardButton('📢 Updates Channel', url=UPDATE_CHANNEL))
    m.add(types.InlineKeyboardButton('📤 Upload File', callback_data='upload'),
          types.InlineKeyboardButton('📂 Check Files', callback_data='check_files'))
    m.add(types.InlineKeyboardButton('⚡ Bot Speed', callback_data='speed'),
          types.InlineKeyboardButton('📊 Statistics', callback_data='stats'))
    if _is_admin(uid):
        m.add(types.InlineKeyboardButton('💳 Subscriptions', callback_data='subscription'))
        m.add(types.InlineKeyboardButton('📢 Broadcast', callback_data='broadcast'))
        m.add(types.InlineKeyboardButton(
            '🔒 Lock Bot' if not bot_locked else '🔓 Unlock Bot',
            callback_data='lock_bot' if not bot_locked else 'unlock_bot'))
        m.add(types.InlineKeyboardButton('🟢 Run All Scripts', callback_data='run_all_scripts'))
        m.add(types.InlineKeyboardButton('♻️ Restart All', callback_data='restart_all'))
        m.add(types.InlineKeyboardButton('👑 Admin Panel', callback_data='admin_panel'))
    m.add(types.InlineKeyboardButton('📞 Contact Owner',
            url=f'https://t.me/{YOUR_USERNAME.replace("@", "")}'))
    return m


def create_reply_keyboard(uid):
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    if _is_admin(uid):
        rows = [["📢 Updates Channel"], ["📤 Upload File", "📂 Check Files"],
                ["⚡ Bot Speed", "📊 Statistics"], ["💳 Subscriptions", "📢 Broadcast"],
                ["🔒 Lock Bot", "🟢 Running All Code"], ["👑 Admin Panel", "📞 Contact Owner"]]
    else:
        rows = [["📢 Updates Channel"], ["📤 Upload File", "📂 Check Files"],
                ["⚡ Bot Speed", "📊 Statistics"], ["📞 Contact Owner"]]
    for r in rows: m.add(*[types.KeyboardButton(t) for t in r])
    return m


def create_control_buttons(owner_id, fname, running):
    m = types.InlineKeyboardMarkup(row_width=2)
    if running:
        m.row(types.InlineKeyboardButton("🔴 Stop", callback_data=f'stop_{owner_id}_{fname}'),
              types.InlineKeyboardButton("🔄 Restart", callback_data=f'restart_{owner_id}_{fname}'))
        m.row(types.InlineKeyboardButton("🗑️ Delete", callback_data=f'delete_{owner_id}_{fname}'),
              types.InlineKeyboardButton("📜 Logs", callback_data=f'logs_{owner_id}_{fname}'))
        m.row(types.InlineKeyboardButton("ℹ️ Info", callback_data=f'info_{owner_id}_{fname}'))
    else:
        m.row(types.InlineKeyboardButton("🟢 Start", callback_data=f'start_{owner_id}_{fname}'),
              types.InlineKeyboardButton("🗑️ Delete", callback_data=f'delete_{owner_id}_{fname}'))
        m.row(types.InlineKeyboardButton("📜 View Logs", callback_data=f'logs_{owner_id}_{fname}'),
              types.InlineKeyboardButton("ℹ️ Info", callback_data=f'info_{owner_id}_{fname}'))
    m.add(types.InlineKeyboardButton("🔙 Back", callback_data='check_files'))
    return m


# ─── Zip handling with symlink blocking ──────────────────────────
def _is_symlink(zinfo):
    return (zinfo.external_attr >> 16) & 0o170000 == 0o120000


def handle_zip_file(content, file_name_zip, message):
    uid = message.from_user.id
    folder = get_user_folder(uid); tmp = None
    MAX_TOTAL_SIZE = 100 * 1024 * 1024
    MAX_FILE_COUNT = 500
    try:
        tmp = tempfile.mkdtemp(prefix=f"zip_{uid}_")
        with open(os.path.join(tmp, file_name_zip), 'wb') as f: f.write(content)
        with zipfile.ZipFile(os.path.join(tmp, file_name_zip), 'r') as zf:
            total = 0
            if len(zf.infolist()) > MAX_FILE_COUNT:
                _safe_reply(bot, message, f"❌ Too many files (>{MAX_FILE_COUNT})."); return
            for m in zf.infolist():
                if _is_symlink(m):
                    _safe_reply(bot, message, f"🚫 Blocked symlink: `{m.filename}`", parse_mode='Markdown')
                    return
                total += m.file_size
                if total > MAX_TOTAL_SIZE:
                    _safe_reply(bot, message,
                        f"❌ Zip too large (>{MAX_TOTAL_SIZE//1024//1024} MB)."); return
                mp = os.path.abspath(os.path.join(tmp, m.filename))
                if not mp.startswith(os.path.abspath(tmp)):
                    raise zipfile.BadZipFile("unsafe path")
            zf.extractall(tmp)
        # Scan .py and .js files
        for item in os.listdir(tmp):
            if item.endswith(('.py', '.js')):
                try:
                    r = _scan_file(os.path.join(tmp, item))
                    if r['verdict'] == 'DANGEROUS':
                        _safe_reply(bot, message,
                            f"🚫 Blocked: `{item}` (risk {r['risk_score']}/100)",
                            parse_mode='Markdown'); return
                except Exception: pass
        extracted = os.listdir(tmp)
        py = [f for f in extracted if f.endswith('.py')]
        js = [f for f in extracted if f.endswith('.js')]
        if 'requirements.txt' in extracted:
            try:
                r = subprocess.run([sys.executable, '-m', 'pip', 'install', '-r',
                                  os.path.join(tmp, 'requirements.txt')],
                                  capture_output=True, text=True, timeout=180)
                if r.returncode != 0:
                    _safe_reply(bot, message, f"❌ pip: {(r.stderr or '')[:400]}")
            except Exception as e: _safe_reply(bot, message, f"❌ pip: {e}")
        if 'package.json' in extracted:
            try:
                r = subprocess.run(['npm', 'install'], cwd=tmp, capture_output=True, text=True, timeout=180)
                if r.returncode != 0:
                    _safe_reply(bot, message, f"❌ npm: {(r.stderr or '')[:400]}")
            except FileNotFoundError: _safe_reply(bot, message, "❌ npm missing.")
            except Exception as e: _safe_reply(bot, message, f"❌ npm: {e}")
        main_script = None; ft = None
        for p in ['main.py', 'bot.py', 'app.py']:
            if p in py: main_script = p; ft = 'py'; break
        if not main_script:
            for p in ['index.js', 'main.js', 'bot.js', 'app.js']:
                if p in js: main_script = p; ft = 'js'; break
        if not main_script:
            if py: main_script = py[0]; ft = 'py'
            elif js: main_script = js[0]; ft = 'js'
        if not main_script:
            _safe_reply(bot, message, "❌ No .py/.js in zip."); return
        for item in os.listdir(tmp):
            s = os.path.join(tmp, item); d = os.path.join(folder, item)
            if os.path.isdir(d): shutil.rmtree(d)
            elif os.path.exists(d): os.remove(d)
            shutil.move(s, d)
        save_user_file(uid, main_script, ft)
        path = os.path.join(folder, main_script)
        _safe_reply(bot, message, f"✅ Starting `{main_script}`...", parse_mode='Markdown')
        if ft == 'py':
            threading.Thread(target=run_script, args=(path, uid, folder, main_script, message)).start()
        else:
            threading.Thread(target=run_js_script, args=(path, uid, folder, main_script, message)).start()
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")
    finally:
        if tmp and os.path.exists(tmp):
            try: shutil.rmtree(tmp)
            except Exception: pass


@bot.message_handler(content_types=['document'])
def handle_doc(message):
    uid = message.from_user.id
    if _is_banned(uid): _safe_reply(bot, message, "🚫 Banned."); return
    if _killswitch_on() and not _is_admin(uid):
        _safe_reply(bot, message, "🔴 Bot disabled."); return
    if not _rate_ok(uid): _safe_reply(bot, message, "⏳ Slow down."); return
    if bot_locked and not _is_admin(uid):
        _safe_reply(bot, message, "🔒 Locked."); return
    doc = message.document
    if not doc or not doc.file_name: return
    # Check .env upload
    is_env = (doc.file_name == '.env' or doc.file_name.lower().endswith('.env'))
    if is_env and doc.file_size > 10 * 1024:
        _safe_reply(bot, message, "⚠️ .env too large (max 10 KB)."); return
    if not is_env and get_user_file_count(uid) >= get_user_file_limit(uid):
        _safe_reply(bot, message, "⚠️ File limit reached."); return
    ext = os.path.splitext(doc.file_name)[1].lower()
    if not is_env and ext not in ['.py', '.js', '.zip']:
        _safe_reply(bot, message, "⚠️ Only .py / .js / .zip / .env allowed."); return
    if doc.file_size > 20 * 1024 * 1024:
        _safe_reply(bot, message, "⚠️ Max 20 MB."); return
    # Disk quota
    folder = get_user_folder(uid)
    if _user_disk_usage(folder) + doc.file_size > MAX_USER_DISK_MB * 1024 * 1024:
        _safe_reply(bot, message, f"⚠️ Disk quota ({MAX_USER_DISK_MB} MB) exceeded."); return
    try:
        try: bot.forward_message(OWNER_ID, message.chat.id, message.message_id)
        except Exception: pass
        fi = bot.get_file(doc.file_id); content = bot.download_file(fi.file_path)
        if is_env:
            path = os.path.join(folder, ".env")
            with open(path, 'wb') as f: f.write(content)
            _safe_reply(bot, message,
                "✅ `.env` saved.\n♻️ Restart your bot to apply.", parse_mode='Markdown')
            return
        if ext == '.zip':
            handle_zip_file(content, doc.file_name, message)
            return
        path = os.path.join(folder, doc.file_name)
        with open(path, 'wb') as f: f.write(content)
        try:
            r = _scan_file(path)
            if r['verdict'] == 'DANGEROUS':
                _safe_reply(bot, message,
                    f"🚫 File blocked: risk {r['risk_score']}/100\n" +
                    "\n".join(r['all_threats'][:5]))
                try: os.remove(path)
                except Exception: pass
                return
        except Exception: pass
        save_user_file(uid, doc.file_name, 'py' if ext == '.py' else 'js')
        if ext == '.py':
            threading.Thread(target=run_script, args=(path, uid, folder, doc.file_name, message)).start()
        else:
            threading.Thread(target=run_js_script, args=(path, uid, folder, doc.file_name, message)).start()
    except Exception as e:
        _safe_reply(bot, message, f"❌ {e}")


# ─── Commands ────────────────────────────────────────────────────
@bot.message_handler(commands=['start', 'help'])
def cmd_start(message):
    uid = message.from_user.id
    if _is_banned(uid): _safe_reply(bot, message, "🚫 Banned."); return
    if _killswitch_on() and not _is_admin(uid):
        _safe_reply(bot, message, "🔴 Disabled."); return
    if bot_locked and not _is_admin(uid):
        _safe_reply(bot, message, "🔒 Locked."); return
    if uid not in active_users:
        add_active_user(uid)
        try: bot.send_message(OWNER_ID,
            f"🎉 **New user!**\n👤 {message.from_user.first_name}\n🆔 `{uid}`",
            parse_mode='Markdown')
        except Exception: pass
    lim = get_user_file_limit(uid); cur = get_user_file_count(uid)
    lim_s = str(lim) if lim != float('inf') else "∞"
    if uid == OWNER_ID: st = "👑 Owner"
    elif uid in admin_ids: st = "🛡️ Admin"
    elif uid in user_subscriptions and user_subscriptions[uid]['expiry'] > datetime.now(): st = "⭐ Premium"
    else: st = "🆓 Free"
    _safe_reply(bot, message,
        f"╔══════════════════════════╗\n"
        f"║   🌟 **Nova Host** 🌟   ║\n"
        f"╚══════════════════════════╝\n\n"
        f"👋 Welcome, **{message.from_user.first_name}**!\n\n"
        f"🆔 User ID: `{uid}`\n"
        f"🔰 Status: {st}\n"
        f"📁 Files: {cur} / {lim_s}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 **Quick Start:**\n"
        f"• 📤 Send a `.py` / `.js` / `.zip` file\n"
        f"• 📂 `/list` — see all your files\n"
        f"• ❓ `/help` — all commands\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━",
        parse_mode='Markdown', reply_markup=create_reply_keyboard(uid))


@bot.message_handler(commands=['commands'])
def cmd_commands(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    text = (
        "📖 **All Commands**\n\n"
        "━━ **📁 Files** ━━\n"
        "`/list` — All files + status\n"
        "`/info <file>` — Detailed info\n"
        "`/logs <file> [N]` — Last N log lines\n"
        "`/delete <file>` — Delete a file\n"
        "`/rename <old> <new>` — Rename a file\n\n"
        "━━ **▶️ Control** ━━\n"
        "`/runall` — Start all your `.py`\n"
        "`/stopall` — Stop all your bots\n\n"
        "━━ **⚙️ Config** ━━\n"
        "`/setenv KEY=VALUE` — Set env var\n"
        "`/delenv KEY` — Remove env var\n"
        "`/showenv` — Show env keys\n"
        "`/setcmd <file> <cmd>` — Custom start command\n"
        "`/resetcmd <file>` — Reset to default\n\n"
        "━━ **🔧 System** ━━\n"
        "`/install <pkg>` — Install package\n"
        "`/scan` — Scan a .py file\n"
        "`/ping` — Latency\n"
        "`/uptime` — Bot uptime\n"
        "`/stats` — Statistics\n"
    )
    if _is_admin(uid):
        text += (
            "\n━━ **👑 Admin** ━━\n"
            "`/terminal <cmd>` — Shell\n"
            "`/live <file>` — Live logs\n"
            "`/killswitch` — Master on/off\n"
            "`/ban <id> [reason]` — Ban user\n"
            "`/unban <id>` — Unban\n"
            "`/restartall` — Restart all bots\n"
            "`/clear` — Clear all logs\n"
        )
    _safe_reply(bot, message, text, parse_mode='Markdown')


@bot.message_handler(commands=['list'])
def cmd_list(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    files = user_files.get(uid, [])
    folder = get_user_folder(uid)
    has_env = os.path.exists(os.path.join(folder, ".env"))
    if not files and not has_env:
        _safe_reply(bot, message, "📂 No files yet.\n\n📤 Send a `.py` / `.js` / `.zip` to start!")
        return
    lines = ["📁 **Your Files**", "━━━━━━━━━━━━━━━━━━━━━━"]
    total = 0
    for fn, ft in sorted(files):
        path = os.path.join(folder, fn)
        try: sz = os.path.getsize(path)
        except Exception: sz = 0
        total += sz
        running = is_bot_running(uid, fn)
        status = "🟢 Running" if running else "🔴 Stopped"
        lines.append(f"{'▸' if not running else '▶'} **{fn}** ({ft}) — {status}")
        lines.append(f"   📦 {_human_size(sz)}")
        if running:
            info = bot_scripts.get(f"{uid}_{fn}") or running_procs.get(f"{uid}_{fn}")
            if info:
                proc = info.get('process') or info.get('proc')
                if proc:
                    try:
                        p = psutil.Process(proc.pid)
                        lines.append(f"   🔢 PID {proc.pid} · 💾 {p.memory_info().rss // 1024 // 1024} MB")
                    except Exception: pass
    if has_env:
        try:
            with open(os.path.join(folder, ".env")) as f:
                keys = [l.split('=')[0].strip() for l in f if '=' in l and not l.strip().startswith('#')]
            lines.append(f"▸ 🔐 **.env** — Active")
            lines.append(f"   🔑 {len(keys)} keys: {', '.join(keys[:5])}" + ("…" if len(keys) > 5 else ""))
        except Exception: pass
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"📊 Total: {len(files)} files · 💾 {_human_size(total)}")
    _safe_reply(bot, message, "\n".join(lines), parse_mode='Markdown')


@bot.message_handler(commands=['info'])
def cmd_info(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(bot, message, "⚙️ `/info <filename>`", parse_mode='Markdown'); return
    fname = args[1].strip()
    files = user_files.get(uid, [])
    if not any(f[0] == fname for f in files):
        _safe_reply(bot, message, f"⚠️ `{fname}` not found.", parse_mode='Markdown'); return
    folder = get_user_folder(uid)
    path = os.path.join(folder, fname)
    ft = next((f[1] for f in files if f[0] == fname), '?')
    lines = [f"ℹ️ **{fname}**", "━━━━━━━━━━━━━━━━━━━━━━"]
    lines.append(f"🔹 Type: `{ft}`")
    try: lines.append(f"📦 Size: {_human_size(os.path.getsize(path))}")
    except Exception: pass
    running = is_bot_running(uid, fname)
    lines.append(f"▶️ Status: {'🟢 Running' if running else '🔴 Stopped'}")
    if running:
        info = bot_scripts.get(f"{uid}_{fname}") or running_procs.get(f"{uid}_{fname}")
        if info:
            proc = info.get('process') or info.get('proc')
            if proc:
                try:
                    p = psutil.Process(proc.pid)
                    lines.append(f"🔢 PID: `{proc.pid}`")
                    lines.append(f"💾 Memory: {p.memory_info().rss // 1024 // 1024} MB")
                    lines.append(f"⚡ CPU: {p.cpu_percent(interval=0.1):.1f}%")
                    st = info.get('start_time')
                    if st: lines.append(f"⏱️ Uptime: {datetime.now() - st}")
                except Exception: pass
    lp = os.path.join(folder, f"{os.path.splitext(fname)[0]}.log")
    if os.path.exists(lp):
        try: lines.append(f"📜 Log: {_human_size(os.path.getsize(lp))}")
        except Exception: pass
    custom = _get_custom_cmd(uid, fname)
    if custom: lines.append(f"⚙️ Start cmd: `{' '.join(custom)}`")
    _safe_reply(bot, message, "\n".join(lines), parse_mode='Markdown')


@bot.message_handler(commands=['uptime'])
def cmd_uptime(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    uptime = datetime.now() - datetime.fromtimestamp(bot_start_time)
    running = sum(1 for v in bot_scripts.values()
                  if v.get('process') and hasattr(v['process'], 'poll') and v['process'].poll() is None)
    _safe_reply(bot, message,
        f"⏱️ **Bot Uptime**\n\n"
        f"🚀 Started: `{datetime.fromtimestamp(bot_start_time).strftime('%Y-%m-%d %H:%M:%S')}`\n"
        f"⏳ Running for: **{uptime}**\n"
        f"🤖 Active bots: `{running}`",
        parse_mode='Markdown')


@bot.message_handler(commands=['status', 'stats'])
def cmd_stats(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    if _is_admin(uid):
        running = sum(1 for v in bot_scripts.values()
                      if v.get('process') and hasattr(v['process'], 'poll') and v['process'].poll() is None)
        text = (f"📊 **Admin Statistics**\n\n"
                f"👥 Users: `{len(active_users)}`\n"
                f"📂 Files: `{sum(len(v) for v in user_files.values())}`\n"
                f"🟢 Running: `{running}`\n"
                f"🔒 Locked: {'✅' if bot_locked else '❌'}\n"
                f"🔴 Killswitch: {'✅ ON' if _killswitch_on() else '❌ OFF'}\n"
                f"🚫 Banned: `{len(_load_bans())}`")
    else:
        cur = get_user_file_count(uid)
        my_run = sum(1 for k, v in bot_scripts.items()
                     if v.get('script_owner_id') == uid and is_bot_running(uid, v['file_name']))
        text = (f"📊 **Your Stats**\n\n"
                f"📁 Files: `{cur}`\n"
                f"🟢 Running: `{my_run}`")
    _safe_reply(bot, message, text, parse_mode='Markdown')


@bot.message_handler(commands=['ping'])
def cmd_ping(message):
    t = time.time()
    m = _safe_reply(bot, message, "🏓")
    if m:
        try: bot.edit_message_text(f"🏓 Pong! `{round((time.time()-t)*1000,2)} ms`",
                                    message.chat.id, m.message_id, parse_mode='Markdown')
        except Exception: pass


@bot.message_handler(commands=['delete'])
def cmd_delete(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(bot, message, "⚙️ `/delete <filename>`", parse_mode='Markdown'); return
    fname = args[1].strip()
    if not any(f[0] == fname for f in user_files.get(uid, [])):
        _safe_reply(bot, message, f"⚠️ `{fname}` not found.", parse_mode='Markdown'); return
    key = f"{uid}_{fname}"
    if is_bot_running(uid, fname):
        i = bot_scripts.get(key) or running_procs.get(key)
        if i: kill_process_tree(i)
        bot_scripts.pop(key, None); running_procs.pop(key, None)
    folder = get_user_folder(uid)
    for p in [os.path.join(folder, fname),
              os.path.join(folder, f"{os.path.splitext(fname)[0]}.log")]:
        try: os.remove(p)
        except Exception: pass
    remove_user_file_db(uid, fname)
    _safe_reply(bot, message, f"🗑️ `{fname}` deleted.", parse_mode='Markdown')


@bot.message_handler(commands=['logs'])
def cmd_logs(message):
    """Alias for /live — easier to remember."""
    message.text = message.text.replace('/logs', '/live', 1)
    cmd_live(message)


@bot.message_handler(commands=['live'])
def cmd_live(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    if not _is_admin(uid):
        _safe_reply(bot, message, "⚠️ Admin only."); return
    args = message.text.split(maxsplit=2)
    if len(args) < 2:
        _safe_reply(bot, message, "📜 `/live <file> [lines]`", parse_mode='Markdown'); return
    fname = args[1]; n = 50
    if len(args) == 3:
        try: n = max(10, min(200, int(args[2])))
        except ValueError: pass
    cands = [get_user_folder(uid)] + [get_user_folder(u) for u in user_files]
    lp = None
    for d in cands:
        p = os.path.join(d, f"{os.path.splitext(fname)[0]}.log")
        if os.path.exists(p): lp = p; break
    if not lp:
        _safe_reply(bot, message, f"⚠️ No log for `{fname}`.", parse_mode='Markdown'); return
    try:
        with open(lp, 'r', encoding='utf-8', errors='ignore') as f:
            text = "".join(f.readlines()[-n:]) or "(empty)"
        text = _sanitize(text, uid)
        _safe_reply(bot, message, f"📜 Last {n} lines:\n```\n{text}\n```", parse_mode='Markdown')
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['terminal'])
def cmd_terminal(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(bot, message, "⚠️ Admin only."); return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(bot, message,
            "🖥️ **Terminal**\n`/terminal <command>`\n\n"
            "Example: `/terminal ls -la`", parse_mode='Markdown'); return
    cmd = args[1].strip()
    # Comprehensive blocklist
    BAD_PATTERNS = [
        r'\brm\s+-[a-zA-Z]*r[a-zA-Z]*f',
        r'\bdd\s+.*if=', r'\bmkfs\.',
        r'>\s*/dev/', r'\bchmod\s+.*777', r'\bchown\s+',
        r'\bkill\s+-9\s+(?:1|0)\b', r'\bkillall\b',
        r'\bshutdown\b', r'\breboot\b', r'\bpoweroff\b', r'\bhalt\b',
        r'\binit\s+(?:0|6)\b', r'\bsudo\b', r'\bpasswd\b', r'\bsu\s',
        r'\bcrontab\b', r'\bmkfifo\b', r'\biptables\b',
        r'\bsystemctl\b', r'\bcurl.*\|\s*sh\b', r'\bwget.*\|\s*sh\b',
        r'\b&\s*$',
    ]
    for pat in BAD_PATTERNS:
        if re.search(pat, cmd):
            _safe_reply(bot, message, f"🚫 Blocked pattern.", parse_mode='Markdown'); return
    _safe_reply(bot, message, f"⏳ `{cmd}`", parse_mode='Markdown')
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                          timeout=30, encoding='utf-8', errors='ignore')
        out = (r.stdout or "") + (r.stderr or "") or "(no output)"
        for i in range(0, len(out), 4000):
            _safe_reply(bot, message, f"```\n{out[i:i+4000]}\n```\n(exit {r.returncode})",
                        parse_mode='Markdown')
    except subprocess.TimeoutExpired: _safe_reply(bot, message, "⏱️ Timeout (30s).")
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['setcmd'])
def cmd_setcmd(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(bot, message,
            "⚙️ `/setcmd <file> <command>`\n\n"
            "Example: `/setcmd bot.py python3 bot.py --debug`",
            parse_mode='Markdown'); return
    fname, new_cmd = args[1], args[2].strip()
    if not any(f[0] == fname for f in user_files.get(uid, [])):
        _safe_reply(bot, message, "⚠️ Not your file."); return
    try:
        import shlex
        parts = shlex.split(new_cmd)
    except Exception:
        _safe_reply(bot, message, "❌ Syntax error."); return
    if not parts: _safe_reply(bot, message, "❌ Empty."); return
    if os.path.basename(parts[0]) not in {'python', 'python3', 'node'}:
        _safe_reply(bot, message,
            "❌ Command must start with `python`, `python3`, or `node`.",
            parse_mode='Markdown'); return
    for p in parts:
        for b in [';', '&&', '||', '|', '`', '$(', '>', '<']:
            if b in p:
                _safe_reply(bot, message, f"❌ Dangerous: `{b}`", parse_mode='Markdown'); return
    try:
        _set_custom_cmd(uid, fname, parts)
        _safe_reply(bot, message, f"✅ Set:\n```\n{new_cmd}\n```", parse_mode='Markdown')
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['resetcmd'])
def cmd_resetcmd(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(bot, message, "⚙️ `/resetcmd <file>`", parse_mode='Markdown'); return
    fname = args[1].strip()
    if _reset_custom_cmd(uid, fname):
        _safe_reply(bot, message, f"✅ Reset `{fname}`.", parse_mode='Markdown')
    else:
        _safe_reply(bot, message, "ℹ️ No custom cmd.")


@bot.message_handler(commands=['setenv'])
def cmd_setenv(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    if _killswitch_on() and not _is_admin(uid):
        _safe_reply(bot, message, "🔴 Disabled."); return
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or '=' not in args[1]:
        _safe_reply(bot, message,
            "⚙️ `/setenv KEY=VALUE`\nExample: `/setenv BOT_TOKEN=123:ABC`",
            parse_mode='Markdown'); return
    key, _, val = args[1].partition('=')
    key = key.strip(); val = val.strip().strip('"').strip("'")
    if not key or not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', key):
        _safe_reply(bot, message, "❌ Invalid key."); return
    if key in BLOCKED_ENV_KEYS:
        _safe_reply(bot, message, f"❌ `{key}` is reserved.", parse_mode='Markdown'); return
    folder = get_user_folder(uid)
    env_path = os.path.join(folder, ".env")
    lines = []; found = False
    if os.path.exists(env_path):
        try:
            with open(env_path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    if line.strip().startswith(f"{key}="):
                        lines.append(f"{key}={val}\n"); found = True
                    else:
                        lines.append(line)
        except Exception: pass
    if not found: lines.append(f"{key}={val}\n")
    try:
        with open(env_path, 'w', encoding='utf-8') as f: f.writelines(lines)
        _safe_reply(bot, message,
            f"✅ `{key}=***` saved.\n♻️ Restart your bot.", parse_mode='Markdown')
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['delenv'])
def cmd_delenv(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(bot, message, "⚙️ `/delenv <KEY>` or `/delenv *`", parse_mode='Markdown'); return
    key = args[1].strip()
    env_path = os.path.join(get_user_folder(uid), ".env")
    if not os.path.exists(env_path):
        _safe_reply(bot, message, "ℹ️ No .env."); return
    if key == '*':
        try: os.remove(env_path); _safe_reply(bot, message, "✅ `.env` deleted.")
        except Exception as e: _safe_reply(bot, message, f"❌ {e}")
        return
    lines = []; removed = False
    try:
        with open(env_path, 'r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                if line.strip().startswith(f"{key}="): removed = True
                else: lines.append(line)
        with open(env_path, 'w', encoding='utf-8') as f: f.writelines(lines)
        _safe_reply(bot, message,
            f"✅ Removed `{key}`." if removed else f"ℹ️ Not found.",
            parse_mode='Markdown')
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['showenv'])
def cmd_showenv(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    env_path = os.path.join(get_user_folder(uid), ".env")
    if not os.path.exists(env_path):
        _safe_reply(bot, message, "ℹ️ No .env file."); return
    try:
        with open(env_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
        if not content.strip():
            _safe_reply(bot, message, "ℹ️ `.env` empty."); return
        masked = []
        for line in content.splitlines():
            if '=' in line and not line.strip().startswith('#'):
                k, _, _ = line.partition('=')
                masked.append(f"{k.strip()}=***")
            else: masked.append(line)
        _safe_reply(bot, message,
            "📄 `.env`:\n```\n" + "\n".join(masked) + "\n```", parse_mode='Markdown')
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['rename'])
def cmd_rename(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(bot, message, "⚙️ `/rename <old> <new>`", parse_mode='Markdown'); return
    old, new = args[1], args[2].strip()
    if '/' in new or '..' in new or ' ' in new:
        _safe_reply(bot, message, "⚠️ Invalid name (no spaces/slashes)."); return
    files = user_files.get(uid, [])
    if not any(f[0] == old for f in files):
        _safe_reply(bot, message, "⚠️ Not your file."); return
    if any(f[0] == new for f in files):
        _safe_reply(bot, message, "⚠️ Name exists."); return
    key = f"{uid}_{old}"
    if key in bot_scripts:
        kill_process_tree(bot_scripts[key]); bot_scripts.pop(key, None)
    folder = get_user_folder(uid)
    try:
        os.rename(os.path.join(folder, old), os.path.join(folder, new))
        ft = next((f[1] for f in files if f[0] == old), 'py')
        remove_user_file_db(uid, old); save_user_file(uid, new, ft)
        _safe_reply(bot, message, f"✅ `{old}` → `{new}`", parse_mode='Markdown')
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['install'])
def cmd_install(message):
    uid = message.from_user.id
    if _is_banned(uid): _safe_reply(bot, message, "🚫 Banned."); return
    if _killswitch_on() and not _is_admin(uid):
        _safe_reply(bot, message, "🔴 Disabled."); return
    if not _rate_ok(uid, limit=5, window=30):
        _safe_reply(bot, message, "⏳ Slow down."); return
    args = message.text.split()
    if len(args) < 2:
        _safe_reply(bot, message,
            "⚙️ `/install <package>`\nExample: `/install requests`",
            parse_mode='Markdown'); return
    pkg = args[1].strip()
    if not re.match(r'^[A-Za-z0-9_.\-]+([<>=!]=?[A-Za-z0-9_.\-]+)?$', pkg):
        _safe_reply(bot, message, "❌ Invalid package name."); return
    if not _is_admin(uid) and pkg.lower() not in [v.lower() for v in TELEGRAM_MODULES.values()]:
        safe_list = ', '.join(sorted(set(TELEGRAM_MODULES.values())))
        _safe_reply(bot, message,
            f"⚠️ Regular users: safe packages only.\n\n✅ **Safe list:**\n`{safe_list}`",
            parse_mode='Markdown'); return
    _safe_reply(bot, message, f"⏳ Installing `{pkg}`...", parse_mode='Markdown')
    try:
        r = subprocess.run([PY_BIN, "-m", "pip", "install", pkg],
                          capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            _safe_reply(bot, message, f"✅ Installed `{pkg}`.", parse_mode='Markdown')
        else:
            err = (r.stderr or r.stdout or "")[-500:]
            _safe_reply(bot, message, f"❌ Failed:\n```\n{err}\n```", parse_mode='Markdown')
    except subprocess.TimeoutExpired:
        _safe_reply(bot, message, "⏱️ Timeout (120s).")
    except Exception as e:
        _safe_reply(bot, message, f"❌ Error: {e}")


@bot.message_handler(commands=['killswitch'])
def cmd_killswitch(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(bot, message, "⚠️ Admin only."); return
    if _killswitch_on():
        try: os.remove(KILLSWITCH_FILE)
        except Exception: pass
        _safe_reply(bot, message, "🟢 Killswitch **OFF** — all users can use the bot.")
    else:
        try:
            with open(KILLSWITCH_FILE, 'w') as f: f.write(datetime.now().isoformat())
        except Exception: pass
        _safe_reply(bot, message, "🔴 Killswitch **ON** — only admins can interact.")


@bot.message_handler(commands=['ban'])
def cmd_ban(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(bot, message, "⚠️ Admin only."); return
    args = message.text.split(maxsplit=2)
    if len(args) < 2:
        _safe_reply(bot, message, "Usage: `/ban <id> [reason]`", parse_mode='Markdown'); return
    try: t = int(args[1])
    except ValueError: _safe_reply(bot, message, "❌ Invalid ID."); return
    reason = args[2] if len(args) > 2 else "No reason"
    bans = _load_bans()
    bans[str(t)] = {"reason": reason, "by": message.from_user.id, "at": datetime.now().isoformat()}
    _save_bans(bans)
    _safe_reply(bot, message, f"🔨 Banned `{t}`\nReason: {reason}", parse_mode='Markdown')


@bot.message_handler(commands=['unban'])
def cmd_unban(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(bot, message, "⚠️ Admin only."); return
    args = message.text.split()
    if len(args) < 2:
        _safe_reply(bot, message, "Usage: `/unban <id>`", parse_mode='Markdown'); return
    try: t = int(args[1])
    except ValueError: _safe_reply(bot, message, "❌ Invalid ID."); return
    bans = _load_bans()
    if str(t) in bans:
        del bans[str(t)]; _save_bans(bans)
        _safe_reply(bot, message, f"✅ Unbanned `{t}`.", parse_mode='Markdown')
    else:
        _safe_reply(bot, message, "ℹ️ Not banned.")


@bot.message_handler(commands=['scan'])
def cmd_scan(message):
    if not message.reply_to_message or not message.reply_to_message.document:
        _safe_reply(bot, message, "📎 Reply to a `.py` with `/scan`.", parse_mode='Markdown'); return
    doc = message.reply_to_message.document
    try:
        fi = bot.get_file(doc.file_id); tmp = f"/tmp/scan_{doc.file_id}.py"
        with open(tmp, "wb") as f: f.write(bot.download_file(fi.file_path))
        r = _scan_file(tmp)
        try: os.remove(tmp)
        except Exception: pass
        icon = {"SAFE": "🟢", "SUSPICIOUS": "🟡", "DANGEROUS": "🔴"}.get(r['verdict'], "⚪")
        text = (f"{icon} **{r['verdict']}**\n"
                f"📊 Risk: `{r['risk_score']}/100`\n"
                f"📝 {r['summary']}\n"
                f"➡️ {r['recommendation']}")
        if r.get('all_threats'): text += "\n\n" + "\n".join(r['all_threats'][:6])
        _safe_reply(bot, message, text, parse_mode='Markdown')
    except Exception as e: _safe_reply(bot, message, f"❌ {e}")


@bot.message_handler(commands=['runall'])
def cmd_runall(message):
    uid = message.from_user.id
    if _is_banned(uid) or (_killswitch_on() and not _is_admin(uid)):
        _safe_reply(bot, message, "⚠️ Denied."); return
    folder = get_user_folder(uid)
    scripts = [f for f in os.listdir(folder) if f.endswith('.py')]
    if not scripts: _safe_reply(bot, message, "❌ No .py files."); return
    count = 0
    for s in scripts:
        if start_script(uid, os.path.join(folder, s), notify=False): count += 1
    _safe_reply(bot, message, f"✅ Started `{count}` scripts.", parse_mode='Markdown')


@bot.message_handler(commands=['stopall'])
def cmd_stopall(message):
    uid = message.from_user.id
    with procs_lock: keys = [k for k in running_procs if k.startswith(f"{uid}_")]
    if not keys: _safe_reply(bot, message, "ℹ️ None running."); return
    for k in keys: stop_script(uid, running_procs[k]["file"])
    _safe_reply(bot, message, f"🛑 Stopped `{len(keys)}`.", parse_mode='Markdown')


@bot.message_handler(commands=['restartall'])
def cmd_restartall(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(bot, message, "⚠️ Admin only."); return
    count = 0
    for u, files in list(user_files.items()):
        for fn, ft in files:
            if is_bot_running(u, fn):
                folder = get_user_folder(u); path = os.path.join(folder, fn)
                key = f"{u}_{fn}"
                i = bot_scripts.get(key) or running_procs.get(key)
                if i: kill_process_tree(i)
                bot_scripts.pop(key, None); running_procs.pop(key, None)
                time.sleep(0.3)
                if ft == 'py':
                    threading.Thread(target=run_script, args=(path, u, folder, fn, message)).start()
                else:
                    threading.Thread(target=run_js_script, args=(path, u, folder, fn, message)).start()
                count += 1
    _safe_reply(bot, message, f"♻️ Restarting `{count}` bots...", parse_mode='Markdown')


@bot.message_handler(commands=['clear'])
def cmd_clear(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(bot, message, "⚠️ Admin only."); return
    cleared = 0
    for u in user_files:
        folder = get_user_folder(u)
        for f in os.listdir(folder):
            if f.endswith('.log') or '.log.' in f:
                try: os.remove(os.path.join(folder, f)); cleared += 1
                except Exception: pass
    _safe_reply(bot, message, f"🧹 Cleared `{cleared}` log files.", parse_mode='Markdown')


# ─── Callbacks ───────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    uid = call.from_user.id; data = call.data
    if _is_banned(uid):
        try: bot.answer_callback_query(call.id, "🚫 Banned.", show_alert=True)
        except Exception: pass
        return
    if _killswitch_on() and not _is_admin(uid) and data not in ['back_to_main', 'speed', 'stats']:
        try: bot.answer_callback_query(call.id, "🔴 Disabled.", show_alert=True)
        except Exception: pass
        return
    if bot_locked and not _is_admin(uid) and data not in ['back_to_main', 'speed', 'stats']:
        try: bot.answer_callback_query(call.id, "🔒 Locked.", show_alert=True)
        except Exception: pass
        return
    if not _rate_ok(uid, limit=20, window=10):
        try: bot.answer_callback_query(call.id, "⏳ Slow down.", show_alert=True)
        except Exception: pass
        return
    try:
        if data == 'upload': cb_upload(call)
        elif data == 'check_files': cb_check_files(call)
        elif data.startswith('file_'): cb_file_control(call)
        elif data.startswith('info_'): cb_info(call)
        elif data.startswith('start_'): cb_start(call)
        elif data.startswith('stop_'): cb_stop(call)
        elif data.startswith('restart_'): cb_restart(call)
        elif data.startswith('delete_'): cb_delete(call)
        elif data.startswith('logs_'): cb_logs(call)
        elif data == 'speed': cb_speed(call)
        elif data == 'back_to_main': cb_back_main(call)
        elif data == 'stats': cb_stats(call)
        elif data == 'subscription' and _is_admin(uid): cb_subs(call)
        elif data == 'lock_bot' and _is_admin(uid): cb_lock(call)
        elif data == 'unlock_bot' and _is_admin(uid): cb_unlock(call)
        elif data == 'broadcast' and _is_admin(uid): cb_broadcast(call)
        elif data == 'admin_panel' and _is_admin(uid): cb_admin_panel(call)
        elif data == 'add_admin' and uid == OWNER_ID: cb_add_admin(call)
        elif data == 'remove_admin' and uid == OWNER_ID: cb_remove_admin(call)
        elif data == 'list_admins' and _is_admin(uid): cb_list_admins(call)
        elif data == 'add_subscription' and _is_admin(uid): cb_add_sub(call)
        elif data == 'remove_subscription' and _is_admin(uid): cb_remove_sub(call)
        elif data == 'check_subscription' and _is_admin(uid): cb_check_sub(call)
        elif data == 'run_all_scripts' and _is_admin(uid): cb_run_all(call)
        elif data == 'restart_all' and _is_admin(uid): cmd_restartall(call.message)
        elif data.startswith('bc_confirm_') and _is_admin(uid): cb_bc_confirm(call)
        elif data == 'bc_cancel' and _is_admin(uid): cb_bc_cancel(call)
        else:
            try: bot.answer_callback_query(call.id, "Unknown.")
            except Exception: pass
    except Exception as e:
        logger.error(f"cb {data}: {e}", exc_info=True)
        try: bot.answer_callback_query(call.id, "Error.", show_alert=True)
        except Exception: pass


def cb_upload(call):
    uid = call.from_user.id
    if get_user_file_count(uid) >= get_user_file_limit(uid):
        try: bot.answer_callback_query(call.id, "⚠️ Limit reached.", show_alert=True)
        except Exception: pass
        return
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    _safe_send(bot, call.message.chat.id,
        "📤 Send a file:\n• `.py` — Python bot\n• `.js` — Node bot\n• `.zip` — Full project\n• `.env` — Environment vars",
        parse_mode='Markdown', viewer_id=uid)


def cb_check_files(call):
    uid = call.from_user.id; files = user_files.get(uid, [])
    folder = get_user_folder(uid); has_env = os.path.exists(os.path.join(folder, ".env"))
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    if not files and not has_env:
        m = types.InlineKeyboardMarkup()
        m.add(types.InlineKeyboardButton("🔙 Back", callback_data='back_to_main'))
        try: bot.edit_message_text("📂 No files yet.", call.message.chat.id,
                                    call.message.message_id, reply_markup=m)
        except Exception: pass
        return
    m = types.InlineKeyboardMarkup(row_width=1)
    for fn, ft in sorted(files):
        icon = "🟢" if is_bot_running(uid, fn) else "🔴"
        m.add(types.InlineKeyboardButton(f"{icon} {fn} ({ft})",
                                          callback_data=f'file_{uid}_{fn}'))
    if has_env:
        m.add(types.InlineKeyboardButton("🔐 .env — view with /showenv",
                                          callback_data='back_to_main'))
    m.add(types.InlineKeyboardButton("🔙 Back", callback_data='back_to_main'))
    try: bot.edit_message_text("📂 **Your Files**", call.message.chat.id,
                                call.message.message_id, reply_markup=m, parse_mode='Markdown')
    except Exception: pass


def cb_file_control(call):
    try:
        _, owner_s, fname = call.data.split('_', 2)
        owner = int(owner_s); uid = call.from_user.id
        if uid != owner and not _is_admin(uid):
            try: bot.answer_callback_query(call.id, "⚠️ Denied.", show_alert=True)
            except Exception: pass
            return
        files = user_files.get(owner, [])
        if not any(f[0] == fname for f in files):
            try: bot.answer_callback_query(call.id, "Not found.", show_alert=True)
            except Exception: pass
            return
        try: bot.answer_callback_query(call.id)
        except Exception: pass
        running = is_bot_running(owner, fname)
        ft = next((f[1] for f in files if f[0] == fname), '?')
        title = f"⚙️ `{fname}` ({ft})\n{'🟢 Running' if running else '🔴 Stopped'}"
        if _is_admin(uid): title += f"\n👤 Owner: `{owner}`"
        try:
            bot.edit_message_text(title, call.message.chat.id, call.message.message_id,
                                  reply_markup=create_control_buttons(owner, fname, running),
                                  parse_mode='Markdown')
        except Exception: pass
    except Exception as e: logger.error(f"cb_file_control: {e}")


def cb_info(call):
    try:
        _, owner_s, fname = call.data.split('_', 2)
        owner = int(owner_s); uid = call.from_user.id
        if uid != owner and not _is_admin(uid):
            try: bot.answer_callback_query(call.id, "⚠️ Denied.", show_alert=True)
            except Exception: pass
            return
        try: bot.answer_callback_query(call.id)
        except Exception: pass
        message_text = f"/info {fname}"
        fake_msg = call.message
        fake_msg.from_user = call.from_user
        fake_msg.text = message_text
        cmd_info(fake_msg)
    except Exception as e: logger.error(f"cb_info: {e}")


def cb_start(call):
    try:
        _, owner_s, fname = call.data.split('_', 2)
        owner = int(owner_s); uid = call.from_user.id
        if uid != owner and not _is_admin(uid):
            try: bot.answer_callback_query(call.id, "⚠️ Denied.", show_alert=True)
            except Exception: pass
            return
        files = user_files.get(owner, [])
        info = next((f for f in files if f[0] == fname), None)
        if not info: return
        ft = info[1]; folder = get_user_folder(owner); path = os.path.join(folder, fname)
        if not os.path.exists(path):
            try: bot.answer_callback_query(call.id, "Missing file.", show_alert=True)
            except Exception: pass
            remove_user_file_db(owner, fname); return
        if is_bot_running(owner, fname):
            try: bot.answer_callback_query(call.id, "Already running.", show_alert=True)
            except Exception: pass
            return
        try: bot.answer_callback_query(call.id, "⏳ Starting...")
        except Exception: pass
        if ft == 'py':
            threading.Thread(target=run_script, args=(path, owner, folder, fname, call.message)).start()
        else:
            threading.Thread(target=run_js_script, args=(path, owner, folder, fname, call.message)).start()
        time.sleep(1.5)
        running = is_bot_running(owner, fname)
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                          reply_markup=create_control_buttons(owner, fname, running))
        except Exception: pass
    except Exception as e: logger.error(f"cb_start: {e}")


def cb_stop(call):
    try:
        _, owner_s, fname = call.data.split('_', 2)
        owner = int(owner_s); uid = call.from_user.id
        if uid != owner and not _is_admin(uid):
            try: bot.answer_callback_query(call.id, "⚠️ Denied.", show_alert=True)
            except Exception: pass
            return
        try: bot.answer_callback_query(call.id, "⏳ Stopping...")
        except Exception: pass
        stop_script(owner, os.path.join(get_user_folder(owner), fname))
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                          reply_markup=create_control_buttons(owner, fname, False))
        except Exception: pass
    except Exception as e: logger.error(f"cb_stop: {e}")


def cb_restart(call):
    try:
        _, owner_s, fname = call.data.split('_', 2)
        owner = int(owner_s); uid = call.from_user.id
        if uid != owner and not _is_admin(uid):
            try: bot.answer_callback_query(call.id, "⚠️ Denied.", show_alert=True)
            except Exception: pass
            return
        files = user_files.get(owner, [])
        info = next((f for f in files if f[0] == fname), None)
        if not info: return
        ft = info[1]; folder = get_user_folder(owner); path = os.path.join(folder, fname)
        try: bot.answer_callback_query(call.id, "⏳ Restarting...")
        except Exception: pass
        if is_bot_running(owner, fname):
            stop_script(owner, path); time.sleep(1)
        if ft == 'py':
            threading.Thread(target=run_script, args=(path, owner, folder, fname, call.message)).start()
        else:
            threading.Thread(target=run_js_script, args=(path, owner, folder, fname, call.message)).start()
        time.sleep(1.5)
        running = is_bot_running(owner, fname)
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                          reply_markup=create_control_buttons(owner, fname, running))
        except Exception: pass
    except Exception as e: logger.error(f"cb_restart: {e}")


def cb_delete(call):
    try:
        _, owner_s, fname = call.data.split('_', 2)
        owner = int(owner_s); uid = call.from_user.id
        if uid != owner and not _is_admin(uid):
            try: bot.answer_callback_query(call.id, "⚠️ Denied.", show_alert=True)
            except Exception: pass
            return
        try: bot.answer_callback_query(call.id, "🗑️ Deleting...")
        except Exception: pass
        key = f"{owner}_{fname}"
        if is_bot_running(owner, fname):
            i = bot_scripts.get(key) or running_procs.get(key)
            if i: kill_process_tree(i)
            bot_scripts.pop(key, None); running_procs.pop(key, None)
        folder = get_user_folder(owner)
        for p in [os.path.join(folder, fname),
                  os.path.join(folder, f"{os.path.splitext(fname)[0]}.log")]:
            try: os.remove(p)
            except Exception: pass
        remove_user_file_db(owner, fname)
        try:
            bot.edit_message_text(f"🗑️ `{fname}` deleted.", call.message.chat.id,
                                  call.message.message_id, parse_mode='Markdown')
        except Exception: pass
    except Exception as e: logger.error(f"cb_delete: {e}")


def cb_logs(call):
    try:
        _, owner_s, fname = call.data.split('_', 2)
        owner = int(owner_s); uid = call.from_user.id
        if uid != owner and not _is_admin(uid):
            try: bot.answer_callback_query(call.id, "⚠️ Denied.", show_alert=True)
            except Exception: pass
            return
        folder = get_user_folder(owner)
        lp = os.path.join(folder, f"{os.path.splitext(fname)[0]}.log")
        if not os.path.exists(lp):
            try: bot.answer_callback_query(call.id, "No logs.", show_alert=True)
            except Exception: pass
            return
        try: bot.answer_callback_query(call.id)
        except Exception: pass
        with open(lp, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
        if not content.strip(): content = "(empty)"
        if len(content) > 3500: content = "...\n" + content[-3500:]
        content = _sanitize(content, uid)
        _safe_send(bot, call.message.chat.id,
                   f"📜 `{fname}`:\n```\n{content}\n```", parse_mode='Markdown', viewer_id=uid)
    except Exception as e: logger.error(f"cb_logs: {e}")


def cb_speed(call):
    uid = call.from_user.id
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    if uid == OWNER_ID: lv = "👑 Owner"
    elif uid in admin_ids: lv = "🛡️ Admin"
    elif uid in user_subscriptions and user_subscriptions[uid]['expiry'] > datetime.now(): lv = "⭐ Premium"
    else: lv = "🆓 Free"
    try:
        bot.edit_message_text(f"⚡ **Speed Test**\n\n🔰 Your level: {lv}",
            call.message.chat.id, call.message.message_id,
            reply_markup=create_main_menu_inline(uid), parse_mode='Markdown')
    except Exception: pass


def cb_back_main(call):
    uid = call.from_user.id
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    cur = get_user_file_count(uid); lim = get_user_file_limit(uid)
    lim_s = str(lim) if lim != float('inf') else "∞"
    try:
        bot.edit_message_text(
            f"╔══════════════════════════╗\n"
            f"║  🌟 **Nova Host** 🌟  ║\n"
            f"╚══════════════════════════╝\n\n"
            f"🆔 `{uid}`\n📁 {cur}/{lim_s}",
            call.message.chat.id, call.message.message_id,
            reply_markup=create_main_menu_inline(uid), parse_mode='Markdown')
    except Exception: pass


def cb_stats(call):
    uid = call.from_user.id
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    if _is_admin(uid):
        running = sum(1 for v in bot_scripts.values()
                      if v.get('process') and hasattr(v['process'], 'poll') and v['process'].poll() is None)
        text = f"📊 **Admin**\n👥 {len(active_users)} | 📂 {sum(len(v) for v in user_files.values())} | 🟢 {running}"
    else:
        cur = get_user_file_count(uid)
        my_run = sum(1 for k, v in bot_scripts.items()
                     if v.get('script_owner_id') == uid and is_bot_running(uid, v['file_name']))
        text = f"📊 **You**\n📁 {cur} | 🟢 {my_run}"
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              reply_markup=create_main_menu_inline(uid), parse_mode='Markdown')
    except Exception: pass


def cb_subs(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = types.InlineKeyboardMarkup(row_width=2)
    m.row(types.InlineKeyboardButton('➕ Add', callback_data='add_subscription'),
          types.InlineKeyboardButton('➖ Remove', callback_data='remove_subscription'))
    m.row(types.InlineKeyboardButton('🔍 Check', callback_data='check_subscription'))
    m.row(types.InlineKeyboardButton('🔙 Back', callback_data='back_to_main'))
    try: bot.edit_message_text("💳 **Subscriptions**", call.message.chat.id,
                               call.message.message_id, reply_markup=m, parse_mode='Markdown')
    except Exception: pass


def cb_lock(call):
    global bot_locked; bot_locked = True
    try: bot.answer_callback_query(call.id, "🔒")
    except Exception: pass
    try: bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                        reply_markup=create_main_menu_inline(call.from_user.id))
    except Exception: pass


def cb_unlock(call):
    global bot_locked; bot_locked = False
    try: bot.answer_callback_query(call.id, "🔓")
    except Exception: pass
    try: bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                        reply_markup=create_main_menu_inline(call.from_user.id))
    except Exception: pass


def cb_broadcast(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = _safe_send(bot, call.message.chat.id, "📢 Send broadcast message or /cancel.")
    if m: bot.register_next_step_handler(m, process_broadcast)


def process_broadcast(message):
    uid = message.from_user.id
    if not _is_admin(uid): return
    if message.text and message.text.lower() == '/cancel':
        _safe_reply(bot, message, "Cancelled."); return
    mk = types.InlineKeyboardMarkup()
    mk.row(types.InlineKeyboardButton("✅ Confirm", callback_data=f"bc_confirm_{message.message_id}"),
           types.InlineKeyboardButton("❌ Cancel", callback_data="bc_cancel"))
    prev = (message.text or "(media)")[:300]
    _safe_reply(bot, message,
        f"📢 **Broadcast Preview**\n\nTargets: `{len(active_users)}`\n\n{prev}",
        parse_mode='Markdown', reply_markup=mk)


def cb_bc_confirm(call):
    try: bot.answer_callback_query(call.id, "Sending...")
    except Exception: pass
    orig = call.message.reply_to_message
    if not orig:
        _safe_send(bot, call.message.chat.id, "❌ Original missing."); return
    sent = failed = 0
    for t in list(active_users):
        try:
            if orig.text: bot.send_message(t, orig.text)
            sent += 1
            time.sleep(0.05)
        except Exception: failed += 1
    _safe_send(bot, call.message.chat.id,
               f"📢 Sent: `{sent}/{len(active_users)}` | ❌ Failed: `{failed}`", parse_mode='Markdown')


def cb_bc_cancel(call):
    try: bot.answer_callback_query(call.id, "Cancelled.")
    except Exception: pass
    try: bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception: pass


def cb_admin_panel(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = types.InlineKeyboardMarkup(row_width=2)
    m.row(types.InlineKeyboardButton('➕ Add Admin', callback_data='add_admin'),
          types.InlineKeyboardButton('➖ Remove Admin', callback_data='remove_admin'))
    m.row(types.InlineKeyboardButton('📋 List Admins', callback_data='list_admins'))
    m.row(types.InlineKeyboardButton('🔙 Back', callback_data='back_to_main'))
    try: bot.edit_message_text("👑 **Admin Panel**", call.message.chat.id,
                               call.message.message_id, reply_markup=m, parse_mode='Markdown')
    except Exception: pass


def cb_add_admin(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = _safe_send(bot, call.message.chat.id, "👑 Send user ID (or /cancel).")
    if m: bot.register_next_step_handler(m, process_add_admin)


def process_add_admin(message):
    if message.from_user.id != OWNER_ID: return
    if message.text and message.text.lower() == '/cancel':
        _safe_reply(bot, message, "Cancelled."); return
    try:
        aid = int(message.text.strip())
        if aid <= 0 or aid == OWNER_ID or aid in admin_ids:
            _safe_reply(bot, message, "⚠️ Invalid."); return
        add_admin_db(aid)
        _safe_reply(bot, message, f"✅ `{aid}` promoted.", parse_mode='Markdown')
    except ValueError: _safe_reply(bot, message, "⚠️ Invalid ID.")


def cb_remove_admin(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = _safe_send(bot, call.message.chat.id, "👑 Send admin ID (or /cancel).")
    if m: bot.register_next_step_handler(m, process_remove_admin)


def process_remove_admin(message):
    if message.from_user.id != OWNER_ID: return
    if message.text and message.text.lower() == '/cancel':
        _safe_reply(bot, message, "Cancelled."); return
    try:
        aid = int(message.text.strip())
        if aid == OWNER_ID: _safe_reply(bot, message, "Can't remove Owner."); return
        if remove_admin_db(aid):
            _safe_reply(bot, message, f"✅ `{aid}` demoted.", parse_mode='Markdown')
        else: _safe_reply(bot, message, "⚠️ Not admin.")
    except ValueError: _safe_reply(bot, message, "⚠️ Invalid ID.")


def cb_list_admins(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    s = "\n".join(f"• `{a}`" + (" (Owner)" if a == OWNER_ID else "") for a in sorted(admin_ids))
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton('🔙 Back', callback_data='admin_panel'))
    try: bot.edit_message_text(f"👑 **Admins**\n\n{s}", call.message.chat.id,
                               call.message.message_id, reply_markup=m, parse_mode='Markdown')
    except Exception: pass


def cb_add_sub(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = _safe_send(bot, call.message.chat.id, "💳 Send `<user_id> <days>` (or /cancel).", parse_mode='Markdown')
    if m: bot.register_next_step_handler(m, process_add_sub)


def process_add_sub(message):
    if not _is_admin(message.from_user.id): return
    if message.text and message.text.lower() == '/cancel':
        _safe_reply(bot, message, "Cancelled."); return
    try:
        p = message.text.split()
        if len(p) != 2: raise ValueError
        uid = int(p[0]); days = int(p[1])
        if uid <= 0 or days <= 0: raise ValueError
        cur = user_subscriptions.get(uid, {}).get('expiry')
        start = max(datetime.now(), cur) if cur else datetime.now()
        save_subscription(uid, start + timedelta(days=days))
        _safe_reply(bot, message, f"✅ Sub for `{uid}` +{days}d", parse_mode='Markdown')
    except ValueError: _safe_reply(bot, message, "⚠️ Format: ID days")


def cb_remove_sub(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = _safe_send(bot, call.message.chat.id, "💳 Send user ID (or /cancel).")
    if m: bot.register_next_step_handler(m, process_remove_sub)


def process_remove_sub(message):
    if not _is_admin(message.from_user.id): return
    if message.text and message.text.lower() == '/cancel': return
    try:
        uid = int(message.text.strip())
        remove_subscription_db(uid)
        _safe_reply(bot, message, f"✅ Removed sub for `{uid}`.", parse_mode='Markdown')
    except ValueError: _safe_reply(bot, message, "⚠️ Invalid ID.")


def cb_check_sub(call):
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    m = _safe_send(bot, call.message.chat.id, "💳 Send user ID (or /cancel).")
    if m: bot.register_next_step_handler(m, process_check_sub)


def process_check_sub(message):
    if not _is_admin(message.from_user.id): return
    if message.text and message.text.lower() == '/cancel': return
    try:
        uid = int(message.text.strip())
        if uid in user_subscriptions:
            exp = user_subscriptions[uid].get('expiry')
            if exp and exp > datetime.now():
                _safe_reply(bot, message,
                    f"✅ `{uid}` active. Expires: {exp:%Y-%m-%d}", parse_mode='Markdown')
            else:
                _safe_reply(bot, message, f"⚠️ `{uid}` expired.", parse_mode='Markdown')
        else:
            _safe_reply(bot, message, f"ℹ️ No sub.", parse_mode='Markdown')
    except ValueError: _safe_reply(bot, message, "⚠️ Invalid ID.")


def cb_run_all(call):
    uid = call.from_user.id
    if not _is_admin(uid): return
    try: bot.answer_callback_query(call.id)
    except Exception: pass
    started = 0
    for u, files in list(user_files.items()):
        for fn, ft in files:
            if not is_bot_running(u, fn):
                folder = get_user_folder(u); path = os.path.join(folder, fn)
                if not os.path.exists(path): continue
                try:
                    if ft == 'py':
                        threading.Thread(target=run_script, args=(path, u, folder, fn, call.message)).start()
                    else:
                        threading.Thread(target=run_js_script, args=(path, u, folder, fn, call.message)).start()
                    started += 1; time.sleep(0.3)
                except Exception: pass
    _safe_send(bot, call.message.chat.id, f"✅ Started `{started}` scripts.", parse_mode='Markdown')


# ─── Button handlers ─────────────────────────────────────────────
BUTTON_MAP = {}
def _btn_upload(m): _safe_reply(bot, m, "📤 Send .py / .js / .zip / .env")
def _btn_files(m): cmd_list(m)
def _btn_speed(m): cmd_ping(m)
def _btn_contact(m): _safe_reply(bot, m, f"📞 https://t.me/{YOUR_USERNAME.replace('@','')}")
def _btn_updates(m): _safe_reply(bot, m, f"📢 {UPDATE_CHANNEL}")
def _btn_lock(m):
    global bot_locked
    if not _is_admin(m.from_user.id): return
    bot_locked = not bot_locked
    _safe_reply(bot, m, f"🔒 {'Locked' if bot_locked else 'Unlocked'}")
def _btn_run_all(m):
    if not _is_admin(m.from_user.id): return
    cmd_runall(m)
def _btn_subs(m):
    if not _is_admin(m.from_user.id): return
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.row(types.InlineKeyboardButton('➕ Add', callback_data='add_subscription'),
           types.InlineKeyboardButton('➖ Remove', callback_data='remove_subscription'))
    mk.row(types.InlineKeyboardButton('🔍 Check', callback_data='check_subscription'))
    _safe_reply(bot, m, "💳 Subscriptions:", reply_markup=mk)
def _btn_broadcast(m):
    if not _is_admin(m.from_user.id): return
    mk = _safe_reply(bot, m, "📢 Send broadcast message or /cancel.")
    if mk: bot.register_next_step_handler(mk, process_broadcast)
def _btn_admin_panel(m):
    if not _is_admin(m.from_user.id): return
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.row(types.InlineKeyboardButton('➕ Add Admin', callback_data='add_admin'),
           types.InlineKeyboardButton('➖ Remove Admin', callback_data='remove_admin'))
    mk.row(types.InlineKeyboardButton('📋 List', callback_data='list_admins'))
    _safe_reply(bot, m, "👑 Admin Panel:", reply_markup=mk)

BUTTON_MAP.update({
    "📢 Updates Channel": _btn_updates,
    "📤 Upload File": _btn_upload,
    "📂 Check Files": _btn_files,
    "⚡ Bot Speed": _btn_speed,
    "📞 Contact Owner": _btn_contact,
    "📊 Statistics": cmd_stats,
    "💳 Subscriptions": _btn_subs,
    "📢 Broadcast": _btn_broadcast,
    "🔒 Lock Bot": _btn_lock,
    "🟢 Running All Code": _btn_run_all,
    "👑 Admin Panel": _btn_admin_panel,
})

@bot.message_handler(func=lambda m: m.text in BUTTON_MAP if m.text else False)
def handle_button_text(message):
    uid = message.from_user.id
    if _is_banned(uid): return
    if _killswitch_on() and not _is_admin(uid): return
    fn = BUTTON_MAP.get(message.text)
    if fn: fn(message)


# ─── Cleanup ─────────────────────────────────────────────────────
def cleanup():
    logger.warning("🛑 Shutting down...")
    for k in list(bot_scripts.keys()):
        try:
            info = bot_scripts.get(k)
            if info: kill_process_tree(info)
        except Exception as e: logger.error(f"cleanup {k}: {e}")
        try: bot_scripts.pop(k, None)
        except Exception: pass
    logger.info("Cleanup done.")
atexit.register(cleanup)


def run_polling():
    while True:
        try:
            bot.infinity_polling(logger_level=logging.WARNING, timeout=60,
                                 long_polling_timeout=30, none_stop=True, interval=3)
        except KeyboardInterrupt: break
        except requests.exceptions.ReadTimeout: time.sleep(5)
        except requests.exceptions.ConnectionError: time.sleep(15)
        except Exception as e:
            logger.critical(f"💥 {e}", exc_info=True); time.sleep(30)


if __name__ == '__main__':
    threading.Thread(target=auto_start_all, daemon=True).start()
    logger.info("=" * 50)
    logger.info("🌟 Nova Host v2.0 — Secure Edition")
    logger.info("=" * 50)
    logger.info(f"🔑 Owner: {OWNER_ID}")
    logger.info(f"🛡️  Admins: {len(admin_ids)}")
    logger.info(f"🔍 Scanner: {'✅' if _SCANNER_AVAILABLE else '❌'}")
    logger.info(f"📁 Base: {BASE_DIR}")
    logger.info(f"💾 Memory limit: {CHILD_MEM_MB} MB")
    logger.info(f"⏱️  CPU limit: {CHILD_CPU_SEC} s")
    logger.info(f"📦 Disk quota: {MAX_USER_DISK_MB} MB/user")
    logger.info("=" * 50)
    keep_alive()
    run_polling()