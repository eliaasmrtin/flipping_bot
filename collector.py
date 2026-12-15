"""Módulo de recolección de anuncios desde alertas IMAP y feeds RSS."""

from __future__ import annotations

import email
import email.policy
import hashlib
import imaplib
import logging
import random
import re
import time
import unicodedata
from email.message import EmailMessage
from typing import NotRequired, TypedDict
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import feedparser
import requests
from bs4 import BeautifulSoup, Tag

from config import (
    BUSQUEDAS_GENERALES,
    IMAP_ALERT_SENDERS,
    KEYWORDS_TECNOLOGIA,
    MAX_BUSQUEDAS_POR_CICLO,
    MAX_CANDIDATOS_IA_POR_CICLO,
    MODO_DESCUBRIMIENTO,
    PRECIO_MAX_GENERAL,
    PRECIO_MIN_GENERAL,
    PRODUCTOS_OBJETIVO,
    RSS_FEEDS,
    WEB_SEARCH_SITES,
    BusquedaGeneral,
    ConfigError,
    ProductoObjetivo,
    RSSFeedConfig,
    validate_brave_config,
    validate_ebay_config,
    validate_imap_config,
)
from db import DatabaseManager, calcular_huella

logger = logging.getLogger(__name__)

_TRACKING_QUERY_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "mkt_tok",
        "ref",
        "referrer",
        "source",
        "utm_campaign",
        "utm_content",
        "utm_medium",
        "utm_source",
        "utm_term",
    }
)

_IGNORED_LINK_KEYWORDS = (
    "unsubscribe",
    "baja",
    "cancelar",
    "desuscrib",
    "privacidad",
    "privacy",
    "terminos",
    "terms",
    "ayuda",
    "help",
    "soporte",
    "support",
    "ajustes",
    "settings",
    "preferencias",
    "preferences",
    "perfil",
    "profile",
    "login",
    "mailto:",
)

_PRICE_RE = re.compile(
    r"(?:(?:EUR|€)\s*([0-9]{1,3}(?:[.,][0-9]{3})+(?:[.,][0-9]{1,2})?|[0-9]+(?:[.,][0-9]{1,2})?))"
    r"|"
    r"(?:([0-9]{1,3}(?:[.,][0-9]{3})+(?:[.,][0-9]{1,2})?|[0-9]+(?:[.,][0-9]{1,2})?)\s*(?:€|EUR\b))",
    re.IGNORECASE,
)

_WALLAPOP_ITEM_RE = re.compile(r"/item/[^/?#]*?-([0-9a-zA-Z]+)(?:[/?#]|$)")
_MILANUNCIOS_ITEM_RE = re.compile(r"-([0-9]+)\.htm(?:[?#]|$)")
_CHOLLOMETRO_ITEM_RE = re.compile(r"-([0-9]+)(?:[/?#]|$)")


class CollectorError(Exception):
    """Error producido durante la recolección de anuncios."""


class AnuncioRecolectado(TypedDict):
    """Formato unificado de anuncio devuelto por todos los recolectores."""

    id_anuncio: str
    fuente: str
    titulo: str
    precio: float
    descripcion: str
    url: str
    imagen_url: NotRequired[str | None]


def _extraer_imagen_tag(tag: Tag, base_url: str = "") -> str | None:
    """Extrae la primera URL de imagen HTTP(S) válida dentro de un contenedor HTML."""
    for img in tag.find_all("img"):
        if not isinstance(img, Tag):
            continue
        for attr in ("data-src", "data-lazy-src", "src"):
            raw = str(img.get(attr) or "").strip()
            if not raw or raw.startswith("data:"):
                continue
            url = urljoin(base_url, raw) if base_url else raw
            if url.lower().startswith(("http://", "https://")):
                return url
    return None


def normalizar_texto(texto: str) -> str:
    """Convierte a minúsculas, elimina tildes y normaliza puntuación/espacios."""
    sin_tildes = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", texto)
        if not unicodedata.combining(ch)
    )
    limpio = re.sub(r"[^a-z0-9]+", " ", sin_tildes.lower())
    return " ".join(limpio.split())


def normalizar_url(url: str) -> str:
    """Limpia parámetros de seguimiento y fragmentos para estabilizar la URL."""
    url_limpia = url.strip()
    if not url_limpia:
        return ""
    parsed = urlparse(url_limpia)
    query_filtrada = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    return urlunparse(
        parsed._replace(
            query=urlencode(query_filtrada, doseq=True),
            fragment="",
        )
    )


def generar_id_anuncio(fuente: str, url: str, raw_id: str | None = None) -> str:
    """Extrae un identificador estable del anuncio a partir de su URL o ID nativo."""
    fuente_norm = fuente.strip().lower()
    url_norm = normalizar_url(url)

    if fuente_norm == "wallapop":
        match = _WALLAPOP_ITEM_RE.search(url_norm)
        if match:
            return match.group(1)
    elif fuente_norm == "milanuncios":
        match = _MILANUNCIOS_ITEM_RE.search(url_norm)
        if match:
            return match.group(1)
    elif fuente_norm == "chollometro":
        match = _CHOLLOMETRO_ITEM_RE.search(url_norm)
        if match:
            return match.group(1)

    if raw_id and raw_id.strip():
        return raw_id.strip()

    digest = hashlib.sha256(url_norm.encode("utf-8")).hexdigest()[:16]
    return f"{fuente_norm}-{digest}"


def _parse_numero_europeo(valor: str) -> float | None:
    """Convierte una cadena numérica europea/española (ej. '1.200,50') a float."""
    limpio = valor.strip()
    if not limpio:
        return None

    if "," in limpio and "." in limpio:
        if limpio.rfind(",") > limpio.rfind("."):
            limpio = limpio.replace(".", "").replace(",", ".")
        else:
            limpio = limpio.replace(",", "")
    elif "," in limpio:
        partes = limpio.split(",")
        if len(partes[-1]) == 3 and len(partes) > 1 and all(len(p) == 3 for p in partes[1:]):
            limpio = limpio.replace(",", "")
        else:
            limpio = limpio.replace(",", ".")
    elif "." in limpio:
        partes = limpio.split(".")
        if len(partes[-1]) == 3 and len(partes) > 1 and all(len(p) == 3 for p in partes[1:]):
            limpio = limpio.replace(".", "")

    try:
        numero = float(limpio)
    except ValueError:
        return None
    return numero if numero > 0 else None


def extraer_precio_eur(texto: str) -> float | None:
    """Extrae el primer precio en euros encontrado en el texto como float."""
    if not texto:
        return None
    for match in _PRICE_RE.finditer(texto):
        candidato = match.group(1) or match.group(2)
        if not candidato:
            continue
        precio = _parse_numero_europeo(candidato)
        if precio is not None:
            return precio
    return None


def limpiar_html(html: str, max_len: int = 240) -> str:
    """Extrae texto plano legible desde HTML y lo recorta a max_len caracteres."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for etiqueta in soup(["script", "style"]):
        etiqueta.decompose()
    texto = " ".join(soup.get_text(" ", strip=True).split())
    if len(texto) <= max_len:
        return texto
    return texto[: max_len - 3].rstrip() + "..."


def coincide_producto_objetivo(
    titulo: str,
    descripcion: str,
    precio: float,
    productos: dict[str, ProductoObjetivo] = PRODUCTOS_OBJETIVO,
) -> str | None:
    """Comprueba si el anuncio encaja con algún producto objetivo y su precio máximo."""
    texto_norm = normalizar_texto(f"{titulo} {descripcion}")
    if not texto_norm:
        return None
    texto_compacto = texto_norm.replace(" ", "")

    for nombre, regla in productos.items():
        if precio > regla["precio_max_compra"]:
            continue

        palabras_clave = [p for p in nombre.split() if p.strip()]
        coincide = True
        for palabra in palabras_clave:
            subtokens = normalizar_texto(palabra).split()
            if not subtokens:
                continue
            todos_subtokens = all(
                re.search(rf"\b{re.escape(tok)}\b", texto_norm) for tok in subtokens
            )
            unido = "".join(subtokens)
            en_compacto = len(subtokens) > 1 and unido in texto_compacto
            if not (todos_subtokens or en_compacto):
                coincide = False
                break

        if coincide:
            return nombre

    return None


def es_anuncio_tecnologia(titulo: str, descripcion: str) -> bool:
    """Comprueba si un anuncio de feed general pertenece a electrónica/tecnología."""
    texto_norm = normalizar_texto(f"{titulo} {descripcion}")
    if not texto_norm:
        return False
    for kw in KEYWORDS_TECNOLOGIA:
        kw_norm = normalizar_texto(kw)
        if kw_norm and re.search(rf"\b{re.escape(kw_norm)}\b", texto_norm):
            return True
    return False


def _intercalar_por_fuente(
    por_fuente: dict[str, list[AnuncioRecolectado]],
) -> list[AnuncioRecolectado]:
    """Alterna anuncios de distintas fuentes (round-robin) para que ninguna acapare el cupo."""
    if not por_fuente:
        return []
    orden_preferido = ["wallapop", "milanuncios", "cashconverters", "ebay", "chollometro"]
    fuentes = [f for f in orden_preferido if f in por_fuente] + sorted(
        f for f in por_fuente if f not in orden_preferido
    )
    resultado: list[AnuncioRecolectado] = []
    idx = 0
    while True:
        agregado = False
        for fuente in fuentes:
            lista = por_fuente[fuente]
            if idx < len(lista):
                resultado.append(lista[idx])
                agregado = True
        if not agregado:
            break
        idx += 1
    return resultado


def es_url_anuncio_valida(fuente: str, url: str) -> bool:
    """Determina si una URL corresponde a un anuncio y no a páginas de gestión."""
    if not url:
        return False
    lower = url.lower()
    if not lower.startswith(("http://", "https://")):
        return False
    if any(kw in lower for kw in _IGNORED_LINK_KEYWORDS):
        return False

    if fuente == "wallapop":
        return "/item/" in lower or "itemid=" in lower
    if fuente == "milanuncios":
        return ".htm" in lower
    return True


def _seleccionar_busquedas_ciclo(
    busquedas: list[BusquedaGeneral],
    limite: int = MAX_BUSQUEDAS_POR_CICLO,
) -> list[BusquedaGeneral]:
    """Rota de forma determinista por las categorías para cubrir todo el mercado."""
    if not busquedas or limite <= 0:
        return []
    if len(busquedas) <= limite:
        return list(busquedas)
    slot = int(time.time() // (15 * 60))
    inicio = (slot * limite) % len(busquedas)
    return [busquedas[(inicio + i) % len(busquedas)] for i in range(limite)]


def _construir_consultas_busqueda(
    productos: dict[str, ProductoObjetivo],
    busquedas_generales: list[BusquedaGeneral] | None = None,
    modo_descubrimiento: bool = MODO_DESCUBRIMIENTO,
    max_busquedas: int = MAX_BUSQUEDAS_POR_CICLO,
) -> list[tuple[str, float, float]]:
    """Devuelve lista de (query, precio_min, precio_max) para los recolectores activos."""
    if busquedas_generales is not None:
        if busquedas_generales:
            return [
                (b["query"], float(b["precio_min"]), float(b["precio_max"]))
                for b in busquedas_generales
            ]
        return [
            (nombre, 0.0, float(regla["precio_max_compra"]))
            for nombre, regla in productos.items()
        ]

    if modo_descubrimiento and productos is PRODUCTOS_OBJETIVO and BUSQUEDAS_GENERALES:
        seleccion = _seleccionar_busquedas_ciclo(BUSQUEDAS_GENERALES, max_busquedas)
        return [
            (b["query"], float(b["precio_min"]), float(b["precio_max"]))
            for b in seleccion
        ]

    return [
        (nombre, 0.0, float(regla["precio_max_compra"]))
        for nombre, regla in productos.items()
    ]


class IMAPAlertCollector:
    """Lee correos no leídos de alertas de Wallapop y Milanuncios vía IMAP."""

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        user: str | None = None,
        password: str | None = None,
        mailbox: str | None = None,
        alert_senders: dict[str, tuple[str, ...]] | None = None,
        timeout: int = 20,
    ) -> None:
        h, p, u, pwd, mbox = validate_imap_config(
            host=host,
            port=port,
            user=user,
            password=password,
            mailbox=mailbox,
        )
        self.host = h
        self.port = p
        self.user = u
        self._password = pwd
        self.mailbox = mbox
        self.alert_senders = alert_senders or IMAP_ALERT_SENDERS
        self.timeout = timeout

    @staticmethod
    def _extraer_cuerpos(msg: EmailMessage) -> tuple[str, str]:
        """Extrae el texto plano y el HTML de un mensaje de correo MIME."""
        partes_texto: list[str] = []
        partes_html: list[str] = []

        if msg.is_multipart():
            for part in msg.walk():
                disposition = str(part.get_content_disposition() or "").lower()
                if disposition == "attachment":
                    continue
                content_type = part.get_content_type()
                try:
                    contenido = part.get_content()
                except Exception:
                    payload = part.get_payload(decode=True)
                    charset = part.get_content_charset() or "utf-8"
                    contenido = (
                        payload.decode(charset, errors="replace")
                        if isinstance(payload, bytes)
                        else str(payload or "")
                    )
                if not isinstance(contenido, str):
                    continue
                if content_type == "text/html":
                    partes_html.append(contenido)
                elif content_type == "text/plain":
                    partes_texto.append(contenido)
        else:
            content_type = msg.get_content_type()
            try:
                contenido = msg.get_content()
            except Exception:
                payload = msg.get_payload(decode=True)
                charset = msg.get_content_charset() or "utf-8"
                contenido = (
                    payload.decode(charset, errors="replace")
                    if isinstance(payload, bytes)
                    else str(payload or "")
                )
            if isinstance(contenido, str):
                if content_type == "text/html":
                    partes_html.append(contenido)
                else:
                    partes_texto.append(contenido)

        return "\n".join(partes_texto).strip(), "\n".join(partes_html).strip()

    @staticmethod
    def _es_url_anuncio_valida(fuente: str, url: str) -> bool:
        """Determina si una URL de correo corresponde a un anuncio y no a enlaces de gestión."""
        return es_url_anuncio_valida(fuente, url)

    @staticmethod
    def _encontrar_contenedor_anuncio(anchor: Tag) -> Tag:
        """Sube por el DOM buscando la tarjeta que contiene título y precio del anuncio."""
        actual: Tag = anchor
        for _ in range(4):
            padre = actual.parent
            if not isinstance(padre, Tag) or padre.name in {"body", "html", "[document]"}:
                break
            texto_padre = " ".join(padre.get_text(" ", strip=True).split())
            if extraer_precio_eur(texto_padre) is not None and len(texto_padre) <= 600:
                return padre
            actual = padre
        return anchor

    def _parsear_html_anuncios(
        self,
        fuente: str,
        html: str,
        asunto: str,
    ) -> list[AnuncioRecolectado]:
        """Extrae anuncios individuales desde el HTML de un correo de alerta."""
        soup = BeautifulSoup(html, "html.parser")
        anuncios: list[AnuncioRecolectado] = []
        urls_vistas: set[str] = set()

        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            if not self._es_url_anuncio_valida(fuente, href):
                continue
            url_limpia = normalizar_url(href)
            if not url_limpia or url_limpia in urls_vistas:
                continue

            contenedor = self._encontrar_contenedor_anuncio(anchor)
            texto_contenedor = " ".join(contenedor.get_text(" ", strip=True).split())
            precio = extraer_precio_eur(texto_contenedor) or extraer_precio_eur(asunto)
            if precio is None:
                continue

            texto_anchor = " ".join(anchor.get_text(" ", strip=True).split())
            titulo = texto_anchor
            if not titulo or len(titulo) < 4 or titulo.lower() in {"ver anuncio", "ver", "ir al anuncio"}:
                titulo = asunto or texto_contenedor[:100]

            descripcion = texto_contenedor
            if len(descripcion) > 240:
                descripcion = descripcion[:237].rstrip() + "..."

            urls_vistas.add(url_limpia)
            anuncios.append(
                AnuncioRecolectado(
                    id_anuncio=generar_id_anuncio(fuente, url_limpia),
                    fuente=fuente,
                    titulo=titulo,
                    precio=precio,
                    descripcion=descripcion,
                    url=url_limpia,
                    imagen_url=_extraer_imagen_tag(contenedor),
                )
            )

        return anuncios

    def _parsear_texto_anuncio(
        self,
        fuente: str,
        texto: str,
        asunto: str,
    ) -> list[AnuncioRecolectado]:
        """Fallback para correos en texto plano: extrae URL, precio y descripción."""
        urls = re.findall(r"https?://[^\s<>'\"]+", texto)
        for raw_url in urls:
            if not self._es_url_anuncio_valida(fuente, raw_url):
                continue
            url_limpia = normalizar_url(raw_url.rstrip(".,);"))
            precio = extraer_precio_eur(f"{asunto} {texto}")
            if precio is None:
                continue
            titulo = asunto.strip() or f"Anuncio {fuente}"
            descripcion = " ".join(texto.split())[:240]
            return [
                AnuncioRecolectado(
                    id_anuncio=generar_id_anuncio(fuente, url_limpia),
                    fuente=fuente,
                    titulo=titulo,
                    precio=precio,
                    descripcion=descripcion,
                    url=url_limpia,
                )
            ]
        return []

    def _parsear_mensaje(self, fuente: str, raw_bytes: bytes) -> list[AnuncioRecolectado]:
        """Convierte un correo electrónico en una lista de AnuncioRecolectado."""
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
        asunto = str(msg.get("Subject") or "").strip()
        texto_plano, html = self._extraer_cuerpos(msg)

        if html:
            anuncios = self._parsear_html_anuncios(fuente, html, asunto)
            if anuncios:
                return anuncios
            texto_desde_html = limpiar_html(html, max_len=1000)
            if texto_desde_html:
                return self._parsear_texto_anuncio(fuente, texto_desde_html, asunto)

        if texto_plano:
            return self._parsear_texto_anuncio(fuente, texto_plano, asunto)

        return []

    def _buscar_uids_no_leidos(
        self,
        imap: imaplib.IMAP4_SSL,
        dominio: str,
    ) -> list[bytes]:
        """Busca UIDs de correos no leídos enviados desde un dominio concreto."""
        status, data = imap.uid("SEARCH", None, "UNSEEN", "FROM", f'"{dominio}"')
        if status != "OK" or not data or not data[0]:
            return []
        return [uid for uid in data[0].split() if uid]

    def recolectar(self) -> list[AnuncioRecolectado]:
        """Conecta vía IMAP, procesa alertas no leídas y las marca como leídas."""
        anuncios: list[AnuncioRecolectado] = []
        imap: imaplib.IMAP4_SSL | None = None

        try:
            imap = imaplib.IMAP4_SSL(self.host, self.port, timeout=self.timeout)
            imap.login(self.user, self._password)
            status_sel, _ = imap.select(self.mailbox, readonly=False)
            if status_sel != "OK":
                raise CollectorError(
                    f"No se pudo abrir la carpeta IMAP '{self.mailbox}'."
                )

            for fuente, dominios in self.alert_senders.items():
                uids_vistos: set[bytes] = set()
                for dominio in dominios:
                    for uid in self._buscar_uids_no_leidos(imap, dominio):
                        if uid in uids_vistos:
                            continue
                        uids_vistos.add(uid)

                        status_fetch, msg_data = imap.uid("FETCH", uid, "(BODY.PEEK[])")
                        if status_fetch != "OK" or not msg_data:
                            logger.warning(
                                "No se pudo descargar el correo UID %s (%s).",
                                uid.decode(errors="ignore"),
                                fuente,
                            )
                            continue

                        raw_bytes = next(
                            (
                                item[1]
                                for item in msg_data
                                if isinstance(item, tuple) and isinstance(item[1], (bytes, bytearray))
                            ),
                            None,
                        )
                        if not raw_bytes:
                            continue

                        extraidos = self._parsear_mensaje(fuente, bytes(raw_bytes))
                        anuncios.extend(extraidos)

                        status_store, _ = imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")
                        if status_store != "OK":
                            logger.warning(
                                "No se pudo marcar como leído el correo UID %s (%s).",
                                uid.decode(errors="ignore"),
                                fuente,
                            )
                        else:
                            logger.debug(
                                "Correo IMAP procesado y marcado como leído (%s, UID %s): %d anuncio(s).",
                                fuente,
                                uid.decode(errors="ignore"),
                                len(extraidos),
                            )

            logger.info("IMAP recolectó %d anuncio(s) bruto(s).", len(anuncios))
            return anuncios

        except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
            msg_seguro = str(exc).replace(self._password, "***")
            logger.error("Error en la lectura IMAP (%s:%d): %s", self.host, self.port, msg_seguro)
            raise CollectorError(f"Error al leer alertas IMAP: {msg_seguro}") from exc
        finally:
            if imap is not None:
                try:
                    imap.close()
                except Exception:
                    pass
                try:
                    imap.logout()
                except Exception:
                    pass


class RSSCollector:
    """Lee feeds RSS configurables (Chollometro u otras fuentes) con feedparser."""

    def __init__(
        self,
        feeds: list[RSSFeedConfig] | None = None,
        timeout: int = 15,
        user_agent: str = "flipping_bot/1.0 (+https://github.com)",
    ) -> None:
        self.feeds = feeds if feeds is not None else RSS_FEEDS
        self.timeout = timeout
        self.user_agent = user_agent

    def _extraer_precio_entry(
        self,
        entry: feedparser.FeedParserDict,
        titulo: str,
        descripcion: str,
    ) -> float | None:
        """Busca el precio en metadatos de la entrada RSS o en título/descripción."""
        for attr in ("price", "pepper_price", "precio"):
            valor = entry.get(attr)
            if valor:
                precio = extraer_precio_eur(str(valor)) or _parse_numero_europeo(str(valor))
                if precio is not None:
                    return precio

        return extraer_precio_eur(f"{titulo} {descripcion}")

    def _recolectar_feed(self, feed_cfg: RSSFeedConfig) -> list[AnuncioRecolectado]:
        """Descarga y parsea un único feed RSS."""
        fuente = feed_cfg["fuente"].strip().lower()
        url_feed = feed_cfg["url"].strip()

        response = requests.get(
            url_feed,
            headers={"User-Agent": self.user_agent},
            timeout=self.timeout,
        )
        response.raise_for_status()

        parsed = feedparser.parse(response.content)
        if getattr(parsed, "bozo", False) and not parsed.entries:
            raise CollectorError(
                f"Feed RSS '{fuente}' inválido o malformado: {getattr(parsed, 'bozo_exception', '')}"
            )

        anuncios: list[AnuncioRecolectado] = []
        for entry in parsed.entries:
            titulo = str(entry.get("title") or "").strip()
            link = normalizar_url(str(entry.get("link") or ""))
            if not titulo or not link:
                continue

            raw_desc = str(entry.get("summary") or entry.get("description") or "")
            descripcion = limpiar_html(raw_desc, max_len=240)
            precio = self._extraer_precio_entry(entry, titulo, descripcion)
            if precio is None:
                logger.debug("Entrada RSS sin precio detectable ignorada: %s", titulo)
                continue

            raw_id = str(entry.get("id") or entry.get("guid") or "")
            imagen_url = self._extraer_imagen_entry(entry, raw_desc, link)
            anuncios.append(
                AnuncioRecolectado(
                    id_anuncio=generar_id_anuncio(fuente, link, raw_id=raw_id),
                    fuente=fuente,
                    titulo=titulo,
                    precio=precio,
                    descripcion=descripcion,
                    url=link,
                    imagen_url=imagen_url,
                )
            )

        return anuncios

    @staticmethod
    def _extraer_imagen_entry(
        entry: feedparser.FeedParserDict,
        raw_desc: str,
        base_url: str,
    ) -> str | None:
        """Extrae la imagen principal de una entrada RSS."""
        for key in ("media_content", "media_thumbnail", "enclosures"):
            items = entry.get(key)
            if isinstance(items, list) and items:
                first = items[0]
                if isinstance(first, dict):
                    href = str(first.get("url") or first.get("href") or "").strip()
                    if href.lower().startswith(("http://", "https://")):
                        return href
        if raw_desc:
            soup = BeautifulSoup(raw_desc, "html.parser")
            return _extraer_imagen_tag(soup, base_url=base_url)
        return None

    def recolectar(self) -> list[AnuncioRecolectado]:
        """Recorre los feeds RSS habilitados y devuelve anuncios unificados."""
        anuncios: list[AnuncioRecolectado] = []
        for feed_cfg in self.feeds:
            if not feed_cfg.get("enabled", True):
                continue
            fuente = feed_cfg.get("fuente", "rss")
            try:
                encontrados = self._recolectar_feed(feed_cfg)
                anuncios.extend(encontrados)
                logger.info("RSS '%s' recolectó %d anuncio(s) bruto(s).", fuente, len(encontrados))
            except (requests.RequestException, CollectorError) as exc:
                logger.warning("No se pudo leer el feed RSS '%s': %s", fuente, exc)
        return anuncios


class EBayCollector:
    """Busca activamente artículos de segunda mano en eBay mediante la Browse API."""

    _OAUTH_URL = "https://api.ebay.com/identity/v1/oauth2/token"
    _SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
    _OAUTH_SCOPE = "https://api.ebay.com/oauth/api_scope"

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        marketplace_id: str | None = None,
        productos: dict[str, ProductoObjetivo] = PRODUCTOS_OBJETIVO,
        busquedas_generales: list[BusquedaGeneral] | None = None,
        timeout: int = 15,
    ) -> None:
        cid, csecret, mkt = validate_ebay_config(
            client_id=client_id,
            client_secret=client_secret,
            marketplace_id=marketplace_id,
        )
        self._client_id = cid
        self._client_secret = csecret
        self.marketplace_id = mkt
        self.productos = productos
        self.busquedas_generales = busquedas_generales
        self.timeout = timeout
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0

    def _sanitize_error(self, message: str) -> str:
        """Oculta credenciales OAuth si aparecen dentro de un mensaje de error."""
        sanitized = message.replace(self._client_secret, "***").replace(self._client_id, "***")
        if self._access_token:
            sanitized = sanitized.replace(self._access_token, "***")
        return sanitized

    def _obtener_access_token(self) -> str:
        """Obtiene o reutiliza un token OAuth Client Credentials de eBay."""
        if self._access_token and time.monotonic() < self._token_expires_at:
            return self._access_token

        try:
            response = requests.post(
                self._OAUTH_URL,
                auth=(self._client_id, self._client_secret),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "client_credentials",
                    "scope": self._OAUTH_SCOPE,
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            safe_err = self._sanitize_error(str(exc))
            logger.error("Error obteniendo token OAuth de eBay: %s", safe_err)
            raise CollectorError(f"Error de autenticación con eBay API: {safe_err}") from exc

        token = str(payload.get("access_token") or "").strip()
        if not token:
            raise CollectorError("La API OAuth de eBay no devolvió access_token.")

        expires_in = int(payload.get("expires_in") or 7200)
        self._access_token = token
        self._token_expires_at = time.monotonic() + max(60, expires_in - 60)
        return token

    @staticmethod
    def _extraer_precio_ebay(item: dict[str, object]) -> float | None:
        """Extrae el precio en EUR desde un itemSummary de eBay."""
        price_obj = item.get("price")
        if not isinstance(price_obj, dict):
            return None
        currency = str(price_obj.get("currency") or "").upper()
        if currency and currency != "EUR":
            return None
        raw_val = price_obj.get("value")
        if raw_val is None:
            return None
        try:
            valor = float(str(raw_val))
            return valor if valor > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _construir_descripcion_ebay(item: dict[str, object]) -> str:
        """Resume estado, ubicación y envío de un artículo de eBay."""
        partes: list[str] = []
        condition = item.get("condition")
        if condition:
            partes.append(f"Estado: {condition}")

        shipping_opts = item.get("shippingOptions")
        if isinstance(shipping_opts, list) and shipping_opts:
            first_ship = shipping_opts[0]
            if isinstance(first_ship, dict):
                ship_cost = first_ship.get("shippingCost")
                if isinstance(ship_cost, dict) and ship_cost.get("value") is not None:
                    partes.append(
                        f"Envío: {ship_cost.get('value')} {ship_cost.get('currency', 'EUR')}"
                    )

        loc = item.get("itemLocation")
        if isinstance(loc, dict):
            ciudad = loc.get("city") or ""
            pais = loc.get("country") or ""
            ubicacion = ", ".join(p for p in (str(ciudad), str(pais)) if p)
            if ubicacion:
                partes.append(f"Ubicación: {ubicacion}")

        return " | ".join(partes)[:240]

    @staticmethod
    def _extraer_imagen_ebay(item: dict[str, object]) -> str | None:
        """Obtiene la imagen principal de un ítem de eBay."""
        image_obj = item.get("image")
        if isinstance(image_obj, dict):
            url = str(image_obj.get("imageUrl") or "").strip()
            if url.lower().startswith(("http://", "https://")):
                return url
        thumbs = item.get("thumbnailImages")
        if isinstance(thumbs, list) and thumbs and isinstance(thumbs[0], dict):
            url = str(thumbs[0].get("imageUrl") or "").strip()
            if url.lower().startswith(("http://", "https://")):
                return url
        return None

    def recolectar(self) -> list[AnuncioRecolectado]:
        """Consulta eBay Browse API para cada producto objetivo del catálogo."""
        token = self._obtener_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": self.marketplace_id,
        }
        anuncios: list[AnuncioRecolectado] = []

        consultas = _construir_consultas_busqueda(
            self.productos,
            busquedas_generales=self.busquedas_generales,
        )
        for query, precio_min, precio_max in consultas:
            rango_precio = (
                f"[{precio_min:.2f}..{precio_max:.2f}]"
                if precio_min > 0
                else f"[..{precio_max:.2f}]"
            )
            params = {
                "q": query,
                "limit": "20",
                "sort": "newlyListed",
                "filter": (
                    f"price:{rango_precio},"
                    "priceCurrency:EUR,"
                    "conditions:{USED|FOR_PARTS_OR_NOT_WORKING},"
                    "buyingOptions:{FIXED_PRICE}"
                ),
            }
            try:
                response = requests.get(
                    self._SEARCH_URL,
                    headers=headers,
                    params=params,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                data = response.json()
            except (requests.RequestException, ValueError) as exc:
                safe_err = self._sanitize_error(str(exc))
                logger.warning("Error consultando eBay para '%s': %s", query, safe_err)
                continue

            items = data.get("itemSummaries") if isinstance(data, dict) else None
            if not isinstance(items, list):
                continue

            for item in items:
                if not isinstance(item, dict):
                    continue
                titulo = str(item.get("title") or "").strip()
                url = normalizar_url(str(item.get("itemWebUrl") or ""))
                precio = self._extraer_precio_ebay(item)
                if not titulo or not url or precio is None:
                    continue

                raw_id = str(item.get("itemId") or "")
                anuncios.append(
                    AnuncioRecolectado(
                        id_anuncio=generar_id_anuncio("ebay", url, raw_id=raw_id),
                        fuente="ebay",
                        titulo=titulo,
                        precio=precio,
                        descripcion=self._construir_descripcion_ebay(item),
                        url=url,
                        imagen_url=self._extraer_imagen_ebay(item),
                    )
                )

        logger.info("eBay API recolectó %d anuncio(s) bruto(s).", len(anuncios))
        return anuncios


class WebSearchCollector:
    """Busca anuncios recientes en la red usando la API oficial de Brave Search."""

    _SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"

    def __init__(
        self,
        api_key: str | None = None,
        freshness: str | None = None,
        sites: dict[str, str] | None = None,
        productos: dict[str, ProductoObjetivo] = PRODUCTOS_OBJETIVO,
        busquedas_generales: list[BusquedaGeneral] | None = None,
        timeout: int = 15,
    ) -> None:
        key, resolved_freshness = validate_brave_config(
            api_key=api_key,
            freshness=freshness,
        )
        self._api_key = key
        self.freshness = resolved_freshness
        self.sites = sites if sites is not None else WEB_SEARCH_SITES
        self.productos = productos
        self.busquedas_generales = busquedas_generales
        self.timeout = timeout

    def _sanitize_error(self, message: str) -> str:
        """Oculta la API key de Brave si aparece en un error."""
        return message.replace(self._api_key, "***")

    def recolectar(self) -> list[AnuncioRecolectado]:
        """Ejecuta búsquedas por sitio y producto en Brave Search API."""
        headers = {
            "Accept": "application/json",
            "X-Subscription-Token": self._api_key,
        }
        anuncios: list[AnuncioRecolectado] = []

        consultas = _construir_consultas_busqueda(
            self.productos,
            busquedas_generales=self.busquedas_generales,
        )
        for query, _pmin, _pmax in consultas:
            for fuente, site in self.sites.items():
                params = {
                    "q": f"site:{site} {query}",
                    "country": "ES",
                    "search_lang": "es",
                    "freshness": self.freshness,
                    "count": "10",
                }
                try:
                    response = requests.get(
                        self._SEARCH_URL,
                        headers=headers,
                        params=params,
                        timeout=self.timeout,
                    )
                    response.raise_for_status()
                    data = response.json()
                except (requests.RequestException, ValueError) as exc:
                    safe_err = self._sanitize_error(str(exc))
                    logger.warning(
                        "Error en búsqueda web Brave para '%s' (%s): %s",
                        query,
                        fuente,
                        safe_err,
                    )
                    continue

                web_block = data.get("web") if isinstance(data, dict) else None
                results = web_block.get("results") if isinstance(web_block, dict) else None
                if not isinstance(results, list):
                    continue

                for res in results:
                    if not isinstance(res, dict):
                        continue
                    raw_url = str(res.get("url") or "")
                    if not es_url_anuncio_valida(fuente, raw_url):
                        continue
                    url_limpia = normalizar_url(raw_url)
                    titulo = str(res.get("title") or "").strip()
                    descripcion = limpiar_html(str(res.get("description") or ""), max_len=240)
                    precio = extraer_precio_eur(f"{titulo} {descripcion}")
                    if not titulo or not url_limpia or precio is None:
                        continue

                    thumb = res.get("thumbnail")
                    imagen_url: str | None = None
                    if isinstance(thumb, dict):
                        src = str(thumb.get("src") or "").strip()
                        if src.lower().startswith(("http://", "https://")):
                            imagen_url = src

                    anuncios.append(
                        AnuncioRecolectado(
                            id_anuncio=generar_id_anuncio(fuente, url_limpia),
                            fuente=fuente,
                            titulo=titulo,
                            precio=precio,
                            descripcion=descripcion,
                            url=url_limpia,
                            imagen_url=imagen_url,
                        )
                    )

        logger.info("Búsqueda web Brave recolectó %d anuncio(s) bruto(s).", len(anuncios))
        return anuncios


class WallapopAPICollector:
    """Busca anuncios recientes directamente en el endpoint JSON de Wallapop."""

    _SEARCH_URL = "https://api.wallapop.com/api/v3/search"

    def __init__(
        self,
        productos: dict[str, ProductoObjetivo] = PRODUCTOS_OBJETIVO,
        busquedas_generales: list[BusquedaGeneral] | None = None,
        timeout: int = 15,
        delay_range: tuple[float, float] = (2.0, 4.0),
    ) -> None:
        self.productos = productos
        self.busquedas_generales = busquedas_generales
        self.timeout = timeout
        self.delay_range = delay_range

    @staticmethod
    def _extraer_items(payload: object) -> list[dict[str, object]]:
        """Extrae la lista de ítems soportando los esquemas JSON habituales de Wallapop."""
        if not isinstance(payload, dict):
            return []

        search_objects = payload.get("search_objects")
        if isinstance(search_objects, list):
            return [x for x in search_objects if isinstance(x, dict)]

        data = payload.get("data")
        if isinstance(data, dict):
            section = data.get("section")
            if isinstance(section, dict):
                sec_payload = section.get("payload")
                if isinstance(sec_payload, dict) and isinstance(sec_payload.get("items"), list):
                    return [x for x in sec_payload["items"] if isinstance(x, dict)]
            if isinstance(data.get("items"), list):
                return [x for x in data["items"] if isinstance(x, dict)]

        return []

    @staticmethod
    def _extraer_precio(item: dict[str, object]) -> float | None:
        """Obtiene el precio en euros del diccionario o campo numérico de Wallapop."""
        raw_price = item.get("price")
        valor: object = raw_price
        if isinstance(raw_price, dict):
            currency = str(raw_price.get("currency") or "EUR").upper()
            if currency != "EUR":
                return None
            valor = raw_price.get("amount")

        if valor is None:
            return None
        try:
            precio = float(str(valor))
            return precio if precio > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _extraer_imagen(item: dict[str, object]) -> str | None:
        """Extrae la URL de la primera foto de un ítem de Wallapop."""
        images = item.get("images")
        if not isinstance(images, list) or not images:
            return None
        first = images[0]
        if isinstance(first, str):
            return first if first.lower().startswith(("http://", "https://")) else None
        if isinstance(first, dict):
            urls = first.get("urls")
            if isinstance(urls, dict):
                for key in ("medium", "big", "small", "original"):
                    val = str(urls.get(key) or "").strip()
                    if val.lower().startswith(("http://", "https://")):
                        return val
            for key in ("medium", "original", "small", "url"):
                val = str(first.get(key) or "").strip()
                if val.lower().startswith(("http://", "https://")):
                    return val
        return None

    def recolectar(self) -> list[AnuncioRecolectado]:
        """Consulta api.wallapop.com por cada producto objetivo con pausas anti-bloqueo."""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "X-DeviceOS": "0",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "es-ES,es;q=0.9",
        }
        anuncios: list[AnuncioRecolectado] = []

        consultas = _construir_consultas_busqueda(
            self.productos,
            busquedas_generales=self.busquedas_generales,
        )
        for idx, (query, precio_min, precio_max) in enumerate(consultas):
            if idx > 0 and self.delay_range[1] > 0:
                pausa = random.uniform(self.delay_range[0], self.delay_range[1])
                time.sleep(pausa)

            params: dict[str, str] = {
                "keywords": query,
                "max_sale_price": str(int(precio_max)),
                "order_by": "newest",
                "source": "search_box",
                "country_code": "ES",
            }
            if precio_min > 0:
                params["min_sale_price"] = str(int(precio_min))

            try:
                response = requests.get(
                    self._SEARCH_URL,
                    headers=headers,
                    params=params,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                logger.warning("Error de red consultando Wallapop API para '%s': %s", query, exc)
                continue

            if response.status_code in (403, 429):
                logger.warning(
                    "Wallapop API devolvió HTTP %d para '%s'; se omite el resto de consultas Wallapop.",
                    response.status_code,
                    query,
                )
                break

            try:
                response.raise_for_status()
                payload = response.json()
            except (requests.RequestException, ValueError) as exc:
                logger.warning("Respuesta inválida de Wallapop API para '%s': %s", query, exc)
                continue

            for item in self._extraer_items(payload):
                titulo = str(item.get("title") or "").strip()
                precio = self._extraer_precio(item)
                web_slug = str(item.get("web_slug") or "").strip().lstrip("/")
                raw_url = (
                    f"https://es.wallapop.com/item/{web_slug}"
                    if web_slug
                    else str(item.get("url") or "")
                )
                url = normalizar_url(raw_url)
                if not titulo or not url or precio is None:
                    continue

                raw_id = str(item.get("id") or "")
                descripcion = " ".join(str(item.get("description") or "").split())[:240]
                anuncios.append(
                    AnuncioRecolectado(
                        id_anuncio=generar_id_anuncio("wallapop", url, raw_id=raw_id),
                        fuente="wallapop",
                        titulo=titulo,
                        precio=precio,
                        descripcion=descripcion,
                        url=url,
                        imagen_url=self._extraer_imagen(item),
                    )
                )

        logger.info("Wallapop API directa recolectó %d anuncio(s) bruto(s).", len(anuncios))
        return anuncios


class CashConvertersCollector:
    """Scraper ligero de búsqueda directa en Cash Converters España."""

    _DEFAULT_SEARCH_URL = "https://www.cashconverters.es/es/es/search"

    def __init__(
        self,
        productos: dict[str, ProductoObjetivo] = PRODUCTOS_OBJETIVO,
        busquedas_generales: list[BusquedaGeneral] | None = None,
        search_url: str = _DEFAULT_SEARCH_URL,
        timeout: int = 15,
        delay_range: tuple[float, float] = (1.5, 3.0),
    ) -> None:
        self.productos = productos
        self.busquedas_generales = busquedas_generales
        self.search_url = search_url
        self.timeout = timeout
        self.delay_range = delay_range

    def _extraer_tarjetas_html(
        self,
        html: str,
        precio_max: float,
        precio_min: float = 0.0,
    ) -> list[AnuncioRecolectado]:
        """Extrae productos del HTML de resultados de Cash Converters."""
        soup = BeautifulSoup(html, "html.parser")
        anuncios: list[AnuncioRecolectado] = []
        urls_vistas: set[str] = set()

        contenedores = soup.select(
            "article, div[class*='product'], li[class*='product'], "
            "div[class*='tile'], div[class*='card']"
        )
        candidatos: list[tuple[Tag, Tag]] = []

        for cont in contenedores:
            anchor = cont.find("a", href=True)
            if isinstance(anchor, Tag):
                candidatos.append((cont, anchor))

        if not candidatos:
            for anchor in soup.find_all("a", href=True):
                href = str(anchor["href"]).lower()
                if ".html" in href or "/segunda-mano/" in href:
                    padre = anchor.parent if isinstance(anchor.parent, Tag) else anchor
                    candidatos.append((padre, anchor))

        for cont, anchor in candidatos:
            href = str(anchor.get("href") or "").strip()
            if not href:
                continue
            url = normalizar_url(urljoin(self.search_url, href))
            if not es_url_anuncio_valida("cashconverters", url) or url in urls_vistas:
                continue

            texto_cont = " ".join(cont.get_text(" ", strip=True).split())
            precio = extraer_precio_eur(texto_cont)
            if precio is None or precio < precio_min or precio > precio_max:
                continue

            titulo_tag = cont.find(["h2", "h3", "h4"])
            titulo = " ".join(titulo_tag.get_text(" ", strip=True).split()) if titulo_tag else ""
            if not titulo:
                titulo = str(anchor.get("title") or "").strip()
            if not titulo:
                titulo = " ".join(anchor.get_text(" ", strip=True).split())
            if not titulo or len(titulo) < 3:
                continue

            descripcion = texto_cont[:240]
            urls_vistas.add(url)
            anuncios.append(
                AnuncioRecolectado(
                    id_anuncio=generar_id_anuncio("cashconverters", url),
                    fuente="cashconverters",
                    titulo=titulo,
                    precio=precio,
                    descripcion=descripcion,
                    url=url,
                    imagen_url=_extraer_imagen_tag(cont, base_url=self.search_url),
                )
            )

        return anuncios

    def recolectar(self) -> list[AnuncioRecolectado]:
        """Consulta Cash Converters España para cada producto objetivo."""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-ES,es;q=0.9",
        }
        anuncios: list[AnuncioRecolectado] = []

        consultas = _construir_consultas_busqueda(
            self.productos,
            busquedas_generales=self.busquedas_generales,
        )
        for idx, (query, precio_min, precio_max) in enumerate(consultas):
            if idx > 0 and self.delay_range[1] > 0:
                time.sleep(random.uniform(self.delay_range[0], self.delay_range[1]))

            params = {
                "q": query,
                "pmax": f"{precio_max:.2f}",
            }
            if precio_min > 0:
                params["pmin"] = f"{precio_min:.2f}"
            try:
                response = requests.get(
                    self.search_url,
                    headers=headers,
                    params=params,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                logger.warning("Error de red consultando Cash Converters para '%s': %s", query, exc)
                continue

            if response.status_code in (403, 429):
                logger.warning(
                    "Cash Converters devolvió HTTP %d para '%s'; se omite el resto de consultas.",
                    response.status_code,
                    query,
                )
                break

            try:
                response.raise_for_status()
            except requests.RequestException as exc:
                logger.warning("Error HTTP en Cash Converters para '%s': %s", query, exc)
                continue

            anuncios.extend(
                self._extraer_tarjetas_html(response.text, precio_max, precio_min=precio_min)
            )

        logger.info("Cash Converters recolectó %d anuncio(s) bruto(s).", len(anuncios))
        return anuncios


class AnuncioCollector:
    """Orquesta IMAP, RSS, eBay, Wallapop API, Cash Converters y búsqueda web."""

    def __init__(
        self,
        db: DatabaseManager,
        productos: dict[str, ProductoObjetivo] = PRODUCTOS_OBJETIVO,
        imap_collector: IMAPAlertCollector | None = None,
        rss_collector: RSSCollector | None = None,
        ebay_collector: EBayCollector | None = None,
        web_collector: WebSearchCollector | None = None,
        wallapop_collector: WallapopAPICollector | None = None,
        cashconverters_collector: CashConvertersCollector | None = None,
    ) -> None:
        self.db = db
        self.productos = productos
        self._imap_collector = imap_collector
        self._rss_collector = rss_collector
        self._ebay_collector = ebay_collector
        self._web_collector = web_collector
        self._wallapop_collector = wallapop_collector
        self._cashconverters_collector = cashconverters_collector

    def filtrar_anuncios(
        self,
        anuncios: list[AnuncioRecolectado],
        modo_descubrimiento: bool = MODO_DESCUBRIMIENTO,
        max_candidatos: int = MAX_CANDIDATOS_IA_POR_CICLO,
    ) -> list[AnuncioRecolectado]:
        """Filtra chollos tech/prioritarios, deduplica y balancea por fuente."""
        fuentes_rss = {f["fuente"].strip().lower() for f in RSS_FEEDS}
        prioritarios: list[AnuncioRecolectado] = []
        por_fuente: dict[str, list[AnuncioRecolectado]] = {}
        claves_vistas: set[tuple[str, str]] = set()
        urls_vistas: set[str] = set()
        huellas_vistas: set[str] = set()

        for anuncio in anuncios:
            producto = coincide_producto_objetivo(
                titulo=anuncio["titulo"],
                descripcion=anuncio["descripcion"],
                precio=anuncio["precio"],
                productos=self.productos,
            )
            es_descubrimiento = (
                producto is None
                and modo_descubrimiento
                and PRECIO_MIN_GENERAL <= anuncio["precio"] <= PRECIO_MAX_GENERAL
            )
            if producto is None and not es_descubrimiento:
                continue

            if es_descubrimiento and anuncio["fuente"].lower() in fuentes_rss:
                if not es_anuncio_tecnologia(anuncio["titulo"], anuncio["descripcion"]):
                    continue

            clave = (anuncio["id_anuncio"], anuncio["fuente"])
            url = anuncio["url"]
            huella = calcular_huella(anuncio["titulo"], anuncio["precio"])

            if clave in claves_vistas or url in urls_vistas or huella in huellas_vistas:
                continue
            claves_vistas.add(clave)
            urls_vistas.add(url)
            huellas_vistas.add(huella)

            if self.db.ya_fue_visto(
                id_anuncio=anuncio["id_anuncio"],
                fuente=anuncio["fuente"],
                url=url,
                titulo=anuncio["titulo"],
                precio=anuncio["precio"],
            ):
                logger.debug(
                    "Anuncio duplicado descartado por SQLite: [%s] %s",
                    anuncio["fuente"],
                    anuncio["id_anuncio"],
                )
                continue

            if producto is not None:
                prioritarios.append(anuncio)
            else:
                por_fuente.setdefault(anuncio["fuente"], []).append(anuncio)

        descubrimiento = _intercalar_por_fuente(por_fuente)
        seleccionados = prioritarios + descubrimiento
        if max_candidatos > 0 and len(seleccionados) > max_candidatos:
            logger.info(
                "Limitando candidatos para IA en este ciclo a %d (de %d únicos).",
                max_candidatos,
                len(seleccionados),
            )
            seleccionados = seleccionados[:max_candidatos]
        return seleccionados

    def recolectar_nuevos(
        self,
        usar_imap: bool = True,
        usar_rss: bool = True,
        usar_ebay: bool = True,
        usar_web: bool = True,
        usar_wallapop: bool = True,
        usar_cashconverters: bool = True,
    ) -> list[AnuncioRecolectado]:
        """Recolecta de las fuentes habilitadas y devuelve solo chollos nuevos."""
        brutos: list[AnuncioRecolectado] = []

        if usar_imap:
            try:
                imap_col = self._imap_collector or IMAPAlertCollector()
                brutos.extend(imap_col.recolectar())
            except ConfigError as exc:
                logger.warning("IMAP omitido por configuración incompleta: %s", exc)
            except CollectorError as exc:
                logger.error("Fallo en recolección IMAP: %s", exc)

        if usar_rss:
            try:
                rss_col = self._rss_collector or RSSCollector()
                brutos.extend(rss_col.recolectar())
            except CollectorError as exc:
                logger.error("Fallo en recolección RSS: %s", exc)

        if usar_ebay:
            try:
                ebay_col = self._ebay_collector or EBayCollector(productos=self.productos)
                brutos.extend(ebay_col.recolectar())
            except ConfigError as exc:
                logger.warning("eBay omitido por configuración incompleta: %s", exc)
            except CollectorError as exc:
                logger.error("Fallo en recolección eBay: %s", exc)

        if usar_web:
            try:
                web_col = self._web_collector or WebSearchCollector(productos=self.productos)
                brutos.extend(web_col.recolectar())
            except ConfigError as exc:
                logger.warning("Búsqueda web Brave omitida por configuración incompleta: %s", exc)
            except CollectorError as exc:
                logger.error("Fallo en recolección por búsqueda web: %s", exc)

        if usar_wallapop:
            try:
                wallapop_col = self._wallapop_collector or WallapopAPICollector(
                    productos=self.productos
                )
                brutos.extend(wallapop_col.recolectar())
            except CollectorError as exc:
                logger.error("Fallo en recolección Wallapop API: %s", exc)

        if usar_cashconverters:
            try:
                cc_col = self._cashconverters_collector or CashConvertersCollector(
                    productos=self.productos
                )
                brutos.extend(cc_col.recolectar())
            except CollectorError as exc:
                logger.error("Fallo en recolección Cash Converters: %s", exc)

        nuevos = self.filtrar_anuncios(brutos)
        logger.info(
            "Recolección finalizada: %d brutos -> %d candidatos nuevos tras filtrar por catálogo, precio y SQLite.",
            len(brutos),
            len(nuevos),
        )
        return nuevos
