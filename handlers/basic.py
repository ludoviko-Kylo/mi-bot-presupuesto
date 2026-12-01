from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import ContextTypes
import config
from database import get_or_create_user, set_user_web_pin

def get_main_keyboard() -> ReplyKeyboardMarkup:
    """Retorna el teclado principal inferior con accesos rápidos."""
    keyboard = [
        [KeyboardButton("☀️ Hoy"), KeyboardButton("📊 Balance")],
        [KeyboardButton("📅 Resumen Mes"), KeyboardButton("🗓️ Esta Semana")],
        [KeyboardButton("🧾 Historial"), KeyboardButton("❓ Ayuda")]
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manejador del comando /start: da la bienvenida y registra al usuario."""
    user = update.effective_user
    if not user:
        return

    db_user = get_or_create_user(
        user_id=user.id,
        username=user.username or "",
        first_name=user.first_name or ""
    )

    name = user.first_name or "amig@"
    welcome_text = (
        f"👋 ¡Hola, <b>{name}</b>! Bienvenido a tu <b>Bot de Presupuesto Personal</b> 💰🤖\n\n"
        "Te ayudaré a registrar tus gastos e ingresos al instante y mantener tus finanzas bajo control.\n\n"
        "🚀 <b>¿Cómo registrar movimientos?</b>\n"
        "• Para un gasto: <code>/gasto &lt;monto&gt; &lt;categoría&gt; [detalle]</code>\n"
        "  <i>Ej: /gasto 450 comida almuerzo</i>\n\n"
        "• Para un ingreso: <code>/ingreso &lt;monto&gt; &lt;categoría&gt; [detalle]</code>\n"
        "  <i>Ej: /ingreso 35000 sueldo quincena</i>\n\n"
        "⚡ <b>¡O también con mensajes rápidos!</b>\n"
        "• <code>-120 transporte taxi</code>\n"
        "• <code>+5000 sueldo</code>\n"
        "• <code>gasto 50 café</code>\n\n"
        "Usa los botones de abajo o escribe /ayuda para ver todos los comandos."
    )

    await update.message.reply_html(welcome_text, reply_markup=get_main_keyboard())

async def help_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manejador del comando /ayuda."""
    help_text = (
        "📖 <b>Guía de Comandos y Atajos</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "💸 <b>Registrar Gastos:</b>\n"
        "• <code>/gasto 150 comida</code> (sin descripción)\n"
        "• <code>/gasto 850 transporte gasolina</code> (con descripción)\n"
        "• <code>-200 compras supermercado</code> (atajo rápido con signo menos)\n\n"
        "💰 <b>Registrar Ingresos:</b>\n"
        "• <code>/ingreso 12000 sueldo</code>\n"
        "• <code>+1500 venta bicicleta</code> (atajo rápido con signo más)\n\n"
        "📊 <b>Consultas y Reportes:</b>\n"
        "• /hoy — Resumen financiero del día actual (ingresos, gastos y balance de hoy).\n"
        "• /balance — Muestra tu balance histórico total acumulado.\n"
        "• /resumen — Resumen detallado del mes actual con porcentajes.\n"
        "• /semana — Reporte de los últimos 7 días.\n"
        "• /historial — Muestra tus últimos movimientos registrados.\n\n"
        "🗑️ <b>Correcciones:</b>\n"
        "• <code>/borrar ID</code> — Elimina una transacción específica (ej. <code>/borrar 5</code>).\n"
        "• <code>/deshacer</code> — Elimina la última transacción registrada inmediatamente.\n\n"
        "🔐 <b>Acceso Web Seguro:</b>\n"
        "• <code>/clave 1234</code> — Configura o cambia tu clave privada para ver y editar tu presupuesto en la web.\n"
        "• /web — Muestra el enlace y el nombre de tu perfil para entrar desde tu navegador.\n"
    )
    await update.message.reply_html(help_text, reply_markup=get_main_keyboard())


async def pin_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manejador del comando /clave <clave>: establece la clave privada para la web."""
    user = update.effective_user
    if not user or not update.message:
        return

    get_or_create_user(
        user_id=user.id,
        username=user.username or "",
        first_name=user.first_name or ""
    )

    if not context.args:
        await update.message.reply_html(
            "🔐 <b>Configurar Clave Web Privada</b>\n\n"
            "Envía: <code>/clave tu_clave</code> (mínimo 4 caracteres).\n"
            "<i>Ejemplo:</i> <code>/clave 4589</code>\n\n"
            "Solo con esta clave se podrá ver, registrar o editar tu presupuesto desde la página web.",
            reply_markup=get_main_keyboard()
        )
        return

    raw_pin = " ".join(context.args).strip()
    try:
        set_user_web_pin(user.id, raw_pin)
    except ValueError as e:
        await update.message.reply_html(f"⚠️ {str(e)}", reply_markup=get_main_keyboard())
        return

    # Intentar borrar el mensaje del usuario para que la clave no quede visible en el historial
    try:
        await update.message.delete()
    except Exception:
        pass

    profile_name = user.first_name or user.username or f"Cuenta #{str(user.id)[-4:]}"
    app_url = (getattr(config, "APP_URL", "") or "").strip()
    url_line = f"🌐 <b>Panel Web:</b> {app_url}\n" if app_url else ""

    await update.effective_chat.send_message(
        text=(
            "✅ <b>Clave web actualizada correctamente</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Tu perfil en la web:</b> {profile_name}\n"
            f"{url_line}"
            "🔒 Cualquier sesión anterior en otros dispositivos quedó cerrada por seguridad.\n"
            "💡 Selecciona tu perfil en la web e ingresa tu nueva clave para entrar."
        ),
        parse_mode="HTML",
        reply_markup=get_main_keyboard()
    )


async def web_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manejador del comando /web: muestra datos de acceso seguro al panel web."""
    user = update.effective_user
    if not user or not update.message:
        return

    db_user = get_or_create_user(
        user_id=user.id,
        username=user.username or "",
        first_name=user.first_name or ""
    )
    has_pin = bool((db_user.get("web_pin_hash") or "").strip())
    profile_name = user.first_name or user.username or f"Cuenta #{str(user.id)[-4:]}"
    app_url = (getattr(config, "APP_URL", "") or "").strip()
    url_line = f"🌐 <b>Enlace:</b> {app_url}\n" if app_url else ""

    status_line = (
        "🔓 <b>Clave configurada:</b> Sí (si la olvidaste, escribe <code>/clave nueva_clave</code>)"
        if has_pin
        else "⚠️ <b>Clave pendiente:</b> Escribe <code>/clave tu_clave</code> (ej. <code>/clave 4589</code>) para poder entrar a la web."
    )

    await update.message.reply_html(
        f"🖥️ <b>Acceso Seguro al Panel Web</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"{url_line}"
        f"👤 <b>Tu perfil:</b> {profile_name}\n"
        f"{status_line}",
        reply_markup=get_main_keyboard()
    )
