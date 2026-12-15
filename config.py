"""Configuración centralizada y catálogo de productos objetivo para flipping_bot."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TypedDict

from dotenv import load_dotenv

BASE_DIR: Path = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

_TOKEN_PLACEHOLDER = "tu_bot_token_de_botfather"
_CHAT_ID_PLACEHOLDER = "tu_chat_id"
_IMAP_USER_PLACEHOLDER = "tu_correo@gmail.com"
_IMAP_PASSWORD_PLACEHOLDER = "tu_contrasena_de_aplicacion_gmail"
_GEMINI_KEY_PLACEHOLDER = "tu_api_key_de_google_ai_studio"
_EBAY_ID_PLACEHOLDER = "tu_ebay_client_id"
_EBAY_SECRET_PLACEHOLDER = "tu_ebay_client_secret"
_BRAVE_KEY_PLACEHOLDER = "tu_brave_search_api_key"


class ConfigError(Exception):
    """Error lanzado cuando falta configuración obligatoria o es inválida."""


class ProductoObjetivo(TypedDict):
    """Umbrales de precio para evaluar oportunidades de compra y reventa."""

    precio_max_compra: float
    precio_medio_reventa: float


class RSSFeedConfig(TypedDict):
    """Definición de una fuente RSS configurable."""

    fuente: str
    url: str
    enabled: bool


class BusquedaGeneral(TypedDict):
    """Búsqueda amplia de categoría electrónica para descubrimiento de chollos."""

    query: str
    precio_min: float
    precio_max: float


PRODUCTOS_OBJETIVO: dict[str, ProductoObjetivo] = {
    "Sony WH-1000XM4": {
        "precio_max_compra": 110.0,
        "precio_medio_reventa": 175.0,
    },
    "Lenovo ThinkPad": {
        "precio_max_compra": 160.0,
        "precio_medio_reventa": 260.0,
    },
    "Wacom Intuos M": {
        "precio_max_compra": 55.0,
        "precio_medio_reventa": 105.0,
    },
    "Bambu Lab A1 mini": {
        "precio_max_compra": 130.0,
        "precio_medio_reventa": 195.0,
    },
}

IMAP_ALERT_SENDERS: dict[str, tuple[str, ...]] = {
    "wallapop": ("wallapop.com",),
    "milanuncios": ("milanuncios.com",),
}

RSS_FEEDS: list[RSSFeedConfig] = [
    {
        "fuente": "chollometro",
        "url": "https://www.chollometro.com/rss/nuevos",
        "enabled": True,
    },
]

WEB_SEARCH_SITES: dict[str, str] = {
    "wallapop": "es.wallapop.com/item",
    "milanuncios": "milanuncios.com",
}

BUSQUEDAS_GENERALES: list[BusquedaGeneral] = [
    {"query": "Sony WH-1000XM4", "precio_min": 40.0, "precio_max": 130.0},
    {"query": "Sony WH-1000XM5", "precio_min": 80.0, "precio_max": 200.0},
    {"query": "Bose QuietComfort", "precio_min": 50.0, "precio_max": 160.0},
    {"query": "AirPods Pro", "precio_min": 50.0, "precio_max": 150.0},
    {"query": "MacBook Air", "precio_min": 150.0, "precio_max": 450.0},
    {"query": "Lenovo ThinkPad", "precio_min": 80.0, "precio_max": 220.0},
    {"query": "iPad Air", "precio_min": 100.0, "precio_max": 300.0},
    {"query": "iPad Pro", "precio_min": 150.0, "precio_max": 400.0},
    {"query": "Nintendo Switch OLED", "precio_min": 90.0, "precio_max": 210.0},
    {"query": "Steam Deck", "precio_min": 140.0, "precio_max": 340.0},
    {"query": "PlayStation 5", "precio_min": 180.0, "precio_max": 360.0},
    {"query": "DJI Mini", "precio_min": 100.0, "precio_max": 320.0},
    {"query": "GoPro Hero", "precio_min": 60.0, "precio_max": 220.0},
    {"query": "Garmin Fenix", "precio_min": 80.0, "precio_max": 280.0},
    {"query": "Bambu Lab A1", "precio_min": 80.0, "precio_max": 260.0},
    {"query": "Wacom Intuos", "precio_min": 35.0, "precio_max": 130.0},
    {"query": "RTX 3060", "precio_min": 90.0, "precio_max": 220.0},
    {"query": "RTX 4060", "precio_min": 120.0, "precio_max": 280.0},
]

KEYWORDS_TECNOLOGIA: tuple[str, ...] = (
    "auriculares",
    "cascos",
    "sony",
    "bose",
    "airpods",
    "macbook",
    "thinkpad",
    "portatil",
    "laptop",
    "ipad",
    "tablet",
    "wacom",
    "switch",
    "nintendo",
    "steam deck",
    "playstation",
    "ps5",
    "xbox",
    "consola",
    "dji",
    "dron",
    "gopro",
    "camara",
    "garmin",
    "smartwatch",
    "bambu",
    "impresora 3d",
    "rtx",
    "grafica",
    "gpu",
    "monitor",
    "ssd",
    "nvme",
    "iphone",
    "samsung galaxy",
    "pixel",
    "kindle",
    "apple watch",
    "altavoz",
    "teclado mecanico",
    "raton gaming",
)


def _resolve_db_path(raw_path: str) -> Path:
    """Resuelve la ruta de la base de datos respecto a BASE_DIR si es relativa."""
    path = Path(raw_path.strip() or "data/flipping_bot.db").expanduser()
    if not path.is_absolute():
        return (BASE_DIR / path).resolve()
    return path.resolve()


def _parse_int_env(name: str, default: int) -> int:
    """Lee un entero desde variable de entorno con valor por defecto seguro."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _parse_float_env(name: str, default: float) -> float:
    """Lee un flotante desde variable de entorno con valor por defecto seguro."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        return default


def _parse_bool_env(name: str, default: bool) -> bool:
    """Lee un booleano desde variable de entorno."""
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "si", "sí", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").strip().upper()
DB_PATH: Path = _resolve_db_path(os.getenv("DB_PATH", "data/flipping_bot.db"))

IMAP_HOST: str = os.getenv("IMAP_HOST", "imap.gmail.com").strip() or "imap.gmail.com"
IMAP_PORT: int = _parse_int_env("IMAP_PORT", 993)
IMAP_USER: str = os.getenv("IMAP_USER", "").strip()
IMAP_PASSWORD: str = os.getenv("IMAP_PASSWORD", "").strip()
IMAP_MAILBOX: str = os.getenv("IMAP_MAILBOX", "INBOX").strip() or "INBOX"

GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-flash-latest").strip() or "gemini-flash-latest"
CHECK_INTERVAL_MINUTES: int = max(1, _parse_int_env("CHECK_INTERVAL_MINUTES", 15))
ESTIMATED_COSTS_EUR: float = _parse_float_env("ESTIMATED_COSTS_EUR", 10.0)

EBAY_CLIENT_ID: str = os.getenv("EBAY_CLIENT_ID", "").strip()
EBAY_CLIENT_SECRET: str = os.getenv("EBAY_CLIENT_SECRET", "").strip()
EBAY_MARKETPLACE_ID: str = os.getenv("EBAY_MARKETPLACE_ID", "EBAY_ES").strip() or "EBAY_ES"

BRAVE_API_KEY: str = os.getenv("BRAVE_API_KEY", "").strip()
WEB_SEARCH_FRESHNESS: str = os.getenv("WEB_SEARCH_FRESHNESS", "pw").strip() or "pw"

MODO_DESCUBRIMIENTO: bool = _parse_bool_env("MODO_DESCUBRIMIENTO", True)
PRECIO_MIN_GENERAL: float = _parse_float_env("PRECIO_MIN_GENERAL", 25.0)
PRECIO_MAX_GENERAL: float = _parse_float_env("PRECIO_MAX_GENERAL", 500.0)
MAX_BUSQUEDAS_POR_CICLO: int = max(1, _parse_int_env("MAX_BUSQUEDAS_POR_CICLO", 5))
MAX_CANDIDATOS_IA_POR_CICLO: int = max(1, _parse_int_env("MAX_CANDIDATOS_IA_POR_CICLO", 20))


def validate_telegram_config(
    bot_token: str | None = None,
    chat_id: str | None = None,
) -> tuple[str, str]:
    """Valida que el Bot Token y el Chat ID de Telegram estén definidos."""
    token = (TELEGRAM_BOT_TOKEN if bot_token is None else bot_token).strip()
    target_chat_id = (TELEGRAM_CHAT_ID if chat_id is None else chat_id).strip()

    if not token or token == _TOKEN_PLACEHOLDER:
        raise ConfigError(
            "TELEGRAM_BOT_TOKEN no está configurado. Define un token válido en el archivo .env."
        )
    if not target_chat_id or target_chat_id == _CHAT_ID_PLACEHOLDER:
        raise ConfigError(
            "TELEGRAM_CHAT_ID no está configurado. Define un chat ID válido en el archivo .env."
        )

    return token, target_chat_id


def validate_imap_config(
    host: str | None = None,
    port: int | None = None,
    user: str | None = None,
    password: str | None = None,
    mailbox: str | None = None,
) -> tuple[str, int, str, str, str]:
    """Valida que la configuración IMAP (host, puerto, usuario y contraseña) sea válida."""
    resolved_host = (IMAP_HOST if host is None else host).strip()
    resolved_port = IMAP_PORT if port is None else port
    resolved_user = (IMAP_USER if user is None else user).strip()
    resolved_password = (IMAP_PASSWORD if password is None else password).strip()
    resolved_mailbox = (IMAP_MAILBOX if mailbox is None else mailbox).strip() or "INBOX"

    if not resolved_host:
        raise ConfigError("IMAP_HOST no puede estar vacío.")
    if resolved_port <= 0:
        raise ConfigError("IMAP_PORT debe ser un puerto válido mayor que 0.")
    if not resolved_user or resolved_user == _IMAP_USER_PLACEHOLDER:
        raise ConfigError(
            "IMAP_USER no está configurado. Define tu correo Gmail en el archivo .env."
        )
    if not resolved_password or resolved_password == _IMAP_PASSWORD_PLACEHOLDER:
        raise ConfigError(
            "IMAP_PASSWORD no está configurado. Define tu contraseña de aplicación en el archivo .env."
        )

    return resolved_host, resolved_port, resolved_user, resolved_password, resolved_mailbox


def validate_gemini_config(
    api_key: str | None = None,
    model: str | None = None,
) -> tuple[str, str]:
    """Valida que la API Key y el modelo de Google Gemini estén configurados."""
    resolved_key = (GEMINI_API_KEY if api_key is None else api_key).strip()
    resolved_model = (GEMINI_MODEL if model is None else model).strip() or "gemini-flash-latest"

    if not resolved_key or resolved_key == _GEMINI_KEY_PLACEHOLDER:
        raise ConfigError(
            "GEMINI_API_KEY no está configurada. Define una clave válida de Google AI Studio en .env."
        )

    return resolved_key, resolved_model


def validate_ebay_config(
    client_id: str | None = None,
    client_secret: str | None = None,
    marketplace_id: str | None = None,
) -> tuple[str, str, str]:
    """Valida que las credenciales OAuth de eBay Browse API estén configuradas."""
    resolved_id = (EBAY_CLIENT_ID if client_id is None else client_id).strip()
    resolved_secret = (EBAY_CLIENT_SECRET if client_secret is None else client_secret).strip()
    resolved_mkt = (EBAY_MARKETPLACE_ID if marketplace_id is None else marketplace_id).strip() or "EBAY_ES"

    if not resolved_id or resolved_id == _EBAY_ID_PLACEHOLDER:
        raise ConfigError(
            "EBAY_CLIENT_ID no está configurado. Define un Client ID de eBay Developers en .env."
        )
    if not resolved_secret or resolved_secret == _EBAY_SECRET_PLACEHOLDER:
        raise ConfigError(
            "EBAY_CLIENT_SECRET no está configurado. Define un Client Secret de eBay Developers en .env."
        )

    return resolved_id, resolved_secret, resolved_mkt


def validate_brave_config(
    api_key: str | None = None,
    freshness: str | None = None,
) -> tuple[str, str]:
    """Valida que la API Key de Brave Search esté configurada."""
    resolved_key = (BRAVE_API_KEY if api_key is None else api_key).strip()
    resolved_freshness = (WEB_SEARCH_FRESHNESS if freshness is None else freshness).strip() or "pw"

    if not resolved_key or resolved_key == _BRAVE_KEY_PLACEHOLDER:
        raise ConfigError(
            "BRAVE_API_KEY no está configurada. Define una clave de Brave Search API en .env."
        )

    return resolved_key, resolved_freshness


def setup_logging(level: str | None = None) -> None:
    """Inicializa el sistema de logging de la aplicación."""
    effective_level_name = (level or LOG_LEVEL or "INFO").strip().upper()
    numeric_level = getattr(logging, effective_level_name, None)
    if not isinstance(numeric_level, int):
        numeric_level = logging.INFO

    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        force=True,
    )
    if numeric_level == logging.INFO and effective_level_name != "INFO":
        logging.getLogger(__name__).warning(
            "Nivel de log desconocido '%s'; usando INFO por defecto.",
            effective_level_name,
        )
