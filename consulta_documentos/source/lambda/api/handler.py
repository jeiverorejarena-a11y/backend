"""Lambda API (consulta_documentos) — API PÚBLICA, sin Cognito.

Rutas (API Gateway REST, integración aws_proxy):
  GET /hello                 ping a Aurora (health check)
  GET /trabajos              búsqueda + filtros + paginación
  GET /trabajos/{id}         ficha de un trabajo (+ tipo de documento: enlace Drive o descarga)
  GET /trabajos/{id}/descarga  URL temporal (10 s) de descarga del PDF en S3, con límites
                               anti-abuso (ver limites.py); 429 + Retry-After si se exceden
  GET /trabajos/{id}/abrir   cuenta la apertura y redirige (302) al documento en Google Drive
  GET /filtros               escuelas/programas, años y niveles disponibles
  GET /estadisticas          cifras agregadas del repositorio
  GET /metricas              más consultados/descargados (mes e histórico) y usuarios mensuales
  POST /metricas/visita      registra una visita (sesión) para los usuarios mensuales

Métricas (ver metricas.py): el navegador envía su ID anónimo en `?v=` (GET) o en
el cuerpo (POST). Nunca bloquean ni rompen la respuesta principal.

Errores con formato estándar {"error": {"code", "message"}}.
503 DATABASE_RESUMING si Aurora sale de auto-pause (la UI reintenta).
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Dict, Optional

import db
import limites
import metricas
import storage
import trabajos

logger = logging.getLogger()
logger.setLevel(logging.INFO)

SERVICE = "consulta_documentos"
ALLOWED_ORIGINS = [
    o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()
]
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 50
MAX_QUERY_LEN = 200
MAX_FILTER_LEN = 200


class BadRequest(Exception):
    pass


# ── HTTP helpers ─────────────────────────────────────────────────────────────
def _resolve_origin(event: Dict[str, Any]) -> str:
    """Refleja el Origin si está permitido; si no, el primero de la lista."""
    headers = event.get("headers") or {}
    origin = headers.get("origin") or headers.get("Origin")
    if ALLOWED_ORIGINS == ["*"]:
        return "*"
    if origin and origin in ALLOWED_ORIGINS:
        return origin
    return ALLOWED_ORIGINS[0] if ALLOWED_ORIGINS else "*"


def _cors_headers(origin: str) -> Dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        "Vary": "Origin",
    }


def _response(status: int, body: Any, origin: str, cache_seconds: int = 0) -> Dict[str, Any]:
    headers = _cors_headers(origin)
    headers["Cache-Control"] = f"public, max-age={cache_seconds}" if cache_seconds else "no-store"
    return {
        "statusCode": status,
        "headers": headers,
        "body": json.dumps(body, ensure_ascii=False, default=str),
    }


def _error(status: int, code: str, message: str, origin: str) -> Dict[str, Any]:
    return _response(status, {"error": {"code": code, "message": message}}, origin)


# ── Validación de parámetros ─────────────────────────────────────────────────
def _int(value: Optional[str], name: str, default: int, lo: int, hi: int) -> int:
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise BadRequest(f"'{name}' debe ser un número entero")
    if not lo <= n <= hi:
        raise BadRequest(f"'{name}' debe estar entre {lo} y {hi}")
    return n


def _text(value: Optional[str], name: str, max_len: int) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    if len(value) > max_len:
        raise BadRequest(f"'{name}' admite máximo {max_len} caracteres")
    return value or None


# ── Rutas ────────────────────────────────────────────────────────────────────
def _hello(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    return _response(
        200,
        {"message": "Hola mundo desde consulta_documentos", "service": SERVICE, "database": db.ping()},
        origin,
    )


def _listar(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    qs = event.get("queryStringParameters") or {}
    filters = {
        "q": _text(qs.get("q"), "q", MAX_QUERY_LEN),
        "escuela": _text(qs.get("escuela"), "escuela", MAX_FILTER_LEN),
        "programa": _text(qs.get("programa"), "programa", MAX_FILTER_LEN),
        "nivel": _text(qs.get("nivel"), "nivel", MAX_FILTER_LEN),
        "anio": _int(qs.get("anio"), "anio", None, 1900, 2100) if qs.get("anio") else None,
    }
    page = _int(qs.get("page"), "page", 1, 1, 10_000)
    page_size = _int(qs.get("page_size"), "page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    return _response(200, trabajos.listar(filters, page, page_size), origin, cache_seconds=30)


def _detalle(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    raw = (event.get("pathParameters") or {}).get("id")
    trabajo_id = _int(raw, "id", 0, 1, 2_147_483_647)
    trabajo = trabajos.detalle(trabajo_id)
    if trabajo is None:
        return _error(404, "NOT_FOUND", "El trabajo solicitado no existe", origin)
    _contar(event, "vistas", trabajo_id)
    trabajo["metricas"] = _conteos(trabajo_id)
    # Caché privada corta: la respuesta incluye contadores que cambian.
    res = _response(200, trabajo, origin, cache_seconds=60)
    res["headers"]["Cache-Control"] = "private, max-age=60"
    return res


def _source_ip(event: Dict[str, Any]) -> str:
    """IP real vista por API Gateway (no X-Forwarded-For, que el cliente puede falsificar)."""
    return ((event.get("requestContext") or {}).get("identity") or {}).get("sourceIp") or "desconocida"


def _user_agent(event: Dict[str, Any]) -> Optional[str]:
    headers = event.get("headers") or {}
    return headers.get("User-Agent") or headers.get("user-agent")


def _vid(event: Dict[str, Any]) -> Optional[str]:
    return (event.get("queryStringParameters") or {}).get("v")


def _contar(event: Dict[str, Any], tipo: str, trabajo_id: int) -> None:
    metricas.registrar_evento(tipo, trabajo_id, _vid(event), _source_ip(event), _user_agent(event))


def _conteos(trabajo_id: int) -> Dict[str, int]:
    try:
        return metricas.conteos(trabajo_id)
    except Exception:  # noqa: BLE001
        logger.exception("metricas_error conteos trabajo=%s", trabajo_id)
        return {"vistas": 0, "descargas": 0}


def _descarga(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    """URL temporal (10 s) que descarga el PDF de S3, sujeta a límites anti-abuso. Nunca se cachea."""
    raw = (event.get("pathParameters") or {}).get("id")
    trabajo_id = _int(raw, "id", 0, 1, 2_147_483_647)
    archivo = trabajos.archivo_s3(trabajo_id)
    if archivo is None:
        return _error(404, "NOT_FOUND", "Este trabajo no tiene un PDF para descargar", origin)

    try:
        limites.registrar_descarga(_source_ip(event), trabajo_id)
    except limites.LimiteExcedido as exc:
        res = _response(
            429,
            {"error": {"code": exc.codigo, "message": str(exc), "retry_after": exc.retry_after}},
            origin,
        )
        res["headers"]["Retry-After"] = str(exc.retry_after)
        return res

    url = storage.url_descarga(
        archivo["archivo_s3_key"], storage.nombre_archivo(trabajo_id, archivo["titulo"])
    )
    logger.info("descarga id=%s", trabajo_id)
    _contar(event, "descargas", trabajo_id)
    return _response(200, {"url": url, "expires_in": storage.DOWNLOAD_EXPIRES}, origin)


def _abrir(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    """Cuenta la apertura del documento histórico y redirige a Google Drive."""
    raw = (event.get("pathParameters") or {}).get("id")
    trabajo_id = _int(raw, "id", 0, 1, 2_147_483_647)
    url = trabajos.enlace_drive(trabajo_id)
    if url is None:
        return _error(404, "NOT_FOUND", "Este trabajo no tiene un documento en Drive", origin)
    _contar(event, "descargas", trabajo_id)
    return {
        "statusCode": 302,
        "headers": {"Location": url, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        "body": "",
    }


def _visita(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    """Registra una visita. Acepta text/plain (evita el preflight CORS) o JSON."""
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        body = {}
    vid = body.get("v") if isinstance(body, dict) else None
    metricas.registrar_visita(vid if isinstance(vid, str) else None, _source_ip(event), _user_agent(event))
    return {"statusCode": 204, "headers": _cors_headers(origin), "body": ""}


def _metricas(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    mes = metricas.mes_actual()
    rankings = {
        tipo: {periodo: metricas.ranking(tipo, clave) for periodo, clave in (("mes", mes), ("total", "total"))}
        for tipo in ("vistas", "descargas")
    }
    ids = [r["id"] for t in rankings.values() for lista in t.values() for r in lista]
    datos = trabajos.por_ids(ids)

    def completar(lista):
        # Omite trabajos que ya no existan en la base.
        return [{**datos[r["id"]], "total": r["total"]} for r in lista if r["id"] in datos]

    serie = metricas.serie_mensual(mes)
    return _response(
        200,
        {
            "mes": mes,
            "actual": serie[-1],
            "serie": serie,
            "mas_consultados": {p: completar(l) for p, l in rankings["vistas"].items()},
            "mas_descargados": {p: completar(l) for p, l in rankings["descargas"].items()},
        },
        origin,
        cache_seconds=120,
    )


def _filtros(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    return _response(200, trabajos.filtros(), origin, cache_seconds=300)


def _estadisticas(event: Dict[str, Any], origin: str) -> Dict[str, Any]:
    return _response(200, trabajos.estadisticas(), origin, cache_seconds=300)


ROUTES: Dict[tuple, Callable[[Dict[str, Any], str], Dict[str, Any]]] = {
    ("GET", "/hello"): _hello,
    ("GET", "/trabajos"): _listar,
    ("GET", "/trabajos/{id}"): _detalle,
    ("GET", "/trabajos/{id}/descarga"): _descarga,
    ("GET", "/trabajos/{id}/abrir"): _abrir,
    ("GET", "/filtros"): _filtros,
    ("GET", "/estadisticas"): _estadisticas,
    ("GET", "/metricas"): _metricas,
    ("POST", "/metricas/visita"): _visita,
}


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    origin = _resolve_origin(event)
    method = event.get("httpMethod", "")

    if method == "OPTIONS":
        return {"statusCode": 200, "headers": _cors_headers(origin), "body": ""}

    route = ROUTES.get((method, event.get("resource", "")))
    if route is None:
        return _error(404, "NOT_FOUND", "Ruta no encontrada", origin)

    try:
        return route(event, origin)
    except BadRequest as exc:
        return _error(400, "BAD_REQUEST", str(exc), origin)
    except db.DatabaseResumingError:
        logger.warning("database_resuming")
        return _error(
            503, "DATABASE_RESUMING",
            "La base de datos se está iniciando, intenta de nuevo en unos segundos",
            origin,
        )
    except Exception:  # noqa: BLE001
        logger.exception("unhandled_error resource=%s", event.get("resource"))
        return _error(500, "INTERNAL_ERROR", "No se pudo procesar la solicitud", origin)
