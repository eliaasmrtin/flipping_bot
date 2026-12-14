"""Notificador de alertas de Telegram con formato MarkdownV2."""

from __future__ import annotations

import logging
import re

import requests

from config import validate_telegram_config
from db import Anuncio

logger = logging.getLogger(__name__)

_TELEGRAM_API_BASE = "https://api.telegram.org"
_MARKDOWN_V2_ESCAPE_RE = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")
_MARKDOWN_V2_URL_ESCAPE_RE = re.compile(r"([\\)])")


class NotifierError(Exception):
    """Error al enviar notificaciones mediante la API de Telegram."""


def escape_markdown_v2(text: str) -> str:
    """Escapa caracteres reservados por el parse_mode MarkdownV2 de Telegram."""
    return _MARKDOWN_V2_ESCAPE_RE.sub(r"\\\1", text)


def escape_markdown_v2_url(url: str) -> str:
    """Escapa caracteres reservados dentro de una URL en enlaces MarkdownV2."""
    return _MARKDOWN_V2_URL_ESCAPE_RE.sub(r"\\\1", url)


class TelegramNotifier:
    """Cliente ligero para enviar mensajes MarkdownV2 a un chat de Telegram."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        timeout: int = 10,
    ) -> None:
        token, target_chat_id = validate_telegram_config(
            bot_token=bot_token,
            chat_id=chat_id,
        )
        self._bot_token = token
        self.chat_id = target_chat_id
        self.timeout = timeout

    def _sanitize_error(self, message: str) -> str:
        """Oculta el token del bot si aparece dentro de un mensaje de error o URL."""
        return message.replace(self._bot_token, "***")

    def enviar_mensaje(
        self,
        texto: str,
        parse_mode: str = "MarkdownV2",
        disable_web_page_preview: bool = False,
    ) -> bool:
        """Envía un mensaje de texto al chat de Telegram configurado."""
        endpoint = f"{_TELEGRAM_API_BASE}/bot{self._bot_token}/sendMessage"
        payload: dict[str, object] = {
            "chat_id": self.chat_id,
            "text": texto,
            "parse_mode": parse_mode,
            "disable_web_page_preview": disable_web_page_preview,
        }

        try:
            response = requests.post(endpoint, json=payload, timeout=self.timeout)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as exc:
            safe_error = self._sanitize_error(str(exc))
            logger.error("Error de red/HTTP al enviar mensaje a Telegram: %s", safe_error)
            raise NotifierError(f"Error de comunicación con Telegram: {safe_error}") from exc
        except ValueError as exc:
            logger.error("La respuesta de Telegram no es JSON válido.")
            raise NotifierError("Respuesta inválida de la API de Telegram.") from exc

        if not isinstance(data, dict) or not data.get("ok"):
            description = (
                data.get("description", "Error desconocido")
                if isinstance(data, dict)
                else "Respuesta inesperada"
            )
            safe_desc = self._sanitize_error(str(description))
            logger.error("La API de Telegram rechazó el mensaje: %s", safe_desc)
            raise NotifierError(f"Telegram devolvió un error: {safe_desc}")

        logger.info("Mensaje enviado correctamente al chat de Telegram (%s).", self.chat_id)
        return True

    def enviar_foto(
        self,
        photo_url: str,
        caption: str,
        parse_mode: str = "MarkdownV2",
    ) -> bool:
        """Envía una fotografía con pie de texto formateado al chat de Telegram."""
        endpoint = f"{_TELEGRAM_API_BASE}/bot{self._bot_token}/sendPhoto"
        payload: dict[str, object] = {
            "chat_id": self.chat_id,
            "photo": photo_url,
            "caption": caption,
            "parse_mode": parse_mode,
        }

        try:
            response = requests.post(endpoint, json=payload, timeout=self.timeout)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as exc:
            safe_error = self._sanitize_error(str(exc))
            logger.warning("Error HTTP al enviar foto a Telegram: %s", safe_error)
            raise NotifierError(f"Error enviando foto a Telegram: {safe_error}") from exc
        except ValueError as exc:
            raise NotifierError("Respuesta inválida de Telegram al enviar foto.") from exc

        if not isinstance(data, dict) or not data.get("ok"):
            description = (
                data.get("description", "Error desconocido")
                if isinstance(data, dict)
                else "Respuesta inesperada"
            )
            safe_desc = self._sanitize_error(str(description))
            raise NotifierError(f"Telegram rechazó sendPhoto: {safe_desc}")

        logger.info("Alerta con foto enviada correctamente al chat (%s).", self.chat_id)
        return True

    def enviar_alerta_chollo(
        self,
        anuncio: Anuncio,
        producto: str,
        precio_medio_reventa: float | None = None,
        *,
        categoria: str | None = None,
        confianza: int | None = None,
        motivo: str | None = None,
        margen_estimado_eur: float | None = None,
        imagen_url: str | None = None,
    ) -> bool:
        """Formatea y envía una alerta de chollo en MarkdownV2."""
        etiqueta_categoria = {
            "CHOLLO_REAL": "🔥 CHOLLO REAL",
            "ROTO_REPARABLE": "🛠️ ROTO REPARABLE",
        }.get((categoria or "").upper(), "Nuevo chollo detectado")

        lineas: list[str] = [
            f"*{escape_markdown_v2(etiqueta_categoria)}: {escape_markdown_v2(producto)}*",
            "",
            f"*Título:* {escape_markdown_v2(anuncio.titulo)}",
            f"*Compra:* {escape_markdown_v2(f'{anuncio.precio:.2f} €')}",
        ]

        if precio_medio_reventa is not None:
            lineas.append(
                f"*Reventa media:* {escape_markdown_v2(f'{precio_medio_reventa:.2f} €')}"
            )

        margen = (
            margen_estimado_eur
            if margen_estimado_eur is not None
            else (
                precio_medio_reventa - anuncio.precio
                if precio_medio_reventa is not None
                else None
            )
        )
        if margen is not None:
            lineas.append(
                f"*Margen neto est\\.:* {escape_markdown_v2(f'{margen:+.2f} €')}"
            )

        if confianza is not None:
            lineas.append(f"*Confianza IA:* {escape_markdown_v2(f'{confianza}/10')}")

        lineas.append(f"*Fuente:* {escape_markdown_v2(anuncio.fuente)}")

        detalle_ia = motivo or anuncio.veredicto_ia
        if detalle_ia:
            lineas.append(f"*Análisis IA:* {escape_markdown_v2(detalle_ia)}")

        url_segura = escape_markdown_v2_url(anuncio.url)
        lineas.extend(
            [
                f"*ID anuncio:* `{escape_markdown_v2(anuncio.id_anuncio)}`",
                "",
                f"[Ver anuncio directo]({url_segura})",
            ]
        )

        mensaje = "\n".join(lineas)
        if imagen_url and len(mensaje) <= 1024:
            try:
                return self.enviar_foto(photo_url=imagen_url, caption=mensaje)
            except NotifierError as exc:
                logger.warning("No se pudo enviar con foto (%s); reintentando solo texto.", exc)

        return self.enviar_mensaje(mensaje, disable_web_page_preview=False)

    def enviar_mensaje_prueba(self) -> bool:
        """Envía un mensaje de prueba para validar la conexión con Telegram."""
        mensaje = (
            "*flipping\\_bot conectado*\n\n"
            "El bot de alertas de chollos está configurado y listo para enviar "
            "notificaciones en *MarkdownV2*\\."
        )
        return self.enviar_mensaje(mensaje, disable_web_page_preview=True)
