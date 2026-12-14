"""Telegram Bot daemon for LaLiga Fantasy.

Zero external pip dependencies: built with Python standard library (urllib.request, json, threading).
"""

import html
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Optional

from .. import auth
from .. import config
from ..matching import POS
from .. import execute as execute_mod
from .. import agent as agent_mod
from ..strategy import rivals as rivals_mod
from ..strategy import history as history_mod
from ..strategy import flip as flip_mod
from ..strategy import clause_steals as clause_steals_mod
from ..strategy import lineup as lineup_opt
from ..sources.market_trends import market_trends
from . import sessions
from . import ui

logger = logging.getLogger("fantasybot.telegram")


class TelegramBot:
    """Zero-dependency Telegram Bot API client and polling daemon."""

    def __init__(self, token: str):
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.offset = 0
        self.running = False

    def _api_call(
        self,
        method: str,
        data: Optional[Dict[str, Any]] = None,
        timeout: int = 12,
        retries: int = 1,
    ) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/{method}"
        headers = {"User-Agent": "FantasyBot-Telegram/1.0"}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode("utf-8")

        # A short timeout plus a retry keeps a single stalled connection from
        # freezing the user's menu: a hung request costs `timeout` seconds, not
        # the minutes a long timeout would.
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    if res.get("ok"):
                        return res.get("result")
                    return None
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="ignore")
                if "message is not modified" in err_body:
                    return {"ok": True, "result": True, "unmodified": True}
                if "query is too old" in err_body:
                    return None
                logger.error("Telegram API Error %d %s: %s", e.code, e.reason, err_body)
                return None
            except Exception as e:
                if attempt < retries:
                    logger.warning("Retrying Telegram API %s after network error: %s", method, e)
                    continue
                logger.error("Network error on Telegram API %s: %s", method, e)
                return None
        return None

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "HTML"
    ) -> Optional[Dict[str, Any]]:
        # Telegram character limit is 4096
        if len(text) > 4000:
            chunks = []
            cur = ""
            for line in text.split("\n"):
                if len(cur) + len(line) + 1 > 3800:
                    chunks.append(cur)
                    cur = line + "\n"
                else:
                    cur += line + "\n"
            if cur:
                chunks.append(cur)

            last_res = None
            for idx, ch in enumerate(chunks):
                is_last = (idx == len(chunks) - 1)
                payload = {
                    "chat_id": chat_id,
                    "text": ch,
                    "parse_mode": parse_mode,
                    "disable_web_page_preview": True,
                }
                if is_last and reply_markup:
                    payload["reply_markup"] = reply_markup
                last_res = self._api_call("sendMessage", payload)
            return last_res

        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._api_call("sendMessage", payload)

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "HTML"
    ) -> Optional[Dict[str, Any]]:
        if len(text) > 4000:
            return self.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)

        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._api_call("editMessageText", payload)
        if res is None:
            # If editing failed (e.g. message too old, format change), fallback to sending new message
            return self.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
        return res

    def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None):
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        return self._api_call("answerCallbackQuery", payload)

    # --- Command & Message Handlers ---

    def handle_update(self, update: Dict[str, Any]):
        if "message" in update:
            self.handle_message(update["message"])
        elif "callback_query" in update:
            self.handle_callback_query(update["callback_query"])
        elif "pre_checkout_query" in update:
            self.handle_pre_checkout_query(update["pre_checkout_query"])

    def handle_message(self, msg: Dict[str, Any]):
        chat_id = msg.get("chat", {}).get("id")
        if not chat_id:
            return

        # Record activity in registry
        sessions.record_user_interaction(chat_id, msg.get("from"))

        # Check for successful payment
        if "successful_payment" in msg:
            self.handle_successful_payment(msg)
            return

        text = msg.get("text", "").strip()
        if not text:
            return

        # Check for OAuth callback URL or code
        if "authredirect://" in text or "code=" in text or (len(text) > 40 and not text.startswith("/")):
            self.process_login_code(chat_id, text)
            return

        if text.startswith("/start") or text.startswith("/menu"):
            self.cmd_start(chat_id)
        elif text.startswith("/help"):
            self.cmd_help(chat_id)
        elif text.startswith("/tutorial"):
            self.cmd_tutorial(chat_id)
        elif text.startswith("/donate") or text.startswith("/donar"):
            self.cmd_donate(chat_id)
        elif text.startswith("/login"):
            self.cmd_login(chat_id)
        elif text.startswith("/logout"):
            self.cmd_logout(chat_id)
        elif text.startswith("/team"):
            self.cmd_team(chat_id)
        elif text.startswith("/rivals"):
            parts = text.split(maxsplit=1)
            query = parts[1] if len(parts) > 1 else None
            self.cmd_rivals(chat_id, query)
        elif text.startswith("/history"):
            parts = text.split(maxsplit=1)
            query = parts[1] if len(parts) > 1 else None
            self.cmd_history(chat_id, query)
        elif text.startswith("/market"):
            self.cmd_market(chat_id)
        elif text.startswith("/trends"):
            self.cmd_trends(chat_id)
        elif text.startswith("/flip"):
            self.cmd_flip(chat_id)
        elif text.startswith("/chollos") or text.startswith("/bargains"):
            parts = text.split(maxsplit=1)
            pos = {"por": 1, "def": 2, "med": 3, "del": 4}.get(parts[1][:3].lower()) if len(parts) > 1 else None
            self.cmd_chollos(chat_id, pos)
        elif text.startswith("/leagues") or text.startswith("/ligas"):
            self.cmd_leagues(chat_id)
        elif text.startswith("/lineup"):
            self.cmd_lineup(chat_id)
        elif text.startswith("/clausulas") or text.startswith("/clausulazos") or text.startswith("/steals") or text.startswith("/robos"):
            parts = text.split(maxsplit=1)
            query = parts[1] if len(parts) > 1 else None
            self.cmd_clause_steals(chat_id, query)
        elif text.startswith("/autopilot") or text.startswith("/run"):
            self.cmd_autopilot(chat_id)
        elif text.startswith("/settings") or text.startswith("/ajustes"):
            self.cmd_settings(chat_id)
        elif text.startswith("/sell") or text.startswith("/vender"):
            self.cmd_sell_menu(chat_id)
        elif text.startswith("/reportes") or text.startswith("/admin_feedback"):
            self.cmd_admin_feedback(chat_id)
        elif text.startswith("/stats") or text.startswith("/admin_stats") or text.startswith("/usuarios"):
            self.cmd_admin_stats(chat_id)
        elif text.startswith("/me"):
            self.cmd_me(chat_id)
        elif text.startswith("/id") or text.startswith("/myid"):
            self.send_message(
                chat_id,
                f"🆔 <b>Tu Telegram Chat ID es:</b> <code>{chat_id}</code>\n\n"
                f"👤 <b>Usuario:</b> @{msg.get('from', {}).get('username', 'Sin alias')}"
            )
        elif text.startswith("/scout_team") or text.startswith("/scoutteam") or text.startswith("/scout_plantilla"):
            self.cmd_scout_team(chat_id)
        elif text.startswith("/scout") or text.startswith("/player") or text.startswith("/jugador"):
            parts = text.split(maxsplit=1)
            query = parts[1] if len(parts) > 1 else None
            self.cmd_scout(chat_id, query)
        elif text.startswith("/bug"):
            content = text[4:].strip()
            self.cmd_report(chat_id, msg.get("from", {}), "BUG", content)
        elif text.startswith("/sugerencia"):
            content = text[11:].strip()
            self.cmd_report(chat_id, msg.get("from", {}), "SUGERENCIA", content)
        else:
            self.send_message(
                chat_id,
                "🤖 Comando no reconocido. Escribe /menu o pulsa en el botón interactivo:",
                reply_markup=ui.main_menu_keyboard(sessions.is_user_logged_in(chat_id))
            )

    def handle_callback_query(self, cb: Dict[str, Any]):
        chat_id = cb.get("message", {}).get("chat", {}).get("id")
        message_id = cb.get("message", {}).get("message_id")
        data = cb.get("data", "")
        cb_id = cb.get("id")

        if cb_id:
            # Answer callback query immediately to clear the Telegram button spinner
            threading.Thread(target=self.answer_callback_query, args=(cb_id,), daemon=True).start()

        if not chat_id:
            return

        sessions.record_user_interaction(chat_id, cb.get("from"))

        if data == "cmd_menu":
            self.cmd_start(chat_id, message_id=message_id)
        elif data == "cmd_help":
            self.cmd_help(chat_id)
        elif data == "cmd_tutorial":
            self.cmd_tutorial(chat_id, message_id=message_id)
        elif data == "cmd_login":
            self.cmd_login(chat_id)
        elif data == "cmd_team":
            self.cmd_team(chat_id, message_id=message_id)
        elif data == "cmd_rivals":
            self.cmd_rivals(chat_id, message_id=message_id)
        elif data == "cmd_history":
            self.cmd_history(chat_id, message_id=message_id)
        elif data == "cmd_market":
            self.cmd_market(chat_id, message_id=message_id)
        elif data == "cmd_trends":
            self.cmd_trends(chat_id, message_id=message_id)
        elif data == "cmd_flip":
            self.cmd_flip(chat_id, message_id=message_id)
        elif data == "cmd_chollos":
            self.cmd_chollos(chat_id, message_id=message_id)
        elif data.startswith("chollos_"):
            self.cmd_chollos(chat_id, int(data.split("_")[1]), message_id=message_id)
        elif data == "cmd_clausulas" or data == "cmd_steals":
            self.cmd_clause_steals(chat_id, message_id=message_id)
        elif data == "cmd_lineup":
            self.cmd_lineup(chat_id, message_id=message_id)
        elif data == "cmd_autopilot":
            self.cmd_autopilot(chat_id, message_id=message_id)
        elif data == "cmd_settings":
            self.cmd_settings(chat_id, message_id=message_id)
        elif data == "action_apply_lineup":
            self.cmd_apply_lineup(chat_id, message_id=message_id)
        elif data == "action_auto_bids":
            self.cmd_auto_bids(chat_id, message_id=message_id)
        elif data == "action_toggle_full_autopilot":
            self.cmd_toggle_full_autopilot(chat_id, message_id=message_id)
        elif data.startswith("bid_"):
            parts = data.split("_")
            mid, amt = parts[1], int(parts[2])
            self.cmd_bid_flip(chat_id, mid, amt, message_id=message_id)
        elif data.startswith("clause_"):
            parts = data.split("_")
            pid, amt = parts[1], int(parts[2])
            self.cmd_pay_clause(chat_id, pid, amt, message_id=message_id)   # asks to confirm
        elif data.startswith("clauseok_"):
            parts = data.split("_")
            pid, amt = parts[1], int(parts[2])
            self.cmd_pay_clause(chat_id, pid, amt, message_id=message_id, confirmed=True)
        elif data == "cmd_sell_menu":
            self.cmd_sell_menu(chat_id, message_id=message_id)
        elif data.startswith("sell_"):
            pid = data.split("sell_")[1]
            self.cmd_sell_player(chat_id, pid, message_id=message_id)
        elif data.startswith("toggle_"):
            key = data.split("toggle_")[1]
            self.cmd_toggle_setting(chat_id, key, message_id=message_id)
        elif data == "cmd_me":
            self.cmd_me(chat_id, message_id=message_id)
        elif data == "cmd_leagues":
            self.cmd_leagues(chat_id, message_id=message_id)
        elif data.startswith("set_league_"):
            lid = data.split("set_league_")[1]
            self.cmd_set_league(chat_id, lid, message_id=message_id)
        elif data == "cmd_sugerencia_btn":
            self.cmd_report(chat_id, {}, "SUGERENCIA", "")
        elif data == "cmd_bug_btn":
            self.cmd_report(chat_id, {}, "BUG", "")
        elif data == "cmd_donate":
            self.cmd_donate(chat_id, message_id=message_id)
        elif data.startswith("donate_"):
            stars = int(data.split("donate_")[1])
            self.send_stars_invoice(chat_id, stars)
        elif data.startswith("rival_"):
            manager_id = data.split("_")[1]
            self.cmd_rival_detail(chat_id, manager_id, message_id=message_id)
        elif data.startswith("history_"):
            manager_id = data.split("_")[1]
            self.cmd_history_detail(chat_id, manager_id, message_id=message_id)
        elif data.startswith("scout_"):
            raw = data[6:]
            parts = raw.split("_", 1)
            pid = parts[0]
            origin = parts[1] if len(parts) > 1 else None
            self.cmd_scout(chat_id, pid, origin=origin, message_id=message_id)
        elif data == "cmd_scout_team":
            self.cmd_scout_team(chat_id, message_id=message_id)

    # --- Actions ---

    def cmd_start(self, chat_id: int, message_id: Optional[int] = None):
        logged_in = sessions.is_user_logged_in(chat_id)
        if logged_in:
            user_name = sessions.get_user_display_name(chat_id)
            status_text = f"✅ Conectado como <b>{html.escape(user_name)}</b>"
        else:
            status_text = "🔒 No has iniciado sesión todavía"

        text = (
            "⚽ <b>Bienvenido a LaLiga Fantasy Bot</b>\n\n"
            f"{status_text}\n\n"
            "Elige una opción en el menú interactivo para consultar tu equipo, mercado, finanzas de rivales o tácticas:"
        )
        markup = ui.main_menu_keyboard(logged_in)
        if message_id:
            self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    def cmd_help(self, chat_id: int):
        text = (
            "📖 <b>Guía de Comandos del Bot:</b>\n\n"
            "🔐 <b>Cuenta:</b>\n"
            "• /login - Conectar tu cuenta de LaLiga Fantasy de forma segura\n"
            "• /logout - Cerrar sesión y borrar tus credenciales\n"
            "• /leagues - Ver todas tus ligas y cambiar de liga activa\n"
            "• /me - Ver tu perfil, saldo y ranking\n"
            "• /id - Ver tu Telegram Chat ID\n\n"
            "📋 <b>Tu Club:</b>\n"
            "• /team - Tu plantilla, valoraciones y cláusulas\n"
            "• /scout_team - Auditoría y scouting histórico de tu plantilla\n"
            "• /lineup - Tu XI actual y alineación óptima recomendada\n"
            "• /sell - Seleccionar y poner jugadores en venta al mercado\n\n"
            "⚔️ <b>Rivales y Mercado:</b>\n"
            "• /rivals [nombre|#1] - Finanzas, saldo estimado y blindajes de rivales\n"
            "• /history [nombre|#1] - Historial de compras/ventas, flips y ROI\n"
            "• /market - Jugadores en venta en el mercado de tu liga\n"
            "• /scout <jugador> - Informe histórico, titularidad y evolución\n"
            "• /trends - Jugadores que más suben y bajan en LaLiga\n"
            "• /flip - Oportunidades de reventa y pujas en mercado libre\n"
            "• /chollos [por|def|med|del] - Top jugadores por puntos por millón\n"
            "• /clausulas [rival] - Detectar robos, flips de cláusula y chollos rivales\n\n"
            "🚀 <b>Autopilot y Ajustes:</b>\n"
            "• /autopilot - Ejecutar alineación óptima y auto-pujas\n"
            "• /settings - Configurar alertas y notificaciones inteligentes\n\n"
            "💖 <b>Apoyo y Donaciones:</b>\n"
            "• /donate - Invitar a un café y apoyar el desarrollo con Telegram Stars ⭐\n\n"
            "💬 <b>Feedback y Soporte:</b>\n"
            "• /bug &lt;mensaje&gt; - Reportar un error al desarrollador\n"
            "• /sugerencia &lt;mensaje&gt; - Enviar una idea o sugerencia"
        )
        self.send_message(chat_id, text, reply_markup=ui.back_to_menu_keyboard())

    def cmd_donate(self, chat_id: int, message_id: Optional[int] = None):
        text = (
            "💖 <b>¡Apoya el Desarrollo de LaLiga Fantasy Bot!</b>\n\n"
            "Este proyecto es de código abierto, gratuito y mantenido de forma independiente. "
            "Si el bot te resulta útil para ganar tus ligas, descubrir chollos y gestionar tu equipo, "
            "puedes contribuir al mantenimiento de los servidores con <b>Telegram Stars ⭐</b>:\n\n"
            "• ☕ <b>Invitar a un Café:</b> 50 ⭐ <i>(~1 €)</i>\n"
            "• 🍕 <b>Invitar a una Pizza:</b> 150 ⭐ <i>(~3 €)</i>\n"
            "• 🚀 <b>Super Sponsor:</b> 500 ⭐ <i>(~10 €)</i>\n\n"
            "<i>¡Muchas gracias por hacer posible este proyecto! ❤️⚽</i>"
        )
        markup = ui.donate_keyboard()
        if message_id:
            self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    def send_stars_invoice(self, chat_id: int, stars: int):
        title = f"Donación al Proyecto ({stars} ⭐)"
        desc = "¡Muchas gracias por apoyar el desarrollo y mantenimiento del bot de LaLiga Fantasy!"
        payload = {
            "chat_id": chat_id,
            "title": title,
            "description": desc,
            "payload": f"donation_{chat_id}_{stars}_{int(time.time())}",
            "currency": "XTR",
            "prices": [{"label": f"{stars} Telegram Stars", "amount": stars}],
        }
        res = self._api_call("sendInvoice", payload)
        if not res:
            logger.error("Failed to sendInvoice for %d with %d stars", chat_id, stars)

    def handle_pre_checkout_query(self, pcq: Dict[str, Any]):
        pcq_id = pcq.get("id")
        if not pcq_id:
            return
        self._api_call("answerPreCheckoutQuery", {
            "pre_checkout_query_id": pcq_id,
            "ok": True
        })

    def handle_successful_payment(self, msg: Dict[str, Any]):
        chat_id = msg.get("chat", {}).get("id")
        sp = msg.get("successful_payment", {})
        stars = sp.get("total_amount", 0)
        from_user = msg.get("from", {})
        uname = from_user.get("username")
        u_str = f"@{uname}" if uname else f"ID: {chat_id}"

        # Thank user
        self.send_message(
            chat_id,
            f"🎉 <b>¡Muchísimas gracias por tu donación de {stars} ⭐!</b>\n\n"
            f"Tu apoyo directo hace posible seguir mejorando el bot y manteniendo los servidores activos. ❤️⚽",
            reply_markup=ui.back_to_menu_keyboard()
        )

        # Notify Admin
        admin_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
        if admin_id:
            try:
                admin_msg = (
                    f"⭐ <b>¡NUEVA DONACIÓN RECIBIDA!</b>\n\n"
                    f"👤 <b>De:</b> {from_user.get('first_name', 'Usuario')} ({u_str})\n"
                    f"💎 <b>Cantidad:</b> <b>{stars} Telegram Stars (XTR)</b>\n"
                    f"🆔 <b>Telegram Payment ID:</b> <code>{sp.get('telegram_payment_charge_id', 'N/A')}</code>\n"
                    f"📦 <b>Invoice Payload:</b> <code>{sp.get('invoice_payload', '')}</code>"
                )
                self.send_message(int(admin_id), admin_msg)
            except Exception as e:
                logger.error("Failed to notify admin of donation: %s", e)

    def cmd_tutorial(self, chat_id: int, message_id: Optional[int] = None):
        text = ui.format_tutorial()
        markup = {
            "inline_keyboard": [
                [{"text": "🔐 Ir a Iniciar Sesión", "callback_data": "cmd_login"}],
                [{"text": "🔙 Menú Principal", "callback_data": "cmd_menu"}]
            ]
        }
        if message_id:
            self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    def cmd_login(self, chat_id: int):
        auth_url, _ = sessions.start_pkce_login(chat_id)
        text = (
            "🔐 <b>Inicio de Sesión Oficial en LaLiga Fantasy</b>\n\n"
            "1️⃣ Haz clic en <b>Iniciar Sesión Oficial en LaLiga</b>.\n"
            "2️⃣ Identifícate en la web oficial con tu cuenta (Google, Apple o Email).\n"
            "3️⃣ Al terminar, copia el enlace de redirección (<code>authredirect://...</code>) y <b>pégalo aquí en el chat</b>.\n\n"
            "<i>💡 ¿Dudas de cómo copiar el enlace? Pulsa el botón de tutorial abajo.</i>"
        )
        markup = {
            "inline_keyboard": [
                [{"text": "🔗 Iniciar Sesión Oficial en LaLiga", "url": auth_url}],
                [{"text": "📖 Ver Tutorial Paso a Paso", "callback_data": "cmd_tutorial"}],
                [{"text": "🔙 Volver", "callback_data": "cmd_menu"}]
            ]
        }
        self.send_message(chat_id, text, reply_markup=markup)

    def cmd_logout(self, chat_id: int):
        sessions.delete_user_session(chat_id)
        self.send_message(chat_id, "🚪 Has cerrado sesión correctamente.", reply_markup=ui.main_menu_keyboard(False))

    def process_login_code(self, chat_id: int, code_or_url: str):
        try:
            res = sessions.complete_pkce_login(chat_id, code_or_url)
            user = res.get("user", {})
            user_name = user.get("managerName") or user.get("nickname") or user.get("name") or "Manager"
            leagues = res.get("leagues", [])
            league_name = leagues[0].get("name") if leagues else "Tu Liga"

            text = (
                f"🎉 <b>¡Inicio de sesión exitoso!</b>\n\n"
                f"👤 <b>Manager:</b> {user_name}\n"
                f"🏆 <b>Liga activa:</b> {league_name}\n\n"
                "Ya puedes usar todos los comandos o navegar con los botones del menú:"
            )
            self.send_message(chat_id, text, reply_markup=ui.main_menu_keyboard(True))
        except Exception as e:
            self.send_message(
                chat_id,
                f"❌ Error al iniciar sesión: <code>{str(e)[:200]}</code>\n\nEscribe /login para intentarlo de nuevo.",
                reply_markup=ui.main_menu_keyboard(False)
            )

    def _get_client_or_ask_login(self, chat_id: int) -> Optional[sessions.UserFantasyClient]:
        if not sessions.is_user_logged_in(chat_id):
            self.send_message(
                chat_id,
                "🔒 Necesitas iniciar sesión primero para ver los datos de tu liga.\n\nEscribe /login o pulsa el botón abajo:",
                reply_markup=ui.main_menu_keyboard(False)
            )
            return None
        try:
            return sessions.get_client_for_user(chat_id)
        except Exception as e:
            self.send_message(chat_id, f"⚠️ Error de sesión: {e}. Escribe /login para renovar.")
            return None

    def cmd_team(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            text = ui.format_team(team_data)
            markup = ui.team_keyboard()
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al cargar tu plantilla: {e}")

    def cmd_rivals(self, chat_id: int, query: Optional[str] = None, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, _ = client.default_ids()
            rivals = rivals_mod.analyze_rivals(client, lid)

            if query:
                q_lower = query.lower().strip()
                matched = []
                clean_num = q_lower.lstrip("#")
                if clean_num.isdigit():
                    matched = [r for r in rivals if r.get("position") == int(clean_num)]
                if not matched and q_lower in ("me", "you", "tu", "yo"):
                    matched = [r for r in rivals if r.get("is_me")]
                if not matched:
                    matched = [r for r in rivals if str(r.get("manager_id")) == query]
                if not matched:
                    matched = [r for r in rivals if q_lower in r.get("manager_name", "").lower()]

                if not matched:
                    self.send_message(chat_id, f"❓ No se encontró ningún rival para '{query}'.")
                    return
                text = ui.format_rival_detail(matched[0])
                markup = ui.back_to_menu_keyboard()
            else:
                text = ui.format_rivals_summary(rivals)
                markup = ui.rivals_keyboard(rivals)

            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al consultar rivales: {e}")

    def cmd_rival_detail(self, chat_id: int, manager_id: str, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, _ = client.default_ids()
            rivals = rivals_mod.analyze_rivals(client, lid)
            matched = [r for r in rivals if str(r.get("manager_id")) == str(manager_id)]
            if not matched:
                self.send_message(chat_id, "Rival no encontrado.")
                return
            text = ui.format_rival_detail(matched[0])
            markup = ui.rival_detail_keyboard()
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error: {e}")

    def cmd_history(self, chat_id: int, query: Optional[str] = None, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, _ = client.default_ids()
            report = history_mod.analyze_league_trading_history(client, lid)
            managers = report.get("managers", [])

            if query:
                q_lower = query.lower().strip()
                matched = []
                clean_num = q_lower.lstrip("#")
                if clean_num.isdigit():
                    matched = [m for m in managers if m.get("position") == int(clean_num)]
                if not matched and q_lower in ("me", "you", "tu", "yo"):
                    matched = [m for m in managers if m.get("is_me")]
                if not matched:
                    matched = [m for m in managers if str(m.get("manager_id")) == query]
                if not matched:
                    matched = [m for m in managers if q_lower in m.get("manager_name", "").lower()]

                if not matched:
                    self.send_message(chat_id, f"❓ No se encontró historial para '{query}'.")
                    return
                text = ui.format_manager_history(matched[0])
                markup = ui.back_to_menu_keyboard()
            else:
                text = ui.format_history_summary(report)
                markup = ui.history_keyboard(managers)

            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al consultar historial: {e}")

    def cmd_history_detail(self, chat_id: int, manager_id: str, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, _ = client.default_ids()
            report = history_mod.analyze_league_trading_history(client, lid)
            managers = report.get("managers", [])
            matched = [m for m in managers if str(m.get("manager_id")) == str(manager_id)]
            if not matched:
                self.send_message(chat_id, "Manager no encontrado.")
                return
            text = ui.format_manager_history(matched[0])
            markup = ui.history_detail_keyboard()
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error: {e}")

    def cmd_market(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, _ = client.default_ids()
            market_items = client.market(lid) or []
            text = ui.format_market(market_items)
            markup = ui.market_keyboard(market_items)
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al cargar mercado: {e}")

    def cmd_chollos(self, chat_id: int, position_id: Optional[int] = None, message_id: Optional[int] = None):
        rows = []
        if position_id is not None:
            client = self._get_client_or_ask_login(chat_id)
            if not client:
                return
            try:
                from ..strategy import bargains as bargains_mod
                from ..sources.lineups import probable_lineups

                lid, tid = client.default_ids()
                market = client.market(lid) or []
                team = client.team(lid, tid)
                rows = bargains_mod.bargains(
                    client.all_players() or [], position_id,
                    prob_index=probable_lineups() or {},
                    on_market={(m.get("playerMaster") or {}).get("id") for m in market},
                    owned={p["playerMaster"].get("id") for p in team.get("players", [])},
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Error al cargar chollos: {e}")
                return
        text = ui.format_chollos(rows, position_id)
        markup = ui.chollos_keyboard(position_id)
        if message_id:
            self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    def cmd_trends(self, chat_id: int, message_id: Optional[int] = None):
        try:
            trends = market_trends()
            text = ui.format_trends(trends)
            markup = ui.trends_keyboard()
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al cargar tendencias: {e}")

    def cmd_scout(self, chat_id: int, query: Optional[str] = None, origin: Optional[str] = None, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        if not query or not query.strip():
            self.send_message(
                chat_id,
                "🔍 <b>Buscar Informe de Scouting:</b>\n\n"
                "Escribe <code>/scout &lt;nombre o apellido&gt;</code> para consultar el historial de temporadas pasadas, titularidad y evolución de cualquier futbolista de LaLiga.\n\n"
                "<i>Ejemplo:</i> <code>/scout Yamal</code> o <code>/scout Batalla</code>",
                reply_markup=ui.back_to_menu_keyboard()
            )
            return

        try:
            from ..strategy import scouting as scouting_mod
            all_p = client.all_players() or []
            matched_pm = scouting_mod.search_player_in_list(query.strip(), all_p)
            if not matched_pm:
                self.send_message(
                    chat_id,
                    f"❓ No se encontró ningún jugador que coincida con '<b>{query}</b>'.\nPrueba a escribir otro nombre o apellido.",
                    reply_markup=ui.back_to_menu_keyboard()
                )
                return

            scout_data = scouting_mod.analyze_player_profile(matched_pm)
            text = ui.format_scouting_card(scout_data)
            markup = ui.scout_card_keyboard(player_id=matched_pm.get("id"), origin=origin)
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al consultar scouting: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_scout_team(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            from ..strategy import scouting as scouting_mod
            ts = scouting_mod.analyze_team_squad(team_data)
            text = ui.format_team_scouting_report(ts)
            markup = ui.scout_team_keyboard(team_data.get("players", []))
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al analizar scouting de plantilla: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_flip(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            owned = {p.get("playerMaster", {}).get("id") for p in team_data.get("players", []) if p.get("playerMaster", {}).get("id")}
            flips = flip_mod.opportunities(client, lid, owned=owned)
            if not flips:
                text = "🔄 <b>Oportunidades de Reventa (Flip)</b>\n\nNo hay oportunidades claras de reventa en el mercado actual."
            else:
                lines = [
                    "🔄 <b>Oportunidades de Reventa (Flips)</b>",
                    "<i>Jugadores con mayor margen proyectado a 7 días:</i>\n"
                ]
                for f in flips[:6]:
                    via = f.get("via", "SISTEMA")
                    owner = f.get("owner", "Mercado Libre")
                    icon = "⚡" if via == "CLAUSULA" else "🛒"
                    diff_sign = "+" if f.get("margin", 0) >= 0 else ""
                    last_p = f.get("last_season_points", 0)
                    p_badge = f" | 🏆 Pasada: <b>{last_p} pts</b>" if last_p > 0 else ""
                    lines.append(
                        f"{icon} <b>{f['nombre']}</b> ({f['pos']}){p_badge}\n"
                        f"  • 👤 <b>Origen:</b> {via} <i>({owner})</i>\n"
                        f"  • 💵 <b>Precio:</b> {ui.fmt_eur(f['buy_price'])}\n"
                        f"  • 📈 <b>Proy. 7d:</b> {ui.fmt_eur(f['proyeccion'])}\n"
                        f"  • 💰 <b>Margen:</b> <b>{diff_sign}{ui.fmt_eur(f['margin'])}</b> ({f['margin_pct']:+.1f}%)\n"
                    )
                text = "\n".join(lines)

            markup = ui.flips_keyboard(flips)
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al buscar flips: {e}")

    def cmd_clause_steals(self, chat_id: int, query: Optional[str] = None, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            my_money = team_data.get("teamMoney", 0)
            from ..sources.lineups import probable_lineups
            steals = clause_steals_mod.find_rival_clause_flips(
                client, lid, manager_query=query, prob_index=probable_lineups() or {})
            text = ui.format_clause_steals(steals, my_balance=my_money)
            markup = ui.clause_steals_keyboard(steals, my_balance=my_money)
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al buscar clausulazos de rivales: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_lineup(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            lineup_data = client.lineup(tid)
            form_dict = lineup_data.get("formation") or {}
            raw_tact = form_dict.get("tacticalFormation") or [3, 4, 3]
            tactical = "-".join(str(x) for x in raw_tact)

            lines = [
                f"⚽ <b>Alineación Actual ({tactical})</b>\n",
            ]
            current_ids = set()
            for pos_key, pos_label, pos_icon in [
                ("goalkeeper", "PORTERO", "🧤"),
                ("defender", "DEFENSAS", "🛡"),
                ("midfield", "MEDIOS", "🎯"),
                ("striker", "DELANTEROS", "⚡")
            ]:
                players_list = form_dict.get(pos_key, [])
                if players_list:
                    pnames = []
                    for p in players_list:
                        pm = p.get("playerMaster") or {}
                        ptid = p.get("playerTeamId") or pm.get("id")
                        if ptid:
                            current_ids.add(str(ptid))
                        pnames.append(pm.get("nickname") or pm.get("name") or "Jugador")
                    lines.append(f"{pos_icon} <b>{pos_label}:</b> " + " • ".join(f"<b>{n}</b>" for n in pnames))

            # Calculate optimal lineup recommendation
            can_apply = False
            try:
                best = lineup_opt.optimize(team_data)
                d, m, f = best["formation"]
                opt_tactical = f"{d}-{m}-{f}"
                optimal_ids = set()
                optimal_ids.add(str(best["goalkeeper"]["playerTeamId"]))
                for d_p in best.get("defender", []):
                    optimal_ids.add(str(d_p["playerTeamId"]))
                for m_p in best.get("midfield", []):
                    optimal_ids.add(str(m_p["playerTeamId"]))
                for s_p in best.get("striker", []):
                    optimal_ids.add(str(s_p["playerTeamId"]))

                if current_ids == optimal_ids:
                    lines.append("\n✅ <b>¡Tu XI actual ya es el óptimo!</b>")
                    lines.append("<i>No necesitas realizar ningún cambio para la próxima jornada.</i>")
                else:
                    can_apply = True
                    lines.append(f"\n🌟 <b>Alineación Óptima Recomendada ({opt_tactical})</b>\n")
                    gk_name = best["goalkeeper"].get("nombre") or best["goalkeeper"].get("name")
                    lines.append(f"🧤 <b>PORTERO:</b> <b>{gk_name}</b>")
                    defs = [p.get("nombre") or p.get("name") for p in best.get("defender", [])]
                    lines.append(f"🛡 <b>DEFENSAS:</b> " + " • ".join(f"<b>{n}</b>" for n in defs))
                    mids = [p.get("nombre") or p.get("name") for p in best.get("midfield", [])]
                    lines.append(f"🎯 <b>MEDIOS:</b> " + " • ".join(f"<b>{n}</b>" for n in mids))
                    strikers = [p.get("nombre") or p.get("name") for p in best.get("striker", [])]
                    lines.append(f"⚡ <b>DELANTEROS:</b> " + " • ".join(f"<b>{n}</b>" for n in strikers))
            except Exception as opt_err:
                lines.append(f"\n<i>(Aviso de optimización: {opt_err})</i>")

            text = "\n".join(lines)
            markup = ui.lineup_keyboard(can_apply=can_apply)
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al consultar alineación: {e}")

    def cmd_apply_lineup(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            best = lineup_opt.optimize(team_data)
            current_ids = agent_mod._current_xi_ids(client, tid)
            res = execute_mod.apply_lineup(client, tid, best, current_ids, dry_run=False)
            d, m, f = best["formation"]
            text = (
                f"🎉 <b>¡Alineación Guardada con Éxito!</b>\n\n"
                f"Se ha aplicado tu <b>XI Óptimo ({d}-{m}-{f})</b> directamente en tu cuenta oficial de LaLiga Fantasy. ⚽"
            )
            self.send_message(chat_id, text, reply_markup=ui.action_success_keyboard("lineup"))
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al aplicar alineación: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_bid_flip(self, chat_id: int, market_id: str, amount: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, _ = client.default_ids()
            client.make_bid(lid, market_id, amount)
            text = (
                f"✅ <b>¡Puja Realizada con Éxito!</b>\n\n"
                f"Has pujado <b>{amount:,} €</b> por el jugador en el mercado de tu liga. 🛒"
            )
            self.send_message(chat_id, text, reply_markup=ui.action_success_keyboard("bid"))
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al realizar puja: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_pay_clause(self, chat_id: int, player_id: str, amount: int, message_id: Optional[int] = None,
                       confirmed: bool = False):
        """Buyout of a rival's player. First call shows a confirmation with the live
        clause; only `confirmed` pays, and never more than the amount confirmed."""
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            my_team = client.team(lid, tid)
            my_money = my_team.get("teamMoney", 0)

            # Find player in league teams to get exact live clause, lock time, and name/owner
            teams = client.league_teams(lid) or []
            target_player = None
            target_owner = "Rival"
            for t in teams:
                if t.get("teamMoney") is not None:
                    continue   # own squad: already ours (e.g. a repeated tap after paying)
                for p in t.get("players", []) or []:
                    pm = p.get("playerMaster") or {}
                    if str(pm.get("id")) == str(player_id):
                        target_player = p
                        target_owner = (t.get("manager") or {}).get("managerName") or "Rival"
                        break
                if target_player:
                    break

            if not target_player:
                self.send_message(
                    chat_id,
                    f"❌ No se encontró al jugador con ID <code>{player_id}</code> en las plantillas de tu liga.",
                    reply_markup=ui.back_to_menu_keyboard()
                )
                return

            pm = target_player.get("playerMaster") or {}
            pname = pm.get("nickname") or pm.get("name") or "Jugador"
            pos = POS.get(pm.get("positionId"), "")
            live_clause = target_player.get("buyoutClause") or 0
            if live_clause <= 0:
                mv = pm.get("marketValue") or 0
                live_clause = round(mv * 1.67) if mv else amount

            lock_time = target_player.get("buyoutClauseLockedEndTime")
            if lock_time:
                try:
                    from datetime import datetime
                    clean_iso = lock_time.replace("Z", "+00:00")
                    dt_unlock = datetime.fromisoformat(clean_iso)
                    now = datetime.now(dt_unlock.tzinfo)
                    if now < dt_unlock:
                        self.send_message(
                            chat_id,
                            f"🔒 <b>Cláusula Bloqueada:</b>\n\n"
                            f"La cláusula de <b>{ui.h(pname)}</b> está protegida temporalmente hasta el <b>{dt_unlock.strftime('%d/%m/%Y a las %H:%M')}</b>.",
                            reply_markup=ui.action_success_keyboard("clause")
                        )
                        return
                except Exception:
                    pass

            if my_money < live_clause:
                self.send_message(
                    chat_id,
                    f"💰 <b>Saldo Insuficiente:</b>\n\n"
                    f"La cláusula actual de <b>{ui.h(pname)}</b> ({ui.h(pos)}) es de <b>{live_clause:,} €</b>, "
                    f"pero tu saldo disponible es de <b>{my_money:,} €</b>.\n"
                    f"<i>(Te faltan {(live_clause - my_money):,} € para poder pagarla).</i>",
                    reply_markup=ui.action_success_keyboard("clause")
                )
                return

            if not confirmed:
                text = ui.clause_confirm_text(pname, pos, target_owner, live_clause, my_money)
                markup = ui.clause_confirm_keyboard(player_id, live_clause)
                if message_id:
                    self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                else:
                    self.send_message(chat_id, text, reply_markup=markup)
                return
            if live_clause > amount:
                self.send_message(
                    chat_id,
                    f"⚠️ La cláusula de <b>{ui.h(pname)}</b> ha subido a <b>{live_clause:,} €</b> "
                    f"(confirmaste {amount:,} €). No se ha pagado nada.",
                    reply_markup=ui.action_success_keyboard("clause"))
                return

            # Execute buyout with exact live clause
            client.pay_buyout_clause(lid, player_id, live_clause)
            from .. import events
            events.emit("clause", f"Buyout clause: {pname} ({player_id}) from {target_owner} for {live_clause:,}")

            text = (
                f"⚡ <b>¡Clausulazo Ejecutado con Éxito!</b>\n\n"
                f"💥 Has pagado la cláusula de <b>{live_clause:,} €</b> por <b>{ui.h(pname)}</b> ({ui.h(pos)}).\n"
                f"👤 <b>Ex-Dueño:</b> {ui.h(target_owner)}\n"
                f"💵 <b>Nuevo Saldo Restante:</b> {(my_money - live_clause):,} €\n\n"
                f"¡El jugador ya forma parte de tu plantilla! ⚽"
            )
            self.send_message(chat_id, text, reply_markup=ui.action_success_keyboard("clause"))
        except Exception as e:
            err_str = str(e)
            if "030.01.49" in err_str or "not updated" in err_str:
                msg = "⚠️ La cláusula de rescisión cambió recientemente en el servidor. Vuelve a abrir /clausulas para ver el valor actualizado."
            elif "030.01.48" in err_str or "locked" in err_str.lower():
                msg = "🔒 La cláusula de este jugador está bloqueada temporalmente por LaLiga."
            else:
                msg = f"❌ Error al pagar cláusula: <code>{err_str}</code>"
            self.send_message(chat_id, msg, reply_markup=ui.action_success_keyboard("clause"))

    def cmd_auto_bids(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team = client.team(lid, tid)
            res = execute_mod.sync_bids(client, lid, team, dry_run=False, chat_id=chat_id)
            placed = res.get("placed", [])
            cancelled = res.get("cancelled", [])
            lines = ["🤖 <b>Resultado de Auto-Pujas:</b>\n"]
            if placed:
                lines.append("💰 <b>Pujas Realizadas:</b>")
                for b in placed:
                    lines.append(f"  • {b['nombre']}: {b['amount']:,} € (+{b['margin_pct']}%)")
            else:
                lines.append("• No hubo nuevos flips que encajaran con tu saldo disponible.")
            if cancelled:
                lines.append("\n🚫 <b>Pujas Canceladas (ya no rentables):</b>")
                for c in cancelled:
                    lines.append(f"  • {c}")
            text = "\n".join(lines)
            self.send_message(chat_id, text, reply_markup=ui.back_to_menu_keyboard())
        except Exception as e:
            self.send_message(chat_id, f"❌ Error en auto-pujas: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_sell_menu(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            players = team_data.get("players", [])
            text = (
                "🏷 <b>Poner Jugador en Venta</b>\n\n"
                "Selecciona el jugador de tu plantilla que deseas listar en el mercado oficial:"
            )
            markup = ui.sell_player_keyboard(players)
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al cargar plantilla para venta: {e}")

    def cmd_sell_player(self, chat_id: int, player_id: str, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team_data = client.team(lid, tid)
            players = team_data.get("players", [])
            target = next((p for p in players if str(p.get("playerMaster", {}).get("id")) == str(player_id)), None)
            if not target:
                self.send_message(chat_id, "Jugador no encontrado en tu plantilla.")
                return
            pm = target.get("playerMaster", {})
            price = pm.get("marketValue") or 1000000
            name = pm.get("nickname") or pm.get("name") or "Jugador"
            client.sell_player(lid, target.get("playerTeamId") or player_id, price)
            text = (
                f"✅ <b>¡Jugador Puesto en Venta!</b>\n\n"
                f"Has listado a <b>{name}</b> en el mercado oficial por <b>{price:,} €</b>. 🏷"
            )
            self.send_message(chat_id, text, reply_markup=ui.back_to_menu_keyboard())
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al poner en venta: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_autopilot(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            lid, tid = client.default_ids()
            team = client.team(lid, tid)
            best = lineup_opt.optimize(team)
            current_ids = agent_mod._current_xi_ids(client, tid)
            res = execute_mod.act(client, lid, tid, team, best, current_ids, dry_run=False, chat_id=chat_id)

            lu = res["lineup"]
            bd = res["bids"]
            lines = ["🚀 <b>Autopilot de LaLiga Fantasy Ejecutado</b>\n"]
            if lu.get("changed"):
                d, m, f = lu["formation"]
                lines.append(f"⚽ <b>Alineación:</b> Actualizada al XI óptimo ({d}-{m}-{f}) ✅")
            else:
                lines.append("⚽ <b>Alineación:</b> Ya estaba 100% óptima ✅")

            if bd.get("placed"):
                lines.append("\n💰 <b>Pujas Realizadas (Flips):</b>")
                for b in bd["placed"]:
                    lines.append(f"  • {b['nombre']}: {b['amount']:,} € (+{b['margin_pct']}%)")
            else:
                lines.append("\n💰 <b>Pujas:</b> No hay nuevas oportunidades de flip dentro de tu saldo.")

            if bd.get("cancelled"):
                lines.append("\n🚫 <b>Pujas Canceladas:</b>")
                for c in bd["cancelled"]:
                    lines.append(f"  • {c}")

            # 3. Auto-Sells: close flips, list non-XI sells, accept the best offer at value
            sl = execute_mod.sync_sells(client, lid, tid, team, best,
                                        dry_run=False, chat_id=chat_id)
            listed_players = sl["listed"]
            accepted_offers = sl["accepted"]

            if listed_players:
                lines.append("\n🏷 <b>Ventas Listadas en el Mercado:</b>")
                for p in listed_players:
                    lines.append(f"  • {p['nombre']}: {p['sale_price']:,} € ({p['reason']})")

            if accepted_offers:
                lines.append("\n✅ <b>Ofertas Aceptadas:</b>")
                for o in accepted_offers:
                    lines.append(f"  • {o['nombre']}: {o['money']:,} € 💰")

            text = "\n".join(lines)
            self.send_message(chat_id, text, reply_markup=ui.back_to_menu_keyboard())
        except Exception as e:
            self.send_message(chat_id, f"❌ Error en autopilot: {e}", reply_markup=ui.back_to_menu_keyboard())

    def cmd_settings(self, chat_id: int, message_id: Optional[int] = None):
        settings = sessions.get_user_settings(chat_id)
        text = (
            "⚙️ <b>Ajustes y Notificaciones Automáticas</b>\n\n"
            "Configura tus alertas inteligentes para recibir avisos o automatizaciones en este chat de Telegram:"
        )
        markup = ui.settings_keyboard(settings)
        if message_id:
            self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    def cmd_toggle_setting(self, chat_id: int, key: str, message_id: Optional[int] = None):
        new_settings = sessions.toggle_user_setting(chat_id, key)
        text = (
            "⚙️ <b>Ajustes y Notificaciones Automáticas</b>\n\n"
            "Configura tus alertas inteligentes para recibir avisos o automatizaciones en este chat de Telegram:"
        )
        markup = ui.settings_keyboard(new_settings)
        if message_id:
            self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    def cmd_toggle_full_autopilot(self, chat_id: int, message_id: Optional[int] = None):
        settings = sessions.get_user_settings(chat_id)
        current = settings.get("auto_lineup", False) and settings.get("auto_bids", False) and settings.get("auto_sells", False)
        new_settings = sessions.set_full_autopilot(chat_id, not current)
        text = (
            "⚙️ <b>Ajustes y Notificaciones Automáticas</b>\n\n"
            "Configura tus alertas inteligentes para recibir avisos o automatizaciones en este chat de Telegram:"
        )
        markup = ui.settings_keyboard(new_settings)
        if message_id:
            self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    def cmd_me(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            me = client.me()
            lid, tid = client.default_ids()
            leagues = client.leagues()
            cur_league = next((l for l in leagues if l.get("id") == lid), {})
            team = client.team(lid, tid)
            user_name = me.get("managerName") or me.get("nickname") or me.get("name") or "Manager"

            text = (
                f"👤 <b>Mi Perfil de LaLiga Fantasy</b>\n\n"
                f"• <b>Usuario:</b> {user_name}\n"
                f"• <b>Liga:</b> {cur_league.get('name', 'Liga')}\n"
                f"• <b>Puntos:</b> {team.get('teamPoints', 0)} pts (#{team.get('position', '-')})\n"
                f"• <b>Valor Plantilla:</b> {team.get('teamValue', 0):,} €\n"
                f"• <b>Saldo Bancario:</b> {team.get('teamMoney', 0):,} €"
            )
            markup = ui.back_to_menu_keyboard()
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error: {e}")

    def cmd_leagues(self, chat_id: int, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            leagues = client.leagues()
            if not leagues:
                self.send_message(chat_id, "No tienes ninguna liga activa en esta cuenta.")
                return

            lid, _ = client.default_ids()
            cur_lg = next((l for l in leagues if str(l.get("id")) == str(lid)), leagues[0])

            text = (
                f"🏆 <b>Tus Ligas en LaLiga Fantasy</b>\n\n"
                f"• <b>Liga activa actual:</b> <b>{cur_lg.get('name', 'Liga')}</b>\n\n"
                f"Pulsa sobre cualquier liga para cambiar de liga activa:"
            )
            markup = ui.leagues_keyboard(leagues, active_lid=str(lid))
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al consultar ligas: {e}")

    def cmd_set_league(self, chat_id: int, league_id: str, message_id: Optional[int] = None):
        client = self._get_client_or_ask_login(chat_id)
        if not client:
            return
        try:
            sessions.set_user_active_league(chat_id, league_id)
            leagues = client.leagues()
            cur_lg = next((l for l in leagues if str(l.get("id")) == str(league_id)), {})
            lg_name = cur_lg.get("name", "Liga seleccionada")

            text = (
                f"✅ <b>¡Liga cambiada con éxito!</b>\n\n"
                f"Ahora estás operando en: 🏆 <b>{lg_name}</b>\n\n"
                f"Todas tus consultas de plantilla, mercado y rivales se aplicarán sobre esta liga."
            )
            markup = ui.main_menu_keyboard(True)
            if message_id:
                self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            else:
                self.send_message(chat_id, text, reply_markup=markup)
        except Exception as e:
            self.send_message(chat_id, f"❌ Error al cambiar de liga: {e}")

    def cmd_report(self, chat_id: int, user_info: Dict[str, Any], report_type: str, content: str):
        from . import feedback
        if not content.strip():
            emoji = "🐛" if report_type == "BUG" else "💡"
            cmd_name = "bug" if report_type == "BUG" else "sugerencia"
            self.send_message(
                chat_id,
                f"{emoji} <b>Enviar {report_type.lower()}:</b>\n\n"
                f"Escribe el comando seguido de tu mensaje. Por ejemplo:\n"
                f"<code>/{cmd_name} Describe aquí tu {report_type.lower()}...</code>",
                reply_markup=ui.back_to_menu_keyboard()
            )
            return

        entry = feedback.record_feedback(chat_id, user_info, report_type, content.strip())
        emoji = "🐛" if report_type == "BUG" else "💡"

        # Acknowledge to user
        self.send_message(
            chat_id,
            f"✅ <b>¡Muchas gracias!</b>\n\n"
            f"Tu {report_type.lower()} ha sido registrado y enviado directamente al desarrollador. 📩",
            reply_markup=ui.back_to_menu_keyboard()
        )

        # Notify Admin if TELEGRAM_ADMIN_CHAT_ID is configured
        admin_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
        if admin_id:
            try:
                uname = user_info.get("username")
                u_str = f"@{html.escape(uname)}" if uname else f"ID: {chat_id}"
                fname = html.escape(user_info.get("first_name") or "Usuario")
                admin_msg = (
                    f"📩 <b>Nuevo Reporte en el Bot</b>\n\n"
                    f"👤 <b>De:</b> {fname} ({u_str})\n"
                    f"🏷 <b>Tipo:</b> {emoji} <b>{report_type}</b>\n"
                    f"📅 <b>Fecha:</b> {entry['date']}\n\n"
                    f"💬 <b>Mensaje:</b>\n<i>{html.escape(content.strip())}</i>"
                )
                self.send_message(int(admin_id), admin_msg)
            except Exception as e:
                logger.error("Failed to forward report to admin: %s", e)

    def _is_admin(self, chat_id: int) -> bool:
        """Admin access comes only from TELEGRAM_ADMIN_CHAT_ID.

        Never hardcode the operator's chat ID here: this repository is public,
        and a literal turns into a standing announcement of who runs the bot.
        """
        admin_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
        return bool(admin_id) and str(chat_id) == str(admin_id).strip()

    def cmd_admin_feedback(self, chat_id: int):
        if not self._is_admin(chat_id):
            self.send_message(chat_id, "⛔ <b>Acceso Restringido:</b> Este comando está reservado exclusivamente para el administrador del bot.")
            return

        from . import feedback
        items = feedback.load_all_feedback()
        if not items:
            self.send_message(chat_id, "📭 No hay reportes ni sugerencias guardadas todavía.", reply_markup=ui.back_to_menu_keyboard())
            return

        lines = [f"📋 <b>Bandeja de Entrada de Reportes ({len(items)}):</b>\n"]
        for idx, item in enumerate(items[-15:], 1):
            emoji = "🐛" if item.get("type") == "BUG" else "💡"
            u_name = item.get("username")
            u_str = f"@{html.escape(u_name)}" if u_name else f"ID: {item.get('chat_id')}"
            msg_txt = html.escape(str(item.get("message") or ""))
            lines.append(f"{idx}. {emoji} <b>[{item.get('type')}]</b> de {u_str} ({item.get('date')})\n   <i>\"{msg_txt}\"</i>\n")

        self.send_message(chat_id, "\n".join(lines), reply_markup=ui.back_to_menu_keyboard())

    def cmd_admin_stats(self, chat_id: int):
        if not self._is_admin(chat_id):
            self.send_message(chat_id, "⛔ <b>Acceso Restringido:</b> Este comando está reservado exclusivamente para el administrador del bot.")
            return

        stats = sessions.get_bot_usage_stats()
        text = ui.format_admin_stats(stats)
        self.send_message(chat_id, text, reply_markup=ui.back_to_menu_keyboard())

    def _safe_handle_update(self, update: Dict[str, Any]):
        t0 = time.time()
        try:
            upd_id = update.get("update_id")
            if "message" in update:
                msg = update["message"]
                chat_id = msg.get("chat", {}).get("id")
                text = msg.get("text", "")
                print(f"[Telegram] 📩 Message from {chat_id}: '{text}'", flush=True)
                self.handle_message(msg)
            elif "callback_query" in update:
                cb = update["callback_query"]
                chat_id = cb.get("message", {}).get("chat", {}).get("id")
                data = cb.get("data", "")
                print(f"[Telegram] 🔘 Callback from {chat_id}: '{data}'", flush=True)
                self.handle_callback_query(cb)
            elif "pre_checkout_query" in update:
                self.handle_pre_checkout_query(update["pre_checkout_query"])
            elif "edited_message" in update:
                self.handle_message(update["edited_message"])
            print(f"[Telegram] ⏱️ Update {upd_id} finished in {time.time() - t0:.2f}s", flush=True)
        except Exception as e:
            print(f"[Telegram] ❌ Error handling update: {e}", flush=True)
            logger.error("Error handling update: %s", e, exc_info=True)

    def start_polling(self):
        import socket
        from .. import net as net_mod

        net_mod.prefer_ipv4()
        socket.setdefaulttimeout(35)
        self.running = True
        print("[Telegram Bot] Polling daemon started successfully.", flush=True)
        print("[Telegram Bot] Open https://t.me/LaLigaFantasyTelegramBot in Telegram!", flush=True)

        # Start background alerts and autopilot worker
        from . import notifications
        notifications.start_notification_worker(self)

        with ThreadPoolExecutor(max_workers=16) as executor:
            while self.running:
                try:
                    updates = self._api_call(
                        "getUpdates",
                        {
                            "offset": self.offset,
                            "timeout": 10,
                            "allowed_updates": [
                                "message",
                                "edited_message",
                                "callback_query",
                                "pre_checkout_query",
                            ],
                        },
                        # Must outlast the 10s server-side long poll.
                        timeout=25,
                        retries=0,
                    )
                    if updates is None:
                        # Backoff briefly on network or API errors to avoid tight error loops
                        time.sleep(2)
                        continue
                    if updates:
                        for upd in updates:
                            upd_id = upd.get("update_id", 0)
                            if upd_id >= self.offset:
                                self.offset = upd_id + 1
                            executor.submit(self._safe_handle_update, upd)
                except KeyboardInterrupt:
                    print("\n[Telegram Bot] Stopping polling daemon...", flush=True)
                    break
                except Exception as e:
                    logger.error("Polling error: %s", e)
                    time.sleep(1)


def run_bot(token: str):
    bot = TelegramBot(token)
    bot.start_polling()
