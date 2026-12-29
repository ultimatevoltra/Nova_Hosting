# security_scanner.py — Nova Hosting Security Engine v4.1 (stdlib + requests)
import re
import os
import json
import time
import hashlib
import requests

# ── Code Threat Patterns ────────────────────────────────────────
DANGEROUS_PATTERNS = [
    # ── CRITICAL ──
    (r'\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\s+/',                       'CRITICAL', 'Filesystem wipe (rm -rf /)'),
    (r'\bopen\s*\(\s*["\']/etc/shadow',                         'CRITICAL', '/etc/shadow access'),
    (r'\b(base64|codecs|zlib)\.(b64)?decode.*(exec|eval)\b',    'CRITICAL', 'Encoded code execution'),
    (r'\bcryptominer|xmrig|minerd|stratum\+tcp',                'CRITICAL', 'Crypto miner'),
    (r'\bnc\s+.*\s+-e\b',                                       'CRITICAL', 'Netcat reverse shell'),
    (r'\bLD_PRELOAD\b',                                         'CRITICAL', 'LD_PRELOAD hijack'),
    (r'/dev/tcp/\d+\.\d+\.\d+\.\d+',                            'CRITICAL', 'Bash reverse shell (/dev/tcp)'),
    (r'/dev/udp/\d+\.\d+\.\d+\.\d+',                            'CRITICAL', 'Bash reverse shell (/dev/udp)'),
    (r':\(\)\s*\{\s*:\|:&\s*\};\s*:',                           'CRITICAL', 'Fork bomb'),
    (r'\b(glob|os\.walk|listdir)\s*\(\s*["\']/(home|root|etc|proc)', 'CRITICAL', 'Host filesystem scan'),
    (r'\bsocat\s+.*tcp:',                                       'CRITICAL', 'Socat reverse shell'),
    (r'\b(?:bash|sh)\s+-i\s+.*>&',                              'CRITICAL', 'Interactive reverse shell'),

    # ── HIGH — Python ──
    (r'\bos\.system\s*\(',                                      'HIGH', 'os.system() shell exec'),
    (r'(?<!\.)\beval\s*\(',                                     'HIGH', 'eval() arbitrary code'),
    (r'(?<!\.)\bexec\s*\(',                                     'HIGH', 'exec() arbitrary code'),
    (r'\bpickle\.loads?\s*\(',                                  'HIGH', 'Pickle deserialization'),
    (r'\bmarshal\.loads?\s*\(',                                 'HIGH', 'Marshal deserialization'),
    (r'\b__builtins__\b',                                       'HIGH', 'Builtins access'),
    (r'\bimportlib\.import_module\s*\(',                        'HIGH', 'Dynamic import'),
    (r'\.__class__\.__bases__',                                 'HIGH', 'Class hijacking'),
    (r'\bpty\.spawn\s*\(',                                      'HIGH', 'PTY spawn'),
    (r'\bcrontab\s+-',                                          'HIGH', 'Cron manipulation'),
    (r'/etc/cron',                                              'HIGH', 'Cron file access'),
    (r'\bmkfifo\b',                                             'HIGH', 'Named pipe'),
    (r'\bsubprocess\.(?:call|run|Popen|check_output)\s*\([^)]*shell\s*=\s*True',
                                                                'HIGH', 'Shell injection'),
    (r'\bopen\s*\(\s*["\']/etc/(passwd|hosts|hostname|environment)', 'HIGH', 'System file access'),
    (r'\bshutil\.rmtree\s*\(\s*["\']/',                         'HIGH', 'rmtree on root path'),
    (r'\bos\.kill\s*\(\s*(?:-1|0|1)\b',                         'HIGH', 'Process kill attack'),
    (r'\b(?:requests|urllib|http\.client)\.(?:post|get)\([^)]*os\.environ',
                                                                'HIGH', 'Env token exfiltration'),
    (r'\b(?:open|Path)\s*\(\s*["\']\.\./',                      'HIGH', 'Parent directory traversal'),
    (r'\bpopen\s*\(',                                           'HIGH', 'popen shell exec'),

    # ── HIGH — JS / Node ──
    (r'require\s*\(\s*["\']child_process["\']',                 'HIGH', 'Node child_process'),
    (r'child_process',                                          'HIGH', 'Node child_process ref'),
    (r'new\s+Function\s*\(',                                    'HIGH', 'JS Function constructor'),
    (r'require\s*\(\s*["\']vm["\']',                            'HIGH', 'Node vm module'),
    (r'fs\.(?:readFile|readFileSync)\s*\(\s*["\']/(etc|proc|root)',
                                                                'HIGH', 'Node system file read'),
    (r'process\.env\s*\[[^\]]+\].*(?:fetch|axios|http|https|request)',
                                                                'HIGH', 'Node env exfil'),

    # ── MEDIUM ──
    (r'\b__import__\s*\(',                                      'MEDIUM', 'Dynamic import'),
    (r'\bos\.environ\b',                                        'MEDIUM', 'Environment access'),
    (r'\bsocket\.(connect|send|sendto)',                        'MEDIUM', 'Raw socket'),
    (r'\b(?:wget|curl)\s+https?://',                            'MEDIUM', 'External download'),
    (r'\bchmod\s+777',                                          'MEDIUM', 'World-writable perms'),
    (r'\bnohup\s+.*&\s*$',                                      'MEDIUM', 'Background persistence'),
    (r'\bssh\s+\S+@',                                           'MEDIUM', 'SSH connection'),
    (r'\bscp\s+',                                               'MEDIUM', 'SCP transfer'),
    (r'require\s*\(\s*["\'](?:fs|net|http|https)["\']',         'MEDIUM', 'Node fs/net module'),
    (r'\bdns\.resolve\b',                                       'MEDIUM', 'DNS resolution'),

    # ── LOW ──
    (r'\bsys\.path\.insert',                                    'LOW', 'sys.path manipulation'),
    (r'\bjson\.loads?\s*\(',                                    'LOW', 'JSON parse'),
]

_WEIGHT = {'CRITICAL': 45, 'HIGH': 22, 'MEDIUM': 10, 'LOW': 3}

# ── Malicious / Typosquat Packages ──────────────────────────────
KNOWN_MALICIOUS_PIP = {
    'colourama', 'python3-dateutil', 'jeilyfish', 'jeiIlyfish',
    'requests-darwin', 'setup-tools', 'pip-install', 'urlib3',
    'crypt', 'pycrypto', 'fakerdb', 'crossenv', 'django-urs',
    'mysql-python3', 'beautifulsoup', 'bs4d', 'telebot-api',
}

POPULAR_PIP = {
    'requests', 'urllib3', 'flask', 'telebot', 'pytelegrambotapi',
    'psutil', 'numpy', 'pandas', 'pillow', 'aiohttp', 'dotenv',
    'python-dotenv', 'telethon', 'pyrogram', 'aiogram', 'beautifulsoup4',
    'lxml', 'sqlalchemy', 'pydantic', 'fastapi', 'uvicorn', 'jinja2',
    'pyyaml', 'openpyxl', 'matplotlib', 'opencv-python', 'discord.py',
    'tweepy', 'selenium', 'playwright', 'pycryptodome', 'cryptography',
    'paramiko', 'redis', 'pymongo', 'mysql-connector-python', 'psycopg2-binary',
    'python-dateutil', 'pytz', 'certifi', 'charset-normalizer', 'idna',
    'werkzeug', 'click', 'itsdangerous', 'markupsafe', 'blinker',
    'gunicorn', 'gevent', 'eventlet', 'httpx', 'websockets',
}

KNOWN_MALICIOUS_NPM = {
    'event-stream', 'flatmap-stream', 'eslint-scope-fake', 'crossenv',
    'django', 'nodemon-fake', 'coa-malicious', 'rc-malicious',
}

# ── Token Regex ─────────────────────────────────────────────────
TOKEN_REGEX = re.compile(r'\b\d{6,12}:[A-Za-z0-9_-]{30,50}\b')

BLOCKED_ENV_KEYS = {
    'LD_PRELOAD', 'LD_LIBRARY_PATH', 'PATH', 'PYTHONPATH', 'PYTHONSTARTUP',
    'HOME', 'SHELL', 'USER', 'LOGNAME', 'PWD', 'OLDPWD', 'TMPDIR',
    'HOSTNAME', 'IFS', 'BASH_ENV', 'ENV', 'CDPATH', 'GLOBIGNORE',
    'PROMPT_COMMAND', 'PS4', 'SHELLOPTS', 'BASHOPTS',
}


def _is_blocked_env_key(key):
    return key.upper() in BLOCKED_ENV_KEYS


def token_fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def mask_token(token):
    if ':' in token:
        a, b = token.split(':', 1)
        return f"{a[:4]}••••{b[-4:]}"
    return token[:4] + "••••" + token[-4:]


def extract_tokens(text):
    return set(TOKEN_REGEX.findall(text or ""))


def is_binary_file(path):
    try:
        with open(path, 'rb') as f:
            chunk = f.read(4096)
        if b'\x00' in chunk:
            return True
        return False
    except Exception:
        return False


def is_symlink_zipinfo(zi):
    try:
        return (zi.external_attr >> 16) & 0o170000 == 0o120000
    except Exception:
        return False


def scan_file(path):
    """Scan a single source file. Returns dict with verdict/risk_score/all_threats."""
    threats = []
    score = 0
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            text = f.read(2 * 1024 * 1024)
    except Exception as e:
        return {"verdict": "SAFE", "risk_score": 0, "all_threats": [], "error": str(e)}
    for pattern, level, desc in DANGEROUS_PATTERNS:
        if re.search(pattern, text):
            threats.append(f"[{level}] {desc}")
            score += _WEIGHT.get(level, 5)
    score = min(score, 100)
    if score >= 60:
        verdict = "DANGEROUS"
    elif score >= 25:
        verdict = "SUSPICIOUS"
    else:
        verdict = "SAFE"
    return {"verdict": verdict, "risk_score": score, "all_threats": threats}


def audit_env_content(content):
    """Parse and validate a .env file. Returns dict with values/errors/tokens."""
    values = {}
    errors = []
    tokens = set()
    if not content:
        return {"values": values, "errors": errors, "tokens": tokens}
    for i, raw in enumerate(content.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            errors.append(f"Line {i}: missing '='")
            continue
        k, _, v = line.partition('=')
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if not re.match(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$', k):
            errors.append(f"Line {i}: invalid key '{k}'")
            continue
        if _is_blocked_env_key(k):
            errors.append(f"Line {i}: key '{k}' is blocked")
            continue
        values[k] = v
        tokens.update(extract_tokens(v))
    return {"values": values, "errors": errors, "tokens": tokens}


def audit_pip_spec(raw_spec, strict=True, allow_network=True):
    """Validate a pip install spec. Returns (ok, reason, clean_spec)."""
    spec = (raw_spec or "").strip()
    if not spec:
        return False, "empty spec", ""
    if any(ch in spec for ch in [';', '&', '|', '`', '$', '>', '<', '\n', '\r']):
        return False, "shell metacharacters", ""
    m = re.match(r'^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[A-Za-z0-9.,_-]+\])?'
                 r'(==[A-Za-z0-9._-]+|>=|<=|~=|!=|>|<)?([A-Za-z0-9._-]+)?$', spec)
    if not m:
        return False, "invalid package syntax", ""
    pkg = m.group(1).lower()
    if pkg in KNOWN_MALICIOUS_PIP:
        return False, f"known malicious package '{pkg}'", ""
    return True, "", spec


def audit_npm_spec(raw_spec):
    spec = (raw_spec or "").strip()
    if not spec:
        return False, "empty spec", ""
    if any(ch in spec for ch in [';', '&', '|', '`', '$', '>', '<', '\n', '\r']):
        return False, "shell metacharacters", ""
    m = re.match(r'^(@[A-Za-z0-9._-]+/)?([A-Za-z0-9._-]+)(@[A-Za-z0-9._-]+)?$', spec)
    if not m:
        return False, "invalid npm syntax", ""
    base = (m.group(2) or "").lower()
    if base in KNOWN_MALICIOUS_NPM:
        return False, f"known malicious npm '{base}'", ""
    return True, "", spec


def audit_requirements_file(path, strict=True):
    """Audit requirements.txt. Returns (ok, clean_specs, errors)."""
    clean = []
    errors = []
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.read().splitlines()
    except Exception as e:
        return False, [], [f"read error: {e}"]
    for i, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith(('-', 'git+', 'http:', 'https:', 'file:')):
            errors.append(f"Line {i}: unsupported source '{line[:40]}'")
            continue
        ok, reason, spec = audit_pip_spec(line, strict=strict)
        if not ok:
            errors.append(f"Line {i}: {reason} ({line[:40]})")
        else:
            clean.append(spec)
    return len(errors) == 0, clean, errors


def audit_package_json(path):
    """Audit package.json dependencies. Returns (ok, errors)."""
    errors = []
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            data = json.load(f)
    except Exception as e:
        return False, [f"JSON parse error: {e}"]
    for section in ('dependencies', 'devDependencies', 'optionalDependencies'):
        deps = data.get(section) or {}
        if not isinstance(deps, dict):
            continue
        for name in deps.keys():
            base = name.split('/')[-1].lower()
            if base in KNOWN_MALICIOUS_NPM:
                errors.append(f"Malicious npm dependency '{name}'")
    return len(errors) == 0, errors