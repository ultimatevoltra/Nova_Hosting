# -*- coding: utf-8 -*-
"""NOVA CORE — Multi-Bot Secure Hosting"""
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
import signal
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
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import socket
from flask import Flask
from threading import Thread

# ── Local Security Engine ───────────────────────────────────────
try:
    import security_scanner as scanner
    _SCANNER_OK = True
except Exception as _e:
    _SCANNER_OK = False
    scanner = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)
logger = logging.getLogger("NovaCore")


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


# ── Host Configuration ──────────────────────────────────────────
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

HOST_TOKEN_FP = scanner.token_fingerprint(TOKEN) if _SCANNER_OK else hashlib.sha256(TOKEN.encode()).hexdigest()[:16]

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_ROOT = os.path.join(BASE_DIR, "upload_bots")
INF_DIR = os.path.join(BASE_DIR, "inf")
DATABASE_PATH = os.path.join(INF_DIR, "bot_data.db")
TOKEN_REG_FILE = os.path.join(INF_DIR, "token_registry.json")
STATE_FILE = os.path.join(INF_DIR, "bot_state.json")
KILLSWITCH_FILE = os.path.join(INF_DIR, ".killswitch")
BAN_FILE = os.path.join(INF_DIR, ".bans.json")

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

# ── Bot instance ────────────────────────────────────────────────
bot = telebot.TeleBot(TOKEN)
BOT_START_TIME = time.time()

# ── IPv4 + Retry session ────────────────────────────────────────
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

# ── Flask Keep-Alive ────────────────────────────────────────────
flask_app = Flask("novacore")


@flask_app.route("/")
def _flask_home():
    return "NOVA CORE — OK"


def keep_alive():
    def _run():
        try:
            flask_app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), use_reloader=False)
        except Exception as e:
            logger.warning(f"Flask keep-alive: {e}")
    t = Thread(target=_run, daemon=True)
    t.start()

# ── In-memory State ─────────────────────────────────────────────
procs_lock = threading.Lock()
running_bots = {}          # bot_id -> dict
manually_stopped = set()   # bot_ids stopped manually
supervising = set()        # bot_ids with active supervisor
supervising_lock = threading.Lock()
user_bots_cache = {}       # uid -> {bot_id: metadata_dict}
user_subscriptions = {}    # uid -> {'expiry': datetime}
active_users = set()
admin_ids = {ADMIN_ID, OWNER_ID}
bot_locked = False
_pending = {}              # uid -> dict(action, bot_id, ...)
_pending_env_temp = {}     # uid -> bytes (uploaded .env awaiting bot selection)
_rate_buckets = {}
_last_rate_gc = [0]
_last_sched_restart = {}   # bot_id -> 'YYYY-MM-DD HH:MM'
reg_lock = threading.Lock()
DB_LOCK = threading.Lock()
_state_lock = threading.Lock()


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


def _rate_ok(uid, limit=20, window=10):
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


# ── Sanitization & Formatting ───────────────────────────────────
_HOST_PATH_RE = re.compile(r'/(?:home|root|etc|var|tmp|usr|data|opt)[\w\-./]*')


def _sanitize(text, viewer_id=None):
    if viewer_id is not None and _is_admin(viewer_id):
        return text
    if not isinstance(text, str):
        text = str(text)
    text = scanner.TOKEN_REGEX.sub("[REDACTED_TOKEN]", text) if _SCANNER_OK else re.sub(r'\d{6,12}:[A-Za-z0-9_-]{30,50}', '[REDACTED]', text)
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
    uid = viewer_id if viewer_id is not None else (message.from_user.id if hasattr(message, "from_user") else None)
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


def _safe_edit(call, text, parse_mode=None, reply_markup=None):
    uid = call.from_user.id
    text = _sanitize(text, uid)
    for pm in ([parse_mode] if parse_mode else []) + [None]:
        try:
            kw = {}
            if pm:
                kw['parse_mode'] = pm
            if reply_markup is not None:
                kw['reply_markup'] = reply_markup
            return bot.edit_message_text(text, call.message.chat.id, call.message.message_id, **kw)
        except Exception as e:
            if "message is not modified" in str(e).lower():
                return None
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


# ── Token Registry & Collision Prevention ───────────────────────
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
    """Scan .env and source files for Telegram bot tokens."""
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
            if low == '.env' or low.endswith('.env') or low in ('env', 'config.txt'):
                pass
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
    """
    Returns list of conflict strings. Empty list = safe.
    """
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
            # 1. Host token check
            if fp == HOST_TOKEN_FP:
                conflicts.append("🚫 Host bot's own token cannot be used in a hosted bot.")
                continue
            # 2. Registry check
            entry = reg.get(fp)
            if entry:
                owner_uid = int(entry.get("uid", 0))
                owner_bot = entry.get("bot_id", "")
                if owner_uid != uid:
                    conflicts.append(f"🚫 Token {masked} belongs to another user.")
                elif owner_bot != bot_id:
                    # Same user, different bot
                    if check_running and owner_bot in running_bots:
                        conflicts.append(f"🚫 Token {masked} is currently running in your other bot ({owner_bot}).")
                    else:
                        conflicts.append(f"🚫 Token {masked} is already assigned to your bot ({owner_bot}).")
            # 3. Running overlap check
            if check_running:
                for rid, rinfo in running_bots.items():
                    if rid == bot_id:
                        continue
                    rfolder = rinfo.get("folder", "")
                    rtokens = _collect_tokens_in_folder(rfolder)
                    if any(scanner.token_fingerprint(t) == fp if _SCANNER_OK else hashlib.sha256(t.encode()).hexdigest()[:16] == fp for t in rtokens):
                        conflicts.append(f"🚫 Token {masked} is already active in running bot {rid}.")
                        break
    return conflicts


def _register_bot_tokens(uid, bot_id, folder, extra_tokens=None):
    tokens = _collect_tokens_in_folder(folder)
    if extra_tokens:
        tokens.update(extra_tokens)
    with reg_lock:
        reg = _load_token_registry()
        # remove old entries for this bot_id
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


# ── Database ────────────────────────────────────────────────────
def init_db():
    try:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS user_bots (
            bot_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            main_file TEXT NOT NULL,
            kind TEXT NOT NULL,
            created_at TEXT NOT NULL,
            auto_restart INTEGER DEFAULT 1,
            restart_time TEXT DEFAULT NULL
        )''')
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
                "auto_restart": bool(ar), "restart_time": rtime
            }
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
                meta.get('restart_time')
            ))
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


def save_subscription(uid, expiry):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('INSERT OR REPLACE INTO subscriptions VALUES (?,?)', (uid, expiry.isoformat()))
            conn.commit()
        finally:
            conn.close()
    user_subscriptions[uid] = {'expiry': expiry}


def remove_subscription_db(uid):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('DELETE FROM subscriptions WHERE user_id=?', (uid,))
            conn.commit()
        finally:
            conn.close()
    user_subscriptions.pop(uid, None)


def add_admin_db(aid):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            conn.execute('INSERT OR IGNORE INTO admins VALUES (?)', (aid,))
            conn.commit()
        finally:
            conn.close()
    admin_ids.add(aid)


def remove_admin_db(aid):
    if aid == OWNER_ID:
        return False
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
        try:
            c = conn.cursor()
            c.execute('DELETE FROM admins WHERE user_id=?', (aid,))
            conn.commit()
            removed = c.rowcount > 0
        finally:
            conn.close()
    if removed:
        admin_ids.discard(aid)
    return removed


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


# ── .env Helpers ────────────────────────────────────────────────
def read_env_file(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        if _SCANNER_OK:
            res = scanner.audit_env_content(content)
            return res['values']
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


# ── Process Environment Isolation ───────────────────────────────
def _build_child_env(uid, bot_id, bot_folder, extra_env=None):
    env = os.environ.copy()
    for k in [
        "BOT_TOKEN", "OWNER_ID", "ADMIN_ID", "YOUR_USERNAME", "UPDATE_CHANNEL",
        "NOVA_BOT_CODE_TOKEN", "NOVA_OWNER_ID", "NOVA_ADMIN_ID",
        "HOST_BOT_TOKEN", "HOST_OWNER_ID", "HOST_ADMIN_ID",
    ]:
        env.pop(k, None)
    # Load bot-specific .env
    dotenv_path = os.path.join(bot_folder, ".env")
    if os.path.exists(dotenv_path):
        try:
            with open(dotenv_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            parsed = scanner.audit_env_content(content) if _SCANNER_OK else {"values": read_env_file(dotenv_path)}
            for k, v in (parsed.get("values") or {}).items():
                if not _SCANNER_OK or k.upper() not in scanner.BLOCKED_ENV_KEYS:
                    env[k] = v
        except Exception:
            pass
    # Isolate HOME / TMP / PORT per bot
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
            if k.upper() not in (scanner.BLOCKED_ENV_KEYS if _SCANNER_OK else set()):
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


# ── Custom Command State ────────────────────────────────────────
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


# ── Bot Process Lifecycle ───────────────────────────────────────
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

    # Token conflict check before start
    conflicts = _check_token_conflicts(uid, bot_id, folder, check_running=True)
    if conflicts:
        msg = "\n".join(conflicts[:3])
        if notify_uid:
            _safe_send(notify_uid, f"🚫 **Start Blocked — Token Conflict**\n\n{msg}",
                       parse_mode="Markdown", viewer_id=notify_uid)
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
        if meta["kind"] == "js":
            cmd = ["node", main_file]
        else:
            cmd = [PY_BIN, main_file]

    try:
        proc = subprocess.Popen(
            cmd, cwd=folder, stdout=log_file, stderr=log_file,
            stdin=subprocess.DEVNULL, env=env, preexec_fn=_preexec_limits
        )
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
            "start_time": datetime.now(), "restarts": 0, "cmd": cmd
        }
    _register_bot_tokens(uid, bot_id, folder)

    # Start supervisor if auto_restart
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
        folder = get_bot_folder(uid, bot_id)
        # Clean log file handle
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
            _safe_send(uid, f"⚠️ Bot `{meta['name']}` (`{bot_id}`) crashed {restarts} times. Auto-restart stopped.",
                       parse_mode="Markdown", viewer_id=uid)
            return
        time.sleep(AUTO_RESTART_DELAY)
        if bot_id in manually_stopped:
            manually_stopped.discard(bot_id)
            return
        # Restart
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


# ── Secure Package Installation ─────────────────────────────────
def install_pip_for_bot(uid, bot_id, raw_spec, viewer_id=None):
    if not _SCANNER_OK:
        return False, "Security scanner module missing"
    ok, reason, clean_spec = scanner.audit_pip_spec(raw_spec, strict=True, allow_network=True)
    if not ok:
        return False, f"🚫 Package blocked: {reason}"
    folder = get_bot_folder(uid, bot_id)
    cmd = [PY_BIN, "-m", "pip", "install", "--only-binary=:all:", "--disable-pip-version-check", clean_spec]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=folder,
                           env=_build_child_env(uid, bot_id, folder))
        if r.returncode == 0:
            return True, f"✅ Installed `{clean_spec}` (wheel-only verified)"
        err = (r.stderr or r.stdout or "")[-500:]
        return False, f"❌ Install failed:\n```\n{err}\n```"
    except subprocess.TimeoutExpired:
        return False, "⏱️ Timeout (180s)"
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
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=folder,
                           env=_build_child_env(uid, bot_id, folder))
        if r.returncode == 0:
            return True, f"✅ Installed npm `{clean_spec}` (scripts disabled)"
        err = (r.stderr or r.stdout or "")[-500:]
        return False, f"❌ NPM failed:\n```\n{err}\n```"
    except Exception as e:
        return False, f"❌ Error: {e}"


# ── Ingest Uploaded Files/ZIPs ──────────────────────────────────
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
                    issues.append(f"🚫 {fn}: risk {res['risk_score']}/100 — " + "; ".join(res['all_threats'][:3]))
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
        # If single top-level directory, flatten it
        items = os.listdir(tmp)
        items = [i for i in items if i != "archive.zip"]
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
        "bot_id": bot_id,
        "user_id": uid,
        "name": name[:40],
        "main_file": main_file,
        "kind": kind,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "auto_restart": True,
        "restart_time": None
    }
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
                f"🚫 **Security Blocked**\nFile: `{file_name}`\nRisk: {scan['risk_score']}/100\n\n" +
                "\n".join(scan['all_threats'][:5]), parse_mode="Markdown")
            return
    conflicts = _check_token_conflicts(uid, bot_id, folder, check_running=True)
    if conflicts:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, "🚫 **Token Conflict**\n\n" + "\n".join(conflicts[:3]))
        return
    meta = _create_bot_record(uid, os.path.splitext(file_name)[0], bot_id, folder, file_name, kind)
    _register_bot_tokens(uid, bot_id, folder)
    _safe_reply(message,
        f"✅ **Bot Deployed**\nID: `{bot_id}`\nName: `{meta['name']}`\nStarting...",
        parse_mode="Markdown")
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
    # Code/Binary scan
    issues = _scan_folder_files(folder)
    if issues:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, "🚫 **Archive Blocked**\n\n" + "\n".join(issues[:5]))
        return
    # requirements.txt audit
    req_path = os.path.join(folder, "requirements.txt")
    if os.path.exists(req_path):
        if _SCANNER_OK:
            ok_req, clean_specs, errs = scanner.audit_requirements_file(req_path, strict=True)
            if not ok_req:
                shutil.rmtree(folder, ignore_errors=True)
                _safe_reply(message,
                    "🚫 **Malicious/Unsafe requirements.txt blocked**\n\n" + "\n".join(errs[:5]))
                return
            if clean_specs:
                _safe_reply(message, f"📦 Installing {len(clean_specs)} audited Python package(s)...")
                for spec in clean_specs:
                    cmd = [PY_BIN, "-m", "pip", "install", "--only-binary=:all:",
                           "--disable-pip-version-check", spec]
                    try:
                        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=folder)
                        if r.returncode != 0:
                            _safe_send(uid, f"⚠️ Failed `{spec}`: {(r.stderr or '')[-300:]}", viewer_id=uid)
                    except Exception as e:
                        _safe_send(uid, f"⚠️ Error installing `{spec}`: {e}", viewer_id=uid)
        else:
            shutil.rmtree(folder, ignore_errors=True)
            _safe_reply(message, "🚫 Scanner module missing. Cannot audit requirements.")
            return
    # package.json audit
    pkg_path = os.path.join(folder, "package.json")
    if os.path.exists(pkg_path):
        if _SCANNER_OK:
            ok_pkg, errs = scanner.audit_package_json(pkg_path)
            if not ok_pkg:
                shutil.rmtree(folder, ignore_errors=True)
                _safe_reply(message, "🚫 **Unsafe package.json blocked**\n\n" + "\n".join(errs[:5]))
                return
        _safe_reply(message, "🟠 Running secure `npm install --ignore-scripts`...")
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
        _safe_reply(message, "❌ No `.py` or `.js` entry file found.")
        return
    conflicts = _check_token_conflicts(uid, bot_id, folder, check_running=True)
    if conflicts:
        shutil.rmtree(folder, ignore_errors=True)
        _safe_reply(message, "🚫 **Token Conflict**\n\n" + "\n".join(conflicts[:3]))
        return
    name = os.path.splitext(zip_name)[0]
    meta = _create_bot_record(uid, name, bot_id, folder, main_file, kind)
    _register_bot_tokens(uid, bot_id, folder)
    _safe_reply(message,
        f"✅ **Project Extracted & Audited**\nID: `{bot_id}`\nName: `{name}`\nEntry: `{main_file}` (`{kind}`)\nStarting...",
        parse_mode="Markdown")
    ok, msg = start_bot(bot_id, notify_uid=uid)
    _safe_send(uid, f"🚀 Launch result: {msg}", viewer_id=uid)


# ── UI Renderers (NOVA CORE Style) ──────────────────────────────
def kb_home(uid):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton("📂 My Bots", callback_data="mylist"),
        types.InlineKeyboardButton("📤 Upload Bot", callback_data="upload_instr")
    )
    m.add(
        types.InlineKeyboardButton("⚡ Ping", callback_data="ping"),
        types.InlineKeyboardButton("📊 Stats", callback_data="stats")
    )
    if _is_admin(uid):
        m.add(
            types.InlineKeyboardButton("👑 Admin Core", callback_data="adm"),
            types.InlineKeyboardButton("🛡 Killswitch", callback_data="adm_ks")
        )
    m.add(types.InlineKeyboardButton("📢 Channel", url=UPDATE_CHANNEL))
    return m


def kb_reply_main(uid):
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    rows = [["📂 My Bots", "📤 Upload"], ["⚡ Ping", "📊 Stats"]]
    if _is_admin(uid):
        rows.append(["👑 Admin Panel", "❓ Help"])
    else:
        rows.append(["❓ Help"])
    for r in rows:
        m.add(*[types.KeyboardButton(t) for t in r])
    return m


def render_bot_card(uid, meta):
    bid = meta["bot_id"]
    running = is_bot_running(bid)
    folder = get_bot_folder(uid, bid)
    size = _human_size(_dir_size(folder))
    lines = [
        "╭─「 🤖 BOT INSTANCE 」",
        f"│ ▸ Name   : `{meta['name']}`",
        f"│ ▸ ID     : `{bid}`",
        f"│ ▸ State  : {'🟢 Running' if running else '🔴 Stopped'}",
        f"│ ▸ Kind   : {meta['kind'].upper()}",
        f"│ ▸ Disk   : {size}",
        f"│ ▸ Auto   : {'♻️ ON' if meta.get('auto_restart') else '⛔ OFF'}",
        f"│ ▸ Sched  : {meta.get('restart_time') or '—'}",
    ]
    with procs_lock:
        info = running_bots.get(bid)
    if running and info:
        try:
            p = psutil.Process(info["proc"].pid)
            mem = p.memory_info().rss // 1024 // 1024
            cpu = p.cpu_percent(interval=None)
            up = _human_time((datetime.now() - info["start_time"]).total_seconds())
            lines.insert(4, f"│ ▸ PID    : `{info['proc'].pid}`")
            lines.insert(5, f"│ ▸ Uptime : {up}")
            lines.append(f"│ ▸ Load   : {mem} MB · CPU {cpu:.1f}%")
        except Exception:
            pass
    lines.append("╰──────────────────────")
    return "\n".join(lines)


def kb_bot_panel(uid, meta):
    bid = meta["bot_id"]
    running = is_bot_running(bid)
    m = types.InlineKeyboardMarkup(row_width=2)
    if running:
        m.row(
            types.InlineKeyboardButton("⏹ Stop", callback_data=f"stop:{bid}"),
            types.InlineKeyboardButton("🔄 Restart", callback_data=f"restart:{bid}")
        )
    else:
        m.row(
            types.InlineKeyboardButton("▶ Start", callback_data=f"start:{bid}"),
            types.InlineKeyboardButton("🔄 Restart", callback_data=f"restart:{bid}")
        )
    m.row(
        types.InlineKeyboardButton("📡 Live Logs", callback_data=f"logs:{bid}"),
        types.InlineKeyboardButton("🔎 Inspect", callback_data=f"info:{bid}")
    )
    m.row(
        types.InlineKeyboardButton("🔐 Env Vars", callback_data=f"env:{bid}"),
        types.InlineKeyboardButton("📦 Packages", callback_data=f"pkg:{bid}")
    )
    m.row(
        types.InlineKeyboardButton("♻️ Clone", callback_data=f"clone:{bid}"),
        types.InlineKeyboardButton("⬇ Export ZIP", callback_data=f"export:{bid}")
    )
    m.row(
        types.InlineKeyboardButton("⏰ Auto/Schedule", callback_data=f"sched:{bid}"),
        types.InlineKeyboardButton("☠ Delete", callback_data=f"del:{bid}")
    )
    m.add(types.InlineKeyboardButton("« My Bots", callback_data="mylist"))
    return m


def render_env_panel(uid, meta):
    bid = meta["bot_id"]
    folder = get_bot_folder(uid, bid)
    env_path = os.path.join(folder, ".env")
    values = read_env_file(env_path)
    lines = [
        "╭─「 🔐 ENV VAULT 」",
        f"│ Instance : `{meta['name']}` (`{bid}`)",
        "│ Scope    : private isolated .env",
        "├──────────────────────",
    ]
    if not values:
        lines.append("│  (No variables configured)")
    else:
        for i, (k, v) in enumerate(list(values.items())[:15], 1):
            masked = "••••••••" if len(str(v)) > 4 else "••••"
            lines.append(f"│  {i}. `{k}` = {masked}  ({len(str(v))} chars)")
        if len(values) > 15:
            lines.append(f"│  ... +{len(values) - 15} more")
    lines.append("╰──────────────────────")
    return "\n".join(lines), values


def kb_env_panel(bid):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.row(
        types.InlineKeyboardButton("➕ Add / Edit", callback_data=f"envadd:{bid}"),
        types.InlineKeyboardButton("🗑 Delete Key", callback_data=f"envdel:{bid}")
    )
    m.row(
        types.InlineKeyboardButton("⬆ Upload .env", callback_data=f"envupl:{bid}"),
        types.InlineKeyboardButton("🧹 Wipe All", callback_data=f"envwipe:{bid}")
    )
    m.add(types.InlineKeyboardButton("« Back to Bot", callback_data=f"bot:{bid}"))
    return m


def render_logs_panel(uid, meta):
    bid = meta["bot_id"]
    folder = get_bot_folder(uid, bid)
    lp = os.path.join(folder, "bot.log")
    if not os.path.exists(lp):
        return "📡 **Live Logs**\n\n(No log file yet)"
    try:
        with open(lp, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-40:]
        txt = "".join(lines).strip() or "(empty)"
        if len(txt) > 3500:
            txt = "...\n" + txt[-3500:]
        txt = _sanitize(txt, uid)
        return f"📡 **Logs — `{meta['name']}`**\n\n```\n{txt}\n```"
    except Exception as e:
        return f"❌ Log read error: {e}"


def kb_logs_panel(bid):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.row(
        types.InlineKeyboardButton("🔄 Refresh", callback_data=f"logsref:{bid}"),
        types.InlineKeyboardButton("⬇ Download Log", callback_data=f"logdl:{bid}")
    )
    m.add(types.InlineKeyboardButton("« Back to Bot", callback_data=f"bot:{bid}"))
    return m


def render_inspect_panel(uid, meta):
    bid = meta["bot_id"]
    folder = get_bot_folder(uid, bid)
    lines = [
        "╭─「 🔎 DEEP INSPECT 」",
        f"│ ID      : `{bid}`",
        f"│ Kind    : {meta['kind']}",
        f"│ Entry   : `{meta['main_file']}`",
        f"│ Created : {meta['created_at']}",
        f"│ Disk    : {_human_size(_dir_size(folder))}",
    ]
    custom = _get_custom_cmd(bid)
    lines.append(f"│ Cmd     : `{' '.join(custom) if custom else 'default'}`")
    conflicts = _check_token_conflicts(uid, bid, folder, check_running=False)
    lines.append(f"│ Token   : {'🚫 CONFLICT' if conflicts else '✅ Isolated'}")
    # List files (without .env content)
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


# ── File Upload Handlers ────────────────────────────────────────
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
        _safe_reply(message, "⚠️ File > 20 MB rejected.")
        return
    fname = doc.file_name
    # Check pending .env upload target
    if uid in _pending and _pending[uid].get("action") == "upload_env":
        bot_id = _pending[uid]["bot_id"]
        meta = get_bot_meta(bot_id)
        if not meta or meta["user_id"] != uid:
            _pending.pop(uid, None)
            _safe_reply(message, "❌ Invalid bot.")
            return
        if not (fname == ".env" or fname.endswith(".env")):
            _safe_reply(message, "⚠️ Please send a `.env` file, or /cancel.")
            return
        fi = bot.get_file(doc.file_id)
        content = bot.download_file(fi.file_path)
        if len(content) > 50 * 1024:
            _safe_reply(message, "⚠️ .env too large.")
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
        conflicts = _check_token_conflicts(uid, bot_id, folder, extra_tokens=new_tokens, check_running=True)
        if conflicts:
            _safe_reply(message, "🚫 Token conflict:\n" + "\n".join(conflicts[:3]))
            return
        env_path = os.path.join(folder, ".env")
        with open(env_path, "wb") as f:
            f.write(content)
        _register_bot_tokens(uid, bot_id, folder, extra_tokens=new_tokens)
        _pending.pop(uid, None)
        card, _ = render_env_panel(uid, meta)
        _safe_reply(message, "✅ `.env` uploaded & validated.\n\n" + card,
                    parse_mode="Markdown", reply_markup=kb_env_panel(bot_id))
        return

    # Regular upload (.py / .js / .zip / standalone .env)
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
            _safe_reply(message, "⚠️ Upload a bot first, then attach its `.env`.")
            return
        _pending_env_temp[uid] = content
        mk = types.InlineKeyboardMarkup(row_width=1)
        for b in bots:
            mk.add(types.InlineKeyboardButton(
                f"🔐 {b['name']} ({b['bot_id']})", callback_data=f"envtgt:{b['bot_id']}"))
        mk.add(types.InlineKeyboardButton("✖ Cancel", callback_data="home"))
        _safe_reply(message, "🎯 Select target bot for this `.env`:", reply_markup=mk)
        return

    if low.endswith('.zip'):
        ingest_zip(message, fname, content)
    elif low.endswith('.py') or low.endswith('.js'):
        ingest_single_file(message, os.path.basename(fname), content)
    else:
        _safe_reply(message, "⚠️ Only `.py`, `.js`, `.zip`, `.env` allowed.")


# ── Commands ────────────────────────────────────────────────────
@bot.message_handler(commands=['start', 'menu'])
def cmd_start(message):
    uid = message.from_user.id
    if _is_banned(uid):
        _safe_reply(message, "🚫 You are banned.")
        return
    add_active_user(uid)
    bots = get_user_bots(uid)
    running_cnt = sum(1 for b in bots if is_bot_running(b['bot_id']))
    status = "👑 SUPER OWNER" if uid == OWNER_ID else ("🛡️ ADMIN" if uid in admin_ids else "👤 USER")
    text = (
        "╔════════════════════════╗\n"
        "║  ⚡ NOVA CORE ⚡  ║\n"
        "╚════════════════════════╝\n\n"
        f"👋 Greetings, **{message.from_user.first_name}**\n"
        f"🆔 `uid` : `{uid}`\n"
        f"🎖 Role  : {status}\n"
        f"🤖 Bots  : `{len(bots)}` total · `{running_cnt}` active\n\n"
        "▰ Send `.py`, `.js`, `.zip` to deploy\n"
        "▰ Use `/help` for full command manual"
    )
    _safe_reply(message, text, parse_mode="Markdown",
                reply_markup=kb_reply_main(uid))


@bot.message_handler(commands=['help', 'commands'])
def cmd_help(message):
    uid = message.from_user.id
    text = (
        "📖 **NOVA CORE — Manual**\n\n"
        "━━「 📂 Bots 」━━\n"
        "`/list` — My bots dashboard\n"
        "`/env <bot_id>` — Manage bot .env\n"
        "`/logs <bot_id> [N]` — Tail logs\n"
        "`/info <bot_id>` — Deep inspect\n"
        "`/delete <bot_id>` — Delete your bot\n"
        "`/setcmd <bot_id> <cmd>` — Custom start\n"
        "`/resetcmd <bot_id>` — Reset start cmd\n"
        "`/runall` — Start all your bots\n"
        "`/stopall` — Stop all your bots\n\n"
        "━━「 🔐 Env 」━━\n"
        "`/setenv <bot_id> KEY=VALUE`\n"
        "`/delenv <bot_id> KEY`\n"
        "`/showenv <bot_id>`\n\n"
        "━━「 📦 Packages 」━━\n"
        "`/install <bot_id> <pkg>` — Safe PyPI wheel\n\n"
        "━━「 🛠 System 」━━\n"
        "`/ping` · `/uptime` · `/stats`\n"
    )
    if _is_admin(uid):
        text += (
            "\n━━「 👑 Admin 」━━\n"
            "`/terminal <cmd>` — Shell (hardened)\n"
            "`/restartall` — Restart all bots\n"
            "`/killswitch` — Master switch\n"
            "`/ban <id>` / `/unban <id>`\n"
            "`/broadcast` — Mass message\n"
            "`/clear` — Clear log files\n"
        )
    _safe_reply(message, text, parse_mode="Markdown")


@bot.message_handler(commands=['list', 'bots'])
def cmd_list(message):
    uid = message.from_user.id
    bots = get_user_bots(uid)
    if not bots:
        _safe_reply(message, "📂 Your bot list is empty.\n\n📤 Send a `.py`, `.js`, or `.zip` file to deploy.",
                    reply_markup=kb_home(uid))
        return
    lines = ["▰▰▰ **YOUR BOTS** ▰▰▰", ""]
    mk = types.InlineKeyboardMarkup(row_width=1)
    for b in sorted(bots, key=lambda x: x['bot_id']):
        bid = b['bot_id']
        running = is_bot_running(bid)
        icon = "🟢" if running else "🔴"
        lines.append(f"{icon} **{b['name']}** (`{bid}`) · {b['kind'].upper()}")
        mk.add(types.InlineKeyboardButton(
            f"{icon} {b['name']} [{bid}]", callback_data=f"bot:{bid}"))
    lines.append("")
    lines.append("ℹ️ Tap a bot to control it. No env data is shown here.")
    mk.row(
        types.InlineKeyboardButton("🗑 Quick Delete", callback_data="quickdel"),
        types.InlineKeyboardButton("📤 Upload", callback_data="upload_instr")
    )
    mk.add(types.InlineKeyboardButton("« Home", callback_data="home"))
    _safe_reply(message, "\n".join(lines), parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=['env'])
def cmd_env(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        bots = get_user_bots(uid)
        if not bots:
            _safe_reply(message, "⚠️ No bots. Upload one first.")
            return
        mk = types.InlineKeyboardMarkup(row_width=1)
        for b in bots:
            mk.add(types.InlineKeyboardButton(
                f"🔐 {b['name']} ({b['bot_id']})", callback_data=f"env:{b['bot_id']}"))
        _safe_reply(message, "Select a bot to manage its `.env`:", reply_markup=mk)
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Bot not found or not yours.")
        return
    card, _ = render_env_panel(uid, meta)
    _safe_reply(message, card, parse_mode="Markdown", reply_markup=kb_env_panel(bid))


@bot.message_handler(commands=['setenv'])
def cmd_setenv(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3 or '=' not in args[2]:
        _safe_reply(message, "⚙️ `/setenv <bot_id> KEY=VALUE`", parse_mode="Markdown")
        return
    bid, kv = args[1], args[2]
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.")
        return
    ok, msg = _apply_env_kv(uid, bid, kv)
    _safe_reply(message, msg, parse_mode="Markdown")
    if ok:
        card, _ = render_env_panel(uid, meta)
        _safe_reply(message, card, parse_mode="Markdown", reply_markup=kb_env_panel(bid))


@bot.message_handler(commands=['delenv'])
def cmd_delenv(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(message, "⚙️ `/delenv <bot_id> <KEY>`", parse_mode="Markdown")
        return
    bid, key = args[1], args[2].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.")
        return
    folder = get_bot_folder(uid, bid)
    env_path = os.path.join(folder, ".env")
    vals = read_env_file(env_path)
    if key not in vals:
        _safe_reply(message, f"ℹ️ `{key}` not found.", parse_mode="Markdown")
        return
    del vals[key]
    write_env_file(env_path, vals)
    _safe_reply(message, f"✅ Removed `{key}` from `.env`.", parse_mode="Markdown")


@bot.message_handler(commands=['showenv'])
def cmd_showenv(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙️ `/showenv <bot_id>`", parse_mode="Markdown")
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.")
        return
    card, _ = render_env_panel(uid, meta)
    _safe_reply(message, card, parse_mode="Markdown", reply_markup=kb_env_panel(bid))


@bot.message_handler(commands=['logs', 'live'])
def cmd_logs(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙️ `/logs <bot_id>`", parse_mode="Markdown")
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or (meta['user_id'] != uid and not _is_admin(uid)):
        _safe_reply(message, "❌ Not authorized.")
        return
    text = render_logs_panel(meta['user_id'], meta)
    _safe_reply(message, text, parse_mode="Markdown", reply_markup=kb_logs_panel(bid))


@bot.message_handler(commands=['info'])
def cmd_info(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙️ `/info <bot_id>`", parse_mode="Markdown")
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or (meta['user_id'] != uid and not _is_admin(uid)):
        _safe_reply(message, "❌ Not authorized.")
        return
    _safe_reply(message, render_inspect_panel(meta['user_id'], meta),
                parse_mode="Markdown", reply_markup=kb_bot_panel(meta['user_id'], meta))


@bot.message_handler(commands=['delete'])
def cmd_delete(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙️ `/delete <bot_id>`", parse_mode="Markdown")
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta:
        _safe_reply(message, "❌ Bot not found.")
        return
    if meta['user_id'] != uid and uid != OWNER_ID:
        _safe_reply(message, "🚫 You can only delete your own bots.")
        return
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.row(
        types.InlineKeyboardButton("☠ Yes, Delete", callback_data=f"delyes:{bid}"),
        types.InlineKeyboardButton("✖ Cancel", callback_data=f"bot:{bid}")
    )
    _safe_reply(message, f"⚠️ Delete bot **{meta['name']}** (`{bid}`) permanently?",
                parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=['setcmd'])
def cmd_setcmd(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(message, "⚙️ `/setcmd <bot_id> <python3 main.py ...>`", parse_mode="Markdown")
        return
    bid, raw = args[1], args[2].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.")
        return
    try:
        parts = shlex.split(raw)
    except Exception:
        _safe_reply(message, "❌ Syntax error.")
        return
    if not parts or os.path.basename(parts[0]) not in {'python', 'python3', 'node'}:
        _safe_reply(message, "❌ Command must start with `python`, `python3`, or `node`.",
                    parse_mode="Markdown")
        return
    for p in parts:
        for bad in [';', '&&', '||', '|', '`', '$(', '>', '<']:
            if bad in p:
                _safe_reply(message, f"❌ Dangerous token `{bad}` blocked.", parse_mode="Markdown")
                return
    _set_custom_cmd(bid, parts)
    _safe_reply(message, f"✅ Custom start command saved for `{bid}`:\n```\n{raw}\n```",
                parse_mode="Markdown")


@bot.message_handler(commands=['resetcmd'])
def cmd_resetcmd(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "⚙️ `/resetcmd <bot_id>`", parse_mode="Markdown")
        return
    bid = args[1].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.")
        return
    if _reset_custom_cmd(bid):
        _safe_reply(message, f"✅ Reset command to default for `{bid}`.", parse_mode="Markdown")
    else:
        _safe_reply(message, "ℹ️ No custom command was set.")


@bot.message_handler(commands=['install'])
def cmd_install(message):
    uid = message.from_user.id
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        _safe_reply(message, "⚙️ `/install <bot_id> <package>`\nExample: `/install 28BGZX requests`",
                    parse_mode="Markdown")
        return
    bid, pkg = args[1].strip(), args[2].strip()
    meta = get_bot_meta(bid)
    if not meta or meta['user_id'] != uid:
        _safe_reply(message, "❌ Not your bot.")
        return
    _safe_reply(message, f"🔍 Auditing `{pkg}`...", parse_mode="Markdown")
    ok, msg = install_pip_for_bot(uid, bid, pkg, viewer_id=uid)
    _safe_reply(message, msg, parse_mode="Markdown")


@bot.message_handler(commands=['runall'])
def cmd_runall(message):
    uid = message.from_user.id
    bots = get_user_bots(uid)
    started = 0
    for b in bots:
        if not is_bot_running(b['bot_id']):
            ok, _ = start_bot(b['bot_id'])
            if ok:
                started += 1
    _safe_reply(message, f"🚀 Started `{started}` bots.", parse_mode="Markdown")


@bot.message_handler(commands=['stopall'])
def cmd_stopall(message):
    uid = message.from_user.id
    bots = get_user_bots(uid)
    stopped = 0
    for b in bots:
        if is_bot_running(b['bot_id']):
            if stop_bot(b['bot_id'], manual=True):
                stopped += 1
    _safe_reply(message, f"⏹ Stopped `{stopped}` bots.", parse_mode="Markdown")


@bot.message_handler(commands=['ping'])
def cmd_ping(message):
    t = time.time()
    m = _safe_reply(message, "🏓 Pong!")
    if m:
        try:
            bot.edit_message_text(f"🏓 Pong! `{round((time.time() - t) * 1000, 2)} ms`",
                                  message.chat.id, m.message_id, parse_mode="Markdown")
        except Exception:
            pass


@bot.message_handler(commands=['uptime'])
def cmd_uptime(message):
    uid = message.from_user.id
    up = _human_time(time.time() - BOT_START_TIME)
    _safe_reply(message, f"⏱ Host Uptime: **{up}**", parse_mode="Markdown")


@bot.message_handler(commands=['stats'])
def cmd_stats(message):
    uid = message.from_user.id
    if _is_admin(uid):
        total_bots = sum(len(v) for v in user_bots_cache.values())
        running_cnt = sum(1 for bid in running_bots if is_bot_running(bid))
        txt = (
            "📊 **SYSTEM TELEMETRY**\n\n"
            f"👥 Users : `{len(active_users)}`\n"
            f"🤖 Bots  : `{total_bots}`\n"
            f"🟢 Active: `{running_cnt}`\n"
            f"🔒 Locked: {'Yes' if bot_locked else 'No'}\n"
            f"🛡 Switch: {'ON' if _killswitch_on() else 'OFF'}\n"
            f"🚫 Banned: `{len(_load_bans())}`"
        )
    else:
        my = get_user_bots(uid)
        run = sum(1 for b in my if is_bot_running(b['bot_id']))
        txt = f"📊 **Your Stats**\n\n🤖 Bots: `{len(my)}`\n🟢 Running: `{run}`"
    _safe_reply(message, txt, parse_mode="Markdown")


# ── Admin Commands ──────────────────────────────────────────────
@bot.message_handler(commands=['terminal'])
def cmd_terminal(message):
    if not _is_admin(message.from_user.id):
        _safe_reply(message, "⛔ Admin only.")
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        _safe_reply(message, "🖥 `/terminal <command>`", parse_mode="Markdown")
        return
    cmd = args[1].strip()
    BAD = [
        r'\brm\s+-[a-zA-Z]*r[a-zA-Z]*f', r'\bdd\s+.*if=', r'\bmkfs\.',
        r'>\s*/dev/', r'\bchmod\s+.*777', r'\bchown\s+', r'\bkillall\b',
        r'\bshutdown\b', r'\breboot\b', r'\bpoweroff\b', r'\bhalt\b',
        r'\bsudo\b', r'\bpasswd\b', r'\bsu\s', r'\bcrontab\b',
        r'\biptables\b', r'\bsystemctl\b', r'\b(?:curl|wget).*\|\s*(?:sh|bash)\b',
    ]
    for pat in BAD:
        if re.search(pat, cmd):
            _safe_reply(message, "🚫 Dangerous command blocked.")
            return
    _safe_reply(message, f"⏳ Executing...")
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=20)
        out = (r.stdout or "") + (r.stderr or "") or "(no output)"
        for i in range(0, len(out), 3800):
            _safe_reply(message, f"```\n{out[i:i + 3800]}\n```\nExit: {r.returncode}",
                        parse_mode="Markdown")
    except subprocess.TimeoutExpired:
        _safe_reply(message, "⏱ Timeout (20s).")
    except Exception as e:
        _safe_reply(message, f"❌ {e}")


@bot.message_handler(commands=['killswitch'])
def cmd_killswitch(message):
    if not _is_admin(message.from_user.id):
        return
    if _killswitch_on():
        try:
            os.remove(KILLSWITCH_FILE)
        except Exception:
            pass
        _safe_reply(message, "🟢 Killswitch OFF — normal access restored.")
    else:
        with open(KILLSWITCH_FILE, "w") as f:
            f.write(datetime.now(timezone.utc).isoformat())
        _safe_reply(message, "🔴 Killswitch ON — non-admins blocked.")


@bot.message_handler(commands=['restartall'])
def cmd_restartall(message):
    if not _is_admin(message.from_user.id):
        return
    cnt = 0
    for bid in list(running_bots.keys()):
        stop_bot(bid, manual=False)
        time.sleep(0.2)
        ok, _ = start_bot(bid)
        if ok:
            cnt += 1
    _safe_reply(message, f"♻️ Restarted `{cnt}` bots.", parse_mode="Markdown")


@bot.message_handler(commands=['clear'])
def cmd_clear(message):
    if not _is_admin(message.from_user.id):
        return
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
    _safe_reply(message, f"🧹 Cleared `{cleared}` log files.", parse_mode="Markdown")


@bot.message_handler(commands=['ban'])
def cmd_ban(message):
    if not _is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=2)
    if len(args) < 2:
        _safe_reply(message, "Usage: `/ban <uid> [reason]`", parse_mode="Markdown")
        return
    try:
        t = int(args[1])
    except ValueError:
        _safe_reply(message, "❌ Invalid ID.")
        return
    reason = args[2] if len(args) > 2 else "No reason"
    bans = _load_bans()
    bans[str(t)] = {"reason": reason, "by": message.from_user.id}
    _save_bans(bans)
    _safe_reply(message, f"🔨 Banned `{t}` — {reason}", parse_mode="Markdown")


@bot.message_handler(commands=['unban'])
def cmd_unban(message):
    if not _is_admin(message.from_user.id):
        return
    args = message.text.split()
    if len(args) < 2:
        return
    try:
        t = int(args[1])
    except ValueError:
        return
    bans = _load_bans()
    if str(t) in bans:
        del bans[str(t)]
        _save_bans(bans)
        _safe_reply(message, f"✅ Unbanned `{t}`.", parse_mode="Markdown")
    else:
        _safe_reply(message, "ℹ️ Not banned.")


# ── Env Apply Helper ────────────────────────────────────────────
def _apply_env_kv(uid, bot_id, kv_text):
    if '=' not in kv_text:
        return False, "❌ Format must be `KEY=VALUE`"
    key, _, val = kv_text.partition('=')
    key = key.strip()
    val = val.strip().strip('"').strip("'")
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$', key):
        return False, "❌ Invalid env key name."
    if _SCANNER_OK and key.upper() in scanner.BLOCKED_ENV_KEYS:
        return False, f"🚫 Key `{key}` is reserved/blocked."
    folder = get_bot_folder(uid, bot_id)
    existing = read_env_file(os.path.join(folder, ".env"))
    existing[key] = val
    # Simulate token check
    extra_tokens = []
    if _SCANNER_OK:
        extra_tokens = scanner.extract_tokens(val)
        if val == TOKEN:
            return False, "🚫 Host bot token cannot be assigned to a hosted bot."
    if val.strip():
        conflicts = _check_token_conflicts(uid, bot_id, folder, extra_tokens=extra_tokens, check_running=True)
        if conflicts:
            return False, "🚫 Token conflict:\n" + "\n".join(conflicts[:3])
    write_env_file(os.path.join(folder, ".env"), existing)
    _register_bot_tokens(uid, bot_id, folder, extra_tokens=extra_tokens)
    return True, f"✅ Saved `{key}` to `.env` (value masked). Restart bot to apply."


# ── Callback Router ─────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: True)
def on_callback(call):
    uid = call.from_user.id
    data = call.data
    if _is_banned(uid):
        try:
            bot.answer_callback_query(call.id, "🚫 Banned.", show_alert=True)
        except Exception:
            pass
        return
    if _killswitch_on() and not _is_admin(uid) and data not in ("home", "ping", "stats"):
        try:
            bot.answer_callback_query(call.id, "🔴 Disabled.", show_alert=True)
        except Exception:
            pass
        return
    if not _rate_ok(uid):
        try:
            bot.answer_callback_query(call.id, "⏳ Slow down.", show_alert=True)
        except Exception:
            pass
        return
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    try:
        if data == "home":
            cmd_start(call.message)
        elif data == "mylist":
            cmd_list(call.message)
        elif data == "upload_instr":
            _safe_edit(call,
                "📤 **Deploy New Bot**\n\n"
                "▰ Send a `.py` or `.js` file → single-file bot\n"
                "▰ Send a `.zip` archive → multi-file project\n"
                "▰ Send `.env` → attach securely to a bot\n\n"
                "🛡 Every file is scanned for malware & token collisions.",
                parse_mode="Markdown", reply_markup=kb_home(uid))
        elif data == "ping":
            _safe_edit(call, "🏓 Pong!", reply_markup=kb_home(uid))
        elif data == "stats":
            cmd_stats(call.message)
        elif data == "quickdel":
            _cb_quickdel(call)
        elif data.startswith("bot:"):
            _cb_open_bot(call, data.split(":", 1)[1])
        elif data.startswith("start:"):
            _cb_start(call, data.split(":", 1)[1])
        elif data.startswith("stop:"):
            _cb_stop(call, data.split(":", 1)[1])
        elif data.startswith("restart:"):
            _cb_restart(call, data.split(":", 1)[1])
        elif data.startswith("logs:"):
            _cb_logs(call, data.split(":", 1)[1], refresh=False)
        elif data.startswith("logsref:"):
            _cb_logs(call, data.split(":", 1)[1], refresh=True)
        elif data.startswith("logdl:"):
            _cb_logdl(call, data.split(":", 1)[1])
        elif data.startswith("info:"):
            _cb_info(call, data.split(":", 1)[1])
        elif data.startswith("env:"):
            _cb_env(call, data.split(":", 1)[1])
        elif data.startswith("envadd:"):
            _cb_envadd(call, data.split(":", 1)[1])
        elif data.startswith("envdel:"):
            _cb_envdel(call, data.split(":", 1)[1])
        elif data.startswith("envdelk:"):
            _cb_envdelk(call, data)
        elif data.startswith("envwipe:"):
            _cb_envwipe(call, data.split(":", 1)[1])
        elif data.startswith("envupl:"):
            _cb_envupl(call, data.split(":", 1)[1])
        elif data.startswith("envtgt:"):
            _cb_envtgt(call, data.split(":", 1)[1])
        elif data.startswith("pkg:"):
            _cb_pkg(call, data.split(":", 1)[1])
        elif data.startswith("pkgpip:"):
            _cb_pkgpip(call, data.split(":", 1)[1])
        elif data.startswith("pkgnpm:"):
            _cb_pkgnpm(call, data.split(":", 1)[1])
        elif data.startswith("clone:"):
            _cb_clone(call, data.split(":", 1)[1])
        elif data.startswith("export:"):
            _cb_export(call, data.split(":", 1)[1])
        elif data.startswith("sched:"):
            _cb_sched(call, data.split(":", 1)[1])
        elif data.startswith("schedauto:"):
            _cb_schedauto(call, data.split(":", 1)[1])
        elif data.startswith("schedset:"):
            _cb_schedset(call, data.split(":", 1)[1])
        elif data.startswith("schedclr:"):
            _cb_schedclr(call, data.split(":", 1)[1])
        elif data.startswith("del:"):
            _cb_del(call, data.split(":", 1)[1])
        elif data.startswith("delyes:"):
            _cb_delyes(call, data.split(":", 1)[1])
        elif data.startswith("delno:"):
            _cb_open_bot(call, data.split(":", 1)[1])
        elif data == "adm":
            _cb_admin_panel(call)
        elif data == "adm_ks":
            cmd_killswitch(call.message)
        elif data == "adm_restartall":
            cmd_restartall(call.message)
        elif data == "adm_clear":
            cmd_clear(call.message)
    except Exception as e:
        logger.error(f"callback {data}: {e}", exc_info=True)
        _safe_send(uid, f"❌ Error processing action: {e}", viewer_id=uid)


def _check_bot_owner(bot_id, uid):
    meta = get_bot_meta(bot_id)
    if not meta:
        return None, "❌ Bot not found"
    if meta['user_id'] != uid and uid != OWNER_ID:
        return None, "🚫 Not your bot"
    return meta, None


def _cb_quickdel(call):
    uid = call.from_user.id
    bots = get_user_bots(uid)
    if not bots:
        _safe_edit(call, "📂 No bots to delete.", reply_markup=kb_home(uid))
        return
    mk = types.InlineKeyboardMarkup(row_width=1)
    for b in bots:
        mk.add(types.InlineKeyboardButton(
            f"🗑 {b['name']} ({b['bot_id']})", callback_data=f"del:{b['bot_id']}"))
    mk.add(types.InlineKeyboardButton("« Back", callback_data="mylist"))
    _safe_edit(call, "⚠️ Select a bot to delete (only your own bots):", reply_markup=mk)


def _cb_open_bot(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_edit(call, err, reply_markup=kb_home(uid))
        return
    card = render_bot_card(meta['user_id'], meta)
    _safe_edit(call, card, parse_mode="Markdown",
               reply_markup=kb_bot_panel(meta['user_id'], meta))


def _cb_start(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    ok, msg = start_bot(bid, notify_uid=uid)
    _safe_send(uid, f"🚀 {msg}", viewer_id=uid)
    _cb_open_bot(call, bid)


def _cb_stop(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    stop_bot(bid, manual=True)
    _safe_send(uid, "⏹ Stopped.", viewer_id=uid)
    _cb_open_bot(call, bid)


def _cb_restart(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    stop_bot(bid, manual=False)
    time.sleep(0.5)
    ok, msg = start_bot(bid, notify_uid=uid)
    _safe_send(uid, f"🔄 {msg}", viewer_id=uid)
    _cb_open_bot(call, bid)


def _cb_logs(call, bid, refresh=False):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_edit(call, err)
        return
    txt = render_logs_panel(meta['user_id'], meta)
    _safe_edit(call, txt, parse_mode="Markdown", reply_markup=kb_logs_panel(bid))


def _cb_logdl(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    lp = os.path.join(get_bot_folder(meta['user_id'], bid), "bot.log")
    if not os.path.exists(lp):
        _safe_send(uid, "ℹ️ No log file.", viewer_id=uid)
        return
    try:
        with open(lp, "rb") as f:
            bot.send_document(uid, f, caption=f"📜 Log — {meta['name']} ({bid})")
    except Exception as e:
        _safe_send(uid, f"❌ {e}", viewer_id=uid)


def _cb_info(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_edit(call, err)
        return
    _safe_edit(call, render_inspect_panel(meta['user_id'], meta),
               parse_mode="Markdown", reply_markup=kb_bot_panel(meta['user_id'], meta))


def _cb_env(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_edit(call, err)
        return
    card, _ = render_env_panel(meta['user_id'], meta)
    _safe_edit(call, card, parse_mode="Markdown", reply_markup=kb_env_panel(bid))


def _cb_envadd(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    _pending[uid] = {"action": "set_env", "bot_id": bid}
    _safe_send(uid,
        "📝 Send in format:\n`KEY=VALUE`\n\nExample: `BOT_TOKEN=123456:ABC...`\n/cancel to abort",
        parse_mode="Markdown", viewer_id=uid)


def _cb_envdel(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_edit(call, err)
        return
    env_path = os.path.join(get_bot_folder(meta['user_id'], bid), ".env")
    vals = read_env_file(env_path)
    if not vals:
        _safe_send(uid, "ℹ️ No keys in .env.", viewer_id=uid)
        return
    mk = types.InlineKeyboardMarkup(row_width=1)
    for k in vals.keys():
        mk.add(types.InlineKeyboardButton(f"🗑 {k}", callback_data=f"envdelk:{bid}:{k}"))
    mk.add(types.InlineKeyboardButton("« Back", callback_data=f"env:{bid}"))
    _safe_send(uid, "Select a key to delete:", reply_markup=mk, viewer_id=uid)


def _cb_envdelk(call, data):
    uid = call.from_user.id
    parts = data.split(":", 2)
    if len(parts) != 3:
        return
    _, bid, key = parts
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    folder = get_bot_folder(meta['user_id'], bid)
    env_path = os.path.join(folder, ".env")
    vals = read_env_file(env_path)
    if key in vals:
        del vals[key]
        write_env_file(env_path, vals)
        _register_bot_tokens(meta['user_id'], bid, folder)
        _safe_send(uid, f"✅ Removed `{key}`.", parse_mode="Markdown", viewer_id=uid)
    else:
        _safe_send(uid, "ℹ️ Key not found.", viewer_id=uid)
    _cb_env(call, bid)


def _cb_envwipe(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    folder = get_bot_folder(meta['user_id'], bid)
    env_path = os.path.join(folder, ".env")
    if os.path.exists(env_path):
        os.remove(env_path)
    _unregister_bot_tokens(bid)
    _register_bot_tokens(meta['user_id'], bid, folder)
    _safe_send(uid, "🧹 `.env` wiped.", viewer_id=uid)
    _cb_env(call, bid)


def _cb_envupl(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    _pending[uid] = {"action": "upload_env", "bot_id": bid}
    _safe_send(uid, "📎 Now send your `.env` file (or /cancel).", viewer_id=uid)


def _cb_envtgt(call, bid):
    uid = call.from_user.id
    content = _pending_env_temp.pop(uid, None)
    if content is None:
        _safe_send(uid, "❌ Upload expired. Send `.env` again.", viewer_id=uid)
        return
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    text = content.decode("utf-8", errors="ignore")
    if _SCANNER_OK:
        audit = scanner.audit_env_content(text)
        if audit["errors"]:
            _safe_send(uid, "❌ Invalid .env:\n" + "\n".join(audit["errors"][:5]), viewer_id=uid)
            return
        new_tokens = audit["tokens"]
    else:
        new_tokens = []
    folder = get_bot_folder(uid, bid)
    conflicts = _check_token_conflicts(uid, bid, folder, extra_tokens=new_tokens, check_running=True)
    if conflicts:
        _safe_send(uid, "🚫 Token conflict:\n" + "\n".join(conflicts[:3]), viewer_id=uid)
        return
    with open(os.path.join(folder, ".env"), "wb") as f:
        f.write(content)
    _register_bot_tokens(uid, bid, folder, extra_tokens=new_tokens)
    _safe_send(uid, "✅ `.env` applied.", viewer_id=uid)
    _cb_env(call, bid)


def _cb_pkg(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_edit(call, err)
        return
    txt = (
        f"📦 **Dependency Center**\n"
        f"Bot: `{meta['name']}` (`{bid}`)\n\n"
        "🛡 Security: PyPI JSON audit + wheel-only install + npm `--ignore-scripts`."
    )
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.row(
        types.InlineKeyboardButton("🐍 Install PyPI", callback_data=f"pkgpip:{bid}"),
        types.InlineKeyboardButton("🟠 Install NPM", callback_data=f"pkgnpm:{bid}")
    )
    mk.add(types.InlineKeyboardButton("« Back to Bot", callback_data=f"bot:{bid}"))
    _safe_edit(call, txt, parse_mode="Markdown", reply_markup=mk)


def _cb_pkgpip(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    _pending[uid] = {"action": "pkg_pip", "bot_id": bid}
    _safe_send(uid, "🐍 Send PyPI package name (e.g. `requests` or `requests==2.31.0`)\n/cancel to abort",
               parse_mode="Markdown", viewer_id=uid)


def _cb_pkgnpm(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    _pending[uid] = {"action": "pkg_npm", "bot_id": bid}
    _safe_send(uid, "🟠 Send NPM package name (e.g. `axios`)\n/cancel to abort",
               parse_mode="Markdown", viewer_id=uid)


def _cb_clone(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    if len(get_user_bots(uid)) >= get_user_bot_limit(uid):
        _safe_send(uid, "⚠️ Bot limit reached.", viewer_id=uid)
        return
    src = get_bot_folder(meta['user_id'], bid)
    new_id = generate_bot_id()
    dst = get_bot_folder(uid, new_id)

    def _ignore(dirpath, names):
        return [n for n in names if n in ('.tmp', '__pycache__', 'node_modules', '.git', '.env') or n == 'bot.log' or n.startswith('bot.log.')]

    try:
        shutil.copytree(src, dst, ignore=_ignore)
    except Exception as e:
        shutil.rmtree(dst, ignore_errors=True)
        _safe_send(uid, f"❌ Clone failed: {e}", viewer_id=uid)
        return
    new_meta = _create_bot_record(uid, f"{meta['name']}-copy", new_id, dst, meta['main_file'], meta['kind'])
    _safe_send(uid,
        f"♻️ Cloned as `{new_meta['name']}` (`{new_id}`)\n"
        "ℹ️ `.env` not copied for token safety — set a different token before starting.",
        parse_mode="Markdown", viewer_id=uid)
    _cb_open_bot(call, new_id)


def _cb_export(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_send(uid, err, viewer_id=uid)
        return
    folder = get_bot_folder(meta['user_id'], bid)
    tmp_zip = os.path.join(tempfile.gettempdir(), f"nova_{bid}_{int(time.time())}.zip")
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(folder):
                dirs[:] = [d for d in dirs if d not in ('.tmp', '__pycache__', 'node_modules', '.git')]
                for fn in files:
                    if fn == '.env' or fn == 'bot.log' or fn.startswith('bot.log.'):
                        continue
                    full = os.path.join(root, fn)
                    arc = os.path.relpath(full, folder)
                    zf.write(full, arc)
        with open(tmp_zip, "rb") as f:
            bot.send_document(uid, f, caption=f"⬇ Export — {meta['name']} ({bid})\n(.env excluded for security)")
    except Exception as e:
        _safe_send(uid, f"❌ Export error: {e}", viewer_id=uid)
    finally:
        try:
            os.remove(tmp_zip)
        except Exception:
            pass


def _cb_sched(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        _safe_edit(call, err)
        return
    txt = (
        f"⏰ **Auto / Schedule — `{meta['name']}`**\n\n"
        f"♻️ Auto-Restart : {'ON' if meta.get('auto_restart') else 'OFF'}\n"
        f"🕒 Daily Restart: `{meta.get('restart_time') or 'Not set'}`"
    )
    mk = types.InlineKeyboardMarkup(row_width=1)
    mk.add(types.InlineKeyboardButton(
        f"♻️ Toggle Auto-Restart ({'ON' if meta.get('auto_restart') else 'OFF'})",
        callback_data=f"schedauto:{bid}"))
    mk.add(types.InlineKeyboardButton("🕒 Set Daily UTC Time (HH:MM)", callback_data=f"schedset:{bid}"))
    mk.add(types.InlineKeyboardButton("🧹 Clear Schedule", callback_data=f"schedclr:{bid}"))
    mk.add(types.InlineKeyboardButton("« Back to Bot", callback_data=f"bot:{bid}"))
    _safe_edit(call, txt, parse_mode="Markdown", reply_markup=mk)


def _cb_schedauto(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        return
    new_val = not meta.get('auto_restart', True)
    meta['auto_restart'] = new_val
    db_update_bot_field(bid, 'auto_restart', 1 if new_val else 0)
    if new_val and is_bot_running(bid):
        _ensure_supervisor(bid)
    _cb_sched(call, bid)


def _cb_schedset(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        return
    _pending[uid] = {"action": "sched_set", "bot_id": bid}
    _safe_send(uid, "🕒 Send daily restart time in UTC `HH:MM` (e.g. `04:00`)\n/cancel to abort",
               parse_mode="Markdown", viewer_id=uid)


def _cb_schedclr(call, bid):
    uid = call.from_user.id
    meta, err = _check_bot_owner(bid, uid)
    if err:
        return
    meta['restart_time'] = None
    db_update_bot_field(bid, 'restart_time', None)
    _safe_send(uid, "🧹 Schedule cleared.", viewer_id=uid)
    _cb_sched(call, bid)


def _cb_del(call, bid):
    uid = call.from_user.id
    meta = get_bot_meta(bid)
    if not meta:
        _safe_edit(call, "❌ Bot not found.")
        return
    if meta['user_id'] != uid and uid != OWNER_ID:
        _safe_send(uid, "🚫 You can only delete your own bots.", viewer_id=uid)
        return
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.row(
        types.InlineKeyboardButton("☠ Confirm Delete", callback_data=f"delyes:{bid}"),
        types.InlineKeyboardButton("✖ Cancel", callback_data=f"bot:{bid}")
    )
    _safe_edit(call, f"⚠️ Permanently delete **{meta['name']}** (`{bid}`) and all its files?",
               parse_mode="Markdown", reply_markup=mk)


def _cb_delyes(call, bid):
    uid = call.from_user.id
    meta = get_bot_meta(bid)
    if not meta:
        _safe_edit(call, "❌ Already deleted.")
        return
    if meta['user_id'] != uid and uid != OWNER_ID:
        _safe_send(uid, "🚫 Permission denied.", viewer_id=uid)
        return
    # Stop process
    stop_bot(bid, manual=True)
    _unregister_bot_tokens(bid)
    folder = get_bot_folder(meta['user_id'], bid)
    shutil.rmtree(folder, ignore_errors=True)
    db_delete_bot(bid)
    _safe_edit(call, f"🗑 Deleted `{meta['name']}` (`{bid}`).", parse_mode="Markdown",
               reply_markup=kb_home(uid))


def _cb_admin_panel(call):
    uid = call.from_user.id
    if not _is_admin(uid):
        return
    total_bots = sum(len(v) for v in user_bots_cache.values())
    txt = (
        "👑 **ADMIN CORE**\n\n"
        f"👥 Users: `{len(active_users)}` | 🤖 Bots: `{total_bots}`\n"
        f"🟢 Running: `{len(running_bots)}`\n"
        f"🚫 Banned: `{len(_load_bans())}`"
    )
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.row(
        types.InlineKeyboardButton("♻️ Restart All", callback_data="adm_restartall"),
        types.InlineKeyboardButton("🧹 Clear Logs", callback_data="adm_clear")
    )
    mk.add(types.InlineKeyboardButton("« Home", callback_data="home"))
    _safe_edit(call, txt, parse_mode="Markdown", reply_markup=mk)


# ── Scheduled Restart Daemon ────────────────────────────────────
def _scheduler_loop():
    while True:
        try:
            now = datetime.now(timezone.utc)
            hhmm = now.strftime("%H:%M")
            date_key = now.strftime("%Y-%m-%d %H:%M")
            for uid, bots in list(user_bots_cache.items()):
                for bid, meta in list(bots.items()):
                    rt = meta.get('restart_time')
                    if rt and rt == hhmm and _last_sched_restart.get(bid) != date_key:
                        _last_sched_restart[bid] = date_key
                        if is_bot_running(bid):
                            stop_bot(bid, manual=False)
                            time.sleep(0.5)
                            start_bot(bid)
        except Exception as e:
            logger.warning(f"scheduler: {e}")
        time.sleep(30)


# ── Pending Text Input Handler & Button Texts ───────────────────
BUTTON_TEXTS = {
    "📂 My Bots": cmd_list,
    "📤 Upload": lambda m: _safe_reply(m, "📤 Send a `.py`, `.js`, `.zip` or `.env` file."),
    "⚡ Ping": cmd_ping,
    "📊 Stats": cmd_stats,
    "👑 Admin Panel": lambda m: cmd_stats(m) if _is_admin(m.from_user.id) else None,
    "❓ Help": cmd_help,
}


@bot.message_handler(func=lambda m: True)
def handle_any_text(message):
    uid = message.from_user.id
    txt = (message.text or "").strip()
    if not txt:
        return
    if _is_banned(uid):
        return
    if txt == "/cancel":
        _pending.pop(uid, None)
        _pending_env_temp.pop(uid, None)
        _safe_reply(message, "✖ Cancelled.")
        return

    # Pending multi-step actions
    if uid in _pending:
        act = _pending[uid]
        action = act.get("action")
        bid = act.get("bot_id")

        if action == "set_env":
            _pending.pop(uid, None)
            meta = get_bot_meta(bid)
            if not meta or meta['user_id'] != uid:
                _safe_reply(message, "❌ Invalid bot.")
                return
            ok, msg = _apply_env_kv(uid, bid, txt)
            try:
                bot.delete_message(message.chat.id, message.message_id)
            except Exception:
                pass
            _safe_send(uid, msg, parse_mode="Markdown", viewer_id=uid)
            if ok:
                card, _ = render_env_panel(uid, meta)
                _safe_send(uid, card, parse_mode="Markdown", reply_markup=kb_env_panel(bid), viewer_id=uid)
            return

        if action == "pkg_pip":
            _pending.pop(uid, None)
            _safe_send(uid, f"🔍 Auditing `{txt}`...", parse_mode="Markdown", viewer_id=uid)
            ok, msg = install_pip_for_bot(uid, bid, txt, viewer_id=uid)
            _safe_reply(message, msg, parse_mode="Markdown")
            return

        if action == "pkg_npm":
            _pending.pop(uid, None)
            _safe_send(uid, f"🔍 Auditing npm `{txt}`...", parse_mode="Markdown", viewer_id=uid)
            ok, msg = install_npm_for_bot(uid, bid, txt)
            _safe_reply(message, msg, parse_mode="Markdown")
            return

        if action == "sched_set":
            _pending.pop(uid, None)
            if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', txt):
                _safe_reply(message, "❌ Format must be `HH:MM` UTC (e.g. `04:00`).")
                return
            meta = get_bot_meta(bid)
            if meta:
                meta['restart_time'] = txt
                db_update_bot_field(bid, 'restart_time', txt)
                _safe_reply(message, f"✅ Daily restart set to `{txt}` UTC.", parse_mode="Markdown")
            return

        _pending.pop(uid, None)

    # Normal button texts
    if txt in BUTTON_TEXTS:
        fn = BUTTON_TEXTS[txt]
        if fn:
            fn(message)
        return

    # Silent ignore other text


# ── Cleanup & Main ──────────────────────────────────────────────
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
    threading.Thread(target=auto_start_saved_bots, daemon=True).start()
    threading.Thread(target=_scheduler_loop, daemon=True).start()
    logger.info("=" * 50)
    logger.info("⚡ NOVA CORE — Secure Multi-Bot Hosting")
    logger.info(f"🔑 Owner: {OWNER_ID}")
    logger.info(f"🛡️  Admins: {len(admin_ids)}")
    logger.info(f"🔍 Scanner: {'✅ ACTIVE' if _SCANNER_OK else '❌ MISSING'}")
    logger.info("=" * 50)
    keep_alive()
    run_polling()