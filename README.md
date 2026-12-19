# flipping_bot

Bot modular en Python para monitorizar anuncios de electrónica de segunda mano en España, filtrarlos con **Google Gemini** (salida JSON estructurada), deduplicarlos en **SQLite** y enviar alertas instantáneas por **Telegram**.

## Arquitectura

- **`collector.py`**: Recolección de candidatos desde alertas por correo **IMAP** (Wallapop / Milanuncios), feeds **RSS** (Chollometro), **eBay Browse API**, búsqueda web con **Brave Search API**, endpoint de **Wallapop** y **Cash Converters**.
- **`analyzer.py`**: Evaluación conservadora de oportunidades con Google Gemini (`google-genai` + `pydantic`), incluyendo detección de estafas/anuncios engañosos e inspección visual cuando hay imagen.
- **`db.py`**: Persistencia y deduplicación de anuncios en SQLite.
- **`notifier.py`**: Envío de alertas en formato `MarkdownV2` mediante Bot API de Telegram.
- **`config.py`**: Catálogo de productos objetivo, umbrales de precio y validación de variables de entorno.
- **`main.py`**: Orquestador CLI (modo continuo, ciclo único y pruebas).
- **`.github/workflows/flipping_bot.yml`**: Ejecución programada en **GitHub Actions** (dos veces al día: 09:17 y 19:17 UTC) con caché de la base de datos SQLite.

## Arranque rápido

```bash
pip install -r requirements.txt
cp .env.example .env
# Completa las variables necesarias en .env
```

## Uso

```bash
python main.py --test           # Flujo completo con 3 anuncios simulados
python main.py --collect        # Recolecta y filtra sin llamar a Gemini ni Telegram
python main.py --once           # Un único ciclo completo (recolección + IA + Telegram)
python main.py --interval 15    # Ejecución continua cada N minutos
python main.py --test-telegram  # Valida el bot de Telegram
python main.py --test-db        # Comprueba inserción y deduplicación en SQLite
```

Flags opcionales para desactivar fuentes concretas: `--no-imap`, `--no-rss`, `--no-ebay`, `--no-web`, `--no-wallapop`, `--no-cashconverters`.
