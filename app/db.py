import json
import sqlite3
import threading
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
DB_PATH = DATA_DIR / "app.db"

_lock = threading.Lock()

DEFAULT_SETTINGS = {
    "api_id": "",
    "api_hash": "",
    "phone": "",
    "monitored_chats": "[]",
    "allowed_domains": json.dumps(
        ["ebay.com", "ebay.us", "ebay.com.br", "rover.ebay.com", "ebay.to"]
    ),
    "auto_send": "0",
    "headless": "0",
    "reply_to_message": "1",
    "caption": "Produto adicionado ao carrinho.",
    "store_user": "",
    "store_password": "",
    "store_login_method": "google",  # google | password
    "notify_on_approval": "1",
}

# chaves que o console pode ler/gravar
SETTING_KEYS = list(DEFAULT_SETTINGS.keys())


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    DATA_DIR.mkdir(exist_ok=True)
    SCREENSHOT_DIR.mkdir(exist_ok=True)
    with _lock, _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                chat_id INTEGER,
                chat_title TEXT,
                message_id INTEGER,
                url TEXT NOT NULL,
                final_url TEXT,
                store TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                screenshot TEXT,
                sent_at REAL
            );
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                level TEXT NOT NULL,
                source TEXT NOT NULL,
                message TEXT NOT NULL
            );
            """
        )
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, value)
            )


def get_setting(key, default=""):
    with _lock, _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key, value):
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def all_settings():
    with _lock, _connect() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}


def create_task(url, final_url=None, chat_id=None, chat_title=None, message_id=None, store=None):
    with _lock, _connect() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (created_at, chat_id, chat_title, message_id, url, final_url, store) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), chat_id, chat_title, message_id, url, final_url, store),
        )
        return cur.lastrowid


def update_task(task_id, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock, _connect() as conn:
        conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*fields.values(), task_id))


def get_task(task_id):
    with _lock, _connect() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


def list_tasks(limit=100):
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def next_pending():
    with _lock, _connect() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' ORDER BY id LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def delete_task(task_id):
    with _lock, _connect() as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


def reset_needs_login_tasks():
    """Volta tarefas travadas em 'needs_login' para 'pending' e limpa o flag da loja."""
    with _lock, _connect() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', error = NULL WHERE status = 'needs_login'"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('store_needs_login', '0') "
            "ON CONFLICT(key) DO UPDATE SET value = '0'"
        )
        return cur.rowcount


def recent_task_with_url(final_url, window_seconds=600):
    with _lock, _connect() as conn:
        row = conn.execute(
            "SELECT id FROM tasks WHERE final_url = ? AND created_at > ? LIMIT 1",
            (final_url, time.time() - window_seconds),
        ).fetchone()
        return row is not None


def task_stats(hours=24):
    """Contagens por status + tarefas criadas por hora nas ultimas `hours` horas."""
    now = time.time()
    since = now - hours * 3600
    with _lock, _connect() as conn:
        by_status = {
            r["status"]: r["n"]
            for r in conn.execute("SELECT status, COUNT(*) n FROM tasks GROUP BY status")
        }
        rows = conn.execute(
            "SELECT CAST((created_at - ?) / 3600 AS INT) AS bucket, COUNT(*) n "
            "FROM tasks WHERE created_at >= ? GROUP BY bucket",
            (since, since),
        ).fetchall()
        hourly = [0] * hours
        for r in rows:
            if 0 <= r["bucket"] < hours:
                hourly[r["bucket"]] = r["n"]
        sent_24h = conn.execute(
            "SELECT COUNT(*) n FROM tasks WHERE status = 'sent' AND created_at >= ?", (since,)
        ).fetchone()["n"]
        errors_24h = conn.execute(
            "SELECT COUNT(*) n FROM logs WHERE level = 'error' AND ts >= ?", (since,)
        ).fetchone()["n"]
    return {
        "total": sum(by_status.values()),
        "by_status": by_status,
        "hourly": hourly,
        "since": since,
        "sent_24h": sent_24h,
        "errors_24h": errors_24h,
    }


def log(level, source, message):
    print(f"[{level}] {source}: {message}")
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO logs (ts, level, source, message) VALUES (?, ?, ?, ?)",
            (time.time(), level, source, message),
        )


def list_logs(limit=200):
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
