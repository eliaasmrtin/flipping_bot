"""Capa de persistencia SQLite para evitar alertas duplicadas de anuncios."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from config import DB_PATH

logger = logging.getLogger(__name__)


class DatabaseError(Exception):
    """Error producido durante operaciones con la base de datos SQLite."""


def calcular_huella(titulo: str, precio: float) -> str:
    """Genera una huella estable de contenido a partir de título normalizado y precio."""
    sin_tildes = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", titulo)
        if not unicodedata.combining(ch)
    )
    titulo_norm = " ".join(re.sub(r"[^a-z0-9]+", " ", sin_tildes.lower()).split())
    clave = f"{titulo_norm}|{float(precio):.2f}"
    return hashlib.sha256(clave.encode("utf-8")).hexdigest()[:24]


@dataclass(slots=True)
class Anuncio:
    """Representa un anuncio de segunda mano detectado por el bot."""

    id_anuncio: str
    fuente: str
    titulo: str
    precio: float
    url: str
    fecha: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    veredicto_ia: str | None = None
    huella: str = ""

    def __post_init__(self) -> None:
        if not self.huella:
            self.huella = calcular_huella(self.titulo, self.precio)


class DatabaseManager:
    """Gestiona el almacenamiento y consulta de anuncios vistos en SQLite."""

    def __init__(self, db_path: Path | str = DB_PATH) -> None:
        self.db_path = Path(db_path)
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DatabaseError(
                f"No se pudo crear el directorio de la base de datos '{self.db_path.parent}': {exc}"
            ) from exc
        self._init_db()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """Abre una conexión SQLite transaccional y garantiza su cierre."""
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(self.db_path, timeout=15.0)
            conn.row_factory = sqlite3.Row
            yield conn
            conn.commit()
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            logger.exception("Error de SQLite en '%s'", self.db_path)
            raise DatabaseError(f"Error al operar con SQLite: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()

    def _init_db(self) -> None:
        """Crea la tabla e índices necesarios y migra columnas si faltan."""
        with self._connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS anuncios_vistos (
                    id_anuncio TEXT NOT NULL,
                    fuente TEXT NOT NULL,
                    titulo TEXT NOT NULL,
                    precio REAL NOT NULL,
                    url TEXT NOT NULL,
                    fecha TEXT NOT NULL,
                    veredicto_ia TEXT,
                    huella TEXT,
                    PRIMARY KEY (id_anuncio, fuente)
                )
                """
            )
            cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(anuncios_vistos)").fetchall()
            }
            if "huella" not in cols:
                conn.execute("ALTER TABLE anuncios_vistos ADD COLUMN huella TEXT")

            filas_sin_huella = conn.execute(
                "SELECT id_anuncio, fuente, titulo, precio FROM anuncios_vistos WHERE huella IS NULL OR huella = ''"
            ).fetchall()
            for fila in filas_sin_huella:
                huella_calc = calcular_huella(str(fila["titulo"]), float(fila["precio"]))
                conn.execute(
                    "UPDATE anuncios_vistos SET huella = ? WHERE id_anuncio = ? AND fuente = ?",
                    (huella_calc, fila["id_anuncio"], fila["fuente"]),
                )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_anuncios_fecha
                ON anuncios_vistos (fecha)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_anuncios_url
                ON anuncios_vistos (url)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_anuncios_huella
                ON anuncios_vistos (huella)
                """
            )
        logger.debug("Base de datos SQLite inicializada en '%s'.", self.db_path)

    @staticmethod
    def _row_to_anuncio(row: sqlite3.Row) -> Anuncio:
        """Convierte una fila SQLite en una instancia de Anuncio."""
        return Anuncio(
            id_anuncio=str(row["id_anuncio"]),
            fuente=str(row["fuente"]),
            titulo=str(row["titulo"]),
            precio=float(row["precio"]),
            url=str(row["url"]),
            fecha=str(row["fecha"]),
            veredicto_ia=row["veredicto_ia"],
            huella=str(row["huella"] or ""),
        )

    def existe_anuncio(self, id_anuncio: str, fuente: str) -> bool:
        """Indica si un anuncio concreto ya ha sido registrado."""
        with self._connection() as conn:
            cursor = conn.execute(
                """
                SELECT 1
                FROM anuncios_vistos
                WHERE id_anuncio = ? AND fuente = ?
                LIMIT 1
                """,
                (id_anuncio, fuente),
            )
            return cursor.fetchone() is not None

    def existe_por_url(self, url: str) -> bool:
        """Indica si ya existe un anuncio registrado con la misma URL normalizada."""
        if not url:
            return False
        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT 1 FROM anuncios_vistos WHERE url = ? LIMIT 1",
                (url,),
            )
            return cursor.fetchone() is not None

    def existe_por_huella(self, titulo: str, precio: float) -> bool:
        """Indica si ya existe un anuncio con el mismo título normalizado y precio."""
        huella = calcular_huella(titulo, precio)
        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT 1 FROM anuncios_vistos WHERE huella = ? LIMIT 1",
                (huella,),
            )
            return cursor.fetchone() is not None

    def ya_fue_visto(
        self,
        id_anuncio: str,
        fuente: str,
        url: str,
        titulo: str,
        precio: float,
    ) -> bool:
        """Comprueba si un anuncio ya existe por (id, fuente), URL o huella de contenido."""
        huella = calcular_huella(titulo, precio)
        with self._connection() as conn:
            cursor = conn.execute(
                """
                SELECT 1
                FROM anuncios_vistos
                WHERE (id_anuncio = ? AND fuente = ?)
                   OR url = ?
                   OR huella = ?
                LIMIT 1
                """,
                (id_anuncio, fuente, url, huella),
            )
            return cursor.fetchone() is not None

    def guardar_anuncio(self, anuncio: Anuncio) -> bool:
        """Inserta un anuncio si no existía previamente.

        Devuelve True si se insertó como nuevo y False si ya estaba registrado.
        """
        huella = anuncio.huella or calcular_huella(anuncio.titulo, anuncio.precio)
        with self._connection() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO anuncios_vistos (
                    id_anuncio,
                    fuente,
                    titulo,
                    precio,
                    url,
                    fecha,
                    veredicto_ia,
                    huella
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    anuncio.id_anuncio,
                    anuncio.fuente,
                    anuncio.titulo,
                    float(anuncio.precio),
                    anuncio.url,
                    anuncio.fecha,
                    anuncio.veredicto_ia,
                    huella,
                ),
            )
            insertado = cursor.rowcount > 0

        if insertado:
            logger.debug(
                "Anuncio guardado: [%s] %s (%.2f EUR)",
                anuncio.fuente,
                anuncio.id_anuncio,
                anuncio.precio,
            )
        else:
            logger.debug(
                "Anuncio duplicado ignorado: [%s] %s",
                anuncio.fuente,
                anuncio.id_anuncio,
            )
        return insertado

    def obtener_anuncio(self, id_anuncio: str, fuente: str) -> Anuncio | None:
        """Recupera un anuncio por su clave primaria compuesta o devuelve None."""
        with self._connection() as conn:
            cursor = conn.execute(
                """
                SELECT id_anuncio, fuente, titulo, precio, url, fecha, veredicto_ia, huella
                FROM anuncios_vistos
                WHERE id_anuncio = ? AND fuente = ?
                """,
                (id_anuncio, fuente),
            )
            row = cursor.fetchone()
            return self._row_to_anuncio(row) if row is not None else None

    def listar_anuncios(self, limite: int = 50) -> list[Anuncio]:
        """Lista los anuncios más recientes ordenados de forma descendente por fecha."""
        if limite <= 0:
            return []
        with self._connection() as conn:
            cursor = conn.execute(
                """
                SELECT id_anuncio, fuente, titulo, precio, url, fecha, veredicto_ia, huella
                FROM anuncios_vistos
                ORDER BY fecha DESC
                LIMIT ?
                """,
                (limite,),
            )
            return [self._row_to_anuncio(row) for row in cursor.fetchall()]

    def contar_anuncios(self) -> int:
        """Devuelve el número total de anuncios almacenados."""
        with self._connection() as conn:
            cursor = conn.execute("SELECT COUNT(*) AS total FROM anuncios_vistos")
            row = cursor.fetchone()
            return int(row["total"]) if row is not None else 0
