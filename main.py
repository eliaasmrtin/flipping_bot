"""Orquestador principal de flipping_bot (recolección, análisis Gemini y alertas)."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from analyzer import AnalyzerError, GeminiAnalyzer, es_alerta_enviable
from collector import (
    AnuncioCollector,
    AnuncioRecolectado,
    CollectorError,
    coincide_producto_objetivo,
)
from config import (
    BASE_DIR,
    CHECK_INTERVAL_MINUTES,
    PRODUCTOS_OBJETIVO,
    ConfigError,
    setup_logging,
)
from db import Anuncio, DatabaseError, DatabaseManager
from notifier import NotifierError, TelegramNotifier

logger = logging.getLogger(__name__)

ANUNCIOS_SIMULADOS_TEST: list[AnuncioRecolectado] = [
    {
        "id_anuncio": "sim-wallapop-switch-001",
        "fuente": "wallapop",
        "titulo": "Nintendo Switch OLED blanca completa",
        "precio": 150.0,
        "descripcion": (
            "Consola en perfecto estado con dock original, Joy-Con blancos, cargador y caja. "
            "Muy poco uso."
        ),
        "url": "https://es.wallapop.com/item/nintendo-switch-oled-999000111",
    },
    {
        "id_anuncio": "sim-wallapop-xm4-caja-002",
        "fuente": "wallapop",
        "titulo": "Sony WH-1000XM4 caja original",
        "precio": 25.0,
        "descripcion": (
            "SOLO CAJA vacía con manuales y cartones originales. No incluye auriculares."
        ),
        "url": "https://es.wallapop.com/item/sony-wh-1000xm4-caja-999000222",
    },
    {
        "id_anuncio": "sim-milanuncios-thinkpad-003",
        "fuente": "milanuncios",
        "titulo": "Lenovo ThinkPad T14 i5 para completar",
        "precio": 135.0,
        "descripcion": (
            "Enciende perfecto y entra en BIOS sin contraseña. Pantalla 14 IPS bien. "
            "Le falta el disco SSD NVMe y el cargador USB-C."
        ),
        "url": "https://www.milanuncios.com/portatiles-de-segunda-mano/lenovo-thinkpad-t14-999000333.htm",
    },
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Procesa los argumentos de línea de comandos."""
    parser = argparse.ArgumentParser(
        prog="flipping_bot",
        description="Bot modular para detectar chollos de electrónica, analizarlos con Gemini y avisar por Telegram.",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Ejecuta el flujo completo con 3 anuncios simulados (sin leer correos reales).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Ejecuta un único ciclo completo (recolección + IA + Telegram) y termina.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=CHECK_INTERVAL_MINUTES,
        help=f"Intervalo entre ciclos en minutos (por defecto: {CHECK_INTERVAL_MINUTES}).",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Valida la configuración de Telegram y envía un mensaje de prueba.",
    )
    parser.add_argument(
        "--test-db",
        action="store_true",
        help="Ejecuta una autocomprobación de inserción y deduplicación en SQLite.",
    )
    parser.add_argument(
        "--collect",
        action="store_true",
        help="Recolecta y filtra anuncios nuevos sin enviar a Gemini ni Telegram.",
    )
    parser.add_argument(
        "--no-imap",
        action="store_true",
        help="Desactiva la recolección por correo IMAP.",
    )
    parser.add_argument(
        "--no-rss",
        action="store_true",
        help="Desactiva la recolección por feeds RSS.",
    )
    parser.add_argument(
        "--no-ebay",
        action="store_true",
        help="Desactiva la búsqueda activa mediante eBay Browse API.",
    )
    parser.add_argument(
        "--no-web",
        action="store_true",
        help="Desactiva la búsqueda web activa mediante Brave Search API.",
    )
    parser.add_argument(
        "--no-wallapop",
        action="store_true",
        help="Desactiva el buscador directo mediante el endpoint JSON de Wallapop.",
    )
    parser.add_argument(
        "--no-cashconverters",
        action="store_true",
        help="Desactiva el buscador directo en Cash Converters España.",
    )
    return parser.parse_args(argv)


def run_test_db(db: DatabaseManager) -> None:
    """Verifica inserción y prevención de duplicados en SQLite con un anuncio de prueba."""
    anuncio_prueba = Anuncio(
        id_anuncio="test-sony-xm4-001",
        fuente="selftest",
        titulo="Sony WH-1000XM4 prueba",
        precio=95.0,
        url="https://example.com/anuncio/test-sony-xm4-001",
        veredicto_ia="Chollo de prueba",
    )
    primero = db.guardar_anuncio(anuncio_prueba)
    segundo = db.guardar_anuncio(anuncio_prueba)
    recuperado = db.obtener_anuncio(anuncio_prueba.id_anuncio, anuncio_prueba.fuente)

    if recuperado is None:
        raise DatabaseError("No se pudo recuperar el anuncio de prueba tras guardarlo.")

    logger.info(
        "Autocomprobación SQLite completada: primera_insercion=%s, segunda_insercion=%s, total=%d",
        primero,
        segundo,
        db.contar_anuncios(),
    )


def procesar_candidatos(
    candidatos: list[AnuncioRecolectado],
    db: DatabaseManager,
    analyzer: GeminiAnalyzer,
    notifier: TelegramNotifier,
) -> dict[str, int]:
    """Analiza cada candidato con Gemini, alerta si cumple umbrales y persiste en SQLite."""
    resumen = {
        "candidatos": len(candidatos),
        "analizados": 0,
        "alertas_enviadas": 0,
        "descartados": 0,
        "errores": 0,
    }

    for item in candidatos:
        if db.ya_fue_visto(
            id_anuncio=item["id_anuncio"],
            fuente=item["fuente"],
            url=item["url"],
            titulo=item["titulo"],
            precio=item["precio"],
        ):
            logger.debug("Candidato ya visto omitido antes de analizar: %s", item["titulo"])
            continue

        producto = coincide_producto_objetivo(
            titulo=item["titulo"],
            descripcion=item["descripcion"],
            precio=item["precio"],
            productos=PRODUCTOS_OBJETIVO,
        )
        precio_reventa: float | None = (
            PRODUCTOS_OBJETIVO[producto]["precio_medio_reventa"]
            if producto is not None
            else None
        )

        try:
            analisis = analyzer.analizar_anuncio(
                anuncio=item,
                producto=producto,
                precio_medio_reventa=precio_reventa,
            )
            resumen["analizados"] += 1
        except AnalyzerError as exc:
            resumen["errores"] += 1
            logger.error(
                "Error analizando [%s] %s: %s",
                item["fuente"],
                item["id_anuncio"],
                exc,
            )
            continue

        producto_final = producto or analisis.producto_detectado
        reventa_final = (
            precio_reventa
            if precio_reventa is not None
            else analisis.precio_medio_reventa_eur
        )

        veredicto_resumen = (
            f"{analisis.categoria.value} | {producto_final} "
            f"(conf {analisis.confianza}/10, margen {analisis.margen_estimado_eur:+.2f} EUR): "
            f"{analisis.motivo}"
        )
        anuncio_db = Anuncio(
            id_anuncio=item["id_anuncio"],
            fuente=item["fuente"],
            titulo=item["titulo"],
            precio=item["precio"],
            url=item["url"],
            veredicto_ia=veredicto_resumen,
        )

        if es_alerta_enviable(analisis):
            logger.info(
                "ALERTA [%s] %s | %s | conf=%d/10 | margen=%.2f EUR",
                item["fuente"],
                producto_final,
                analisis.categoria.value,
                analisis.confianza,
                analisis.margen_estimado_eur,
            )
            try:
                notifier.enviar_alerta_chollo(
                    anuncio=anuncio_db,
                    producto=producto_final,
                    precio_medio_reventa=reventa_final,
                    categoria=analisis.categoria.value,
                    confianza=analisis.confianza,
                    motivo=analisis.motivo,
                    margen_estimado_eur=analisis.margen_estimado_eur,
                    imagen_url=item.get("imagen_url"),
                )
                resumen["alertas_enviadas"] += 1
                db.guardar_anuncio(anuncio_db)
            except NotifierError as exc:
                resumen["errores"] += 1
                logger.error(
                    "No se pudo enviar alerta a Telegram para [%s] %s (se reintentará en el próximo ciclo): %s",
                    item["fuente"],
                    item["id_anuncio"],
                    exc,
                )
        else:
            resumen["descartados"] += 1
            logger.info(
                "DESCARTADO [%s] %s | %s | conf=%d/10 | margen=%.2f EUR | %s",
                item["fuente"],
                producto_final,
                analisis.categoria.value,
                analisis.confianza,
                analisis.margen_estimado_eur,
                analisis.motivo,
            )
            db.guardar_anuncio(anuncio_db)

    return resumen


def ejecutar_ciclo(
    db: DatabaseManager,
    analyzer: GeminiAnalyzer,
    notifier: TelegramNotifier,
    usar_imap: bool = True,
    usar_rss: bool = True,
    usar_ebay: bool = True,
    usar_web: bool = True,
    usar_wallapop: bool = True,
    usar_cashconverters: bool = True,
) -> dict[str, int]:
    """Ejecuta un ciclo completo: recolección -> filtrado -> Gemini -> Telegram -> SQLite."""
    collector = AnuncioCollector(db)
    candidatos = collector.recolectar_nuevos(
        usar_imap=usar_imap,
        usar_rss=usar_rss,
        usar_ebay=usar_ebay,
        usar_web=usar_web,
        usar_wallapop=usar_wallapop,
        usar_cashconverters=usar_cashconverters,
    )
    resumen = procesar_candidatos(
        candidatos=candidatos,
        db=db,
        analyzer=analyzer,
        notifier=notifier,
    )
    logger.info(
        "Ciclo completado: candidatos=%d, analizados=%d, alertas=%d, descartados=%d, errores=%d",
        resumen["candidatos"],
        resumen["analizados"],
        resumen["alertas_enviadas"],
        resumen["descartados"],
        resumen["errores"],
    )
    return resumen


def ejecutar_modo_test(
    analyzer: GeminiAnalyzer,
    notifier: TelegramNotifier,
    test_db_path: Path | None = None,
) -> dict[str, int]:
    """Ejecuta el flujo completo con 3 anuncios simulados sobre una BD temporal aislada."""
    ruta_db = test_db_path or (BASE_DIR / "data" / "flipping_bot_test.db")
    if ruta_db.exists():
        ruta_db.unlink()

    db_test = DatabaseManager(ruta_db)
    collector = AnuncioCollector(db_test)
    candidatos = collector.filtrar_anuncios(ANUNCIOS_SIMULADOS_TEST)
    logger.info(
        "Modo --test: %d anuncios simulados -> %d tras filtro inicial de producto/precio.",
        len(ANUNCIOS_SIMULADOS_TEST),
        len(candidatos),
    )

    resumen = procesar_candidatos(
        candidatos=candidatos,
        db=db_test,
        analyzer=analyzer,
        notifier=notifier,
    )
    logger.info(
        "Modo --test finalizado: analizados=%d, alertas_enviadas=%d, descartados=%d, errores=%d, guardados_en_db=%d",
        resumen["analizados"],
        resumen["alertas_enviadas"],
        resumen["descartados"],
        resumen["errores"],
        db_test.contar_anuncios(),
    )
    return resumen


def ejecutar_bucle(
    intervalo_minutos: int = CHECK_INTERVAL_MINUTES,
    usar_imap: bool = True,
    usar_rss: bool = True,
    usar_ebay: bool = True,
    usar_web: bool = True,
    usar_wallapop: bool = True,
    usar_cashconverters: bool = True,
) -> int:
    """Ejecuta ciclos periódicos cada N minutos con parada limpia ante Ctrl+C."""
    intervalo = max(1, intervalo_minutos)
    stop_event = threading.Event()

    def _manejar_senal(signum: int, _frame: Any) -> None:
        logger.info("Señal %s recibida; deteniendo flipping_bot de forma segura...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _manejar_senal)
    signal.signal(signal.SIGTERM, _manejar_senal)

    db = DatabaseManager()
    notifier = TelegramNotifier()
    analyzer = GeminiAnalyzer()

    logger.info(
        "Iniciando bucle continuo de flipping_bot (intervalo: %d min | productos: %d | registros SQLite: %d).",
        intervalo,
        len(PRODUCTOS_OBJETIVO),
        db.contar_anuncios(),
    )

    ciclo = 0
    while not stop_event.is_set():
        ciclo += 1
        logger.info("=== Inicio del ciclo #%d ===", ciclo)
        try:
            ejecutar_ciclo(
                db=db,
                analyzer=analyzer,
                notifier=notifier,
                usar_imap=usar_imap,
                usar_rss=usar_rss,
                usar_ebay=usar_ebay,
                usar_web=usar_web,
                usar_wallapop=usar_wallapop,
                usar_cashconverters=usar_cashconverters,
            )
        except Exception:
            logger.exception("Error inesperado durante el ciclo #%d; el bot continuará.", ciclo)

        if stop_event.is_set():
            break

        logger.info("Esperando %d minuto(s) hasta el siguiente ciclo (Ctrl+C para salir)...", intervalo)
        stop_event.wait(timeout=intervalo * 60)

    logger.info("flipping_bot detenido correctamente.")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Punto de entrada CLI de flipping_bot."""
    setup_logging()
    args = parse_args(argv)

    try:
        if args.test_db:
            db = DatabaseManager()
            run_test_db(db)
            return 0

        if args.test_telegram:
            notifier = TelegramNotifier()
            notifier.enviar_mensaje_prueba()
            logger.info("Mensaje de prueba enviado correctamente a Telegram.")
            return 0

        if args.collect:
            db = DatabaseManager()
            collector = AnuncioCollector(db)
            candidatos = collector.recolectar_nuevos(
                usar_imap=not args.no_imap,
                usar_rss=not args.no_rss,
                usar_ebay=not args.no_ebay,
                usar_web=not args.no_web,
                usar_wallapop=not args.no_wallapop,
                usar_cashconverters=not args.no_cashconverters,
            )
            logger.info("Candidatos filtrados listos para análisis: %d", len(candidatos))
            for item in candidatos:
                logger.info(
                    " * [%s] %s | %.2f EUR | %s",
                    item["fuente"],
                    item["titulo"],
                    item["precio"],
                    item["url"],
                )
            return 0

        if args.test:
            notifier = TelegramNotifier()
            analyzer = GeminiAnalyzer()
            resumen = ejecutar_modo_test(analyzer=analyzer, notifier=notifier)
            return 0 if resumen["errores"] == 0 else 1

        if args.once:
            db = DatabaseManager()
            notifier = TelegramNotifier()
            analyzer = GeminiAnalyzer()
            resumen = ejecutar_ciclo(
                db=db,
                analyzer=analyzer,
                notifier=notifier,
                usar_imap=not args.no_imap,
                usar_rss=not args.no_rss,
                usar_ebay=not args.no_ebay,
                usar_web=not args.no_web,
                usar_wallapop=not args.no_wallapop,
                usar_cashconverters=not args.no_cashconverters,
            )
            return 0 if resumen["errores"] == 0 else 1

        return ejecutar_bucle(
            intervalo_minutos=args.interval,
            usar_imap=not args.no_imap,
            usar_rss=not args.no_rss,
            usar_ebay=not args.no_ebay,
            usar_web=not args.no_web,
            usar_wallapop=not args.no_wallapop,
            usar_cashconverters=not args.no_cashconverters,
        )

    except KeyboardInterrupt:
        logger.info("Interrupción por teclado (Ctrl+C). Saliendo limpiamente.")
        return 0
    except (ConfigError, DatabaseError, NotifierError, CollectorError, AnalyzerError) as exc:
        logger.error("%s", exc)
        return 1
    except Exception:
        logger.exception("Error inesperado ejecutando flipping_bot.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
