"""Registro de trabajos de grado nuevos en unipaz_repositorio.trabajos_grado.

Formulario (solo español): escuela, programa, título, autores, año, resumen,
palabras clave y PDF (en S3). Se completan automáticamente:
  - codigo: el código más usado por ese programa en los registros existentes.
  - nivel:  POSGRADO si la escuela es de posgrados, si no PREGRADO.
  - autor:  autores unidos con el formato histórico "A, B Y C".
  - creado_por: email del usuario de Cognito; creado_en: now().
Título y autores se guardan en MAYÚSCULAS, igual que los registros históricos.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List

import db
import storage

TABLE = "unipaz_repositorio.trabajos_grado"
ANIO_MIN = 1980
LIMITES = {
    "titulo": (10, 500),
    "autor": (3, 150),
    "resumen": (50, 10_000),
    "palabra": (2, 80),
}
MAX_AUTORES = 10
MAX_PALABRAS = 15


class ValidationError(Exception):
    def __init__(self, errores: Dict[str, str]):
        super().__init__("Datos inválidos")
        self.errores = errores


def _limpio(value: Any) -> str:
    return re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""


def unir_autores(autores: List[str]) -> str:
    if len(autores) == 1:
        return autores[0]
    return ", ".join(autores[:-1]) + " Y " + autores[-1]


def nivel_de(escuela: str) -> str:
    return "POSGRADO" if "POSGRADO" in escuela.upper() else "PREGRADO"


def catalogo() -> Dict[str, Any]:
    """Escuelas y sus programas (los valores válidos para el formulario)."""
    rows = db.query(
        f"""
        SELECT escuela, programa FROM {TABLE}
        WHERE escuela IS NOT NULL AND programa IS NOT NULL
        GROUP BY escuela, programa ORDER BY escuela, programa
        """
    )
    escuelas: Dict[str, List[str]] = {}
    for r in rows:
        escuelas.setdefault(r["escuela"], []).append(r["programa"])
    return {
        "escuelas": [{"nombre": e, "programas": p} for e, p in escuelas.items()],
        "anio_max": datetime.now(timezone.utc).year,
        "anio_min": ANIO_MIN,
        "max_pdf_mb": storage.max_bytes() // (1024 * 1024),
    }


def validar(body: Dict[str, Any]) -> Dict[str, Any]:
    """Normaliza y valida el cuerpo del formulario. Lanza ValidationError con errores por campo."""
    errores: Dict[str, str] = {}

    escuela = _limpio(body.get("escuela"))
    programa = _limpio(body.get("programa"))
    if not escuela:
        errores["escuela"] = "Selecciona la escuela"
    if not programa:
        errores["programa"] = "Selecciona el programa"

    titulo = _limpio(body.get("titulo")).upper()
    lo, hi = LIMITES["titulo"]
    if not lo <= len(titulo) <= hi:
        errores["titulo"] = f"El título debe tener entre {lo} y {hi} caracteres"

    autores_raw = body.get("autores")
    autores = [
        _limpio(a).upper() for a in (autores_raw if isinstance(autores_raw, list) else []) if _limpio(a)
    ]
    lo, hi = LIMITES["autor"]
    if not autores:
        errores["autores"] = "Agrega al menos un autor"
    elif len(autores) > MAX_AUTORES:
        errores["autores"] = f"Máximo {MAX_AUTORES} autores"
    elif any(not lo <= len(a) <= hi for a in autores):
        errores["autores"] = f"Cada autor debe tener entre {lo} y {hi} caracteres"

    anio_max = datetime.now(timezone.utc).year
    anio = body.get("anio")
    try:
        anio = int(anio)
        if not ANIO_MIN <= anio <= anio_max:
            raise ValueError
    except (TypeError, ValueError):
        errores["anio"] = f"El año debe estar entre {ANIO_MIN} y {anio_max}"
        anio = None

    resumen = (body.get("resumen") or "").strip() if isinstance(body.get("resumen"), str) else ""
    lo, hi = LIMITES["resumen"]
    if not lo <= len(resumen) <= hi:
        errores["resumen"] = f"El resumen debe tener entre {lo} y {hi} caracteres"

    pc_raw = body.get("palabras_clave")
    if isinstance(pc_raw, list):
        pc_raw = ",".join(p for p in pc_raw if isinstance(p, str))
    palabras = [_limpio(p) for p in re.split(r"[,;]", pc_raw if isinstance(pc_raw, str) else "")]
    palabras = list(dict.fromkeys(p for p in palabras if p))  # sin vacíos ni repetidas
    lo, hi = LIMITES["palabra"]
    if not palabras:
        errores["palabras_clave"] = "Agrega al menos una palabra clave"
    elif len(palabras) > MAX_PALABRAS:
        errores["palabras_clave"] = f"Máximo {MAX_PALABRAS} palabras clave"
    elif any(not lo <= len(p) <= hi for p in palabras):
        errores["palabras_clave"] = f"Cada palabra clave debe tener entre {lo} y {hi} caracteres"

    s3_key = body.get("s3_key") if isinstance(body.get("s3_key"), str) else ""
    if not storage.KEY_RE.match(s3_key):
        errores["archivo"] = "Adjunta el PDF del trabajo"

    # La pareja escuela/programa debe existir en el catálogo.
    if escuela and programa and "escuela" not in errores:
        existe = db.query(
            f"SELECT 1 AS ok FROM {TABLE} WHERE escuela = :escuela AND programa = :programa LIMIT 1",
            {"escuela": escuela, "programa": programa},
        )
        if not existe:
            errores["programa"] = "El programa no pertenece a la escuela seleccionada"

    if errores:
        raise ValidationError(errores)

    return {
        "escuela": escuela,
        "programa": programa,
        "titulo": titulo,
        "autor": unir_autores(autores),
        "anio": anio,
        "nivel": nivel_de(escuela),
        "resumen": resumen,
        "palabras_clave": ", ".join(palabras),
        "s3_key": s3_key,
    }


def registrar(datos: Dict[str, Any], creado_por: str) -> Dict[str, Any]:
    """Inserta el trabajo validado; el PDF ya debe estar en S3."""
    try:
        storage.validar_pdf(datos["s3_key"])
    except storage.InvalidPdf as exc:
        raise ValidationError({"archivo": str(exc)}) from exc

    rows = db.query(
        f"""
        INSERT INTO {TABLE}
          (escuela, programa, codigo, titulo, autor, anio, nivel, resumen,
           palabras_clave, archivo_s3_key, creado_por)
        VALUES
          (:escuela, :programa,
           (SELECT codigo FROM {TABLE}
             WHERE programa = :programa AND codigo IS NOT NULL
             GROUP BY codigo ORDER BY count(*) DESC LIMIT 1),
           :titulo, :autor, :anio, :nivel, :resumen,
           :palabras_clave, :s3_key, :creado_por)
        RETURNING id, codigo, nivel, creado_en::text AS creado_en
        """,
        {**datos, "creado_por": creado_por},
    )
    return {**rows[0], "titulo": datos["titulo"]}


def recientes(limite: int = 20) -> List[Dict[str, Any]]:
    """Últimos trabajos cargados desde esta UI, con enlace temporal al PDF."""
    rows = db.query(
        f"""
        SELECT id, titulo, autor, anio, escuela, programa, creado_por,
               creado_en::text AS creado_en, archivo_s3_key
        FROM {TABLE}
        WHERE archivo_s3_key IS NOT NULL
        ORDER BY creado_en DESC NULLS LAST, id DESC
        LIMIT :limite
        """,
        {"limite": limite},
    )
    for r in rows:
        r["pdf_url"] = storage.url_lectura(r.pop("archivo_s3_key"))
    return rows
