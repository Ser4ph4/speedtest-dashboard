from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from functools import wraps
import hmac
import json
import math
import os
import sqlite3
import time

from flask import Flask, g, jsonify, make_response, redirect, render_template, request, url_for
from flask_jwt_extended import (
    JWTManager, create_access_token, set_access_cookies,
    unset_jwt_cookies, verify_jwt_in_request,
)
from werkzeug.middleware.proxy_fix import ProxyFix


def required_env(name):
    value = os.environ.get(name, '')
    if not value:
        raise RuntimeError(f'Defina a variável de ambiente {name}')
    return value


DB_PATH    = os.environ.get('DB_PATH', '/data/speedtest.db')
API_KEY    = required_env('API_KEY')
ADMIN_USER = os.environ.get('ADMIN_USER', 'admin')
ADMIN_PASS = required_env('ADMIN_PASS')

app = Flask(__name__)
app.config.update(
    JWT_SECRET_KEY=required_env('JWT_SECRET'),
    JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=24),
    JWT_TOKEN_LOCATION=['cookies'],
    JWT_COOKIE_SECURE=os.environ.get('COOKIE_SECURE') == '1',  # 1 se usar HTTPS
    JWT_COOKIE_CSRF_PROTECT=False,  # só há leituras autenticadas; SameSite=Lax cobre o resto
    JWT_COOKIE_SAMESITE='Lax',
    MAX_CONTENT_LENGTH=256 * 1024,
)
JWTManager(app)

# Só ative atrás de UM proxy reverso, senão o IP pode ser forjado
if os.environ.get('TRUST_PROXY') == '1':
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

COLUMNS = ('id, host, timestamp, download_mbps, upload_mbps, ping_ms, jitter_ms, '
           'isp, server_name, server_location, result_url')
TS_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


# ── Banco ────────────────────────────────────────────────────────────────────

def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA synchronous=NORMAL')  # seguro com WAL, menos fsync
    return conn


def get_db():
    if 'db' not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def query(sql, params=()):
    return [dict(r) for r in get_db().execute(sql, params).fetchall()]


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or '.', exist_ok=True)
    conn = connect()
    conn.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS results (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            host            TEXT NOT NULL,
            timestamp       TEXT NOT NULL,
            download_mbps   REAL,
            upload_mbps     REAL,
            ping_ms         REAL,
            jitter_ms       REAL,
            isp             TEXT,
            server_name     TEXT,
            server_location TEXT,
            result_url      TEXT,
            raw_json        TEXT,
            created_at      TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_host_ts   ON results(host, timestamp);
        CREATE INDEX IF NOT EXISTS idx_timestamp ON results(timestamp);
        DROP INDEX IF EXISTS idx_host;
    ''')
    conn.close()


# ── Auth ─────────────────────────────────────────────────────────────────────

def same(a, b):
    """Comparação em tempo constante."""
    return hmac.compare_digest(str(a).encode(), str(b).encode())


def api_key_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not same(request.headers.get('X-API-Key', ''), API_KEY):
            return jsonify(error='Invalid API key'), 401
        return f(*args, **kwargs)
    return decorated


def web_auth_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        try:
            verify_jwt_in_request()
        except Exception:
            if request.path.startswith('/api/'):
                return jsonify(error='Não autenticado'), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


# Falhas de login por IP (em memória: use 1 worker com várias threads)
failed_logins = defaultdict(deque)
MAX_FAILS, WINDOW = 5, 300


# ── Web ──────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return redirect(url_for('dashboard'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET':
        return render_template('login.html')

    attempts = failed_logins[request.remote_addr]
    now = time.monotonic()
    while attempts and now - attempts[0] > WINDOW:
        attempts.popleft()
    if len(attempts) >= MAX_FAILS:
        return jsonify(error='Muitas tentativas. Aguarde alguns minutos.'), 429

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    user_ok = same(data.get('username', ''), ADMIN_USER)
    pass_ok = same(data.get('password', ''), ADMIN_PASS)
    if not (user_ok and pass_ok):
        attempts.append(now)
        return jsonify(error='Credenciais inválidas'), 401

    failed_logins.pop(request.remote_addr, None)
    resp = make_response(jsonify(success=True))
    set_access_cookies(resp, create_access_token(identity=ADMIN_USER))
    return resp


@app.route('/logout')
def logout():
    resp = make_response(redirect(url_for('login')))
    unset_jwt_cookies(resp)
    return resp


@app.route('/dashboard')
@web_auth_required
def dashboard():
    return render_template('dashboard.html')


# ── API do agente ────────────────────────────────────────────────────────────

def section(data, key):
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def number(value, scale=1):
    """Float finito e não negativo, ou None (NULL não distorce as médias)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return round(value / scale, 2)


def normalize_ts(value):
    """Converte para UTC no formato do Ookla, para ordenar e filtrar como texto."""
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(TS_FORMAT)


@app.route('/api/push', methods=['POST'])
@api_key_required
def push_result():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error='No JSON payload'), 400

    host, raw = data.get('host'), data.get('raw')
    if not isinstance(host, str) or not host.strip() or not raw:
        return jsonify(error='Missing host or raw'), 400
    host = host.strip()[:64]

    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return jsonify(error='Invalid raw JSON'), 400
    if not isinstance(parsed, dict):
        return jsonify(error='Invalid raw JSON'), 400

    # Ookla informa bytes/s: dividir por 125000 dá Mbps
    dl = number(section(parsed, 'download').get('bandwidth'), 125_000)
    ul = number(section(parsed, 'upload').get('bandwidth'), 125_000)
    if dl is None or ul is None:
        return jsonify(error='Resultado sem download/upload'), 400

    ping = section(parsed, 'ping')
    server = section(parsed, 'server')
    ts = normalize_ts(parsed.get('timestamp'))

    db = get_db()
    with db:  # commit ou rollback automático
        cur = db.execute('''
            INSERT INTO results
                (host, timestamp, download_mbps, upload_mbps, ping_ms, jitter_ms,
                 isp, server_name, server_location, result_url, raw_json)
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (SELECT 1 FROM results WHERE host = ? AND timestamp = ?)
        ''', (
            host, ts, dl, ul,
            number(ping.get('latency')), number(ping.get('jitter')),
            str(parsed.get('isp') or ''),
            str(server.get('name') or ''),
            str(server.get('location') or ''),
            str(section(parsed, 'result').get('url') or ''),
            json.dumps(parsed, separators=(',', ':')),
            host, ts,
        ))

    return jsonify(ok=True, host=host, download_mbps=dl, duplicate=cur.rowcount == 0)


# ── API do dashboard ─────────────────────────────────────────────────────────

def int_arg(name, default, maximum):
    value = request.args.get(name, default, type=int)
    return max(1, min(value, maximum))


def filters(days=None):
    clauses, params = ['1=1'], []
    if days:
        clauses.append(f"timestamp >= strftime('{TS_FORMAT}', 'now', ?)")
        params.append(f'-{days} days')
    if host := request.args.get('host'):
        clauses.append('host = ?')
        params.append(host)
    return ' AND '.join(clauses), params


@app.route('/api/hosts')
@web_auth_required
def get_hosts():
    return jsonify([r['host'] for r in query('SELECT DISTINCT host FROM results ORDER BY host')])


@app.route('/api/stats')
@web_auth_required
def get_stats():
    where, params = filters(int_arg('days', 30, 3650))
    averages = query(
        'SELECT AVG(download_mbps) avg_dl, AVG(upload_mbps) avg_ul, '
        f'AVG(ping_ms) avg_ping, AVG(jitter_ms) avg_jitter FROM results WHERE {where}',
        params,
    )[0]
    latest = query('''
        SELECT host, download_mbps, upload_mbps, ping_ms, jitter_ms, timestamp, isp
        FROM (SELECT *, ROW_NUMBER() OVER
                  (PARTITION BY host ORDER BY timestamp DESC) AS rn
              FROM results)
        WHERE rn = 1 ORDER BY host
    ''')
    return jsonify(latest=latest, averages=averages)


@app.route('/api/results')
@web_auth_required
def get_results():
    where, params = filters(int_arg('days', 30, 3650))
    params.append(int_arg('limit', 500, 5000))
    # pega os N mais recentes e devolve em ordem cronológica
    return jsonify(query(
        f'SELECT * FROM (SELECT {COLUMNS} FROM results WHERE {where} '
        'ORDER BY timestamp DESC LIMIT ?) ORDER BY timestamp ASC',
        params,
    ))


@app.route('/api/recent')
@web_auth_required
def get_recent():
    where, params = filters()
    params.append(int_arg('limit', 20, 500))
    return jsonify(query(
        f'SELECT {COLUMNS} FROM results WHERE {where} ORDER BY timestamp DESC LIMIT ?',
        params,
    ))


init_db()  # fora do __main__ para funcionar também com gunicorn

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)