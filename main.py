import logging
import sys
import time
from pathlib import Path

# Asegurar codificación UTF-8 en consolas Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

BASE_DIR = Path(__file__).resolve().parent
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes
)

from config import TELEGRAM_BOT_TOKEN, PORT, HOST, DATABASE_URL, APP_URL, BASE_DIR
from database import (
    init_db,
    get_db_cursor,
    is_postgres,
    list_public_profiles,
    authenticate_user_pin,
    get_user_by_web_token,
    update_user_currency
)
from handlers.basic import start_handler, help_handler, pin_handler, web_handler
from handlers.transactions import (
    expense_handler,
    income_handler,
    delete_handler,
    undo_handler,
    quick_text_handler
)
from handlers.reports import (
    balance_handler,
    today_summary_handler,
    month_summary_handler,
    week_summary_handler,
    history_handler
)
from services.transaction_service import (
    export_transactions_to_json,
    get_transactions_for_user,
    _format_transaction_for_web,
    add_transaction,
    update_transaction,
    delete_transaction,
    clear_all_transactions
)
import http.server
import socketserver
import threading
import json
from urllib.parse import urlparse
from functools import partial

# Configuración de logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("PresupuestoBot")

def run_local_server(port: int = None, host: str = None) -> None:
    """Ejecuta un servidor HTTP en segundo plano con soporte para API REST, CORS y archivos estáticos."""
    server_port = int(port if port is not None else PORT)
    server_host = str(host if host is not None else HOST)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(BASE_DIR), **kwargs)

        def log_message(self, format, *args):
            # No saturar la consola con logs de peticiones HTTP estáticas
            pass

        def _send_cors_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS, PUT")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With, X-User-Token")

        def end_headers(self):
            self._send_cors_headers()
            super().end_headers()

        def _send_json(self, status_code: int, payload_obj: dict):
            payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _read_json_body(self) -> dict:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0:
                return {}
            body = self.rfile.read(content_length)
            return json.loads(body.decode("utf-8"))

        def _get_authenticated_user(self):
            auth_header = self.headers.get("Authorization", "")
            token = ""
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()
            if not token:
                token = self.headers.get("X-User-Token", "").strip()
            if not token:
                return None
            return get_user_by_web_token(token)

        def do_OPTIONS(self):
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            clean_path = parsed.path.rstrip("/")

            if clean_path in ("/api/health", "/health"):
                db_status = "ok"
                try:
                    with get_db_cursor() as cursor:
                        cursor.execute("SELECT 1")
                        cursor.fetchone()
                except Exception as db_err:
                    db_status = "error"
                    logger.warning(f"Healthcheck DB warning: {db_err}")

                self._send_json(200, {
                    "status": "ok",
                    "app": "mi-bot-presupuesto",
                    "db": db_status
                })
                return

            # Bloquear archivos globales sin autenticación para proteger la privacidad entre perfiles
            if clean_path == "/transacciones.json":
                self._send_json(403, {"status": "error", "message": "Acceso restringido. Inicia sesión con tu clave."})
                return

            if clean_path == "/transacciones_data.js":
                js_body = b"// Modo seguro activo\nwindow.LOCAL_TRANSACTIONS = null;\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(js_body)))
                self.end_headers()
                self.wfile.write(js_body)
                return

            if clean_path == "/api/users":
                try:
                    self._send_json(200, {"status": "ok", "users": list_public_profiles()})
                except Exception as e:
                    self._send_json(500, {"status": "error", "message": str(e)})
                return

            if clean_path == "/api/auth/me":
                auth_user = self._get_authenticated_user()
                if not auth_user:
                    self._send_json(401, {"status": "error", "message": "Sesión no válida o expirada."})
                    return
                self._send_json(200, {"status": "ok", "user": auth_user})
                return

            if clean_path in ("/api/transactions", "/api/transactions/all"):
                auth_user = self._get_authenticated_user()
                if not auth_user:
                    self._send_json(401, {"status": "error", "message": "Debes ingresar tu clave para ver tus movimientos."})
                    return
                try:
                    payload = get_transactions_for_user(auth_user["user_id"])
                    self._send_json(200, payload)
                except Exception as e:
                    self._send_json(500, {"status": "error", "message": str(e)})
                return

            # Para archivos estáticos, delegar en SimpleHTTPRequestHandler
            super().do_GET()

        def do_DELETE(self):
            parsed = urlparse(self.path)
            clean_path = parsed.path.rstrip("/")

            auth_user = self._get_authenticated_user()
            if not auth_user:
                self._send_json(401, {"status": "error", "message": "No autorizado. Ingresa tu clave."})
                return

            if clean_path in ("/api/transactions", "/api/clear", "/api/reset"):
                try:
                    deleted_count = clear_all_transactions(user_id=auth_user["user_id"])
                    self._send_json(200, {
                        "status": "ok",
                        "message": "Todas tus transacciones han sido eliminadas físicamente de la base de datos.",
                        "deleted_count": deleted_count
                    })
                except Exception as e:
                    self._send_json(500, {"status": "error", "message": str(e)})
            elif clean_path.startswith("/api/transactions/"):
                try:
                    raw_id = clean_path.split("/")[-1].replace("tx_", "")
                    tx_id = int(raw_id)
                    deleted = delete_transaction(auth_user["user_id"], tx_id)
                    if not deleted:
                        self._send_json(404, {"status": "error", "message": "Transacción no encontrada o sin permiso."})
                        return
                    self._send_json(200, {"status": "ok", "deleted": True, "id": tx_id})
                except Exception as e:
                    self._send_json(400, {"status": "error", "message": str(e)})
            else:
                self.send_response(404)
                self.end_headers()

        def do_PUT(self):
            parsed = urlparse(self.path)
            clean_path = parsed.path.rstrip("/")

            auth_user = self._get_authenticated_user()
            if not auth_user:
                self._send_json(401, {"status": "error", "message": "No autorizado. Ingresa tu clave."})
                return

            if clean_path == "/api/user/currency":
                try:
                    data = self._read_json_body()
                    currency = (data.get("currency") or "").strip()
                    update_user_currency(auth_user["user_id"], currency)
                    self._send_json(200, {"status": "ok", "currency": currency})
                except Exception as e:
                    self._send_json(400, {"status": "error", "message": str(e)})
                return

            if clean_path.startswith("/api/transactions/"):
                try:
                    raw_id = clean_path.split("/")[-1].replace("tx_", "")
                    tx_id = int(raw_id)
                    data = self._read_json_body()
                    tx_type = "gasto" if data.get("type") == "expense" else (data.get("type") or "gasto")
                    amount = float(data.get("amount", 0))
                    category = data.get("category", "Otros")
                    concept = data.get("concept") or data.get("description") or ""
                    created_at = data.get("created_at") or data.get("datetime")

                    updated = update_transaction(
                        user_id=auth_user["user_id"],
                        transaction_id=tx_id,
                        type_=tx_type,
                        amount=amount,
                        category=category,
                        description=concept,
                        created_at=created_at
                    )
                    if not updated:
                        self._send_json(404, {"status": "error", "message": "Transacción no encontrada o sin permiso."})
                        return
                    self._send_json(200, {"status": "ok", "transaction": _format_transaction_for_web(updated)})
                except Exception as e:
                    self._send_json(400, {"status": "error", "message": str(e)})
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            parsed = urlparse(self.path)
            clean_path = parsed.path.rstrip("/")

            if clean_path == "/api/auth/login":
                try:
                    data = self._read_json_body()
                    user_id = int(data.get("user_id", 0))
                    pin = str(data.get("pin", "")).strip()

                    with get_db_cursor() as cursor:
                        cursor.execute("SELECT user_id, web_pin_hash FROM users WHERE user_id = ?", (user_id,))
                        row = cursor.fetchone()

                    if not row:
                        self._send_json(404, {"status": "error", "message": "Perfil no encontrado."})
                        return

                    if not (row["web_pin_hash"] or "").strip():
                        self._send_json(403, {
                            "status": "error",
                            "code": "NO_PIN",
                            "message": "Este perfil aún no tiene clave. Escribe /clave tu_clave en el bot de Telegram."
                        })
                        return

                    auth_result = authenticate_user_pin(user_id, pin)
                    if not auth_result:
                        self._send_json(401, {
                            "status": "error",
                            "code": "INVALID_PIN",
                            "message": "Clave incorrecta."
                        })
                        return

                    token = auth_result.pop("token")
                    self._send_json(200, {"status": "ok", "token": token, "user": auth_result})
                except Exception as e:
                    self._send_json(400, {"status": "error", "message": str(e)})
                return

            auth_user = self._get_authenticated_user()
            if not auth_user:
                self._send_json(401, {"status": "error", "message": "No autorizado. Ingresa tu clave."})
                return

            if clean_path in ("/api/clear", "/api/reset"):
                return self.do_DELETE()

            if clean_path == "/api/transactions":
                try:
                    data = self._read_json_body()
                    tx_type = "gasto" if data.get("type") == "expense" else (data.get("type") or "gasto")
                    amount = float(data.get("amount", 0))
                    category = data.get("category", "Otros")
                    concept = data.get("concept") or data.get("description") or ""
                    created_at = data.get("created_at") or data.get("datetime")

                    tx = add_transaction(
                        user_id=auth_user["user_id"],
                        type_=tx_type,
                        amount=amount,
                        category=category,
                        description=concept,
                        created_at=created_at
                    )

                    self._send_json(201, {"status": "ok", "transaction": _format_transaction_for_web(tx)})
                except Exception as e:
                    self._send_json(400, {"status": "error", "message": str(e)})
            else:
                self.send_response(404)
                self.end_headers()

    class ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    ports_to_try = [server_port] if server_port != 8000 else [server_port, 8080, 5500, 8001]
    for p in ports_to_try:
        try:
            with ReusableThreadingTCPServer((server_host, p), QuietHandler) as httpd:
                print(f"🌐 Panel Web disponible en: http://{server_host}:{p} (API activa)")
                httpd.serve_forever()
                break
        except OSError as e:
            if p == ports_to_try[-1]:
                print(f"⚠️ No se pudo iniciar el servidor web en el puerto {p}: {e}")
            continue

async def button_dispatcher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Distribuye las pulsaciones del teclado inferior a sus respectivos manejadores."""
    if not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    if text in ("☀️ Hoy", "📅 Hoy", "Hoy"):
        await today_summary_handler(update, context)
    elif text == "📊 Balance":
        await balance_handler(update, context)
    elif text == "📅 Resumen Mes":
        await month_summary_handler(update, context)
    elif text == "🗓️ Esta Semana":
        await week_summary_handler(update, context)
    elif text == "🧾 Historial":
        await history_handler(update, context)
    elif text == "❓ Ayuda":
        await help_handler(update, context)
    else:
        # Si no es un botón fijo, evaluar si es un atajo rápido (+500, -150 comida, etc.)
        await quick_text_handler(update, context)

def main() -> None:
    """Punto de entrada principal para ejecutar el bot y sincronizar la app web."""
    print("=" * 60)
    print(" 🤖 INICIANDO BOT DE PRESUPUESTO PERSONAL EN TELEGRAM")
    print("=" * 60)

    # 1. Verificar Token
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "tu_token_aqui":
        print("\n❌ ERROR: No se ha configurado el TELEGRAM_BOT_TOKEN en el archivo .env")
        print("\nPasos para configurarlo:")
        print("1. Abre Telegram y busca @BotFather")
        print("2. Envía /newbot y sigue los pasos para obtener tu Token")
        print("3. Crea o edita el archivo .env en esta carpeta:")
        print("   TELEGRAM_BOT_TOKEN=123456789:ABCdefGhIJKlmNoPQRstuVWXyz")
        print("4. Vuelve a ejecutar: python main.py\n")
        sys.exit(1)

    # 2. Iniciar servidor web de inmediato para evitar timeouts de arranque en la nube
    web_thread = threading.Thread(target=run_local_server, args=(PORT, HOST), daemon=True)
    web_thread.start()

    # 3. Inicializar Base de Datos (PostgreSQL o SQLite) con reintento rápido
    if is_postgres():
        print("🐘 Conectando a PostgreSQL / Supabase en la nube...")
    else:
        print("📦 Inicializando base de datos SQLite local...")

    for attempt in (1, 2):
        try:
            init_db()
            print("✅ Base de datos lista.")
            print("📄 Sincronizando transacciones.json...")
            export_transactions_to_json()
            print("✅ Archivo transacciones.json actualizado.")
            break
        except Exception as e:
            logger.warning(f"Intento {attempt} de conexión a BD fallido: {e}")
            if attempt == 1:
                time.sleep(2)
            else:
                print(f"⚠️ No se pudo inicializar la BD en el arranque ({e}). Se reintentará al recibir peticiones.")

    # 5. Construir la aplicación del bot
    print("🔌 Conectando con la API de Telegram...")
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()

    # Comandos básicos
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler(["ayuda", "help"], help_handler))
    app.add_handler(CommandHandler(["clave", "pin"], pin_handler))
    app.add_handler(CommandHandler("web", web_handler))

    # Comandos de transacciones
    app.add_handler(CommandHandler("gasto", expense_handler))
    app.add_handler(CommandHandler("ingreso", income_handler))
    app.add_handler(CommandHandler("borrar", delete_handler))
    app.add_handler(CommandHandler("deshacer", undo_handler))

    # Comandos de reportes
    app.add_handler(CommandHandler(["hoy", "today"], today_summary_handler))
    app.add_handler(CommandHandler("balance", balance_handler))
    app.add_handler(CommandHandler("resumen", month_summary_handler))
    app.add_handler(CommandHandler(["semana", "week"], week_summary_handler))
    app.add_handler(CommandHandler(["historial", "history"], history_handler))

    # Manejo de botones de teclado inferior y texto rápido
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, button_dispatcher))

    print("🚀 Bot en funcionamiento (Polling activo). Presiona Ctrl+C para detener.")
    app.run_polling()

if __name__ == "__main__":
    main()

