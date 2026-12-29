# security_scanner.py — Nova Hosting Security Engine v4.0 (stdlib + requests)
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

BLOCKED_ENV_KEYS = {
    'LD_PRELOAD', 'LD_LIBRARY_PATH', 'LD_AUDIT', 'LD_DEBUG',
    'PYTHONPATH', 'PYTHONSTARTUP', 'PYTHONHOME', 'PYTHONEXECUTABLE',
    'PYTHONCASEOK', 'PYTHONNOUSERSITE', 'VIRTUAL_ENV',
    'NODE_OPTIONS', 'NODE_PATH', 'PATH', 'SHELL',
    'IFS', 'BASH_ENV', 'ENV', 'PROMPT_COMMAND', 'PS4',
    'HOME', 'TMPDIR', 'TMP', 'TEMP', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'PORT',
    'NOVA_BOT_CODE_TOKEN', 'NOVA_OWNER_ID', 'NOVA_ADMIN_ID',
    'HOST_BOT_TOKEN', 'HOST_OWNER_ID', 'HOST_ADMIN_ID',
}

TOKEN_REGEX = re.compile(r'\b(\d{6,12}):([A-Za-z0-9_-]{30,50})\b')
_ENV_KEY_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')

SUSPICIOUS_URL_PATTERNS = [
    (r'https?://\d+\.\d+\.\d+\.\d+',                        'IP-based URL'),
    (r'https?://[^/\s]+\.onion',                            'Tor onion URL'),
    (r'https?://[^/\s]+:(?!80|443|8080|8443)\d{2,5}/',      'Non-standard port URL'),
]

_PKG_CACHE = {}
_PKG_CACHE_TTL = 3600


# ── Token Helpers ───────────────────────────────────────────────
def token_fingerprint(tok: str) -> str:
    return hashlib.sha256(tok.encode('utf-8', errors='ignore')).hexdigest()[:16]


def mask_token(tok: str) -> str:
    if len(tok) <= 10:
        return '••••'
    return f"{tok[:4]}••••{tok[-4:]}"


def extract_tokens(text: str) -> list:
    if not text:
        return []
    return [m.group(0) for m in TOKEN_REGEX.finditer(text)]


def _is_blocked_env_key(key: str) -> bool:
    ku = key.upper()
    return ku in BLOCKED_ENV_KEYS or ku.startswith('BASH_FUNC_')


# ── Typosquat Detection ─────────────────────────────────────────
def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]


def _is_typosquat(name: str) -> bool:
    low = name.lower()
    if low in POPULAR_PIP:
        return False
    if len(low) < 5:
        return False
    for pop in POPULAR_PIP:
        if abs(len(low) - len(pop)) <= 1 and _levenshtein(low, pop) == 1:
            return True
    return False


# ── Code Scanning ───────────────────────────────────────────────
def scan_content(content: str) -> dict:
    threats = []
    total = 0
    for pattern, severity, desc in DANGEROUS_PATTERNS:
        for m in re.finditer(pattern, content, re.IGNORECASE):
            line_no = content[:m.start()].count('\n') + 1
            threats.append(f"• {severity}: {desc} (line {line_no})")
            total += _WEIGHT.get(severity, 3)
            break

    # URL / network indicators
    for pat, desc in SUSPICIOUS_URL_PATTERNS:
        for m in re.finditer(pat, content, re.IGNORECASE):
            threats.append(f"• MEDIUM: {desc} — {m.group(0)[:60]}")
            total += _WEIGHT['MEDIUM']
            break

    total = min(100, total)
    if total >= 50:
        verdict, rec = 'DANGEROUS', '❌ BLOCKED'
    elif total >= 25:
        verdict, rec = 'SUSPICIOUS', '⚠️ REVIEW'
    else:
        verdict, rec = 'SAFE', '✅ ALLOWED'
    return {
        'verdict': verdict,
        'risk_score': total,
        'summary': f"{len(threats)} threat(s) detected",
        'recommendation': rec,
        'all_threats': threats,
    }


def scan_file(path: str) -> dict:
    try:
        if os.path.getsize(path) > 2 * 1024 * 1024:
            return {'verdict': 'SUSPICIOUS', 'risk_score': 30,
                    'summary': 'File > 2MB (not fully scanned)',
                    'recommendation': '⚠️ REVIEW', 'all_threats': ['• Large file']}
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
        return scan_content(content)
    except Exception as e:
        return {'verdict': 'UNKNOWN', 'risk_score': 0,
                'summary': f'Cannot read: {e}',
                'recommendation': 'SKIP', 'all_threats': []}


def is_binary_file(path: str) -> bool:
    try:
        with open(path, 'rb') as f:
            head = f.read(4)
        if head.startswith(b'\x7fELF'):
            return True
        if head.startswith(b'MZ'):
            return True
        if head.startswith(b'\xfe\xed\xfa') or head.startswith(b'\xcf\xfa\xed\xfe'):
            return True
        return False
    except Exception:
        return False


def is_symlink_zipinfo(zinfo) -> bool:
    return ((zinfo.external_attr >> 16) & 0o170000) == 0o120000


# ── .env Auditing ───────────────────────────────────────────────
def audit_env_content(content: str) -> dict:
    """Parse .env safely. Returns keys, errors, tokens."""
    values = {}
    errors = []
    tokens = []
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            errors.append(f"Malformed line: {line[:40]}")
            continue
        key, _, val = line.partition('=')
        key = key.strip()
        val = val.strip()
        if val and val[0] in ('"', "'"):
            q = val[0]
            end = val.rfind(q)
            if end > 0:
                val = val[1:end]
        else:
            hi = val.find('#')
            if hi != -1:
                val = val[:hi].strip()
        if not _ENV_KEY_RE.match(key):
            errors.append(f"Invalid key: {key[:30]}")
            continue
        if _is_blocked_env_key(key):
            errors.append(f"Blocked key: {key}")
            continue
        values[key] = val
        for t in extract_tokens(val):
            tokens.append(t)
    return {'values': values, 'errors': errors, 'tokens': tokens}


# ── Package Auditing ────────────────────────────────────────────
_PIP_SPEC_RE = re.compile(
    r'^([A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?)'
    r'(\[[A-Za-z0-9,._-]+\])?'
    r'((?:(?:==|>=|<=|~=|!=|>|<)[A-Za-z0-9._*+!-]+)'
    r'(?:,(?:==|>=|<=|~=|!=|>|<)[A-Za-z0-9._*+!-]+)*)?$'
)


def audit_pip_spec(spec: str, strict: bool = True, allow_network: bool = True) -> tuple:
    """Returns (ok, reason, clean_spec). FIXED: fresh-PyPI-fetch bug."""
    spec = spec.strip()
    # Strip environment markers (e.g. "; python_version >= '3.8'")
    if ';' in spec:
        spec = spec.split(';', 1)[0].strip()
    if not spec:
        return False, "Empty package", ""
    if any(x in spec for x in ['://', 'git+', 'file:', '-e ', '--', '..', '/',
                               '\\', ';', '&&', '|', '`', '$(', '\n']):
        return False, "URL/VCS/shell syntax blocked", ""
    m = _PIP_SPEC_RE.match(spec)
    if not m:
        return False, "Invalid package name/version format", ""
    name = m.group(1).lower()
    if name in KNOWN_MALICIOUS_PIP:
        return False, f"Known malicious package: {name}", ""
    if strict and _is_typosquat(name):
        return False, f"Possible typosquat of popular package: {name}", ""
    if not allow_network:
        ok = name in POPULAR_PIP
        return ok, ("" if ok else "Not in safe allowlist"), spec

    cache_key = name
    now = time.time()
    cached = _PKG_CACHE.get(cache_key)
    pj = None
    if cached and now - cached['ts'] < _PKG_CACHE_TTL:
        cd = cached['data']
        if not cd.get('exists'):
            return False, f"Package not found on PyPI: {name}", ""
        pj = cd.get('json') or {}
    else:
        try:
            r = requests.get(f"https://pypi.org/pypi/{name}/json", timeout=6)
            if r.status_code == 404:
                _PKG_CACHE[cache_key] = {'ts': now, 'data': {'exists': False}}
                return False, f"Package not found on PyPI: {name}", ""
            if r.status_code != 200:
                return (name in POPULAR_PIP), "PyPI unavailable", spec
            pj = r.json()
            _PKG_CACHE[cache_key] = {'ts': now, 'data': {'exists': True, 'json': pj}}
        except Exception:
            return (name in POPULAR_PIP), "Offline: not in safe allowlist", spec

    releases = pj.get('releases') or {}
    if not releases:
        return False, f"No releases found for {name}", ""
    all_yanked = True
    latest_time = 0
    for ver, files in releases.items():
        for f in files:
            if not f.get('yanked', False):
                all_yanked = False
                try:
                    ut = f.get('upload_time_iso_8601') or f.get('upload_time')
                    if ut:
                        latest_time = max(
                            latest_time,
                            time.mktime(time.strptime(ut[:19], "%Y-%m-%dT%H:%M:%S"))
                        )
                except Exception:
                    pass
    if all_yanked:
        return False, f"All releases yanked for {name}", ""
    if strict and name not in POPULAR_PIP and latest_time and (now - latest_time) < 7200:
        return False, f"Package {name} is brand-new (<2h) — blocked for safety", ""
    return True, "", spec


def audit_requirements_file(path: str, strict: bool = True) -> tuple:
    """Returns (ok, clean_specs, errors)."""
    clean = []
    errors = []
    if not os.path.exists(path):
        return True, clean, errors
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()
        for line_no, raw in enumerate(lines, 1):
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if '#' in line:
                line = line.split('#', 1)[0].strip()
            if not line:
                continue
            if line.startswith('-'):
                errors.append(f"Line {line_no}: pip options not allowed ({line[:40]})")
                continue
            ok, reason, clean_spec = audit_pip_spec(line, strict=strict)
            if not ok:
                errors.append(f"Line {line_no}: {reason} ({line})")
            else:
                if clean_spec:
                    clean.append(clean_spec)
        return (len(errors) == 0), clean, errors
    except Exception as e:
        errors.append(f"Read error: {e}")
        return False, clean, errors


def audit_npm_spec(spec: str) -> tuple:
    """Returns (ok, reason, clean_spec)."""
    spec = spec.strip()
    if not spec:
        return False, "Empty package", ""
    if any(x in spec for x in ['://', 'git+', 'file:', '..', '/', '\\',
                               ';', '&&', '|', '`', '$(', '\n']):
        return False, "URL/path/shell syntax blocked", ""
    if not re.match(r'^(@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+(@[A-Za-z0-9._-]+)?$', spec):
        return False, "Invalid npm package name", ""
    base = spec.split('@')[0] if not spec.startswith('@') else '@' + spec.split('@')[1]
    if base.lower() in KNOWN_MALICIOUS_NPM:
        return False, f"Known malicious package: {base}", ""
    return True, "", spec


def audit_package_json(path: str) -> tuple:
    """Returns (ok, errors)."""
    errors = []
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            data = json.load(f)
    except Exception as e:
        return False, [f"Cannot parse package.json: {e}"]
    for section in ('dependencies', 'devDependencies', 'optionalDependencies'):
        deps = data.get(section) or {}
        for name, ver in deps.items():
            if name.lower() in KNOWN_MALICIOUS_NPM:
                errors.append(f"Malicious dependency: {name}")
            if isinstance(ver, str) and any(x in ver for x in ['://', 'git+', 'file:', '..']):
                errors.append(f"Suspicious version spec for {name}: {ver}")
    scripts = data.get('scripts') or {}
    for sname, scmd in scripts.items():
        if isinstance(scmd, str) and any(x in scmd for x in ['curl', 'wget', 'http://', 'https://']):
            errors.append(f"Suspicious script {sname}: {scmd[:60]}")
    return (len(errors) == 0), errors