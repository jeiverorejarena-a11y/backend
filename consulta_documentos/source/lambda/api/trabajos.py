"""Consultas públicas sobre unipaz_repositorio.trabajos_grado.

Documento de cada trabajo:
  - La lista solo indica `tiene_documento` (sin enlaces).
  - La ficha incluye `documento`: {"tipo": "enlace", "url": <Drive>} para los
    históricos o {"tipo": "descarga"} para los PDF en S3. La clave de S3 nunca
    se expone; la URL temporal de descarga se pide aparte (GET /trabajos/{id}/descarga).
No se exponen campos en inglés (abstract, keywords).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import db
import storage

TABLE = "unipaz_repositorio.trabajos_grado"
TIENE_DOCUMENTO = (
    "(archivo_s3_key IS NOT NULL OR link_drive ~ '^https://(drive|docs)[.]google[.]com/')"
)
MAX_TERMS = 6
RESUMEN_PREVIEW = 360

# Orden "recientes": primero lo cargado desde la nueva UI, luego por año.
ORDER_BY = "creado_en DESC NULLS LAST, anio DESC NULLS LAST, id DESC"


def parse_terms(q: str) -> List[str]:
    """Separa la búsqueda en términos; lo que va entre comillas es una frase exacta."""
    terms: List[str] = []
    for phrase, word in re.findall(r'"([^"]+)"|(\S+)', q):
        term = (phrase or word).strip()
        if len(term) >= 2:
            terms.append(term)
    return terms[:MAX_TERMS]


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _where(filters: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    clauses: List[str] = []
    params: Dict[str, Any] = {}
    for i, term in enumerate(parse_terms(filters.get("q") or "")):
        clauses.append(
            f"busqueda ILIKE '%' || unipaz_repositorio.f_unaccent(lower(:t{i})) || '%'"
        )
        params[f"t{i}"] = _escape_like(term)
    for col in ("escuela", "programa", "nivel"):
        if filters.get(col):
            clauses.append(f"{col} = :{col}")
            params[col] = filters[col]
    if filters.get("anio") is not None:
        clauses.append("anio = :anio")
        params["anio"] = filters["anio"]
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def listar(filters: Dict[str, Any], page: int, page_size: int) -> Dict[str, Any]:
    where, params = _where(filters)
    params.update(limit=page_size, offset=(page - 1) * page_size)
    rows = db.query(
        f"""
        SELECT id, titulo, autor, anio, escuela, programa, nivel, palabras_clave,
               left(resumen, {RESUMEN_PREVIEW}) AS resumen,
               length(resumen) > {RESUMEN_PREVIEW} AS resumen_truncado,
               {TIENE_DOCUMENTO} AS tiene_documento,
               count(*) OVER () AS total
        FROM {TABLE}{where}
        ORDER BY {ORDER_BY}
        LIMIT :limit OFFSET :offset
        """,
        params,
    )
    total = int(rows[0]["total"]) if rows else _count(where, params)
    for r in rows:
        r.pop("total", None)
    return {
        "items": rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, -(-total // page_size)),
    }


def _count(where: str, params: Dict[str, Any]) -> int:
    """Total cuando la página pedida está vacía (p. ej. página fuera de rango)."""
    p = {k: v for k, v in params.items() if k not in ("limit", "offset")}
    return int(db.query(f"SELECT count(*) AS n FROM {TABLE}{where}", p)[0]["n"])


def detalle(trabajo_id: int) -> Optional[Dict[str, Any]]:
    rows = db.query(
        f"""
        SELECT id, titulo, autor, anio, escuela, programa, nivel, codigo,
               resumen, palabras_clave, creado_en::text AS creado_en,
               archivo_s3_key, link_drive
        FROM {TABLE} WHERE id = :id
        """,
        {"id": trabajo_id},
    )
    if not rows:
        return None
    trabajo = rows[0]
    s3_key = trabajo.pop("archivo_s3_key", None)
    drive = storage.enlace_drive(trabajo.pop("link_drive", None))
    if s3_key:
        trabajo["documento"] = {"tipo": "descarga"}
    elif drive:
        trabajo["documento"] = {"tipo": "enlace", "url": drive}
    else:
        trabajo["documento"] = None
    return trabajo


def por_ids(ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Datos básicos de varios trabajos (para los rankings), indexados por id."""
    ids = list(dict.fromkeys(int(i) for i in ids))[:50]
    if not ids:
        return {}
    marcadores = ", ".join(f":i{n}" for n in range(len(ids)))
    rows = db.query(
        f"""
        SELECT id, titulo, autor, anio, escuela, programa
        FROM {TABLE} WHERE id IN ({marcadores})
        """,
        {f"i{n}": v for n, v in enumerate(ids)},
    )
    return {int(r["id"]): r for r in rows}


def enlace_drive(trabajo_id: int) -> Optional[str]:
    """Enlace de Drive validado del trabajo, o None."""
    rows = db.query(f"SELECT link_drive FROM {TABLE} WHERE id = :id", {"id": trabajo_id})
    return storage.enlace_drive(rows[0]["link_drive"]) if rows else None


def archivo_s3(trabajo_id: int) -> Optional[Dict[str, Any]]:
    """Clave S3 y título del trabajo (para generar la descarga), o None si no tiene PDF en S3."""
    rows = db.query(
        f"SELECT titulo, archivo_s3_key FROM {TABLE} WHERE id = :id AND archivo_s3_key IS NOT NULL",
        {"id": trabajo_id},
    )
    return rows[0] if rows else None


def filtros() -> Dict[str, Any]:
    rows = db.query(
        f"""
        SELECT escuela, programa, count(*) AS total
        FROM {TABLE}
        WHERE escuela IS NOT NULL AND programa IS NOT NULL
        GROUP BY escuela, programa
        ORDER BY escuela, programa
        """
    )
    escuelas: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        e = escuelas.setdefault(r["escuela"], {"nombre": r["escuela"], "total": 0, "programas": []})
        e["total"] += int(r["total"])
        e["programas"].append({"nombre": r["programa"], "total": int(r["total"])})

    anios = db.query(
        f"SELECT DISTINCT anio FROM {TABLE} WHERE anio IS NOT NULL ORDER BY anio DESC"
    )
    niveles = db.query(
        f"SELECT nivel AS nombre, count(*) AS total FROM {TABLE} "
        "WHERE nivel IS NOT NULL GROUP BY nivel ORDER BY total DESC"
    )
    return {
        "escuelas": list(escuelas.values()),
        "anios": [int(a["anio"]) for a in anios],
        "niveles": [{"nombre": n["nombre"], "total": int(n["total"])} for n in niveles],
    }


def estadisticas() -> Dict[str, Any]:
    resumen = db.query(
        f"""
        SELECT count(*) AS total,
               count(DISTINCT programa) AS programas,
               count(DISTINCT escuela) AS escuelas,
               min(anio) AS anio_min,
               max(anio) AS anio_max,
               count(*) FILTER (WHERE creado_en >= now() - interval '30 days') AS ultimos_30_dias
        FROM {TABLE}
        """
    )[0]

    def grupo(col: str, order: str = "total DESC") -> List[Dict[str, Any]]:
        rows = db.query(
            f"SELECT {col} AS nombre, count(*) AS total FROM {TABLE} "
            f"WHERE {col} IS NOT NULL GROUP BY {col} ORDER BY {order}"
        )
        return [{"nombre": r["nombre"], "total": int(r["total"])} for r in rows]

    programas = db.query(
        f"""
        SELECT programa AS nombre, escuela, count(*) AS total
        FROM {TABLE} WHERE programa IS NOT NULL
        GROUP BY programa, escuela ORDER BY total DESC
        """
    )
    return {
        "total": int(resumen["total"]),
        "programas": int(resumen["programas"]),
        "escuelas": int(resumen["escuelas"]),
        "anio_min": resumen["anio_min"],
        "anio_max": resumen["anio_max"],
        "ultimos_30_dias": int(resumen["ultimos_30_dias"]),
        "por_escuela": grupo("escuela"),
        "por_nivel": grupo("nivel"),
        "por_anio": grupo("anio", order="nombre ASC"),
        "por_programa": [
            {"nombre": p["nombre"], "escuela": p["escuela"], "total": int(p["total"])}
            for p in programas
        ],
    }
