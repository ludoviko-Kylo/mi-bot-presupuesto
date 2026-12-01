import hashlib
import hmac
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from typing import Generator, Any, Optional, List, Dict
import config

_lock = threading.Lock()

def is_postgres() -> bool:
    """Verifica si la base de datos configurada es PostgreSQL / Supabase en la nube."""
    url = (getattr(config, "DATABASE_URL", None) or "").strip().lower()
    return url.startswith("postgresql://") or url.startswith("postgres://")

def get_normalized_pg_url() -> str:
    """Convierte prefijos postgres:// a postgresql:// para compatibilidad con psycopg2."""
    url = (getattr(config, "DATABASE_URL", None) or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url

class PgCursorWrapper:
    """
    Wrapper para el cursor de psycopg2 que unifica la interfaz con la de sqlite3:
    1. Traduce marcadores de parámetros '?' a '%s'.
    2. Emula cursor.lastrowid en sentencias INSERT mediante RETURNING id.
    """
    def __init__(self, raw_cursor):
        self._cursor = raw_cursor
        self.lastrowid = None

    def execute(self, query: str, params: Any = None):
        # Convertir placeholders '?' a '%s' para PostgreSQL
        pg_query = query.replace("?", "%s")

        is_insert = pg_query.strip().upper().startswith("INSERT INTO")
        has_returning = "RETURNING" in pg_query.upper()

        if is_insert and not has_returning and "transactions" in pg_query:
            pg_query_with_returning = pg_query.rstrip(";\n ") + " RETURNING id;"
            try:
                if params is not None:
                    self._cursor.execute(pg_query_with_returning, params)
                else:
                    self._cursor.execute(pg_query_with_returning)
                row = self._cursor.fetchone()
                if row:
                    self.lastrowid = row["id"] if isinstance(row, dict) else row[0]
                return self
            except Exception:
                # Si fallara la cláusula RETURNING, reintentar la consulta original
                pass

        if params is not None:
            self._cursor.execute(pg_query, params)
        else:
            self._cursor.execute(pg_query)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def fetchmany(self, size=None):
        return self._cursor.fetchmany(size)

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def __getattr__(self, name):
        return getattr(self._cursor, name)

def get_connection():
    """Establece conexión a PostgreSQL (si DATABASE_URL está definida) o SQLite local."""
    if is_postgres():
        try:
            import psycopg2
            from psycopg2.extras import RealDictCursor
        except ImportError:
            raise ImportError(
                "La variable DATABASE_URL está configurada para PostgreSQL, pero falta la librería psycopg2.\n"
                "Instálala con: pip install psycopg2-binary"
            )
        dsn = get_normalized_pg_url()
        # Agregar sslmode=require si nos conectamos a proveedores cloud como Supabase o Neon
        conn_kwargs = {
            "cursor_factory": RealDictCursor,
            "connect_timeout": 10
        }
        if "sslmode" not in dsn and any(host in dsn for host in ("supabase", "render", "railway", "neon")):
            conn_kwargs["sslmode"] = "require"
        return psycopg2.connect(dsn, **conn_kwargs)
    else:
        conn = sqlite3.connect(getattr(config, "DATABASE_PATH", "presupuesto.db"), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

@contextmanager
def get_db_cursor() -> Generator[Any, None, None]:
    """Context manager seguro para ejecutar transacciones en SQLite o PostgreSQL."""
    with _lock:
        conn = get_connection()
        raw_cursor = conn.cursor()
        cursor = PgCursorWrapper(raw_cursor) if is_postgres() else raw_cursor
        try:
            yield cursor
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                raw_cursor.close()
            except Exception:
                pass
            conn.close()

def init_db() -> None:
    """Crea las tablas e índices si no existen tanto en PostgreSQL como en SQLite."""
    with get_db_cursor() as cursor:
        if is_postgres():
            # Esquema optimizado para PostgreSQL / Supabase
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    currency TEXT DEFAULT '$',
                    web_pin_hash TEXT DEFAULT '',
                    web_token TEXT DEFAULT '',
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS web_pin_hash TEXT DEFAULT '';")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS web_token TEXT DEFAULT '';")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS transactions (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    type VARCHAR(10) NOT NULL CHECK(type IN ('gasto', 'ingreso')),
                    amount NUMERIC(12, 2) NOT NULL CHECK(amount > 0),
                    category TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );
            """)

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_transactions_user_date 
                ON transactions(user_id, created_at);
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_transactions_user_type 
                ON transactions(user_id, type);
            """)
        else:
            # Esquema estándar para SQLite local
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    currency TEXT DEFAULT '$',
                    web_pin_hash TEXT DEFAULT '',
                    web_token TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("PRAGMA table_info(users);")
            existing_cols = {row["name"] for row in cursor.fetchall()}
            if "web_pin_hash" not in existing_cols:
                cursor.execute("ALTER TABLE users ADD COLUMN web_pin_hash TEXT DEFAULT '';")
            if "web_token" not in existing_cols:
                cursor.execute("ALTER TABLE users ADD COLUMN web_token TEXT DEFAULT '';")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    type TEXT NOT NULL CHECK(type IN ('gasto', 'ingreso')),
                    amount REAL NOT NULL CHECK(amount > 0),
                    category TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );
            """)

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_transactions_user_date 
                ON transactions(user_id, created_at);
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_transactions_user_type 
                ON transactions(user_id, type);
            """)

def get_or_create_user(user_id: int, username: str = "", first_name: str = "") -> dict:
    """Obtiene un usuario o lo registra si es nuevo (compatible con PostgreSQL y SQLite)."""
    with get_db_cursor() as cursor:
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if row:
            # Preservar el nombre/username reales si se llama sin datos (ej. desde add_transaction)
            existing_username = row["username"] or ""
            existing_first_name = row["first_name"] or ""
            new_username = username if username else existing_username
            new_first_name = first_name if first_name else existing_first_name
            if new_username != existing_username or new_first_name != existing_first_name:
                cursor.execute(
                    "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
                    (new_username, new_first_name, user_id)
                )
                cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
                row = cursor.fetchone()
            return dict(row)

        cursor.execute(
            "INSERT INTO users (user_id, username, first_name, currency) VALUES (?, ?, ?, ?)",
            (user_id, username or "", first_name or "Usuario", getattr(config, "DEFAULT_CURRENCY", "$"))
        )
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return dict(cursor.fetchone())


def hash_pin(pin: str) -> str:
    """Genera un hash PBKDF2-HMAC-SHA256 con salt aleatorio para la clave web."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return f"{salt}${digest}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    """Verifica una clave en texto plano contra el hash almacenado en tiempo constante."""
    if not pin or not stored_hash or "$" not in stored_hash:
        return False
    salt, expected_hex = stored_hash.split("$", 1)
    candidate_hex = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return hmac.compare_digest(candidate_hex, expected_hex)


def set_user_web_pin(user_id: int, pin: str) -> None:
    """Configura la clave web del usuario y revoca sesiones anteriores."""
    clean_pin = (pin or "").strip()
    if len(clean_pin) < 4:
        raise ValueError("La clave debe tener al menos 4 caracteres.")
    pin_hash = hash_pin(clean_pin)
    with get_db_cursor() as cursor:
        cursor.execute(
            "UPDATE users SET web_pin_hash = ?, web_token = '' WHERE user_id = ?",
            (pin_hash, user_id)
        )


def authenticate_user_pin(user_id: int, pin: str) -> Optional[Dict[str, Any]]:
    """Valida la clave del perfil seleccionado y devuelve token de sesión + perfil."""
    clean_pin = (pin or "").strip()
    if not clean_pin:
        return None
    with get_db_cursor() as cursor:
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if not row:
            return None
        user = dict(row)
        stored_hash = user.get("web_pin_hash") or ""
        if not verify_pin(clean_pin, stored_hash):
            return None
        token = user.get("web_token") or ""
        if not token:
            token = secrets.token_urlsafe(32)
            cursor.execute("UPDATE users SET web_token = ? WHERE user_id = ?", (token, user_id))
        return {
            "user_id": user["user_id"],
            "display_name": user.get("first_name") or user.get("username") or f"Usuario {user['user_id']}",
            "username": user.get("username") or "",
            "currency": user.get("currency") or getattr(config, "DEFAULT_CURRENCY", "$"),
            "token": token,
        }


def get_user_by_web_token(token: str) -> Optional[Dict[str, Any]]:
    """Obtiene el usuario autenticado por su token web o None si es inválido."""
    clean_token = (token or "").strip()
    if not clean_token:
        return None
    with get_db_cursor() as cursor:
        cursor.execute("SELECT * FROM users WHERE web_token = ?", (clean_token,))
        row = cursor.fetchone()
        if not row:
            return None
        user = dict(row)
        return {
            "user_id": user["user_id"],
            "display_name": user.get("first_name") or user.get("username") or f"Usuario {user['user_id']}",
            "username": user.get("username") or "",
            "currency": user.get("currency") or getattr(config, "DEFAULT_CURRENCY", "$"),
        }


def list_public_profiles() -> List[Dict[str, Any]]:
    """Lista los perfiles disponibles para seleccionar en la pantalla de bloqueo (sin datos financieros)."""
    with get_db_cursor() as cursor:
        cursor.execute("""
            SELECT
                u.user_id,
                u.username,
                u.first_name,
                u.web_pin_hash,
                COUNT(t.id) AS tx_count
            FROM users u
            LEFT JOIN transactions t ON t.user_id = u.user_id
            WHERE u.user_id != 99999999
            GROUP BY u.user_id, u.username, u.first_name, u.web_pin_hash, u.created_at
            ORDER BY u.created_at ASC, u.user_id ASC
        """)
        rows = cursor.fetchall()

    profiles = []
    for r in rows:
        uid = r["user_id"]
        has_pin = bool((r["web_pin_hash"] or "").strip())
        tx_count = int(r["tx_count"] or 0)
        # Ocultar el usuario genérico 1 si no tiene movimientos ni clave configurada
        if uid == 1 and tx_count == 0 and not has_pin:
            continue
        name = (r["first_name"] or "").strip()
        if not name or name == "Usuario":
            uname = (r["username"] or "").strip()
            name = f"@{uname}" if uname else f"Cuenta #{str(uid)[-4:]}"
        profiles.append({
            "user_id": uid,
            "display_name": name,
            "has_pin": has_pin,
        })
    return profiles


def update_user_currency(user_id: int, currency: str) -> None:
    """Actualiza la moneda preferida del usuario."""
    clean_currency = (currency or "").strip()[:10]
    if not clean_currency:
        return
    with get_db_cursor() as cursor:
        cursor.execute("UPDATE users SET currency = ? WHERE user_id = ?", (clean_currency, user_id))
