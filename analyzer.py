"""Módulo de análisis de anuncios con Google Gemini y salida JSON estructurada."""

from __future__ import annotations

import logging
from enum import Enum
from typing import Any

import requests
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from collector import AnuncioRecolectado
from config import ESTIMATED_COSTS_EUR, GEMINI_MODEL, validate_gemini_config

logger = logging.getLogger(__name__)

_SYSTEM_INSTRUCTION = (
    "Eres un analista experto en compraventa (flipping) de electrónica y tecnología de segunda mano en España. "
    "Evalúa cada anuncio con criterio conservador para detectar posibles estafas, anuncios engañosos "
    "('solo caja', 'solo funda', 'solo accesorios', 'para piezas', cuentas sospechosas), dispositivos "
    "bloqueados (iCloud/MDM/BIOS con contraseña), productos que NO son tecnología/electrónica rentable "
    "o fallos ocultos.\n"
    "Cuando se adjunte la fotografía del anuncio, inspecciónala visualmente para detectar daños físicos "
    "(pantallas rotas, golpes, grietas, bisagras dañadas), fotos de caja vacía, ausencia de componentes "
    "o incoherencias entre la foto y el título/descripción.\n"
    "Si no se indica un precio medio de reventa de referencia, estima de forma realista y conservadora el "
    "precio medio de reventa en el mercado de segunda mano en España (Wallapop/eBay) para ese producto exacto.\n"
    "Debes clasificar el anuncio en exactamente una categoría:\n"
    "- CHOLLO_REAL: producto tecnológico auténtico y funcional con margen claro de reventa.\n"
    "- ROTO_REPARABLE: fallo menor o falta de accesorio/componente barato (cargador, SSD, batería, almohadillas) "
    "que sigue dejando buen margen tras repararlo.\n"
    "- DESCARTAR: solo caja/accesorios, probable estafa, no es electrónica demandada, bloqueo serio, daño irreparable o margen insuficiente.\n"
    "Devuelve siempre un JSON válido conforme al esquema solicitado:\n"
    "- producto_detectado: nombre claro del modelo/producto identificado\n"
    "- precio_medio_reventa_eur: precio medio de reventa estimado en EUR (>= 0)\n"
    "- categoria: CHOLLO_REAL | ROTO_REPARABLE | DESCARTAR\n"
    "- confianza: entero del 1 al 10\n"
    "- motivo: explicación breve en español (máximo 2 frases)\n"
    "- margen_estimado_eur: precio_medio_reventa_eur - precio_compra - costes_estimados"
)


class AnalyzerError(Exception):
    """Error producido durante el análisis de un anuncio con Gemini."""


class CategoriaAnuncio(str, Enum):
    """Clasificación devuelta por la IA para un anuncio candidato."""

    CHOLLO_REAL = "CHOLLO_REAL"
    ROTO_REPARABLE = "ROTO_REPARABLE"
    DESCARTAR = "DESCARTAR"


class AnalisisAnuncio(BaseModel):
    """Esquema JSON estructurado para el veredicto de Gemini."""

    producto_detectado: str = Field(..., min_length=1, max_length=120)
    precio_medio_reventa_eur: float = Field(..., ge=0.0)
    categoria: CategoriaAnuncio
    confianza: int = Field(..., ge=1, le=10)
    motivo: str = Field(..., min_length=1, max_length=400)
    margen_estimado_eur: float


def es_alerta_enviable(analisis: AnalisisAnuncio) -> bool:
    """Determina si el veredicto cumple los umbrales para alertar por Telegram."""
    return (
        analisis.categoria in {CategoriaAnuncio.CHOLLO_REAL, CategoriaAnuncio.ROTO_REPARABLE}
        and analisis.confianza >= 7
        and analisis.margen_estimado_eur >= 25.0
    )


def _descargar_imagen(
    url: str,
    timeout: int = 10,
    max_bytes: int = 5 * 1024 * 1024,
) -> tuple[bytes, str] | None:
    """Descarga una imagen en memoria validando MIME y tamaño máximo."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    try:
        response = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            },
            timeout=timeout,
        )
        response.raise_for_status()
        content_type = str(response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if not content_type.startswith("image/"):
            logger.warning("URL de imagen ignorada por Content-Type '%s': %s", content_type, url)
            return None
        data = response.content
        if not data or len(data) > max_bytes:
            logger.warning("Imagen ignorada por tamaño (%d bytes): %s", len(data), url)
            return None
        return data, content_type
    except requests.RequestException as exc:
        logger.warning("No se pudo descargar la imagen '%s' (seguimos solo con texto): %s", url, exc)
        return None


class GeminiAnalyzer:
    """Cliente de análisis de anuncios basado en el SDK oficial google-genai."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        costes_estimados_eur: float = ESTIMATED_COSTS_EUR,
        client: Any | None = None,
    ) -> None:
        self.costes_estimados_eur = float(costes_estimados_eur)
        self._api_key = ""

        if client is not None:
            self._client = client
            self.model = (model or GEMINI_MODEL).strip() or "gemini-flash-latest"
        else:
            resolved_key, resolved_model = validate_gemini_config(
                api_key=api_key,
                model=model,
            )
            self._api_key = resolved_key
            self.model = resolved_model
            self._client = genai.Client(api_key=resolved_key)

    def _sanitize_error(self, message: str) -> str:
        """Oculta la API key si apareciera en un mensaje de error."""
        if self._api_key:
            return message.replace(self._api_key, "***")
        return message

    def _construir_prompt(
        self,
        anuncio: AnuncioRecolectado,
        producto: str | None = None,
        precio_medio_reventa: float | None = None,
    ) -> str:
        """Construye el prompt de evaluación para un anuncio concreto o general."""
        if producto and precio_medio_reventa is not None:
            margen_teorico = precio_medio_reventa - anuncio["precio"] - self.costes_estimados_eur
            referencia = (
                f"Producto objetivo de referencia: {producto}\n"
                f"Precio medio de reventa estimado: {precio_medio_reventa:.2f} EUR\n"
                f"Fórmula de margen neto: {precio_medio_reventa:.2f} - {anuncio['precio']:.2f} "
                f"- {self.costes_estimados_eur:.2f} = {margen_teorico:.2f} EUR\n"
            )
        else:
            referencia = (
                "Producto objetivo: Descubrimiento libre de electrónica/tecnología.\n"
                "Identifica el modelo exacto en 'producto_detectado', estima de forma conservadora "
                "su precio medio de reventa en España en 'precio_medio_reventa_eur' y calcula "
                "margen_estimado_eur = precio_medio_reventa_eur - precio_compra - costes_estimados.\n"
            )

        return (
            f"{referencia}"
            f"Fuente: {anuncio['fuente']}\n"
            f"Título del anuncio: {anuncio['titulo']}\n"
            f"Descripción: {anuncio['descripcion'] or '(sin descripción)'}\n"
            f"Precio de compra: {anuncio['precio']:.2f} EUR\n"
            f"Costes estimados (envío/comisión): {self.costes_estimados_eur:.2f} EUR\n"
            f"URL: {anuncio['url']}\n\n"
            "Analiza este anuncio (y su imagen si se adjunta) y responde únicamente con el JSON estructurado."
        )

    def analizar_anuncio(
        self,
        anuncio: AnuncioRecolectado,
        producto: str | None = None,
        precio_medio_reventa: float | None = None,
    ) -> AnalisisAnuncio:
        """Analiza un anuncio nuevo usando Gemini con texto e imagen si está disponible."""
        prompt = self._construir_prompt(
            anuncio=anuncio,
            producto=producto,
            precio_medio_reventa=precio_medio_reventa,
        )

        contents: Any = prompt
        imagen_url = str(anuncio.get("imagen_url") or "").strip()
        if imagen_url:
            descarga = _descargar_imagen(imagen_url)
            if descarga is not None:
                img_bytes, mime_type = descarga
                contents = [
                    prompt,
                    types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
                ]
                logger.debug("Imagen adjuntada al análisis de Gemini (%s, %d bytes).", mime_type, len(img_bytes))

        try:
            response = self._client.models.generate_content(
                model=self.model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=_SYSTEM_INSTRUCTION,
                    response_mime_type="application/json",
                    response_schema=AnalisisAnuncio,
                    temperature=0.1,
                ),
            )
        except Exception as exc:
            safe_err = self._sanitize_error(str(exc))
            logger.error("Error al consultar la API de Gemini (%s): %s", self.model, safe_err)
            raise AnalyzerError(f"Error en el análisis con Gemini: {safe_err}") from exc

        try:
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, AnalisisAnuncio):
                return parsed
            if isinstance(parsed, BaseModel):
                return AnalisisAnuncio.model_validate(parsed.model_dump())

            raw_text = getattr(response, "text", None)
            if not raw_text:
                raise ValueError("Gemini devolvió una respuesta vacía.")
            return AnalisisAnuncio.model_validate_json(raw_text)
        except Exception as exc:
            logger.error("No se pudo validar la salida JSON de Gemini: %s", exc)
            raise AnalyzerError(f"Salida JSON inválida de Gemini: {exc}") from exc
