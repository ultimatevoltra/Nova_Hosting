# -*- coding: utf-8 -*-
"""NOVA HOSTING — Multi-Bot Secure Hosting"""
import telebot
import subprocess
import os
import zipfile
import tempfile
import shutil
import time
import psutil
import sqlite3
import json
import logging
import threading
import re
import sys
import atexit
import secrets
import hashlib
import shlex
import requests
from datetime import datetime, timedelta, timezone
from telebot import types
from telebot.types import BotCommand
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import socket
from flask import Flask
from threading import Thread

try:
    import security_scanner as scanner
    _SCANNER_OK = True
except Exception:
    _SCANNER_OK = False
    scanner = None

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
logger = logging.getLogger("NovaHosting")


def _env_str(name, default=""):
    v = os.environ.get(name)
    if v is None:
        return default
    v = v.strip()
    return v if v else default


def _env_int(name, default=None):
    v = os.environ.get(name)
    if v is None or not v.strip():
        return default
    try:
        return int(v.strip())
    except ValueError:
        return default


TOKEN = _env_str("NOVA_BOT_CODE_TOKEN") or _env_str("BOT_TOKEN") or ""
OWNER_ID = _env_int("NOVA_OWNER_ID") or _env_int("OWNER_ID") or 6097891113
ADMIN_ID = _env_int("NOVA_ADMIN_ID") or _env_int("ADMIN_ID") or OWNER_ID
YOUR_USERNAME = _env_str("YOUR_USERNAME") or "@ProRayhan"
UPDATE_CHANNEL = _env_str("UPDATE_CHANNEL") or "https://t.me/Ultra1Net"

if not TOKEN or ':' not in TOKEN:
    logger.critical("❌ NOVA_BOT_CODE_TOKEN missing/invalid")
    sys.exit(1)
if not OWNER_ID:
    logger.critical("❌ NOVA_OWNER_ID missing/invalid")
    sys.exit(1)

HOST_TOKEN_FP = (scanner.token_fingerprint(TOKEN) if _SCANNER_OK
                  else hashlib.sha256(TOKEN.encode()).hexdigest()[:16])

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_ROOT = os.path.join(BASE_DIR, "upload_bots")
INF_DIR = os.path.join(BASE_DIR, "inf")
DATABASE_PATH = os.path.join(INF_DIR, "bot_data.db")
TOKEN_REG_FILE = os.path.join(INF_DIR, "token_registry.json")
STATE_FILE = os.path.join(INF_DIR, "bot_state.json")
KILLSWITCH_FILE = os.path.join(INF_DIR, ".killswitch")
BAN_FILE = os.path.join(INF_DIR, ".bans.json")
AUDIT_LOG = os.path.join(INF_DIR, "admin_audit.log")

os.makedirs(UPLOAD_ROOT, exist_ok=True)
os.makedirs(INF_DIR, exist_ok=True)

PY_BIN = sys.executable
FREE_BOT_LIMIT = 3
SUB_BOT_LIMIT = 15
ADMIN_BOT_LIMIT = 50
OWNER_BOT_LIMIT = 999

MAX_USER_DISK_MB = int(os.environ.get("MAX_USER_DISK_MB", "500"))
CHILD_MEM_MB = int(os.environ.get("CHILD_MEM_MB", "512"))
CHILD_CPU_SEC = int(os.environ.get("CHILD_CPU_SEC", "3600"))
CHILD_FSIZE_MB = int(os.environ.get("CHILD_FSIZE_MB", "100"))
MAX_LOG_SIZE = 2 * 1024 * 1024
MAX_LOG_BACKUPS = 3
AUTO_RESTART_DELAY = 4
AUTO_RESTART_MAX = 5

bot = telebot.TeleBot(TOKEN)
BOT_START_TIME = time.time()

_orig_gai = socket.getaddrinfo


def _v4_gai(host, port, *args, **kwargs):
    try:
        res = _orig_gai(host, port, *args, **kwargs)
        v4 = [r for r in res if r[0] == socket.AF_INET]
        return v4 if v4 else res
    except Exception:
        return _orig_gai(host, port, *args, **kwargs)


socket.getaddrinfo = _v4_gai


def _build_session():
    s = requests.Session()
    retry = Retry(total=5, connect=5, read=5, backoff_factor=1.5,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=None, raise_on_status=False)
    ad = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8, pool_block=False)
    s.mount("https://", ad)
    s.mount("http://", ad)
    s.headers.update({"Connection": "close"})
    return s


SHARED_SESSION = _build_session()
try:
    import telebot.apihelper as apihelper
    apihelper.session = SHARED_SESSION
except Exception:
    pass

flask_app = Flask("novahosting")


@flask_app.route("/")
def _flask_home():
    return "NOVA HOSTING — OK"


def keep_alive():
    def _run():
        try:
            flask_app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), use_reloader=False)
        except Exception as e:
            logger.warning(f"Flask keep-alive: {e}")
    Thread(target=_run, daemon=True).start()


# ── In-memory State ─────────────────────────────────────────────
procs_lock = threading.Lock()
running_bots = {}
manually_stopped = set()
supervising = set()
supervising_lock = threading.Lock()
user_bots_cache = {}
user_subscriptions = {}
active_users = set()
admin_ids = {ADMIN_ID, OWNER_ID}
bot_locked = False
_pending_env_temp = {}
_rate_buckets = {}
_last_rate_gc = [0]
_last_sched_restart = {}
reg_lock = threading.Lock()
DB_LOCK = threading.Lock()

# UI state
MENU = {}
CTX = {}
PENDING = {}

MAIN_MENU_BUTTONS = {
    "📂 My Bots", "📤 Upload Bot", "🔐 ENV Manager", "📦 Packages",
    "🚀 Run All", "⏹️ Stop All", "⏹ Stop All", "⚡ Ping", "📊 Stats",
    "⏱️ Uptime", "⏱ Uptime", "❓ Help", "📢 Channel",
    "👑 Admin Panel", "🆘 Support",
}


def _is_admin(uid):
    return uid in admin_ids or uid == OWNER_ID


def _killswitch_on():
    return os.path.exists(KILLSWITCH_FILE)


def _load_bans():
    try:
        with open(BAN_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_bans(data):
    try:
        with open(BAN_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def _is_banned(uid):
    return str(uid) in _load_bans()


def _audit_log(uid, action, details=""):
    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] admin={uid} action={action} details={details}\n")
    except Exception:
        pass


def _rate_ok(uid, limit=30, window=10):
    now = time.time()
    if now - _last_rate_gc[0] > 300:
        for k in list(_rate_buckets.keys()):
            if not _rate_buckets[k] or now - _rate_buckets[k][-1] > window:
                _rate_buckets.pop(k, None)
        _last_rate_gc[0] = now
    bucket = _rate_buckets.setdefault(uid, [])
    bucket[:] = [t for t in bucket if now - t < window]
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


_HOST_PATH_RE = re.compile(r'/(?:home|root|etc|var|tmp|usr|data|opt)[\w\-./]*')


def _sanitize(text, viewer_id=None):
    if viewer_id is not None and _is_admin(viewer_id):
        return text
    if not isinstance(text, str):
        text = str(text)
    if _SCANNER_OK:
        text = scanner.TOKEN_REGEX.sub("[REDACTED_TOKEN]", text)
    else:
        text = re.sub(r'\d{6,12}:[A-Za-z0-9_-]{30,50}', '[REDACTED]', text)
    text = _HOST_PATH_RE.sub("[PATH]", text)
    return text


def _safe_send(chat_id, text, parse_mode=None, reply_markup=None, viewer_id=None):
    if viewer_id is not None:
        text = _sanitize(text, viewer_id)
    for pm in ([parse_mode] if parse_mode else []) + [None]:
        try:
            kw = {}
            if pm:
                kw['parse_mode'] = pm
            if reply_markup is not None:
                kw['reply_markup'] = reply_markup
            return bot.send_message(chat_id, text, **kw)
        except Exception:
            continue
    return None


def _safe_reply(message, text, parse_mode=None, reply_markup=None, viewer_id=None):
    uid = viewer_id if viewer_id is not None else (
        message.from_user.id if hasattr(message, "from_user") else None)
    if uid is not None:
        text = _sanitize(text, uid)
    for pm in ([parse_mode] if parse_mode else []) + [None]:
        try:
            kw = {}
            if pm:
                kw['parse_mode'] = pm
            if reply_markup is not None:
                kw['reply_markup'] = reply_markup
            return bot.reply_to(message, text, **kw)
        except Exception:
            continue
    return None


def _human_size(n):
    try:
        n = float(n)
    except Exception:
        return "0 B"
    for u in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PB"


def _human_time(seconds):
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}h {m:02d}m {s:02d}s"
    if m:
        return f"{m:02d}m {s:02d}s"
    return f"{s:02d}s"


def _dir_size(path):
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in ('.tmp', '__pycache__', '.git')]
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except Exception:
                pass
    return total


# ── Token Registry ─────────────────────────────────────────────
def _load_token_registry():
    try:
        with open(TOKEN_REG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_token_registry(reg):
    try:
        with open(TOKEN_REG_FILE, "w", encoding="utf-8") as f:
            json.dump(reg, f, indent=2)
    except Exception:
        pass


def _collect_tokens_in_folder(folder):
    tokens = set()
    if not folder or not os.path.isdir(folder):
        return tokens
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ('.tmp', '__pycache__', 'node_modules', '.git')]
        for fn in files:
            path = os.path.join(root, fn)
            low = fn.lower()
            if not low.endswith(('.py', '.js', '.env', '.json', '.txt', '.cfg', '.ini', '.yaml', '.yml', '.toml', '')):
                continue
            try:
                if os.path.getsize(path) > 1.5 * 1024 * 1024:
                    continue
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
                if _SCANNER_OK:
                    tokens.update(scanner.extract_tokens(txt))
                else:
                    tokens.update(re.findall(r'\b\d{6,12}:[A-Za-z0-9_-]{30,50}\b', txt))
            except Exception:
                continue
    return tokens


def _check_token_conflicts(uid, bot_id, folder, extra_tokens=None, check_running=True):
    conflicts = []
    tokens = _collect_tokens_in_folder(folder)
    if extra_tokens:
        tokens.update(extra_tokens)
    if not tokens:
        return conflicts
    with reg_lock:
        reg = _load_token_registry()
        for tok in tokens:
            if _SCANNER_OK:
                fp = scanner.token_fingerprint(tok)
                masked = scanner.mask_token(tok)
            else:
                fp = hashlib.sha256(tok.encode()).hexdigest()[:16]
                masked = tok[:4] + "••••" + tok[-4:]
            if fp == HOST_TOKEN_FP:
                conflicts.append("🚫 Host bot's own token cannot be used in a hosted bot.")
                continue
            entry = reg.get(fp)
            if entry:
                owner_uid = int(entry.get("uid", 0))
                owner_bot = entry.get("bot_id", "")
                if owner_uid != uid:
                    conflicts.append(f"🚫 Token {masked} belongs to another user.")
                elif owner_bot != bot_id:
                    if check_running and owner_bot in running_bots:
                        conflicts.append(f"🚫 Token {masked} is currently running in your other bot ({owner_bot}).")
                    else:
                        conflicts.append(f"🚫 Token {masked} is already assigned to your bot ({owner_bot}).")
            if check_running:
                for rid, rinfo in running_bots.items():
                    if rid == bot_id:
                        continue
                    rfolder = rinfo.get("folder", "")
                    rtokens = _collect_tokens_in_folder(rfolder)
                    matched = False
                    for t in rtokens:
                        if _SCANNER_OK:
                            if scanner.token_fingerprint(t) == fp:
                                matched = True
                                break
                        else:
                            if hashlib.sha256(t.encode()).hexdigest()[:16] == fp:
                                matched = True
                                break
                    if matched:
                        conflicts.append(f"🚫 Token {masked} is already active in running bot {rid}.")
                        break
    return conflicts


def _register_bot_tokens(uid, bot_id, folder, extra_tokens=None):
    tokens = _collect_tokens_in_folder(folder)
    if extra_tokens:
        tokens.update(extra_tokens)
    with reg_lock:
        reg = _load_token_registry()
        for fp in list(reg.keys()):
            if reg[fp].get("bot_id") == bot_id:
                del reg[fp]
        for tok in tokens:
            if _SCANNER_OK:
                fp = scanner.token_fingerprint(tok)
                masked = scanner.mask_token(tok)
            else:
                fp = hashlib.sha256(tok.encode()).hexdigest()[:16]
                masked = tok[:4] + "••••" + tok[-4:]
            if fp == HOST_TOKEN_FP:
                continue
            if fp not in reg:
                reg[fp] = {"uid": uid, "bot_id": bot_id, "masked": masked,
                           "created": datetime.now(timezone.utc).isoformat()}
        _save_token_registry(reg)


def _unregister_bot_tokens(bot_id):
    with reg_lock:
        reg = _load_token_registry()
        changed = False
        for fp in list(reg.keys()):
            if reg[fp].get("bot_id") == bot_id:
                del reg[fp]
                changed = True
        if changed:
            _save_token_registry(reg)


# ── Database ───────────────────────────────────────────────────
def init_db():
    try:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS user_bots (
            bot_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL,
            main_file TEXT NOT NULL, kind TEXT NOT NULL, created_at TEXT NOT NULL,
            auto_restart INTEGER DEFAULT 1, restart_time TEXT DEFAULT NULL)''')
        c.execute('CREATE TABLE IF NOT EXISTS subscriptions (user_id INTEGER PRIMARY KEY, expiry TEXT)')
        c.execute('CREATE TABLE IF NOT EXISTS active_users (user_id INTEGER PRIMARY KEY)')
        c.execute('CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)')
        c.execute('INSERT OR IGNORE INTO admins (user_id) VALUES (?)', (OWNER_ID,))
        if ADMIN_ID != OWNER_ID:
            c.execute('INSERT OR IGNORE INTO admins (user_id) VALUES (?)', (ADMIN_ID,))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"DB init error: {e}", exc_info=True)


def load_data():
    try:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        c = conn.cursor()
        c.execute('SELECT user_id, expiry FROM subscriptions')
        for uid, exp in c.fetchall():
            try:
                user_subscriptions[uid] = {'expiry': datetime.fromisoformat(exp)}
            except Exception:
                pass
        c.execute('SELECT user_id FROM active_users')
        active_users.update(uid for (uid,) in c.fetchall())
        c.execute('SELECT user_id FROM admins')
        admin_ids.update(uid for (uid,) in c.fetchall())
        c.execute('SELECT bot_id, user_id, name, main_file, kind, created_at, auto_restart, restart_time FROM user_bots')
        for row in c.fetchall():
            bid, uid, name, mfile, kind, created, ar, rtime = row
            user_bots_cache.setdefault(uid, {})[bid] = {
                "bot_id": bid, "user_id": uid, "name": name, "main_file": mfile,
                "kind": kind, "created_at": created,
                "auto_restart": bool(ar), "restart_time": rtime}
        conn.close()
    except Exception as e:
        logger.error(f"Load data error: {e}", exc_info=True)


def db_save_bot(meta):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('''INSERT OR REPLACE INTO user_bots
                (bot_id, user_id, name, main_file, kind, created_at, auto_restart, restart_time)
                VALUES (?,?,?,?,?,?,?,?)''', (
                meta['bot_id'], meta['user_id'], meta['name'], meta['main_file'],
                meta['kind'], meta['created_at'], 1 if meta.get('auto_restart', True) else 0,
                meta.get('restart_time')))
            conn.commit()
        finally:
            conn.close()
    user_bots_cache.setdefault(meta['user_id'], {})[meta['bot_id']] = meta


def db_update_bot_field(bot_id, field, value):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute(f'UPDATE user_bots SET {field}=? WHERE bot_id=?', (value, bot_id))
            conn.commit()
        finally:
            conn.close()


def db_delete_bot(bot_id):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('DELETE FROM user_bots WHERE bot_id=?', (bot_id,))
            conn.commit()
        finally:
            conn.close()
    for uid in list(user_bots_cache.keys()):
        user_bots_cache[uid].pop(bot_id, None)


def add_active_user(uid):
    active_users.add(uid)
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('INSERT OR IGNORE INTO active_users VALUES (?)', (uid,))
            conn.commit()
        finally:
            conn.close()


def get_user_bot_limit(uid):
    if uid == OWNER_ID:
        return OWNER_BOT_LIMIT
    if uid in admin_ids:
        return ADMIN_BOT_LIMIT
    if uid in user_subscriptions and user_subscriptions[uid]['expiry'] > datetime.now():
        return SUB_BOT_LIMIT
    return FREE_BOT_LIMIT


def get_user_bots(uid):
    return list(user_bots_cache.get(uid, {}).values())


def get_bot_meta(bot_id):
    for uid, bots in user_bots_cache.items():
        if bot_id in bots:
            return bots[bot_id]
    return None


def get_user_root(uid):
    p = os.path.join(UPLOAD_ROOT, str(uid))
    os.makedirs(p, exist_ok=True)
    return p


def get_bot_folder(uid, bot_id):
    p = os.path.join(get_user_root(uid), bot_id)
    os.makedirs(p, exist_ok=True)
    return p


def generate_bot_id():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(50):
        bid = "".join(secrets.choice(alphabet) for _ in range(6))
        if not get_bot_meta(bid):
            return bid
    return secrets.token_hex(4).upper()[:6]


# ── .env Helpers ───────────────────────────────────────────────
def read_env_file(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        if _SCANNER_OK:
            return scanner.audit_env_content(content)['values']
        out = {}
        for line in content.splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, _, v = line.partition('=')
                out[k.strip()] = v.strip()
        return out
    except Exception:
        return {}


def write_env_file(path, values: dict):
    lines = []
    for k, v in values.items():
        v = str(v).replace("\n", "").replace("\r", "")
        if any(c in v for c in (' ', '#', '"', "'")):
            v = '"' + v.replace('"', '\\"') + '"'
        lines.append(f"{k}={v}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))


# ── Process Isolation ──────────────────────────────────────────
def _build_child_env(uid, bot_id, bot_folder, extra_env=None):
    env = os.environ.copy()
    for k in ["BOT_TOKEN", "OWNER_ID", "ADMIN_ID", "YOUR_USERNAME", "UPDATE_CHANNEL",
              "NOVA_BOT_CODE_TOKEN", "NOVA_OWNER_ID", "NOVA_ADMIN_ID",
              "HOST_BOT_TOKEN", "HOST_OWNER_ID", "HOST_ADMIN_ID"]:
        env.pop(k, None)
    dotenv_path = os.path.join(bot_folder, ".env")
    if os.path.exists(dotenv_path):
        try:
            with open(dotenv_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            parsed = (scanner.audit_env_content(content) if _SCANNER_OK
                      else {"values": read_env_file(dotenv_path)})
            for k, v in (parsed.get("values") or {}).items():
                if not _SCANNER_OK or not scanner._is_blocked_env_key(k):
                    env[k] = v
        except Exception:
            pass
    tmp_dir = os.path.join(bot_folder, ".tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    env["TMPDIR"] = tmp_dir
    env["TEMP"] = tmp_dir
    env["TMP"] = tmp_dir
    env["HOME"] = bot_folder
    env["XDG_CONFIG_HOME"] = os.path.join(bot_folder, ".config")
    env["XDG_CACHE_HOME"] = os.path.join(bot_folder, ".cache")
    port_hash = int(hashlib.sha256(bot_id.encode()).hexdigest()[:4], 16)
    env["PORT"] = str(8200 + (port_hash % 700))
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["NODE_ENV"] = "production"
    if extra_env:
        for k, v in extra_env.items():
            if not _SCANNER_OK or not scanner._is_blocked_env_key(k):
                env[k] = str(v)
    return env


def _preexec_limits():
    try:
        os.setsid()
    except Exception:
        pass
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (CHILD_MEM_MB * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (CHILD_CPU_SEC, CHILD_CPU_SEC))
        resource.setrlimit(resource.RLIMIT_FSIZE, (CHILD_FSIZE_MB * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:
        pass


def _rotate_log(log_path):
    if not os.path.exists(log_path):
        return
    try:
        if os.path.getsize(log_path) < MAX_LOG_SIZE:
            return
        for i in range(MAX_LOG_BACKUPS - 1, 0, -1):
            src = f"{log_path}.{i}"
            dst = f"{log_path}.{i + 1}"
            if os.path.exists(src):
                if os.path.exists(dst):
                    os.remove(dst)
                os.rename(src, dst)
        os.rename(log_path, f"{log_path}.1")
    except Exception:
        pass


def _load_state_json():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state_json(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass


def _get_custom_cmd(bot_id):
    return _load_state_json().get(bot_id, {}).get("cmd")


def _set_custom_cmd(bot_id, cmd_parts):
    s = _load_state_json()
    s.setdefault(bot_id, {})["cmd"] = cmd_parts
    _save_state_json(s)


def _reset_custom_cmd(bot_id):
    s = _load_state_json()
    if bot_id in s and "cmd" in s[bot_id]:
        del s[bot_id]["cmd"]
        _save_state_json(s)
        return True
    return False


# ── Process Lifecycle ──────────────────────────────────────────
def is_bot_running(bot_id):
    with procs_lock:
        info = running_bots.get(bot_id)
        if not info:
            return False
        proc = info.get("proc")
        if not proc:
            return False
        try:
            p = psutil.Process(proc.pid)
            alive = p.is_running() and p.status() != psutil.STATUS_ZOMBIE
            if not alive:
                running_bots.pop(bot_id, None)
            return alive
        except psutil.NoSuchProcess:
            running_bots.pop(bot_id, None)
            return False
        except Exception:
            return False


def kill_process_tree(info):
    try:
        lf = info.get("log_file")
        if lf and hasattr(lf, "close") and not lf.closed:
            try:
                lf.close()
            except Exception:
                pass
        proc = info.get("proc")
        if proc and getattr(proc, "pid", None):
            try:
                parent = psutil.Process(proc.pid)
                children = parent.children(recursive=True)
                for c in children:
                    try:
                        c.terminate()
                    except Exception:
                        pass
                _, alive = psutil.wait_procs(children, timeout=1)
                for p in alive:
                    try:
                        p.kill()
                    except Exception:
                        pass
                try:
                    parent.terminate()
                    parent.wait(timeout=1)
                except Exception:
                    try:
                        parent.kill()
                    except Exception:
                        pass
            except psutil.NoSuchProcess:
                pass
    except Exception as e:
        logger.error(f"kill_process_tree: {e}")


def start_bot(bot_id, notify_uid=None, notify_msg=None):
    meta = get_bot_meta(bot_id)
    if not meta:
        return False, "Bot not found"
    uid = meta["user_id"]
    folder = get_bot_folder(uid, bot_id)
    main_file = meta["main_file"]
    main_path = os.path.join(folder, main_file)
    if not os.path.exists(main_path):
        return False, f"Main file missing: {main_file}"
    if is_bot_running(bot_id):
        return True, "Already running"
    conflicts = _check_token_conflicts(uid, bot_id, folder, check_running=True)
    if conflicts:
        msg = "\n".join(conflicts[:3])
        if notify_uid:
            _safe_send(notify_uid, f"🚫 Start Blocked — Token Conflict\n\n{msg}",
                       viewer_id=notify_uid)
        return False, msg
    manually_stopped.discard(bot_id)
    log_path = os.path.join(folder, "bot.log")
    _rotate_log(log_path)
    try:
        log_file = open(log_path, "a", encoding="utf-8", errors="ignore")
    except Exception as e:
        return False, f"Cannot open log: {e}"
    env = _build_child_env(uid, bot_id, folder)
    custom = _get_custom_cmd(bot_id)
    if custom:
        cmd = custom
    else:
        cmd = ["node", main_file] if meta["kind"] == "js" else [PY_BIN, main_file]
    try:
        proc = subprocess.Popen(
            cmd, cwd=folder, stdout=log_file, stderr=log_file,
            stdin=subprocess.DEVNULL, env=env, preexec_fn=_preexec_limits)
    except Exception as e:
        try:
            log_file.close()
        except Exception:
            pass
        return False, f"Launch failed: {e}"
    with procs_lock:
        running_bots[bot_id] = {
            "proc": proc, "log_file": log_file, "log_path": log_path,
            "uid": uid, "bot_id": bot_id, "folder": folder,
            "start_time": datetime.now(), "restarts": 0, "cmd": cmd}
    _register_bot_tokens(uid, bot_id, folder)
    if meta.get("auto_restart", True):
        _ensure_supervisor(bot_id)
    return True, f"Started (PID {proc.pid})"


def stop_bot(bot_id, manual=True):
    if manual:
        manually_stopped.add(bot_id)
    with procs_lock:
        info = running_bots.pop(bot_id, None)
    if not info:
        return False
    kill_process_tree(info)
    return True


def _ensure_supervisor(bot_id):
    with supervising_lock:
        if bot_id in supervising:
            return
        supervising.add(bot_id)

    def _run():
        try:
            _supervise_loop(bot_id)
        finally:
            with supervising_lock:
                supervising.discard(bot_id)

    threading.Thread(target=_run, daemon=True).start()


def _supervise_loop(bot_id):
    while True:
        with procs_lock:
            info = running_bots.get(bot_id)
            if not info:
                return
            proc = info["proc"]
        proc.wait()
        with procs_lock:
            still = running_bots.get(bot_id)
            if not still or still["proc"] is not proc:
                return
            restarts = still.get("restarts", 0)
            running_bots.pop(bot_id, None)
        meta = get_bot_meta(bot_id)
        if not meta:
            return
        uid = meta["user_id"]
        try:
            if info.get("log_file") and not info["log_file"].closed:
                info["log_file"].close()
        except Exception:
            pass
        if bot_id in manually_stopped:
            manually_stopped.discard(bot_id)
            return
        if not meta.get("auto_restart", True):
            return
        if restarts >= AUTO_RESTART_MAX:
            _safe_send(uid, f"⚠️ Bot {meta['name']} ({bot_id}) crashed {restarts} times. Auto-restart stopped.",
                       viewer_id=uid)
            return
        time.sleep(AUTO_RESTART_DELAY)
        if bot_id in manually_stopped:
            manually_stopped.discard(bot_id)
            return
        ok, msg = start_bot(bot_id)
        if ok:
            with procs_lock:
                if bot_id in running_bots:
                    running_bots[bot_id]["restarts"] = restarts + 1
        else:
            return


def auto_start_saved_bots():
    for uid, bots in list(user_bots_cache.items()):
        for bid, meta in list(bots.items()):
            try:
                if meta.get("auto_restart", True):
                    start_bot(bid)
            except Exception as e:
                logger.error(f"autostart {bid}: {e}")


# ── Package Installation ───────────────────────────────────────
def install_pip_for_bot(uid, bot_id, raw_spec, viewer_id=None):
    if not _SCANNER_OK:
        return False, "Security scanner module missing"
    ok, reason, clean_spec = scanner.audit_pip_spec(raw_spec, strict=True, allow_network=True)
    if not ok:
        return False, f"🚫 Package blocked: {reason}"
    folder = get_bot_folder(uid, bot_id)
    cmd = [PY_BIN, "-m", "pip", "install", "--only-binary=:all:",
           "--disable-pip-version-check", clean_spec]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                           cwd=folder, env=_build_child_env(uid, bot_id, folder))
        if r.returncode == 0:
            return True, f"✅ Installed {clean_spec} (wheel-only verified)"
        err = (r.stderr or r.stdout or "")[-500:]
        return False, f"❌ Install failed:\n{err}"
    except subprocess.TimeoutExpired:
        return False, "⏱ Timeout (180s)"
    except Exception as e:
        return False, f"❌ Error: {e}"


def install_npm_for_bot(uid, bot_id, raw_spec):
    if not _SCANNER_OK:
        return False, "Security scanner missing"
    ok, reason, clean_spec = scanner.audit_npm_spec(raw_spec)
    if not ok:
        return False, f"🚫 NPM blocked: {reason}"
    folder = get_bot_folder(uid, bot_id)
    cmd = ["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund", clean_spec]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                           cwd=folder, env=_build_child_env(uid, bot_id, folder))
        if r.returncode == 0:
            return True, f"✅ Installed npm {clean_spec} (scripts disabled)"
        err = (r.stderr or r.stdout or "")[-500:]
        return False, f"❌ NPM failed:\n{err}"
    except Exception as e:
        return False, f"❌ Error: {e}"


# ── Ingest ─────────────────────────────────────────────────────
def _scan_folder_files(folder):
    issues = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ('.tmp', '__pycache__', 'node_modules', '.git')]
        for fn in files:
            p = os.path.join(root, fn)
            low = fn.lower()
            if _SCANNER_OK and scanner.is_binary_file(p):
                issues.append(f"🚫 Binary executable blocked: {fn}")
                continue
            if low.endswith(('.py', '.js')):
                res = scanner.scan_file(p) if _SCANNER_OK else {"verdict": "SAFE"}
                if res['verdict'] == 'DANGEROUS':
                    issues.append(f"🚫 {fn}: risk {res['risk_score']}/100 — " +
                                  "; ".join(res['all_threats'][:3]))
    return issues


def _extract_zip_secure(zip_bytes, dest_dir):
    max_total = 100 * 1024 * 1024
    max_files = 500
    tmp = tempfile.mkdtemp(prefix="nova_zip_")
    try:
        zpath = os.path.join(tmp, "archive.zip")
        with open(zpath, "wb") as f:
            f.write(zip_bytes)
        with zipfile.ZipFile(zpath, "r") as zf:
            infos = zf.infolist()
            if len(infos) > max_files:
                return False, f"Too many files (>{max_files})"
            total = 0
            for zi in infos:
                if _SCANNER_OK and scanner.is_symlink_zipinfo(zi):
                    return False, f"Symlink blocked: {zi.filename}"
                total += zi.file_size
                if total > max_total:
                    return False, "Uncompressed size exceeds 100MB"
                mp = os.path.abspath(os.path.join(tmp, zi.filename))
                if not mp.startswith(os.path.abspath(tmp)):
                    return False, "Zip traversal attack blocked"
            zf.extractall(tmp)
        items = [i for i in os.listdir(tmp) if i != "archive.zip"]
        src_root = tmp
        if len(items) == 1 and os.path.isdir(os.path.join(tmp, items[0])):
            src_root = os.path.join(tmp, items[0])
        for item in os.listdir(src_root):
            s = os.path.join(src_root, item)
            d = os.path.join(dest_dir, item)
            if os.path.isdir(s):
                if os.path.exists(d):
                    shutil.rmtree(d)
                shutil.move(s, d)
            else:
                shutil.move(s, d)
        return True, ""
    except Exception as e:
        return False, str(e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _detect_entry(folder):
    files = os.listdir(folder)
    py = [f for f in files if f.endswith('.py')]
    js = [f for f in files if f.endswith('.js')]
    for p in ('main.py', 'bot.py', 'app.py', 'run.py'):
        if p in py:
            return p, 'py'
    for p in ('index.js', 'main.js', 'bot.js', 'app.js', 'server.js'):
        if p in js:
            return p, 'js'
    if py:
        return py[0], 'py'
    if js:
        return js[0], 'js'
    return None, None


def _create_bot_record(uid, name, bot_id, folder, main_file, kind):
    meta = {
        "bot_id": bot_id, "user_id": uid, "name": name[:40],
        "main_file": main_file, "kind": kind,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "auto_restart": True, "restart_time": None}
    db_save_bot(meta)
    return meta


def ingest_single_file(message, file_name, content):
    uid = message.from_user.id
    if len(get_user_bots(uid)) >= get_user_bot_limit(uid):
        _safe_reply(message, f"⚠️ Bot limit reached ({get_user_bot_limit(uid)}). Delete a bot first.")
        return
    if _dir_size(get_user_root(uid)) + len(content) > MAX_USER_DISK_MB * 1024 * 1024:
        _safe_reply(message, f"⚠️ Disk quota ({MAX_USER_DISK_MB} MB) exceeded.")
        return
    kind = 'py' if file_name.endswith('.py') else 'js'
    bot_id = generate_bot_id()
    folder = get_bot_folder(uid, bot_id)
    path = os.path.join(folder, file_name)
    with open(path, "wb") as f:
        f.write(content)
    if _SCANNER_OK:
        scan = scanner.scan_file(path)
        if scan['verdict'] == 'DANGEROUS':
            shutil.rmtree(folder, ignore_errors=True)
            _safe_reply(message,
                f"🚫 Security Blocked\nFile: {file_name}\nRisk: {scan['risk_score']}/100\n\n" +
                "\n".join(scan['all_threats'][:5]))
            return
    conflicts = _check_token_conflicts(uid, bot_id, folder, check_running=True)
    if conflicts:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, "🚫 Token Conflict\n\n" + "\n".join(conflicts[:3]))
        return
    meta = _create_bot_record(uid, os.path.splitext(file_name)[0], bot_id, folder, file_name, kind)
    _register_bot_tokens(uid, bot_id, folder)
    _safe_reply(message,
        f"✅ Bot Deployed\nID: {bot_id}\nName: {meta['name']}\nStarting...",
        reply_markup=_kb_main(uid))
    ok, msg = start_bot(bot_id, notify_uid=uid)
    _safe_send(uid, f"🚀 Launch result: {msg}", viewer_id=uid)


def ingest_zip(message, zip_name, content):
    uid = message.from_user.id
    if len(get_user_bots(uid)) >= get_user_bot_limit(uid):
        _safe_reply(message, f"⚠️ Bot limit reached ({get_user_bot_limit(uid)}).")
        return
    if _dir_size(get_user_root(uid)) + len(content) > MAX_USER_DISK_MB * 1024 * 1024:
        _safe_reply(message, f"⚠️ Disk quota ({MAX_USER_DISK_MB} MB) exceeded.")
        return
    bot_id = generate_bot_id()
    folder = get_bot_folder(uid, bot_id)
    ok, err = _extract_zip_secure(content, folder)
    if not ok:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, f"❌ Zip rejected: {err}")
        return
    issues = _scan_folder_files(folder)
    if issues:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, "🚫 Archive Blocked\n\n" + "\n".join(issues[:5]))
        return
    req_path = os.path.join(folder, "requirements.txt")
    if os.path.exists(req_path):
        if _SCANNER_OK:
            ok_req, clean_specs, errs = scanner.audit_requirements_file(req_path, strict=True)
            if not ok_req:
                shutil.rmtree(folder, ignore_errors=True)
                _safe_reply(message,
                    "🚫 Malicious/Unsafe requirements.txt blocked\n\n" + "\n".join(errs[:5]))
                return
            if clean_specs:
                _safe_reply(message, f"📦 Installing {len(clean_specs)} audited Python package(s)...")
                for spec in clean_specs:
                    cmd = [PY_BIN, "-m", "pip", "install", "--only-binary=:all:",
                           "--disable-pip-version-check", spec]
                    try:
                        r = subprocess.run(cmd, capture_output=True, text=True,
                                           timeout=180, cwd=folder)
                        if r.returncode != 0:
                            _safe_send(uid, f"⚠️ Failed {spec}: {(r.stderr or '')[-300:]}",
                                       viewer_id=uid)
                    except Exception as e:
                        _safe_send(uid, f"⚠️ Error installing {spec}: {e}", viewer_id=uid)
        else:
            shutil.rmtree(folder, ignore_errors=True)
            _safe_reply(message, "🚫 Scanner module missing. Cannot audit requirements.")
            return
    pkg_path = os.path.join(folder, "package.json")
    if os.path.exists(pkg_path):
        if _SCANNER_OK:
            ok_pkg, errs = scanner.audit_package_json(pkg_path)
            if not ok_pkg:
                shutil.rmtree(folder, ignore_errors=True)
                _safe_reply(message, "🚫 Unsafe package.json blocked\n\n" + "\n".join(errs[:5]))
                return
        _safe_reply(message, "🟠 Running secure npm install --ignore-scripts...")
        try:
            r = subprocess.run(["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund"],
                               capture_output=True, text=True, timeout=180, cwd=folder)
            if r.returncode != 0:
                _safe_send(uid, f"⚠️ npm install warning: {(r.stderr or '')[-300:]}", viewer_id=uid)
        except Exception as e:
            _safe_send(uid, f"⚠️ npm error: {e}", viewer_id=uid)
    main_file, kind = _detect_entry(folder)
    if not main_file:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, "❌ No .py or .js entry file found.")
        return
    conflicts = _check_token_conflicts(uid, bot_id, folder, check_running=True)
    if conflicts:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, "🚫 Token Conflict\n\n" + "\n".join(conflicts[:3]))
        return
    name = os.path.splitext(zip_name)[0]
    meta = _create_bot_record(uid, name, bot_id, folder, main_file, kind)
    _register_bot_tokens(uid, bot_id, folder)
    _safe_reply(message,
        f"✅ Project Extracted & Audited\nID: {bot_id}\nName: {name}\nEntry: {main_file} ({kind})\nStarting...",
        reply_markup=_kb_main(uid))
    ok, msg = start_bot(bot_id, notify_uid=uid)
    _safe_send(uid, f"🚀 Launch result: {msg}", viewer_id=uid)


# ── REPLY KEYBOARDS ────────────────────────────────────────────
def _kb_main(uid):
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("📂 My Bots", "📤 Upload Bot")
    m.row("🔐 ENV Manager", "📦 Packages")
    m.row("🚀 Run All", "⏹️ Stop All")
    m.row("⚡ Ping", "📊 Stats")
    m.row("⏱️ Uptime", "❓ Help")
    if _is_admin(uid):
        m.row("📢 Channel", "👑 Admin Panel")
    else:
        m.row("📢 Channel", "🆘 Support")   # ✅ paired → half-width
    return m


def _kb_back_main():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True)
    m.add("🔙 Back to Menu")
    return m


def _kb_env_menu():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("➕ Add ENV", "🗑️ Delete ENV")
    m.row("📋 Show ENV", "⬆️ Upload .env")
    m.row("🧹 Wipe ENV")
    m.add("🔙 Back to Menu")
    return m


def _kb_pkg_menu():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("🐍 Install PyPI", "🟠 Install NPM")
    m.add("🔙 Back to Menu")
    return m


def _kb_bot_select(uid):
    bots = get_user_bots(uid)
    if not bots:
        m = types.ReplyKeyboardMarkup(resize_keyboard=True)
        m.add("🔙 Back to Menu")
        return m, False
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    for b in bots:
        m.add(f"🤖 {b['name']} [{b['bot_id']}]")
    m.add("🔙 Back to Menu")
    return m, True


def _kb_bot_actions(bid):
    running = is_bot_running(bid)
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    if running:
        m.row("⏹️ Stop", "🔄 Restart")
    else:
        m.row("▶️ Start", "🔄 Restart")
    m.row("📡 Logs", "🔎 Inspect")
    m.row("⏰ Schedule", "♻️ Clone")
    m.row("⬇️ Export", "🛠️ Set Command")
    m.row("🔄 Reset Command", "☠️ Delete")
    m.add("🔙 Back to Bots")
    return m


def _kb_bot_delete_confirm():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("✅ Yes, Delete", "✖ Cancel")
    return m


def _kb_env_del_keys(keys):
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    for k in keys[:20]:
        m.add(f"🗑️ {k}")
    m.add("🔙 Back to ENV")
    return m


def _kb_env_wipe_confirm():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("✅ Yes, Wipe", "✖ Cancel")
    return m


def _kb_admin_menu():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("♻️ Restart All", "🧹 Clear Logs")
    m.row("🛡️ Killswitch", "📋 Ban List")
    m.row("🔨 Ban User", "✅ Unban User")
    m.row("📢 Broadcast", "🖥️ Terminal")
    m.row("📊 System Stats")
    m.add("🔙 Back to Menu")
    return m


def _kb_logs_menu():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("🔄 Refresh", "⬇️ Download")
    m.add("🔙 Back to Bot")
    return m


def _kb_schedule_menu(bid):
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.row("♻️ Toggle Auto", "🕒 Set Time")
    m.add("🧹 Clear Schedule")
    m.add("🔙 Back to Bot")
    return m


# ── Renderers ──────────────────────────────────────────────────
def _render_bot_card(uid, meta):
    bid = meta["bot_id"]
    running = is_bot_running(bid)
    folder = get_bot_folder(uid, bid)
    size = _human_size(_dir_size(folder))
    lines = [
        "╭─「 🤖 BOT INSTANCE 」",
        f"│ Name   : {meta['name']}",
        f"│ ID     : {bid}",
        f"│ State  : {'🟢 Running' if running else '🔴 Stopped'}",
        f"│ Kind   : {meta['kind'].upper()}",
        f"│ Disk   : {size}",
        f"│ Auto   : {'♻️ ON' if meta.get('auto_restart') else '⛔ OFF'}",
        f"│ Sched  : {meta.get('restart_time') or '—'}",
    ]
    with procs_lock:
        info = running_bots.get(bid)
    if running and info:
        try:
            p = psutil.Process(info["proc"].pid)
            mem = p.memory_info().rss // 1024 // 1024
            up = _human_time((datetime.now() - info["start_time"]).total_seconds())
            lines.insert(4, f"│ PID    : {info['proc'].pid}")
            lines.insert(5, f"│ Uptime : {up}")
            lines.append(f"│ Load   : {mem} MB")
        except Exception:
            pass
    lines.append("╰──────────────────────")
    return "\n".join(lines)


def _render_env_panel(uid, meta):
    bid = meta["bot_id"]
    folder = get_bot_folder(uid, bid)
    env_path = os.path.join(folder, ".env")
    values = read_env_file(env_path)
    lines = [
        "╭─「 🔐 ENV VAULT 」",
        f"│ Instance : {meta['name']} ({bid})",
        "│ Scope    : private isolated .env",
        "├──────────────────────",
    ]
    if not values:
        lines.append("│  (No variables configured)")
    else:
        for i, (k, v) in enumerate(list(values.items())[:15], 1):
            masked = "••••••••" if len(str(v)) > 4 else "••••"
            lines.append(f"│  {i}. {k} = {masked}  ({len(str(v))} chars)")
        if len(values) > 15:
            lines.append(f"│  ... +{len(values) - 15} more")
    lines.append("╰──────────────────────")
    return "\n".join(lines), values


def _render_logs_panel(uid, meta):
    bid = meta["bot_id"]
    folder = get_bot_folder(uid, bid)
    lp = os.path.join(folder, "bot.log")
    if not os.path.exists(lp):
        return "📡 Live Logs\n\n(No log file yet)"
    try:
        with open(lp, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-40:]
        txt = "".join(lines).strip() or "(empty)"
        if len(txt) > 3500:
            txt = "...\n" + txt[-3500:]
        txt = _sanitize(txt, uid)
        return f"📡 Logs — {meta['name']}\n\n{txt}"
    except Exception as e:
        return f"❌ Log read error: {e}"


def _render_inspect_panel(uid, meta):
    bid = meta["bot_id"]
    folder = get_bot_folder(uid, bid)
    lines = [
        "╭─「 🔎 DEEP INSPECT 」",
        f"│ ID      : {bid}",
        f"│ Kind    : {meta['kind']}",
        f"│ Entry   : {meta['main_file']}",
        f"│ Created : {meta['created_at']}",
        f"│ Disk    : {_human_size(_dir_size(folder))}",
    ]
    custom = _get_custom_cmd(bid)
    lines.append(f"│ Cmd     : {' '.join(custom) if custom else 'default'}")
    conflicts = _check_token_conflicts(uid, bid, folder, check_running=False)
    lines.append(f"│ Token   : {'🚫 CONFLICT' if conflicts else '✅ Isolated'}")
    files = []
    for root, dirs, fns in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ('.tmp', '__pycache__', 'node_modules', '.git')]
        for fn in fns:
            rel = os.path.relpath(os.path.join(root, fn), folder)
            if rel != "bot.log" and not rel.startswith("bot.log."):
                files.append(rel)
    lines.append("├──────────────────────")
    lines.append(f"│ Files ({len(files)}):")
    for f in sorted(files)[:12]:
        lines.append(f"│  • {f}")
    if len(files) > 12:
        lines.append(f"│  ... +{len(files) - 12} more")
    lines.append("╰──────────────────────")
    return "\n".join(lines)


# ── Navigation / Helpers ───────────────────────────────────────
def _reset_flow(uid):
    PENDING.pop(uid, None)
    CTX.pop(uid, None)


def _go_main(message):
    uid = message.from_user.id
    _reset_flow(uid)
    MENU[uid] = 'main'
    _safe_reply(message,
        "🏠 Main Menu — pick an option from the keyboard below.",
        reply_markup=_kb_main(uid))


def _show_my_bots(message):
    uid = message.from_user.id
    _reset_flow(uid)
    bots = get_user_bots(uid)
    if not bots:
        MENU[uid] = 'main'
        _safe_reply(message,
            "📂 Your bot list is empty.\n\nSend a .py, .js or .zip file to deploy.",
            reply_markup=_kb_main(uid))
        return
    MENU[uid] = 'select_bot'
    lines = ["▰▰▰ YOUR BOTS ▰▰▰", ""]
    for b in sorted(bots, key=lambda x: x['bot_id']):
        running = is_bot_running(b['bot_id'])
        icon = "🟢" if running else "🔴"
        lines.append(f"{icon} {b['name']} [{b['bot_id']}] ({b['kind'].upper()})")
    lines.append("")
    lines.append("Tap a bot button below to open its controls.")
    kb, _ = _kb_bot_select(uid)
    _safe_reply(message, "\n".join(lines), reply_markup=kb)


def _parse_bot_button(txt):
    m = re.search(r'\[([A-Z0-9]{4,12})\]\s*$', txt or "")
    return m.group(1) if m else None


def _handle_bot_select(message, txt):
    uid = message.from_user.id
    bid = _parse_bot_button(txt)
    if not bid:
        return False
    meta = get_bot_meta(bid)
    if not meta or (meta['user_id'] != uid and not _is_admin(uid)):
        _safe_reply(message, "❌ Bot not found or not yours.")
        return True
    old_ctx = CTX.get(uid, {})
    after = old_ctx.get('after_select')
    PENDING.pop(uid, None)
    if after:
        CTX.pop(uid, None)
        if after == 'set_env':
            PENDING[uid] = {'action': 'set_env', 'bot_id': bid}
            MENU[uid] = 'env_menu'
            _safe_reply(message,
                f"📝 Send KEY=VALUE for bot {meta['name']} ({bid}).\n"
                "Example: BOT_TOKEN=123456:ABC...\n\nSend /cancel to abort.",
                reply_markup=_kb_env_menu())
            return True
        if after == 'del_env':
            folder = get_bot_folder(meta['user_id'], bid)
            vals = read_env_file(os.path.join(folder, ".env"))
            if not vals:
                MENU[uid] = 'env_menu'
                _safe_reply(message, "ℹ No keys in .env.", reply_markup=_kb_env_menu())
                return True
            CTX[uid] = {'bot_id': bid}
            MENU[uid] = 'env_del_keys'
            _safe_reply(message, "Select a key to delete:",
                        reply_markup=_kb_env_del_keys(list(vals.keys())))
            return True
        if after == 'show_env':
            card, _ = _render_env_panel(meta['user_id'], meta)
            MENU[uid] = 'env_menu'
            _safe_reply(message, card, reply_markup=_kb_env_menu())
            return True
        if after == 'upload_env':
            PENDING[uid] = {'action': 'upload_env', 'bot_id': bid}
            MENU[uid] = 'env_menu'
            _safe_reply(message,
                f"📎 Now send your .env file for {meta['name']} ({bid}).\n\nSend /cancel to abort.",
                reply_markup=_kb_env_menu())
            return True
        if after == 'wipe_env':
            CTX[uid] = {'bot_id': bid}
            MENU[uid] = 'env_wipe_confirm'
            _safe_reply(message,
                f"⚠ Wipe all env vars for {meta['name']} ({bid})?",
                reply_markup=_kb_env_wipe_confirm())
            return True
        if after == 'pkg_pip':
            PENDING[uid] = {'action': 'pkg_pip', 'bot_id': bid}
            MENU[uid] = 'pkg_menu'
            _safe_reply(message,
                f"🐍 Send PyPI package name for {meta['name']} (e.g. requests or requests==2.31.0)\n\n"
                "Send /cancel to abort.",
                reply_markup=_kb_pkg_menu())
            return True
        if after == 'pkg_npm':
            PENDING[uid] = {'action': 'pkg_npm', 'bot_id': bid}
            MENU[uid] = 'pkg_menu'
            _safe_reply(message,
                f"🟠 Send NPM package name for {meta['name']} (e.g. axios)\n\nSend /cancel to abort.",
                reply_markup=_kb_pkg_menu())
            return True
        if after == '_env_attach':
            content = _pending_env_temp.pop(uid, None)
            if content is None:
                MENU[uid] = 'main'
                _safe_reply(message, "❌ Upload expired. Send .env again.",
                            reply_markup=_kb_main(uid))
                return True
            text = content.decode("utf-8", errors="ignore")
            if _SCANNER_OK:
                audit = scanner.audit_env_content(text)
                if audit["errors"]:
                    _safe_reply(message, "❌ Invalid .env:\n" + "\n".join(audit["errors"][:5]),
                                reply_markup=_kb_env_menu())
                    MENU[uid] = 'env_menu'
                    return True
                new_tokens = audit["tokens"]
            else:
                new_tokens = []
            folder = get_bot_folder(meta['user_id'], bid)
            conflicts = _check_token_conflicts(uid, bid, folder,
                                               extra_tokens=new_tokens, check_running=True)
            if conflicts:
                _safe_reply(message, "🚫 Token conflict:\n" + "\n".join(conflicts[:3]),
                            reply_markup=_kb_env_menu())
                MENU[uid] = 'env_menu'
                return True
            with open(os.path.join(folder, ".env"), "wb") as f:
                f.write(content)
            _register_bot_tokens(uid, bid, folder, extra_tokens=new_tokens)
            MENU[uid] = 'env_menu'
            _safe_reply(message, "✅ .env applied & validated.",
                        reply_markup=_kb_env_menu())
            return True
        return True
    CTX[uid] = {'bot_id': bid}
    MENU[uid] = 'bot_actions'
    card = _render_bot_card(meta['user_id'], meta)
    _safe_reply(message, card, reply_markup=_kb_bot_actions(bid))
    return True


def _handle_bot_action(message, txt):
    uid = message.from_user.id
    ctx = CTX.get(uid, {})
    bid = ctx.get('bot_id')
    meta = get_bot_meta(bid) if bid else None
    if not meta or (meta['user_id'] != uid and not _is_admin(uid)):
        MENU[uid] = 'main'
        _safe_reply(message, "❌ Bot not found.", reply_markup=_kb_main(uid))
        return True

    PENDING.pop(uid, None)

    if txt == "🔙 Back to Bots":
        _show_my_bots(message)
        return True
    if txt in ("▶️ Start", "▶ Start"):
        ok, msg = start_bot(bid, notify_uid=uid)
        _safe_send(uid, f"🚀 {msg}", viewer_id=uid)
        CTX[uid] = {'bot_id': bid}
        MENU[uid] = 'bot_actions'
        _safe_reply(message, _render_bot_card(meta['user_id'], meta),
                    reply_markup=_kb_bot_actions(bid))
        return True
    if txt in ("⏹️ Stop", "⏹ Stop"):
        stop_bot(bid, manual=True)
        _safe_send(uid, "⏹️ Stopped.", viewer_id=uid)
        CTX[uid] = {'bot_id': bid}
        MENU[uid] = 'bot_actions'
        _safe_reply(message, _render_bot_card(meta['user_id'], meta),
                    reply_markup=_kb_bot_actions(bid))
        return True
    if txt == "🔄 Restart":
        stop_bot(bid, manual=False)
        time.sleep(0.5)
        ok, msg = start_bot(bid, notify_uid=uid)
        _safe_send(uid, f"🔄 {msg}", viewer_id=uid)
        CTX[uid] = {'bot_id': bid}
        MENU[uid] = 'bot_actions'
        _safe_reply(message, _render_bot_card(meta['user_id'], meta),
                    reply_markup=_kb_bot_actions(bid))
        return True
    if txt == "📡 Logs":
        MENU[uid] = 'bot_logs'
        CTX[uid] = {'bot_id': bid}
        _safe_reply(message, _render_logs_panel(meta['user_id'], meta),
                    reply_markup=_kb_logs_menu())
        return True
    if txt == "🔎 Inspect":
        _safe_reply(message, _render_inspect_panel(meta['user_id'], meta),
                    reply_markup=_kb_bot_actions(bid))
        return True
    if txt == "⏰ Schedule":
        MENU[uid] = 'bot_schedule'
        CTX[uid] = {'bot_id': bid}
        txt2 = (f"⏰ Auto/Schedule — {meta['name']}\n\n"
                f"♻️ Auto-Restart : {'ON' if meta.get('auto_restart') else 'OFF'}\n"
                f"🕒 Daily Restart: {meta.get('restart_time') or 'Not set'}")
        _safe_reply(message, txt2, reply_markup=_kb_schedule_menu(bid))
        return True
    if txt in ("♻️ Clone", "♻ Clone"):
        if len(get_user_bots(uid)) >= get_user_bot_limit(uid):
            _safe_reply(message, "⚠ Bot limit reached.", reply_markup=_kb_bot_actions(bid))
            return True
        src = get_bot_folder(meta['user_id'], bid)
        new_id = generate_bot_id()
        dst = get_bot_folder(uid, new_id)

        def _ignore(dirpath, names):
            return [n for n in names
                    if n in ('.tmp', '__pycache__', 'node_modules', '.git', '.env')
                    or n == 'bot.log' or n.startswith('bot.log.')]

        try:
            shutil.copytree(src, dst, ignore=_ignore)
        except Exception as e:
            shutil.rmtree(dst, ignore_errors=True)
            _safe_reply(message, f"❌ Clone failed: {e}", reply_markup=_kb_bot_actions(bid))
            return True
        new_meta = _create_bot_record(uid, f"{meta['name']}-copy", new_id,
                                      dst, meta['main_file'], meta['kind'])
        CTX[uid] = {'bot_id': new_id}
        MENU[uid] = 'bot_actions'
        _safe_reply(message,
            f"♻️ Cloned as {new_meta['name']} ({new_id}).\n"
            "ℹ .env not copied for token safety — set a different token before starting.",
            reply_markup=_kb_bot_actions(new_id))
        return True
    if txt in ("⬇️ Export", "⬇ Export"):
        folder = get_bot_folder(meta['user_id'], bid)
        tmp_zip = os.path.join(tempfile.gettempdir(), f"nova_{bid}_{int(time.time())}.zip")
        try:
            with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, dirs, files in os.walk(folder):
                    dirs[:] = [d for d in dirs
                               if d not in ('.tmp', '__pycache__', 'node_modules', '.git')]
                    for fn in files:
                        if fn == '.env' or fn == 'bot.log' or fn.startswith('bot.log.'):
                            continue
                        full = os.path.join(root, fn)
                        arc = os.path.relpath(full, folder)
                        zf.write(full, arc)
            with open(tmp_zip, "rb") as f:
                bot.send_document(uid, f,
                    caption=f"⬇️ Export — {meta['name']} ({bid})\n(.env excluded for security)")
        except Exception as e:
            _safe_send(uid, f"❌ Export error: {e}", viewer_id=uid)
        finally:
            try:
                os.remove(tmp_zip)
            except Exception:
                pass
        _safe_reply(message, "✅ Export sent.", reply_markup=_kb_bot_actions(bid))
        return True
    if txt in ("🛠️ Set Command", "🛠 Set Command"):
        PENDING[uid] = {'action': 'bot_setcmd', 'bot_id': bid}
        MENU[uid] = 'bot_actions'
        _safe_reply(message,
            f"🛠️ Send custom start command for {meta['name']} ({bid})\n"
            "Example: python3 main.py --flag\n\nSend /cancel to abort.",
            reply_markup=_kb_bot_actions(bid))
        return True
    if txt == "🔄 Reset Command":
        if _reset_custom_cmd(bid):
            _audit_log(uid, "resetcmd", f"bot={bid}")
            _safe_reply(message, f"✅ Reset command to default for {bid}.",
                        reply_markup=_kb_bot_actions(bid))
        else:
            _safe_reply(message, "ℹ No custom command was set.",
                        reply_markup=_kb_bot_actions(bid))
        return True
    if txt in ("☠️ Delete", "☠ Delete"):
        MENU[uid] = 'bot_delete_confirm'
        CTX[uid] = {'bot_id': bid}
        _safe_reply(message,
            f"⚠ Permanently delete {meta['name']} ({bid}) and all its files?",
            reply_markup=_kb_bot_delete_confirm())
        return True
    return False


def _handle_bot_logs(message, txt):
    uid = message.from_user.id
    ctx = CTX.get(uid, {})
    bid = ctx.get('bot_id')
    meta = get_bot_meta(bid) if bid else None
    if not meta:
        MENU[uid] = 'main'
        _safe_reply(message, "❌ Bot not found.", reply_markup=_kb_main(uid))
        return True
    PENDING.pop(uid, None)
    if txt == "🔙 Back to Bot":
        CTX[uid] = {'bot_id': bid}
        MENU[uid] = 'bot_actions'
        _safe_reply(message, _render_bot_card(meta['user_id'], meta),
                    reply_markup=_kb_bot_actions(bid))
        return True
    if txt == "🔄 Refresh":
        _safe_reply(message, _render_logs_panel(meta['user_id'], meta),
                    reply_markup=_kb_logs_menu())
        return True
    if txt in ("⬇️ Download", "⬇ Download"):
        lp = os.path.join(get_bot_folder(meta['user_id'], bid), "bot.log")
        if not os.path.exists(lp):
            _safe_reply(message, "ℹ No log file.", reply_markup=_kb_logs_menu())
            return True
        try:
            with open(lp, "rb") as f:
                bot.send_document(uid, f, caption=f"📜 Log — {meta['name']} ({bid})")
        except Exception as e:
            _safe_send(uid, f"❌ {e}", viewer_id=uid)
        return True
    return False


def _handle_bot_schedule(message, txt):
    uid = message.from_user.id
    ctx = CTX.get(uid, {})
    bid = ctx.get('bot_id')
    meta = get_bot_meta(bid) if bid else None
    if not meta:
        MENU[uid] = 'main'
        _safe_reply(message, "❌ Bot not found.", reply_markup=_kb_main(uid))
        return True
    PENDING.pop(uid, None)
    if txt == "🔙 Back to Bot":
        CTX[uid] = {'bot_id': bid}
        MENU[uid] = 'bot_actions'
        _safe_reply(message, _render_bot_card(meta['user_id'], meta),
                    reply_markup=_kb_bot_actions(bid))
        return True
    if txt in ("♻️ Toggle Auto", "♻ Toggle Auto"):
        new_val = not meta.get('auto_restart', True)
        meta['auto_restart'] = new_val
        db_update_bot_field(bid, 'auto_restart', 1 if new_val else 0)
        if new_val and is_bot_running(bid):
            _ensure_supervisor(bid)
        _safe_reply(message,
            f"♻️ Auto-Restart now {'ON' if new_val else 'OFF'}.",
            reply_markup=_kb_schedule_menu(bid))
        return True
    if txt == "🕒 Set Time":
        PENDING[uid] = {'action': 'sched_set', 'bot_id': bid}
        MENU[uid] = 'bot_schedule'
        _safe_reply(message,
            "Send daily restart time in UTC HH:MM (e.g. 04:00)\n\nSend /cancel to abort.",
            reply_markup=_kb_schedule_menu(bid))
        return True
    if txt == "🧹 Clear Schedule":
        meta['restart_time'] = None
        db_update_bot_field(bid, 'restart_time', None)
        _safe_reply(message, "🧹 Schedule cleared.", reply_markup=_kb_schedule_menu(bid))
        return True
    return False


def _handle_bot_delete_confirm(message, txt):
    uid = message.from_user.id
    ctx = CTX.get(uid, {})
    bid = ctx.get('bot_id')
    meta = get_bot_meta(bid) if bid else None
    if not meta:
        MENU[uid] = 'main'
        _safe_reply(message, "❌ Already deleted.", reply_markup=_kb_main(uid))
        return True
    if txt == "✖ Cancel":
        CTX[uid] = {'bot_id': bid}
        MENU[uid] = 'bot_actions'
        _safe_reply(message, "Cancelled.", reply_markup=_kb_bot_actions(bid))
        return True
    if txt == "✅ Yes, Delete":
        stop_bot(bid, manual=True)
        _unregister_bot_tokens(bid)
        folder = get_bot_folder(meta['user_id'], bid)
        shutil.rmtree(folder, ignore_errors=True)
        db_delete_bot(bid)
        _reset_flow(uid)
        MENU[uid] = 'main'
        _safe_reply(message, f"🗑️ Deleted {meta['name']} ({bid}).",
                    reply_markup=_kb_main(uid))
        return True
    return False


# ── ENV flows ──────────────────────────────────────────────────
def _show_env_menu(message):
    uid = message.from_user.id
    _reset_flow(uid)
    MENU[uid] = 'env_menu'
    _safe_reply(message,
        "🔐 ENV Manager\n\n"
        "Pick an action:\n"
        "• ➕ Add ENV — set KEY=VALUE\n"
        "• 🗑️ Delete ENV — remove a key\n"
        "• 📋 Show ENV — inspect masked values\n"
        "• ⬆️ Upload .env — send file\n"
        "• 🧹 Wipe ENV — clear all keys",
        reply_markup=_kb_env_menu())


def _handle_env_menu(message, txt):
    uid = message.from_user.id
    PENDING.pop(uid, None)
    if txt == "➕ Add ENV":
        kb, ok = _kb_bot_select(uid)
        if not ok:
            MENU[uid] = 'main'
            _safe_reply(message, "⚠ No bots. Upload one first.", reply_markup=_kb_main(uid))
            return True
        CTX[uid] = {'after_select': 'set_env'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "➕ Add ENV — choose a bot:", reply_markup=kb)
        return True
    if txt in ("🗑️ Delete ENV", "🗑 Delete ENV"):
        kb, ok = _kb_bot_select(uid)
        if not ok:
            MENU[uid] = 'main'
            _safe_reply(message, "⚠ No bots.", reply_markup=_kb_main(uid))
            return True
        CTX[uid] = {'after_select': 'del_env'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "🗑️ Delete ENV — choose a bot:", reply_markup=kb)
        return True
    if txt == "📋 Show ENV":
        kb, ok = _kb_bot_select(uid)
        if not ok:
            MENU[uid] = 'main'
            _safe_reply(message, "⚠ No bots.", reply_markup=_kb_main(uid))
            return True
        CTX[uid] = {'after_select': 'show_env'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "📋 Show ENV — choose a bot:", reply_markup=kb)
        return True
    if txt in ("⬆️ Upload .env", "⬆ Upload .env"):
        kb, ok = _kb_bot_select(uid)
        if not ok:
            MENU[uid] = 'main'
            _safe_reply(message, "⚠ No bots.", reply_markup=_kb_main(uid))
            return True
        CTX[uid] = {'after_select': 'upload_env'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "⬆️ Upload .env — choose a bot:", reply_markup=kb)
        return True
    if txt == "🧹 Wipe ENV":
        kb, ok = _kb_bot_select(uid)
        if not ok:
            MENU[uid] = 'main'
            _safe_reply(message, "⚠ No bots.", reply_markup=_kb_main(uid))
            return True
        CTX[uid] = {'after_select': 'wipe_env'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "🧹 Wipe ENV — choose a bot:", reply_markup=kb)
        return True
    return False


def _handle_env_del_keys(message, txt):
    uid = message.from_user.id
    ctx = CTX.get(uid, {})
    bid = ctx.get('bot_id')
    meta = get_bot_meta(bid) if bid else None
    if not meta:
        MENU[uid] = 'main'
        _safe_reply(message, "❌ Bot not found.", reply_markup=_kb_main(uid))
        return True
    PENDING.pop(uid, None)
    if txt == "🔙 Back to ENV":
        _show_env_menu(message)
        return True
    if txt.startswith("🗑️ ") or txt.startswith("🗑 "):
        key = txt[2:].strip() if txt.startswith("🗑 ") else txt[2:].strip()
        folder = get_bot_folder(meta['user_id'], bid)
        env_path = os.path.join(folder, ".env")
        vals = read_env_file(env_path)
        if key in vals:
            del vals[key]
            write_env_file(env_path, vals)
            _register_bot_tokens(meta['user_id'], bid, folder)
            _safe_send(uid, f"✅ Removed {key}.", viewer_id=uid)
        else:
            _safe_send(uid, "ℹ Key not found.", viewer_id=uid)
        vals = read_env_file(env_path)
        if not vals:
            CTX.pop(uid, None)
            MENU[uid] = 'env_menu'
            _safe_reply(message, "No keys left. Back to ENV Manager.",
                        reply_markup=_kb_env_menu())
        else:
            _safe_reply(message, "Select another key to delete:",
                        reply_markup=_kb_env_del_keys(list(vals.keys())))
        return True
    return False


def _handle_env_wipe_confirm(message, txt):
    uid = message.from_user.id
    ctx = CTX.get(uid, {})
    bid = ctx.get('bot_id')
    meta = get_bot_meta(bid) if bid else None
    if not meta:
        MENU[uid] = 'main'
        _safe_reply(message, "❌ Bot not found.", reply_markup=_kb_main(uid))
        return True
    if txt == "✖ Cancel":
        _show_env_menu(message)
        return True
    if txt == "✅ Yes, Wipe":
        folder = get_bot_folder(meta['user_id'], bid)
        env_path = os.path.join(folder, ".env")
        if os.path.exists(env_path):
            os.remove(env_path)
        _unregister_bot_tokens(bid)
        _register_bot_tokens(meta['user_id'], bid, folder)
        _reset_flow(uid)
        MENU[uid] = 'env_menu'
        _safe_reply(message, "🧹 .env wiped.", reply_markup=_kb_env_menu())
        return True
    return False


# ── Packages flow ──────────────────────────────────────────────
def _show_pkg_menu(message):
    uid = message.from_user.id
    _reset_flow(uid)
    MENU[uid] = 'pkg_menu'
    _safe_reply(message,
        "📦 Package Center\n\n"
        "🛡 Security: PyPI JSON audit + wheel-only install + npm --ignore-scripts\n\n"
        "Pick an action from the keyboard.",
        reply_markup=_kb_pkg_menu())


def _handle_pkg_menu(message, txt):
    uid = message.from_user.id
    PENDING.pop(uid, None)
    if txt == "🐍 Install PyPI":
        kb, ok = _kb_bot_select(uid)
        if not ok:
            MENU[uid] = 'main'
            _safe_reply(message, "⚠ No bots.", reply_markup=_kb_main(uid))
            return True
        CTX[uid] = {'after_select': 'pkg_pip'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "🐍 Install PyPI — choose a bot:", reply_markup=kb)
        return True
    if txt == "🟠 Install NPM":
        kb, ok = _kb_bot_select(uid)
        if not ok:
            MENU[uid] = 'main'
            _safe_reply(message, "⚠ No bots.", reply_markup=_kb_main(uid))
            return True
        CTX[uid] = {'after_select': 'pkg_npm'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "🟠 Install NPM — choose a bot:", reply_markup=kb)
        return True
    return False


# ── Pending text handler ───────────────────────────────────────
def _handle_pending_text(message, txt):
    uid = message.from_user.id
    p = PENDING[uid]
    action = p['action']
    bid = p.get('bot_id')
    meta = get_bot_meta(bid) if bid else None

    if action == 'set_env':
        PENDING.pop(uid, None)
        if not meta:
            _safe_reply(message, "❌ Invalid bot.", reply_markup=_kb_env_menu())
            return
        ok, msg = _apply_env_kv(uid, bid, txt)
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception:
            pass
        _safe_send(uid, msg, viewer_id=uid)
        if ok:
            card, _ = _render_env_panel(uid, meta)
            _safe_send(uid, card, reply_markup=_kb_env_menu(), viewer_id=uid)
        return

    if action == 'pkg_pip':
        PENDING.pop(uid, None)
        if not meta:
            _safe_reply(message, "❌ Invalid bot.", reply_markup=_kb_pkg_menu())
            return
        _safe_reply(message, f"🔍 Auditing {txt}...", reply_markup=_kb_pkg_menu())
        ok, msg = install_pip_for_bot(uid, bid, txt, viewer_id=uid)
        _safe_reply(message, msg, reply_markup=_kb_pkg_menu())
        return

    if action == 'pkg_npm':
        PENDING.pop(uid, None)
        if not meta:
            _safe_reply(message, "❌ Invalid bot.", reply_markup=_kb_pkg_menu())
            return
        _safe_reply(message, f"🔍 Auditing npm {txt}...", reply_markup=_kb_pkg_menu())
        ok, msg = install_npm_for_bot(uid, bid, txt)
        _safe_reply(message, msg, reply_markup=_kb_pkg_menu())
        return

    if action == 'sched_set':
        PENDING.pop(uid, None)
        if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', txt):
            _safe_reply(message, "❌ Format must be HH:MM UTC (e.g. 04:00).",
                        reply_markup=_kb_schedule_menu(bid) if bid else _kb_main(uid))
            return
        if meta:
            meta['restart_time'] = txt
            db_update_bot_field(bid, 'restart_time', txt)
            _safe_reply(message, f"✅ Daily restart set to {txt} UTC.",
                        reply_markup=_kb_schedule_menu(bid))
        return

    if action == 'bot_setcmd':
        PENDING.pop(uid, None)
        if not meta:
            _safe_reply(message, "❌ Invalid bot.", reply_markup=_kb_main(uid))
            return
        try:
            parts = shlex.split(txt)
        except Exception:
            _safe_reply(message, "❌ Syntax error.", reply_markup=_kb_bot_actions(bid))
            return
        if not parts or os.path.basename(parts[0]) not in {'python', 'python3', 'node'}:
            _safe_reply(message, "❌ Command must start with python, python3, or node.",
                        reply_markup=_kb_bot_actions(bid))
            return
        for part in parts:
            for bad in [';', '&&', '||', '|', '`', '$(', '>', '<']:
                if bad in part:
                    _safe_reply(message, f"❌ Dangerous token {bad} blocked.",
                                reply_markup=_kb_bot_actions(bid))
                    return
        if len(parts) >= 2:
            folder = get_bot_folder(meta['user_id'], bid)
            script = parts[1]
            script_path = os.path.abspath(os.path.join(folder, script))
            if not script_path.startswith(os.path.abspath(folder)) or not os.path.exists(script_path):
                _safe_reply(message, f"❌ Script not found inside bot folder: {script}",
                            reply_markup=_kb_bot_actions(bid))
                return
        _set_custom_cmd(bid, parts)
        _audit_log(uid, "setcmd", f"bot={bid} cmd={txt[:100]}")
        _safe_reply(message, f"✅ Custom start command saved for {bid}:\n{txt}",
                    reply_markup=_kb_bot_actions(bid))
        return

    if action == 'ban_user':
        PENDING.pop(uid, None)
        _admin_do_ban(message, txt)
        return

    if action == 'unban_user':
        PENDING.pop(uid, None)
        _admin_do_unban(message, txt)
        return

    if action == 'broadcast':
        PENDING.pop(uid, None)
        _admin_do_broadcast(message, txt)
        return

    if action == 'terminal':
        PENDING.pop(uid, None)
        _admin_do_terminal(message, txt)
        return

    PENDING.pop(uid, None)


def _apply_env_kv(uid, bot_id, kv_text):
    if '=' not in kv_text:
        return False, "❌ Format must be KEY=VALUE"
    key, _, val = kv_text.partition('=')
    key = key.strip()
    val = val.strip().strip('"').strip("'")
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$', key):
        return False, "❌ Invalid env key name."
    if _SCANNER_OK and scanner._is_blocked_env_key(key):
        return False, f"🚫 Key {key} is reserved/blocked."
    folder = get_bot_folder(uid, bot_id)
    existing = read_env_file(os.path.join(folder, ".env"))
    existing[key] = val
    extra_tokens = []
    if _SCANNER_OK:
        extra_tokens = scanner.extract_tokens(val)
        if val == TOKEN:
            return False, "🚫 Host bot token cannot be assigned to a hosted bot."
    if val.strip():
        conflicts = _check_token_conflicts(uid, bot_id, folder,
                                           extra_tokens=extra_tokens, check_running=True)
        if conflicts:
            return False, "🚫 Token conflict:\n" + "\n".join(conflicts[:3])
    write_env_file(os.path.join(folder, ".env"), existing)
    _register_bot_tokens(uid, bot_id, folder, extra_tokens=extra_tokens)
    return True, f"✅ Saved {key} to .env (value masked). Restart bot to apply."


# ── Admin Control System ───────────────────────────────────────
def _show_admin_menu(message):
    uid = message.from_user.id
    if not _is_admin(uid):
        return
    _reset_flow(uid)
    MENU[uid] = 'admin_menu'
    bans = _load_bans()
    total_bots = sum(len(v) for v in user_bots_cache.values())
    running_cnt = sum(1 for bid in running_bots if is_bot_running(bid))
    txt = (
        "╭─「 👑 ADMIN CONTROL 」\n"
        f"│ 👥 Users      : {len(active_users)}\n"
        f"│ 🤖 Total Bots : {total_bots}\n"
        f"│ 🟢 Running    : {running_cnt}\n"
        f"│ 🛡️ Killswitch : {'ON' if _killswitch_on() else 'OFF'}\n"
        f"│ 🚫 Banned     : {len(bans)}\n"
        "╰──────────────────────\n\n"
        "Pick an action from the keyboard below."
    )
    _safe_reply(message, txt, reply_markup=_kb_admin_menu())


def _handle_admin_menu(message, txt):
    uid = message.from_user.id
    if not _is_admin(uid):
        return False
    PENDING.pop(uid, None)

    if txt in ("♻️ Restart All", "♻ Restart All"):
        cnt = 0
        for bid in list(running_bots.keys()):
            stop_bot(bid, manual=False)
            time.sleep(0.2)
            ok, _ = start_bot(bid)
            if ok:
                cnt += 1
        _audit_log(uid, "restartall", f"count={cnt}")
        _safe_reply(message, f"♻️ Restarted {cnt} bots.", reply_markup=_kb_admin_menu())
        return True

    if txt == "🧹 Clear Logs":
        cleared = 0
        for uid_dir in os.listdir(UPLOAD_ROOT):
            root = os.path.join(UPLOAD_ROOT, uid_dir)
            if not os.path.isdir(root):
                continue
            for bdir in os.listdir(root):
                bpath = os.path.join(root, bdir)
                if not os.path.isdir(bpath):
                    continue
                for fn in os.listdir(bpath):
                    if fn == "bot.log" or fn.startswith("bot.log."):
                        try:
                            os.remove(os.path.join(bpath, fn))
                            cleared += 1
                        except Exception:
                            pass
        _audit_log(uid, "clearlogs", f"files={cleared}")
        _safe_reply(message, f"🧹 Cleared {cleared} log files.", reply_markup=_kb_admin_menu())
        return True

    if txt in ("🛡️ Killswitch", "🛡 Killswitch"):
        if _killswitch_on():
            try:
                os.remove(KILLSWITCH_FILE)
            except Exception:
                pass
            _audit_log(uid, "killswitch", "OFF")
            _safe_reply(message, "🟢 Killswitch OFF — normal access restored.",
                        reply_markup=_kb_admin_menu())
        else:
            with open(KILLSWITCH_FILE, "w") as f:
                f.write(datetime.now(timezone.utc).isoformat())
            _audit_log(uid, "killswitch", "ON")
            _safe_reply(message, "🔴 Killswitch ON — non-admins blocked.",
                        reply_markup=_kb_admin_menu())
        return True

    if txt == "📋 Ban List":
        bans = _load_bans()
        if not bans:
            _safe_reply(message, "ℹ No banned users.", reply_markup=_kb_admin_menu())
        else:
            lines = [f"🚫 Banned Users ({len(bans)}):", ""]
            for uid_str, info in list(bans.items())[:30]:
                reason = info.get('reason', '?')
                by = info.get('by', '?')
                lines.append(f"• {uid_str} — {reason} (by {by})")
            if len(bans) > 30:
                lines.append(f"... +{len(bans) - 30} more")
            _safe_reply(message, "\n".join(lines), reply_markup=_kb_admin_menu())
        return True

    if txt == "🔨 Ban User":
        PENDING[uid] = {'action': 'ban_user'}
        _safe_reply(message, "Send: UID reason (e.g. 123456789 spam)\n\n/cancel to abort.",
                    reply_markup=_kb_admin_menu())
        return True

    if txt == "✅ Unban User":
        PENDING[uid] = {'action': 'unban_user'}
        _safe_reply(message, "Send UID to unban.\n\n/cancel to abort.",
                    reply_markup=_kb_admin_menu())
        return True

    if txt == "📢 Broadcast":
        PENDING[uid] = {'action': 'broadcast'}
        _safe_reply(message, "Send the broadcast text.\n\n/cancel to abort.",
                    reply_markup=_kb_admin_menu())
        return True

    if txt in ("🖥️ Terminal", "🖥 Terminal"):
        PENDING[uid] = {'action': 'terminal'}
        _safe_reply(message, "Send shell command.\n\n/cancel to abort.",
                    reply_markup=_kb_admin_menu())
        return True

    if txt == "📊 System Stats":
        total_bots = sum(len(v) for v in user_bots_cache.values())
        running_cnt = sum(1 for bid in running_bots if is_bot_running(bid))
        txt2 = (
            "📊 SYSTEM TELEMETRY\n\n"
            f"👥 Users : {len(active_users)}\n"
            f"🤖 Bots  : {total_bots}\n"
            f"🟢 Active: {running_cnt}\n"
            f"🔒 Locked: {'Yes' if bot_locked else 'No'}\n"
            f"🛡️ Switch: {'ON' if _killswitch_on() else 'OFF'}\n"
            f"🚫 Banned: {len(_load_bans())}"
        )
        _safe_reply(message, txt2, reply_markup=_kb_admin_menu())
        return True

    return False


def _admin_do_ban(message, txt):
    uid = message.from_user.id
    if not _is_admin(uid):
        return
    parts = txt.split(maxsplit=1)
    try:
        t = int(parts[0])
    except Exception:
        _safe_reply(message, "❌ Invalid ID.", reply_markup=_kb_admin_menu())
        return
    reason = parts[1] if len(parts) > 1 else "No reason"
    bans = _load_bans()
    bans[str(t)] = {"reason": reason, "by": uid}
    _save_bans(bans)
    _audit_log(uid, "ban", f"target={t} reason={reason[:60]}")
    _safe_reply(message, f"🔨 Banned {t} — {reason}", reply_markup=_kb_admin_menu())


def _admin_do_unban(message, txt):
    uid = message.from_user.id
    if not _is_admin(uid):
        return
    try:
        t = int(txt.strip())
    except Exception:
        _safe_reply(message, "❌ Invalid ID.", reply_markup=_kb_admin_menu())
        return
    bans = _load_bans()
    if str(t) in bans:
        del bans[str(t)]
        _save_bans(bans)
        _audit_log(uid, "unban", f"target={t}")
        _safe_reply(message, f"✅ Unbanned {t}.", reply_markup=_kb_admin_menu())
    else:
        _safe_reply(message, "ℹ Not banned.", reply_markup=_kb_admin_menu())


def _admin_do_broadcast(message, txt):
    uid = message.from_user.id
    if not _is_admin(uid):
        return
    sent = 0
    for u in list(active_users):
        try:
            _safe_send(u, f"📢 Broadcast:\n\n{txt}", viewer_id=u)
            sent += 1
        except Exception:
            pass
    _audit_log(uid, "broadcast", f"sent={sent} text={txt[:60]}")
    _safe_reply(message, f"📢 Sent to {sent} users.", reply_markup=_kb_admin_menu())


def _admin_do_terminal(message, txt):
    uid = message.from_user.id
    if not _is_admin(uid):
        return
    BAD = [r'\brm\s+-[a-zA-Z]*r[a-zA-Z]*f', r'\bdd\s+.*if=', r'\bmkfs\.',
           r'>\s*/dev/', r'\bchmod\s+.*777', r'\bchown\s+', r'\bkillall\b',
           r'\bshutdown\b', r'\breboot\b', r'\bpoweroff\b', r'\bhalt\b',
           r'\bsudo\b', r'\bpasswd\b', r'\bsu\s', r'\bcrontab\b',
           r'\biptables\b', r'\bsystemctl\b',
           r'\b(?:curl|wget).*\|\s*(?:sh|bash)\b']
    for pat in BAD:
        if re.search(pat, txt):
            _safe_reply(message, "🚫 Dangerous command blocked.", reply_markup=_kb_admin_menu())
            return
    _audit_log(uid, "terminal", f"cmd={txt[:100]}")
    _safe_reply(message, "⏳ Executing...")
    try:
        r = subprocess.run(txt, shell=True, capture_output=True, text=True, timeout=20)
        out = (r.stdout or "") + (r.stderr or "") or "(no output)"
        for i in range(0, len(out), 3800):
            _safe_reply(message, f"{out[i:i + 3800]}\nExit: {r.returncode}",
                        reply_markup=_kb_admin_menu())
    except subprocess.TimeoutExpired:
        _safe_reply(message, "⏱ Timeout (20s).", reply_markup=_kb_admin_menu())
    except Exception as e:
        _safe_reply(message, f"❌ {e}", reply_markup=_kb_admin_menu())


# ── Document Handler ───────────────────────────────────────────
@bot.message_handler(content_types=['document'])
def handle_document(message):
    uid = message.from_user.id
    if _is_banned(uid):
        _safe_reply(message, "🚫 You are banned.")
        return
    if _killswitch_on() and not _is_admin(uid):
        _safe_reply(message, "🔴 System killswitch active.")
        return
    if not _rate_ok(uid):
        _safe_reply(message, "⏳ Rate limit exceeded.")
        return
    doc = message.document
    if not doc or not doc.file_name:
        return
    if doc.file_size > 20 * 1024 * 1024:
        _safe_reply(message, "⚠ File > 20 MB rejected.")
        return
    fname = doc.file_name

    # .env upload flow from ENV Manager
    if uid in PENDING and PENDING[uid].get("action") == "upload_env":
        bot_id = PENDING[uid]["bot_id"]
        meta = get_bot_meta(bot_id)
        if not meta or meta["user_id"] != uid:
            PENDING.pop(uid, None)
            _safe_reply(message, "❌ Invalid bot.")
            return
        if not (fname == ".env" or fname.endswith(".env")):
            _safe_reply(message, "⚠ Please send a .env file, or /cancel.")
            return
        fi = bot.get_file(doc.file_id)
        content = bot.download_file(fi.file_path)
        if len(content) > 50 * 1024:
            _safe_reply(message, "⚠ .env too large.")
            return
        text = content.decode("utf-8", errors="ignore")
        if _SCANNER_OK:
            audit = scanner.audit_env_content(text)
            if audit["errors"]:
                _safe_reply(message, "❌ Invalid .env:\n" + "\n".join(audit["errors"][:5]))
                return
            new_tokens = audit["tokens"]
        else:
            new_tokens = []
        folder = get_bot_folder(uid, bot_id)
        conflicts = _check_token_conflicts(uid, bot_id, folder,
                                           extra_tokens=new_tokens, check_running=True)
        if conflicts:
            _safe_reply(message, "🚫 Token conflict:\n" + "\n".join(conflicts[:3]))
            return
        with open(os.path.join(folder, ".env"), "wb") as f:
            f.write(content)
        _register_bot_tokens(uid, bot_id, folder, extra_tokens=new_tokens)
        PENDING.pop(uid, None)
        card, _ = _render_env_panel(uid, meta)
        MENU[uid] = 'env_menu'
        _safe_reply(message, "✅ .env uploaded & validated.\n\n" + card,
                    reply_markup=_kb_env_menu())
        return

    try:
        fi = bot.get_file(doc.file_id)
        content = bot.download_file(fi.file_path)
    except Exception as e:
        _safe_reply(message, f"❌ Download failed: {e}")
        return

    low = fname.lower()
    if fname == ".env" or low.endswith(".env"):
        bots = get_user_bots(uid)
        if not bots:
            _safe_reply(message, "⚠ Upload a bot first, then attach its .env.")
            return
        _pending_env_temp[uid] = content
        _reset_flow(uid)
        kb, _ = _kb_bot_select(uid)
        CTX[uid] = {'after_select': '_env_attach'}
        MENU[uid] = 'select_bot'
        _safe_reply(message, "🎯 Select target bot for this .env:", reply_markup=kb)
        return

    if low.endswith('.zip'):
        ingest_zip(message, fname, content)
    elif low.endswith('.py') or low.endswith('.js'):
        ingest_single_file(message, os.path.basename(fname), content)
    else:
        _safe_reply(message, "⚠ Only .py, .js, .zip, .env allowed.")


# ── Telegram Command Menu Registration ─────────────────────────
def set_bot_commands():
    commands = [
        BotCommand("start",    "🏠 Open main menu"),
        BotCommand("help",     "❓ Full manual"),
        BotCommand("list",     "📂 My bots"),
        BotCommand("upload",   "📤 How to deploy"),
        BotCommand("env",      "🔐 ENV manager"),
        BotCommand("packages", "📦 Package center"),
        BotCommand("runall",   "🚀 Start all my bots"),
        BotCommand("stopall",  "⏹️ Stop all my bots"),
        BotCommand("ping",     "⚡ Latency"),
        BotCommand("stats",    "📊 Stats"),
        BotCommand("uptime",   "⏱️ Host uptime"),
        BotCommand("channel",  "📢 Official channel"),
    ]
    try:
        bot.set_my_commands(commands)
        logger.info("✅ Telegram command menu registered")
    except Exception as e:
        logger.warning(f"set_my_commands: {e}")


# ── Commands ───────────────────────────────────────────────────
@bot.message_handler(commands=['start', 'menu'])
def cmd_start(message):
    uid = message.from_user.id
    if _is_banned(uid):
        _safe_reply(message, "🚫 You are banned.")
        return
    add_active_user(uid)
    _reset_flow(uid)
    MENU[uid] = 'main'
    bots = get_user_bots(uid)
    running_cnt = sum(1 for b in bots if is_bot_running(b['bot_id']))
    status = "👑 SUPER OWNER" if uid == OWNER_ID else ("🛡️ ADMIN" if uid in admin_ids else "👤 USER")
    text = (
        "╔════════════════════════╗\n"
        "║  ⚡ NOVA HOSTING ⚡  ║\n"
        "╚════════════════════════╝\n\n"
        f"👋 Greetings, {message.from_user.first_name}\n"
        f"🆔 uid : {uid}\n"
        f"🎖️ Role  : {status}\n"
        f"🤖 Bots  : {len(bots)} total · {running_cnt} active\n\n"
        "▰ Send .py, .js, .zip to deploy\n"
        "▰ Use the keyboard below to navigate\n"
        "▰ Type /help for full manual"
    )
    _safe_reply(message, text, reply_markup=_kb_main(uid))


@bot.message_handler(commands=['help', 'commands'])
def cmd_help(message):
    uid = message.from_user.id
    text = (
        "📖 NOVA HOSTING — Manual\n\n"
        "━━「 📂 Bots 」━━\n"
        "/list — My bots dashboard\n"
        "/env <bot_id> — Manage bot .env\n"
        "/logs <bot_id> — Tail logs\n"
        "/info <bot_id> — Deep inspect\n"
        "/delete <bot_id> — Delete your bot\n"
        "/setcmd <bot_id> <cmd> — Custom start\n"
        "/resetcmd <bot_id> — Reset start cmd\n"
        "/runall — Start all your bots\n"
        "/stopall — Stop all your bots\n\n"
        "━━「 🔐 Env 」━━\n"
        "/setenv <bot_id> KEY=VALUE\n"
        "/delenv <bot_id> KEY\n"
        "/showenv <bot_id>\n\n"
        "━━「 📦 Packages 」━━\n"
        "/install <bot_id> <pkg> — Safe PyPI wheel\n\n"
        "━━「 🛠️ System 」━━\n"
        "/ping · /uptime · /stats\n\n"
        "━━「 🎛️ Keyboard 」━━\n"
        "Every command above is also a button.\n"
        "The bottom keyboard is the main menu.\n"
        "Each button opens its own sub-keyboard.\n"
        "Use 🔙 Back to Menu to return."
    )
    if _is_admin(uid):
        text += (
            "\n━━「 👑 Admin 」━━\n"
            "/terminal <cmd> — Shell (hardened)\n"
            "/restartall — Restart all bots\n"
            "/killswitch — Master switch\n"
            "/ban <id> [reason] / /unban <id>\n"
            "/broadcast — Mass message\n"
            "/clear — Clear log files\n"
        )
    _safe_reply(message, text, reply_markup=_kb_main(uid))


@bot.message_handler(commands=['upload'])
def cmd_upload(message):
    uid = message.from_user.id
    _reset_flow(uid)
    MENU[uid] = 'main'
    _safe_reply(message,
        "📤 Deploy New Bot\n\n"
        "▰ Send a .py or .js file → single-file bot\n"
        "▰ Send a .zip archive → multi-file project\n"
        "▰ Send .env → attach securely to a bot\n\n"
        "🛡️ Every file is scanned for malware & token collisions.",
        reply_markup=_kb_main(uid))


@bot.message_handler(commands=['channel'])
def cmd_channel(message):
    _safe_reply(message, f"📢 Official Channel:\n{UPDATE_CHANNEL}",
                reply_markup=_kb_main(message.from_user.id))


@bot.message_handler(commands=['packages'])
def cmd_packages(message):
    _show_pkg_menu(message)


@bot.message_handler(commands=['list', 'bots'])
def cmd_list(message):
    _show_my_bots(message)


@bot.message_handler(commands=['env'])
def cmd_env(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _show_env_menu(message)
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Bot not found or not yours.", reply_markup=_kb_main(uid))
        return
    card, _ = _render_env_panel(uid, meta)
    _reset_flow(uid)
    CTX[uid] = {'bot_id': bid}
    MENU[uid] = 'env_menu'
    _safe_reply(message, card, reply_markup=_kb_env_menu())


@bot.message_handler(commands=['setenv'])
def cmd_setenv(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3 or '=' not in args[2]:
        _safe_reply(message, "⚙ /setenv <bot_id> KEY=VALUE", reply_markup=_kb_main(uid))
        return
    bid, kv = args[1], args[2]
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.", reply_markup=_kb_main(uid))
        return
    ok, msg = _apply_env_kv(uid, bid, kv)
    _safe_reply(message, msg, reply_markup=_kb_main(uid))


@bot.message_handler(commands=['delenv'])
def cmd_delenv(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(message, "⚙ /delenv <bot_id> <KEY>", reply_markup=_kb_main(uid))
        return
    bid, key = args[1], args[2].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.", reply_markup=_kb_main(uid))
        return
    folder = get_bot_folder(uid, bid)
    env_path = os.path.join(folder, ".env")
    vals = read_env_file(env_path)
    if key not in vals:
        _safe_reply(message, f"ℹ {key} not found.", reply_markup=_kb_main(uid))
        return
    del vals[key]
    write_env_file(env_path, vals)
    _safe_reply(message, f"✅ Removed {key} from .env.", reply_markup=_kb_main(uid))


@bot.message_handler(commands=['showenv'])
def cmd_showenv(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙ /showenv <bot_id>", reply_markup=_kb_main(uid))
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.", reply_markup=_kb_main(uid))
        return
    card, _ = _render_env_panel(uid, meta)
    _reset_flow(uid)
    CTX[uid] = {'bot_id': bid}
    MENU[uid] = 'env_menu'
    _safe_reply(message, card, reply_markup=_kb_env_menu())


@bot.message_handler(commands=['logs', 'live'])
def cmd_logs(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙ /logs <bot_id>", reply_markup=_kb_main(uid))
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or (meta['user_id'] != uid and not _is_admin(uid)):
        _safe_reply(message, "❌ Not authorized.", reply_markup=_kb_main(uid))
        return
    _reset_flow(uid)
    CTX[uid] = {'bot_id': bid}
    MENU[uid] = 'bot_logs'
    _safe_reply(message, _render_logs_panel(meta['user_id'], meta),
                reply_markup=_kb_logs_menu())


@bot.message_handler(commands=['info'])
def cmd_info(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙ /info <bot_id>", reply_markup=_kb_main(uid))
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or (meta['user_id'] != uid and not _is_admin(uid)):
        _safe_reply(message, "❌ Not authorized.", reply_markup=_kb_main(uid))
        return
    _reset_flow(uid)
    CTX[uid] = {'bot_id': bid}
    MENU[uid] = 'bot_actions'
    _safe_reply(message, _render_inspect_panel(meta['user_id'], meta),
                reply_markup=_kb_bot_actions(bid))


@bot.message_handler(commands=['delete'])
def cmd_delete(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙ /delete <bot_id>", reply_markup=_kb_main(uid))
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta:
        _safe_reply(message, "❌ Bot not found.", reply_markup=_kb_main(uid))
        return
    if meta['user_id'] != uid and uid != OWNER_ID:
        _safe_reply(message, "🚫 You can only delete your own bots.", reply_markup=_kb_main(uid))
        return
    _reset_flow(uid)
    CTX[uid] = {'bot_id': bid}
    MENU[uid] = 'bot_delete_confirm'
    _safe_reply(message,
        f"⚠ Delete bot {meta['name']} ({bid}) permanently?",
        reply_markup=_kb_bot_delete_confirm())


@bot.message_handler(commands=['setcmd'])
def cmd_setcmd(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(message, "⚙ /setcmd <bot_id> <python3 main.py ...>",
                    reply_markup=_kb_main(uid))
        return
    bid, raw = args[1], args[2].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.", reply_markup=_kb_main(uid))
        return
    try:
        parts = shlex.split(raw)
    except Exception:
        _safe_reply(message, "❌ Syntax error.", reply_markup=_kb_main(uid))
        return
    if not parts or os.path.basename(parts[0]) not in {'python', 'python3', 'node'}:
        _safe_reply(message, "❌ Command must start with python, python3, or node.",
                    reply_markup=_kb_main(uid))
        return
    for part in parts:
        for bad in [';', '&&', '||', '|', '`', '$(', '>', '<']:
            if bad in part:
                _safe_reply(message, f"❌ Dangerous token {bad} blocked.",
                            reply_markup=_kb_main(uid))
                return
    if len(parts) >= 2:
        folder = get_bot_folder(uid, bid)
        script = parts[1]
        script_path = os.path.abspath(os.path.join(folder, script))
        if not script_path.startswith(os.path.abspath(folder)) or not os.path.exists(script_path):
            _safe_reply(message, f"❌ Script not found: {script}",
                        reply_markup=_kb_main(uid))
            return
    _set_custom_cmd(bid, parts)
    _audit_log(uid, "setcmd", f"bot={bid} cmd={raw[:100]}")
    _safe_reply(message, f"✅ Custom start command saved for {bid}:\n{raw}",
                reply_markup=_kb_main(uid))


@bot.message_handler(commands=['resetcmd'])
def cmd_resetcmd(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙ /resetcmd <bot_id>", reply_markup=_kb_main(uid))
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.", reply_markup=_kb_main(uid))
        return
    if _reset_custom_cmd(bid):
        _audit_log(uid, "resetcmd", f"bot={bid}")
        _safe_reply(message, f"✅ Reset command to default for {bid}.",
                    reply_markup=_kb_main(uid))
    else:
        _safe_reply(message, "ℹ No custom command was set.", reply_markup=_kb_main(uid))


@bot.message_handler(commands=['install'])
def cmd_install(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(message, "⚙ /install <bot_id> <package>",
                    reply_markup=_kb_main(uid))
        return
    bid, pkg = args[1].strip(), args[2].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.", reply_markup=_kb_main(uid))
        return
    _safe_reply(message, f"🔍 Auditing {pkg}...", reply_markup=_kb_main(uid))
    ok, msg = install_pip_for_bot(uid, bid, pkg, viewer_id=uid)
    _safe_reply(message, msg, reply_markup=_kb_main(uid))


@bot.message_handler(commands=['runall'])
def cmd_runall(message):
    uid = message.from_user.id
    started = 0
    for b in get_user_bots(uid):
        if not is_bot_running(b['bot_id']):
            ok, _ = start_bot(b['bot_id'])
            if ok:
                started += 1
    _safe_reply(message, f"🚀 Started {started} bots.", reply_markup=_kb_main(uid))


@bot.message_handler(commands=['stopall'])
def cmd_stopall(message):
    uid = message.from_user.id
    stopped = 0
    for b in get_user_bots(uid):
        if is_bot_running(b['bot_id']):
            if stop_bot(b['bot_id'], manual=True):
                stopped += 1
    _safe_reply(message, f"⏹️ Stopped {stopped} bots.", reply_markup=_kb_main(uid))


@bot.message_handler(commands=['ping'])
def cmd_ping(message):
    t = time.time()
    _safe_reply(message,
        f"🏓 Pong! {round((time.time() - t) * 1000, 2)} ms",
        reply_markup=_kb_main(message.from_user.id))


@bot.message_handler(commands=['uptime'])
def cmd_uptime(message):
    up = _human_time(time.time() - BOT_START_TIME)
    _safe_reply(message, f"⏱️ Host Uptime: {up}",
                reply_markup=_kb_main(message.from_user.id))


@bot.message_handler(commands=['stats'])
def cmd_stats(message):
    uid = message.from_user.id
    if _is_admin(uid):
        total_bots = sum(len(v) for v in user_bots_cache.values())
        running_cnt = sum(1 for bid in running_bots if is_bot_running(bid))
        txt = (
            "📊 SYSTEM TELEMETRY\n\n"
            f"👥 Users : {len(active_users)}\n"
            f"🤖 Bots  : {total_bots}\n"
            f"🟢 Active: {running_cnt}\n"
            f"🔒 Locked: {'Yes' if bot_locked else 'No'}\n"
            f"🛡️ Switch: {'ON' if _killswitch_on() else 'OFF'}\n"
            f"🚫 Banned: {len(_load_bans())}"
        )
    else:
        my = get_user_bots(uid)
        run = sum(1 for b in my if is_bot_running(b['bot_id']))
        txt = f"📊 Your Stats\n\n🤖 Bots: {len(my)}\n🟢 Running: {run}"
    _safe_reply(message, txt, reply_markup=_kb_main(uid))


@bot.message_handler(commands=['terminal'])
def cmd_terminal(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(message, "⛔ Admin only.")
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "🖥️ /terminal <command>", reply_markup=_kb_admin_menu())
        return
    _admin_do_terminal(message, args[1].strip())


@bot.message_handler(commands=['killswitch'])
def cmd_killswitch(message):
    if not _is_admin(message.from_user.id):
        return
    if _killswitch_on():
        try:
            os.remove(KILLSWITCH_FILE)
        except Exception:
            pass
        _audit_log(message.from_user.id, "killswitch", "OFF")
        _safe_reply(message, "🟢 Killswitch OFF — normal access restored.",
                    reply_markup=_kb_admin_menu())
    else:
        with open(KILLSWITCH_FILE, "w") as f:
            f.write(datetime.now(timezone.utc).isoformat())
        _audit_log(message.from_user.id, "killswitch", "ON")
        _safe_reply(message, "🔴 Killswitch ON — non-admins blocked.",
                    reply_markup=_kb_admin_menu())


@bot.message_handler(commands=['restartall'])
def cmd_restartall(message):
    if not _is_admin(message.from_user.id):
        return
    _handle_admin_menu(message, "♻️ Restart All")


@bot.message_handler(commands=['clear'])
def cmd_clear(message):
    if not _is_admin(message.from_user.id):
        return
    _handle_admin_menu(message, "🧹 Clear Logs")


@bot.message_handler(commands=['ban'])
def cmd_ban(message):
    if not _is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=2)
    if len(args) < 2:
        _safe_reply(message, "Usage: /ban <uid> [reason]", reply_markup=_kb_admin_menu())
        return
    _admin_do_ban(message, " ".join(args[1:]))


@bot.message_handler(commands=['unban'])
def cmd_unban(message):
    if not _is_admin(message.from_user.id):
        return
    args = message.text.split()
    if len(args) < 2:
        return
    _admin_do_unban(message, args[1])


@bot.message_handler(commands=['broadcast'])
def cmd_broadcast(message):
    if not _is_admin(message.from_user.id):
        return
    uid = message.from_user.id
    PENDING[uid] = {'action': 'broadcast'}
    _safe_reply(message, "Send the broadcast text.\n\n/cancel to abort.",
                reply_markup=_kb_admin_menu())


# ── MAIN TEXT ROUTER ───────────────────────────────────────────
@bot.message_handler(func=lambda m: True)
def handle_any_text(message):
    uid = message.from_user.id
    txt = (message.text or "").strip()
    if not txt:
        return
    if _is_banned(uid):
        return
    if _killswitch_on() and not _is_admin(uid):
        _safe_reply(message, "🔴 System killswitch active.",
                    reply_markup=_kb_back_main())
        return

    # 1) /cancel
    if txt == "/cancel":
        _pending_env_temp.pop(uid, None)
        _reset_flow(uid)
        MENU[uid] = 'main'
        _safe_reply(message, "✖ Cancelled.", reply_markup=_kb_main(uid))
        return

    # 2) slash commands
    if txt.startswith('/'):
        cmd_map = {
            '/start': cmd_start, '/menu': cmd_start, '/help': cmd_help,
            '/commands': cmd_help, '/list': cmd_list, '/bots': cmd_list,
            '/upload': cmd_upload, '/channel': cmd_channel,
            '/packages': cmd_packages,
            '/env': cmd_env, '/setenv': cmd_setenv, '/delenv': cmd_delenv,
            '/showenv': cmd_showenv, '/logs': cmd_logs, '/live': cmd_logs,
            '/info': cmd_info, '/delete': cmd_delete, '/setcmd': cmd_setcmd,
            '/resetcmd': cmd_resetcmd, '/install': cmd_install,
            '/runall': cmd_runall, '/stopall': cmd_stopall,
            '/ping': cmd_ping, '/uptime': cmd_uptime, '/stats': cmd_stats,
            '/terminal': cmd_terminal, '/killswitch': cmd_killswitch,
            '/restartall': cmd_restartall, '/clear': cmd_clear,
            '/ban': cmd_ban, '/unban': cmd_unban, '/broadcast': cmd_broadcast,
        }
        cmd = txt.split()[0]
        if cmd in cmd_map:
            cmd_map[cmd](message)
            return
        _safe_reply(message, "❓ Unknown command. Type /help.",
                    reply_markup=_kb_main(uid))
        return

    # 3) global back
    if txt in ("🔙 Back to Menu", "🏠 Main Menu"):
        _go_main(message)
        return

    # 4) main-menu buttons (universal escape)
    if txt in ("📂 My Bots",):
        _show_my_bots(message); return
    if txt in ("📤 Upload Bot",):
        cmd_upload(message); return
    if txt in ("🔐 ENV Manager",):
        _show_env_menu(message); return
    if txt in ("📦 Packages",):
        _show_pkg_menu(message); return
    if txt in ("🚀 Run All",):
        _reset_flow(uid); cmd_runall(message); return
    if txt in ("⏹️ Stop All", "⏹ Stop All"):
        _reset_flow(uid); cmd_stopall(message); return
    if txt in ("⚡ Ping",):
        cmd_ping(message); return
    if txt in ("📊 Stats",):
        cmd_stats(message); return
    if txt in ("⏱️ Uptime", "⏱ Uptime"):
        cmd_uptime(message); return
    if txt in ("❓ Help",):
        cmd_help(message); return
    if txt in ("📢 Channel",):
        _safe_reply(message, f"📢 Official Channel:\n{UPDATE_CHANNEL}",
                    reply_markup=_kb_main(uid)); return
    if txt in ("👑 Admin Panel",) and _is_admin(uid):
        _show_admin_menu(message); return
    if txt in ("🆘 Support",):
    _safe_reply(message,
        f"🆘 Need help?\n\n"
        f"👤 Owner: {YOUR_USERNAME}\n"
        f"📢 Updates: {UPDATE_CHANNEL}\n\n"
        f"Type /help for the full manual.",
        reply_markup=_kb_main(uid))
    return
    
    # 5) menu-specific routing
    menu = MENU.get(uid, 'main')
    if menu == 'env_menu':
        if _handle_env_menu(message, txt):
            return
    if menu == 'pkg_menu':
        if _handle_pkg_menu(message, txt):
            return
    if menu in ('select_bot', 'bots_list'):
        if _handle_bot_select(message, txt):
            return
    if menu == 'bot_actions':
        if _handle_bot_action(message, txt):
            return
    if menu == 'bot_logs':
        if _handle_bot_logs(message, txt):
            return
    if menu == 'bot_schedule':
        if _handle_bot_schedule(message, txt):
            return
    if menu == 'env_del_keys':
        if _handle_env_del_keys(message, txt):
            return
    if menu == 'env_wipe_confirm':
        if _handle_env_wipe_confirm(message, txt):
            return
    if menu == 'bot_delete_confirm':
        if _handle_bot_delete_confirm(message, txt):
            return
    if menu == 'admin_menu':
        if _handle_admin_menu(message, txt):
            return

    # 6) pending text input
    if uid in PENDING:
        _handle_pending_text(message, txt)
        return

    # 7) fallback
    _safe_reply(message,
        "🤔 I didn't understand that. Use the keyboard or type /help.",
        reply_markup=_kb_main(uid))


# ── Cleanup & Main ─────────────────────────────────────────────
def cleanup():
    logger.warning("Shutting down — stopping child bots...")
    for bid in list(running_bots.keys()):
        try:
            stop_bot(bid, manual=True)
        except Exception:
            pass


atexit.register(cleanup)


def run_polling():
    while True:
        try:
            bot.infinity_polling(logger_level=logging.WARNING, timeout=60,
                                 long_polling_timeout=30, none_stop=True, interval=3)
        except KeyboardInterrupt:
            break
        except requests.exceptions.ReadTimeout:
            time.sleep(5)
        except requests.exceptions.ConnectionError:
            time.sleep(15)
        except Exception as e:
            logger.critical(f"Polling error: {e}", exc_info=True)
            time.sleep(30)


if __name__ == '__main__':
    init_db()
    load_data()
    set_bot_commands()
    threading.Thread(target=auto_start_saved_bots, daemon=True).start()
    logger.info("=" * 50)
    logger.info("⚡ NOVA HOSTING — Secure Multi-Bot Hosting")
    logger.info(f"🔑 Owner: {OWNER_ID}")
    logger.info(f"🛡️ Admins: {len(admin_ids)}")
    logger.info(f"🔍 Scanner: {'✅ ACTIVE' if _SCANNER_OK else '❌ MISSING'}")
    logger.info("=" * 50)
    keep_alive()
    run_polling()