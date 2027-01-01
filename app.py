import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
from flask import Flask, jsonify, request, send_from_directory

try:
    import psycopg
    from psycopg.rows import dict_row
except Exception:  # psycopg is only needed when DATABASE_URL (PostgreSQL) is configured
    psycopg = None
    dict_row = None

app = Flask(__name__)

@app.get("/")
def serve_index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")

DATA_DIR = os.environ.get("DATA_DIR") or os.getcwd()
DB_PATH = os.path.join(DATA_DIR, "hogwarts_duel.db")


def normalize_database_url(raw):
    """Normalize DATABASE_URL (e.g. Supabase Session Pooler) for psycopg."""
    url = (raw or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://") and "sslmode=" not in url:
        if url.endswith("?") or url.endswith("&"):
            url += "sslmode=require"
        elif "?" in url:
            url += "&sslmode=require"
        else:
            url += "?sslmode=require"
    return url, url.startswith("postgresql://")


DATABASE_URL, USE_PG = normalize_database_url(os.environ.get("DATABASE_URL"))

SELECT_DURATION = 15.0
VS_DURATION = 3.5
ROOM_STALE_SEC = 180.0

UNLOCK_LV = {
    "harry": 1, "hermione": 1, "draco": 1, "dumbledore": 1, "snape": 1, "voldemort": 1,
    "ron": 2, "bellatrix": 3, "mcgonagall": 4, "luna": 5, "sirius": 6, "grindelwald": 7,
    "neville": 8, "lupin": 9, "cedric": 10, "twins": 11, "lucius": 12, "tonks": 13,
    "moody": 14, "newt": 15,
}
MAX_HP = {
    "harry": 125, "hermione": 120, "draco": 115, "dumbledore": 150, "snape": 130, "voldemort": 140,
    "ron": 148, "bellatrix": 112, "mcgonagall": 136, "luna": 126, "sirius": 124, "grindelwald": 145,
    "neville": 162, "lupin": 136, "cedric": 138, "twins": 124, "lucius": 132, "tonks": 116,
    "moody": 150, "newt": 144,
}


def wins_needed(lv):
    return 10 + (lv - 1) * 10 + (lv - 1) * (lv - 2) * 5 // 2


def get_level(wins):
    w = max(0, int(wins))
    lv = 1
    while w >= wins_needed(lv):
        w -= wins_needed(lv)
        lv += 1
    return lv


# ---------------------------------------------------------------------------
# Storage layer: PostgreSQL (DATABASE_URL) with automatic SQLite fallback.
# The request handlers are written in SQLite style (`with get_db() as conn:`,
# `?` placeholders, dict-like rows). DBConn translates that to psycopg3.
# ---------------------------------------------------------------------------

_PG_SCALAR_MAX_RE = re.compile(r"\bMAX\s*\(\s*0\s*,", re.IGNORECASE)


class _InsertResult:
    """Cursor stand-in exposing `.lastrowid` for INSERT ... RETURNING id."""

    def __init__(self, lastrowid):
        self.lastrowid = lastrowid
        self.rowcount = 1

    def fetchone(self):
        return None

    def fetchall(self):
        return []


def _to_pg_sql(sql, params):
    """Translate SQLite-flavoured SQL to PostgreSQL: `?` -> `%s` and scalar
    `MAX(0, x)` (SQLite) -> `GREATEST(0, x)` (PostgreSQL)."""
    query = _PG_SCALAR_MAX_RE.sub("GREATEST(0,", sql)
    placeholders = query.count("?")
    param_count = 0 if params is None else len(params)
    if placeholders != param_count:
        raise ValueError(
            f"SQL placeholder mismatch: {placeholders} '?' but {param_count} params"
        )
    if placeholders:
        query = query.replace("%", "%%").replace("?", "%s")
    return query


class DBConn:
    """Tiny compatibility layer over a psycopg3 connection.

    - `with get_db() as conn:` commits on clean exit, rolls back on error and
      always closes the connection.
    - `conn.execute(sql, params)` accepts SQLite-style `?` placeholders and
      returns dict-like rows (`row["col"]`).
    - `INSERT INTO accounts ...` gets `RETURNING id` appended so `cur.lastrowid`
      works like it does with sqlite3.
    """

    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                self._conn.close()
            except Exception:
                pass
        return False

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def execute(self, sql, params=()):
        query = _to_pg_sql(sql, params)
        cur = self._conn.cursor()
        stripped = query.lstrip().upper()
        if stripped.startswith("INSERT INTO ACCOUNTS") and "RETURNING" not in stripped:
            returning_query = query.rstrip().rstrip(";") + " RETURNING id"
            if params:
                cur.execute(returning_query, tuple(params))
            else:
                cur.execute(returning_query)
            row = cur.fetchone()
            cur.close()
            return _InsertResult(row["id"] if row else None)
        if params:
            cur.execute(query, tuple(params))
        else:
            cur.execute(query)
        return cur


PG_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id SERIAL PRIMARY KEY,
        username TEXT UNIQUE NOT NULL,
        pw_hash TEXT NOT NULL,
        pw_salt TEXT NOT NULL,
        wins INTEGER NOT NULL DEFAULT 0,
        hell_best INTEGER NOT NULL DEFAULT 0,
        multi_wins INTEGER NOT NULL DEFAULT 0,
        multi_losses INTEGER NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        created_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rooms (
        code TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        is_quick INTEGER NOT NULL DEFAULT 0,
        p1_id INTEGER,
        p1_name TEXT,
        p1_char TEXT,
        p1_ready INTEGER NOT NULL DEFAULT 0,
        p1_state TEXT,
        p1_seen DOUBLE PRECISION NOT NULL DEFAULT 0,
        p2_id INTEGER,
        p2_name TEXT,
        p2_char TEXT,
        p2_ready INTEGER NOT NULL DEFAULT 0,
        p2_state TEXT,
        p2_seen DOUBLE PRECISION NOT NULL DEFAULT 0,
        select_deadline DOUBLE PRECISION NOT NULL DEFAULT 0,
        vs_deadline DOUBLE PRECISION NOT NULL DEFAULT 0,
        winner_side TEXT,
        settled INTEGER NOT NULL DEFAULT 0,
        seq INTEGER NOT NULL DEFAULT 0,
        events TEXT NOT NULL DEFAULT '[]',
        updated_at DOUBLE PRECISION NOT NULL
    )
    """,
)


def _connect():
    if USE_PG:
        if psycopg is None:
            raise RuntimeError("DATABASE_URL is set but psycopg is not installed")
        raw = psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
            connect_timeout=10,
            prepare_threshold=None,  # pooler-safe: no server-side prepared statements
        )
        return DBConn(raw)
    conn = sqlite3.connect(DB_PATH, timeout=8.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    if USE_PG:
        with _connect() as conn:
            # Guard against concurrent CREATE TABLE IF NOT EXISTS races between workers
            conn.execute("SELECT pg_advisory_xact_lock(?)", (810271,))
            for stmt in PG_SCHEMA:
                conn.execute(stmt)
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                pw_hash TEXT NOT NULL,
                pw_salt TEXT NOT NULL,
                wins INTEGER NOT NULL DEFAULT 0,
                hell_best INTEGER NOT NULL DEFAULT 0,
                multi_wins INTEGER NOT NULL DEFAULT 0,
                multi_losses INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                account_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rooms (
                code TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                is_quick INTEGER NOT NULL DEFAULT 0,
                p1_id INTEGER,
                p1_name TEXT,
                p1_char TEXT,
                p1_ready INTEGER NOT NULL DEFAULT 0,
                p1_state TEXT,
                p1_seen REAL NOT NULL DEFAULT 0,
                p2_id INTEGER,
                p2_name TEXT,
                p2_char TEXT,
                p2_ready INTEGER NOT NULL DEFAULT 0,
                p2_state TEXT,
                p2_seen REAL NOT NULL DEFAULT 0,
                select_deadline REAL NOT NULL DEFAULT 0,
                vs_deadline REAL NOT NULL DEFAULT 0,
                winner_side TEXT,
                settled INTEGER NOT NULL DEFAULT 0,
                seq INTEGER NOT NULL DEFAULT 0,
                events TEXT NOT NULL DEFAULT '[]',
                updated_at REAL NOT NULL
            )
        """)


_db_ready = False
_db_init_lock = threading.Lock()


def ensure_db():
    """Create tables on first use. If the import-time attempt failed (e.g. a
    transient network hiccup reaching the database), retry on first request."""
    global _db_ready
    if _db_ready:
        return
    with _db_init_lock:
        if _db_ready:
            return
        init_db()
        _db_ready = True


def get_db():
    ensure_db()
    return _connect()


def _is_unique_violation(exc):
    if isinstance(exc, sqlite3.IntegrityError):
        return "UNIQUE" in str(exc).upper()
    if psycopg is not None and isinstance(exc, psycopg.errors.UniqueViolation):
        return True
    return False


def hash_password(password, salt=None):
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 60000)
    return dk.hex(), salt


def verify_password(password, pw_hash, salt):
    calc, _ = hash_password(password, salt)
    return hmac.compare_digest(calc, pw_hash)


def serialize_account(row):
    wins = int(row["wins"])
    return {
        "id": row["id"],
        "username": row["username"],
        "wins": wins,
        "level": get_level(wins),
        "hell_best": int(row["hell_best"]),
        "multi_wins": int(row["multi_wins"]),
        "multi_losses": int(row["multi_losses"]),
    }


def get_auth_account(conn):
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    if not token:
        token = request.headers.get("X-Auth-Token", "").strip()
    if not token:
        return None
    row = conn.execute("""
        SELECT a.* FROM sessions s
        JOIN accounts a ON a.id = s.account_id
        WHERE s.token = ?
    """, (token,)).fetchone()
    return row


def clean_username(raw):
    name = (raw or "").strip()
    if len(name) < 2 or len(name) > 16:
        return None
    return name


def make_room_code(conn):
    for _ in range(40):
        code = f"{random.randint(1000, 9999)}"
        exists = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not exists:
            return code
    return secrets.token_hex(3).upper()


def cleanup_stale(conn):
    cutoff = time.time() - ROOM_STALE_SEC
    conn.execute("DELETE FROM rooms WHERE updated_at < ?", (cutoff,))


def default_state(side, char_id):
    return {
        "x": -3.9 if side == "p1" else 3.9,
        "z": 0.0,
        "yaw": 1.57 if side == "p1" else -1.57,
        "hp": MAX_HP.get(char_id or "harry", 125),
        "maxHp": MAX_HP.get(char_id or "harry", 125),
        "mana": 100,
        "shield": 0,
        "stun": 0,
        "dance": 0,
        "dot": 0,
        "walking": False,
        "walkPhase": 0,
        "recoil": 0,
        "fall": 0,
    }


def advance_room(conn, row):
    now = time.time()
    status = row["status"]
    updates = {}
    if status == "select" and row["p1_id"] and row["p2_id"]:
        both_ready = bool(row["p1_ready"]) and bool(row["p2_ready"])
        if both_ready or now >= float(row["select_deadline"]):
            p1_char = row["p1_char"] or "harry"
            p2_char = row["p2_char"] or "draco"
            updates = {
                "status": "vs",
                "p1_char": p1_char,
                "p2_char": p2_char,
                "p1_ready": 1,
                "p2_ready": 1,
                "p1_state": json.dumps(default_state("p1", p1_char)),
                "p2_state": json.dumps(default_state("p2", p2_char)),
                "vs_deadline": now + VS_DURATION,
                "updated_at": now,
            }
    elif status == "vs":
        if now >= float(row["vs_deadline"]):
            updates = {"status": "battle", "updated_at": now}
    if updates:
        sets = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE rooms SET {sets} WHERE code = ?", (*updates.values(), row["code"]))
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (row["code"],)).fetchone()
    return row


def settle_room_winner(conn, row, winner_side):
    if int(row["settled"]) or winner_side not in ("p1", "p2"):
        return row
    loser_side = "p2" if winner_side == "p1" else "p1"
    w_id = row[f"{winner_side}_id"]
    l_id = row[f"{loser_side}_id"]
    if w_id:
        conn.execute(
            "UPDATE accounts SET wins = wins + 50, multi_wins = multi_wins + 1 WHERE id = ?",
            (w_id,),
        )
    if l_id:
        conn.execute(
            "UPDATE accounts SET wins = MAX(0, wins - 10), multi_losses = multi_losses + 1 WHERE id = ?",
            (l_id,),
        )
    now = time.time()
    conn.execute(
        "UPDATE rooms SET status = 'finished', winner_side = ?, settled = 1, updated_at = ? WHERE code = ?",
        (winner_side, now, row["code"]),
    )
    return conn.execute("SELECT * FROM rooms WHERE code = ?", (row["code"],)).fetchone()


def room_view(row, me_id, since_seq=0):
    now = time.time()
    my_side = "p1" if row["p1_id"] == me_id else ("p2" if row["p2_id"] == me_id else None)
    opp_side = "p2" if my_side == "p1" else "p1"
    reveal_opp = row["status"] in ("vs", "battle", "finished")
    try:
        events = json.loads(row["events"] or "[]")
    except Exception:
        events = []
    new_events = [e for e in events if int(e.get("seq", 0)) > since_seq and e.get("by") != my_side]
    p1_state = json.loads(row["p1_state"]) if row["p1_state"] else None
    p2_state = json.loads(row["p2_state"]) if row["p2_state"] else None
    return {
        "code": row["code"],
        "status": row["status"],
        "my_side": my_side,
        "select_left": max(0.0, round(float(row["select_deadline"]) - now, 2)) if row["status"] == "select" else 0.0,
        "vs_left": max(0.0, round(float(row["vs_deadline"]) - now, 2)) if row["status"] == "vs" else 0.0,
        "p1": {
            "name": row["p1_name"],
            "char": row["p1_char"] if (my_side == "p1" or reveal_opp) else None,
            "ready": bool(row["p1_ready"]),
            "state": p1_state,
            "present": bool(row["p1_id"]),
        },
        "p2": {
            "name": row["p2_name"],
            "char": row["p2_char"] if (my_side == "p2" or reveal_opp) else None,
            "ready": bool(row["p2_ready"]),
            "state": p2_state,
            "present": bool(row["p2_id"]),
        },
        "opp_present": bool(row[f"{opp_side}_id"]) if my_side else False,
        "winner_side": row["winner_side"],
        "settled": bool(row["settled"]),
        "seq": int(row["seq"]),
        "events": new_events,
    }


try:
    ensure_db()
except Exception as exc:  # don't crash worker boot on a transient DB blip
    app.logger.warning("Database init failed at startup (%s); will retry on first request", exc)


@app.get("/api/load")
def api_load():
    # Static payload so the app shell doesn't keep triggering reload prompts
    return jsonify(ok=True, game="hogwarts-duel-3d", version=2)


@app.get("/api/ping")
def api_ping():
    return jsonify(ok=True, online=True, db=("postgres" if USE_PG else "sqlite"))


@app.post("/api/auth/register")
def api_register():
    data = request.get_json(silent=True) or {}
    username = clean_username(data.get("username"))
    password = str(data.get("password") or "")
    if not username:
        return jsonify(ok=False, error="닉네임은 2~16자로 입력해 주세요."), 400
    if len(password) < 4:
        return jsonify(ok=False, error="비밀번호는 4자 이상이어야 해요."), 400
    pw_hash, salt = hash_password(password)
    token = secrets.token_urlsafe(24)
    now = time.time()
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM accounts WHERE username = ?", (username,)).fetchone()
        if exists:
            return jsonify(ok=False, error="이미 사용 중인 닉네임이에요."), 409
        try:
            cur = conn.execute(
                "INSERT INTO accounts (username, pw_hash, pw_salt, wins, hell_best, multi_wins, multi_losses, created_at) VALUES (?, ?, ?, 0, 0, 0, 0, ?)",
                (username, pw_hash, salt, now),
            )
        except Exception as exc:
            # Race-proof duplicate username handling (sqlite3.IntegrityError / psycopg UniqueViolation)
            if _is_unique_violation(exc):
                try:
                    conn.rollback()
                except Exception:
                    pass
                return jsonify(ok=False, error="이미 사용 중인 닉네임이에요."), 409
            raise
        aid = cur.lastrowid
        conn.execute("INSERT INTO sessions (token, account_id, created_at) VALUES (?, ?, ?)", (token, aid, now))
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (aid,)).fetchone()
    return jsonify(ok=True, token=token, account=serialize_account(row))


@app.post("/api/auth/login")
def api_login():
    data = request.get_json(silent=True) or {}
    username = clean_username(data.get("username"))
    password = str(data.get("password") or "")
    if not username or not password:
        return jsonify(ok=False, error="닉네임과 비밀번호를 입력해 주세요."), 400
    with get_db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE username = ?", (username,)).fetchone()
        if not row or not verify_password(password, row["pw_hash"], row["pw_salt"]):
            return jsonify(ok=False, error="닉네임 또는 비밀번호가 맞지 않아요."), 401
        token = secrets.token_urlsafe(24)
        conn.execute("INSERT INTO sessions (token, account_id, created_at) VALUES (?, ?, ?)", (token, row["id"], time.time()))
    return jsonify(ok=True, token=token, account=serialize_account(row))


@app.get("/api/auth/me")
def api_me():
    with get_db() as conn:
        row = get_auth_account(conn)
        if not row:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        return jsonify(ok=True, account=serialize_account(row))


@app.post("/api/auth/logout")
def api_logout():
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else request.headers.get("X-Auth-Token", "").strip()
    if token:
        with get_db() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    return jsonify(ok=True)


@app.post("/api/account/single_result")
def api_single_result():
    data = request.get_json(silent=True) or {}
    delta = int(data.get("win_delta", 0))
    hell_best = data.get("hell_best")
    if delta < 0 or delta > 200:
        return jsonify(ok=False, error="잘못된 보상 값이에요."), 400
    with get_db() as conn:
        row = get_auth_account(conn)
        if not row:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        new_wins = max(0, int(row["wins"]) + delta)
        new_hb = max(int(row["hell_best"]), int(hell_best)) if hell_best is not None else int(row["hell_best"])
        conn.execute("UPDATE accounts SET wins = ?, hell_best = ? WHERE id = ?", (new_wins, new_hb, row["id"]))
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (row["id"],)).fetchone()
    return jsonify(ok=True, account=serialize_account(row))


@app.post("/api/multi/quick")
def api_multi_quick():
    with get_db() as conn:
        cleanup_stale(conn)
        acc = get_auth_account(conn)
        if not acc:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        now = time.time()
        # Check if already in an active room
        existing = conn.execute(
            "SELECT * FROM rooms WHERE (p1_id = ? OR p2_id = ?) AND status != 'finished' ORDER BY updated_at DESC LIMIT 1",
            (acc["id"], acc["id"]),
        ).fetchone()
        if existing:
            existing = advance_room(conn, existing)
            return jsonify(ok=True, room=room_view(existing, acc["id"]))
        # Find another player waiting in quick match
        waiting = conn.execute(
            "SELECT * FROM rooms WHERE is_quick = 1 AND status = 'waiting' AND p1_id != ? ORDER BY updated_at ASC LIMIT 1",
            (acc["id"],),
        ).fetchone()
        if waiting:
            conn.execute(
                "UPDATE rooms SET p2_id = ?, p2_name = ?, p2_seen = ?, status = 'select', select_deadline = ?, updated_at = ? WHERE code = ?",
                (acc["id"], acc["username"], now, now + SELECT_DURATION, now, waiting["code"]),
            )
            row = conn.execute("SELECT * FROM rooms WHERE code = ?", (waiting["code"],)).fetchone()
            return jsonify(ok=True, room=room_view(row, acc["id"]))
        # Create a new quick waiting room
        code = make_room_code(conn)
        conn.execute(
            "INSERT INTO rooms (code, status, is_quick, p1_id, p1_name, p1_seen, updated_at) VALUES (?, 'waiting', 1, ?, ?, ?, ?)",
            (code, acc["id"], acc["username"], now, now),
        )
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
    return jsonify(ok=True, room=room_view(row, acc["id"]))


@app.post("/api/multi/create")
def api_multi_create():
    with get_db() as conn:
        cleanup_stale(conn)
        acc = get_auth_account(conn)
        if not acc:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        now = time.time()
        code = make_room_code(conn)
        conn.execute(
            "INSERT INTO rooms (code, status, is_quick, p1_id, p1_name, p1_seen, updated_at) VALUES (?, 'waiting', 0, ?, ?, ?, ?)",
            (code, acc["id"], acc["username"], now, now),
        )
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
    return jsonify(ok=True, room=room_view(row, acc["id"]))


@app.post("/api/multi/join")
def api_multi_join():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip().upper()
    if not code:
        return jsonify(ok=False, error="방 코드를 입력해 주세요."), 400
    with get_db() as conn:
        cleanup_stale(conn)
        acc = get_auth_account(conn)
        if not acc:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
        if not row:
            return jsonify(ok=False, error="존재하지 않는 방 코드예요."), 404
        if row["p1_id"] == acc["id"] or row["p2_id"] == acc["id"]:
            row = advance_room(conn, row)
            return jsonify(ok=True, room=room_view(row, acc["id"]))
        if row["status"] != "waiting" or row["p2_id"]:
            return jsonify(ok=False, error="이미 게임이 시작되었거나 인원이 꽉 찼어요."), 409
        now = time.time()
        conn.execute(
            "UPDATE rooms SET p2_id = ?, p2_name = ?, p2_seen = ?, status = 'select', select_deadline = ?, updated_at = ? WHERE code = ?",
            (acc["id"], acc["username"], now, now + SELECT_DURATION, now, code),
        )
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
    return jsonify(ok=True, room=room_view(row, acc["id"]))


@app.post("/api/multi/select")
def api_multi_select():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip().upper()
    char_id = str(data.get("char") or "")
    ready = 1 if data.get("ready") else 0
    if char_id not in UNLOCK_LV:
        return jsonify(ok=False, error="올바르지 않은 캐릭터예요."), 400
    with get_db() as conn:
        acc = get_auth_account(conn)
        if not acc:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
        if not row:
            return jsonify(ok=False, error="방을 찾을 수 없어요."), 404
        if get_level(acc["wins"]) < UNLOCK_LV[char_id]:
            return jsonify(ok=False, error="아직 해금되지 않은 캐릭터예요."), 403
        side = "p1" if row["p1_id"] == acc["id"] else ("p2" if row["p2_id"] == acc["id"] else None)
        if not side:
            return jsonify(ok=False, error="이 방의 참가자가 아니에요."), 403
        now = time.time()
        conn.execute(
            f"UPDATE rooms SET {side}_char = ?, {side}_ready = ?, {side}_seen = ?, updated_at = ? WHERE code = ?",
            (char_id, ready, now, now, code),
        )
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
        row = advance_room(conn, row)
    return jsonify(ok=True, room=room_view(row, acc["id"]))


@app.post("/api/multi/sync")
def api_multi_sync():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip().upper()
    since_seq = int(data.get("since_seq") or 0)
    my_state = data.get("state")
    out_events = data.get("events") or []
    report_winner = data.get("winner_side")
    with get_db() as conn:
        acc = get_auth_account(conn)
        if not acc:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
        if not row:
            return jsonify(ok=False, error="방을 찾을 수 없어요."), 404
        side = "p1" if row["p1_id"] == acc["id"] else ("p2" if row["p2_id"] == acc["id"] else None)
        if not side:
            return jsonify(ok=False, error="이 방의 참가자가 아니에요."), 403
        now = time.time()
        seq = int(row["seq"])
        try:
            events = json.loads(row["events"] or "[]")
        except Exception:
            events = []
        if isinstance(out_events, list) and out_events:
            for ev in out_events[:10]:
                if isinstance(ev, dict):
                    seq += 1
                    ev_copy = dict(ev)
                    ev_copy["seq"] = seq
                    ev_copy["by"] = side
                    events.append(ev_copy)
            events = events[-60:]
        if isinstance(my_state, dict):
            conn.execute(
                f"UPDATE rooms SET {side}_state = ?, {side}_seen = ?, seq = ?, events = ?, updated_at = ? WHERE code = ?",
                (json.dumps(my_state), now, seq, json.dumps(events), now, code),
            )
        else:
            conn.execute(
                f"UPDATE rooms SET {side}_seen = ?, updated_at = ? WHERE code = ?",
                (now, now, code),
            )
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
        row = advance_room(conn, row)
        if row["status"] == "battle" and not int(row["settled"]) and report_winner in ("p1", "p2"):
            row = settle_room_winner(conn, row, report_winner)
        fresh_acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc["id"],)).fetchone()
    return jsonify(ok=True, room=room_view(row, acc["id"], since_seq), account=serialize_account(fresh_acc))


@app.post("/api/multi/leave")
def api_multi_leave():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip().upper()
    with get_db() as conn:
        acc = get_auth_account(conn)
        if not acc:
            return jsonify(ok=False, error="로그인이 필요해요."), 401
        row = conn.execute("SELECT * FROM rooms WHERE code = ?", (code,)).fetchone()
        if not row:
            return jsonify(ok=True)
        side = "p1" if row["p1_id"] == acc["id"] else ("p2" if row["p2_id"] == acc["id"] else None)
        if not side:
            return jsonify(ok=True)
        if row["status"] == "waiting":
            conn.execute("DELETE FROM rooms WHERE code = ?", (code,))
        elif row["status"] in ("select", "vs", "battle") and not int(row["settled"]):
            other = "p2" if side == "p1" else "p1"
            settle_room_winner(conn, row, other)
    return jsonify(ok=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
