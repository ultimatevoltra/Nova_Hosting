# security_scanner.py — stdlib only
import re

DANGEROUS_PATTERNS = [
    # ── CRITICAL ──
    (r'\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\s+/',        'CRITICAL', 'Filesystem wipe (rm -rf /)'),
    (r'\bopen\s*\(\s*["\']/etc/shadow',          'CRITICAL', '/etc/shadow access'),
    (r'\b(base64|codecs)\.(b64)?decode.*exec\b','CRITICAL', 'Encoded code execution'),
    (r'\bcryptominer|xmrig|minerd|stratum',      'CRITICAL', 'Crypto mining'),
    (r'\bnc\s+.*\s+-e\b',                        'CRITICAL', 'Netcat reverse shell'),
    (r'\bLD_PRELOAD\b',                          'CRITICAL', 'LD_PRELOAD hijack'),
    (r'\brm\s+-rf\s+/',                          'CRITICAL', 'rm -rf /'),

    # ── HIGH (Python) ──
    (r'\bos\.system\s*\(',                       'HIGH', 'os.system() shell exec'),
    (r'(?<!\.)\beval\s*\(',                      'HIGH', 'eval() arbitrary code'),
    (r'(?<!\.)\bexec\s*\(',                      'HIGH', 'exec() arbitrary code'),
    (r'\bpickle\.loads?\s*\(',                   'HIGH', 'Pickle deserialization'),
    (r'\b__builtins__\b',                        'HIGH', 'Builtins access'),
    (r'\bimportlib\.import_module\s*\(',         'HIGH', 'Dynamic import'),
    (r'\.__class__\.__bases__',                  'HIGH', 'Class hijacking'),
    (r'\bpty\.spawn\s*\(',                       'HIGH', 'PTY spawn'),
    (r'\bcrontab\s+-',                           'HIGH', 'Cron manipulation'),
    (r'/etc/cron',                               'HIGH', 'Cron file access'),
    (r'\bmkfifo\b',                              'HIGH', 'Named pipe'),
    (r'\bsubprocess\.(?:call|run|Popen|check_output)\s*\([^)]*shell\s*=\s*True',
                                                 'HIGH', 'Shell injection'),
    (r'\bopen\s*\(\s*["\']/etc/(passwd|hosts|hostname)', 'HIGH', 'System file access'),
    (r'\bshutil\.rmtree\s*\(\s*["\']/',          'HIGH', 'rmtree on root path'),
    (r'\bos\.remove\s*\(\s*["\']/etc/',          'HIGH', 'Deleting system file'),

    # ── HIGH (JS / Node) ──
    (r'require\s*\(\s*["\']child_process["\']',  'HIGH', 'Node child_process'),
    (r'child_process',                           'HIGH', 'Node child_process ref'),
    (r'new\s+Function\s*\(',                     'HIGH', 'JS Function constructor'),
    (r'require\s*\(\s*["\']vm["\']',             'HIGH', 'Node vm module'),

    # ── MEDIUM ──
    (r'\b__import__\s*\(',                       'MEDIUM', 'Dynamic import'),
    (r'\bos\.environ\s*\[',                      'MEDIUM', 'Environment access'),
    (r'\bsocket\.(connect|send|sendto)',         'MEDIUM', 'Raw socket'),
    (r'\bwget\s+http|curl\s+http',               'MEDIUM', 'External download'),
    (r'\bchmod\s+777',                           'MEDIUM', 'World-writable perms'),
    (r'\bnohup\s+.*&\s*$',                       'MEDIUM', 'Background persistence'),
    (r'\bssh\s+\S+@',                            'MEDIUM', 'SSH connection'),
    (r'\bscp\s+',                                'MEDIUM', 'SCP transfer'),
    (r'\brequests\.post\s*\([^)]*token',         'MEDIUM', 'Token exfil pattern'),
    (r'require\s*\(\s*["\']fs["\']',             'MEDIUM', 'Node fs module'),
    (r'require\s*\(\s*["\']net["\']',            'MEDIUM', 'Node net module'),
    (r'require\s*\(\s*["\']http["\']',           'MEDIUM', 'Node http module'),
    (r'process\.env\b',                          'MEDIUM', 'Node process.env'),

    # ── LOW ──
    (r'\bsys\.path\.insert',                     'LOW', 'sys.path manipulation'),
    (r'\bjson\.loads?\s*\(',                     'LOW', 'JSON parse'),
]

_WEIGHT = {'CRITICAL': 40, 'HIGH': 20, 'MEDIUM': 10, 'LOW': 3}


def scan_content(content: str) -> dict:
    threats = []
    total = 0
    for pattern, severity, desc in DANGEROUS_PATTERNS:
        for m in re.finditer(pattern, content, re.IGNORECASE):
            line_no = content[:m.start()].count('\n') + 1
            threats.append(f"• {severity}: {desc} (line {line_no})")
            total += _WEIGHT.get(severity, 3)
            break
    total = min(100, total)
    if total >= 60:
        verdict, rec = 'DANGEROUS', '❌ BLOCKED'
    elif total >= 25:
        verdict, rec = 'SUSPICIOUS', '⚠️ NEEDS REVIEW'
    else:
        verdict, rec = 'SAFE', '✅ ALLOWED'
    return {'verdict': verdict, 'risk_score': total,
            'summary': f"{len(threats)} threat(s) found",
            'recommendation': rec, 'all_threats': threats}


def scan_file(path: str) -> dict:
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
    except Exception as e:
        return {'verdict': 'UNKNOWN', 'risk_score': 0,
                'summary': f'Cannot read: {e}',
                'recommendation': 'SKIP', 'all_threats': []}
    return scan_content(content)