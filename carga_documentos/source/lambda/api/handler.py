"""Lambda API (carga_documentos) — todas las rutas requieren token de Cognito.

API Gateway ya validó el ID token (Cognito User Pool Authorizer); aquí se leen
los claims para auditar quién carga cada trabajo.

Rutas (API Gateway REST, integración aws_proxy):
  GET  /hello                 ping a Aurora (health check autenticado)
  GET  /catalogo              escuelas/programas válidos + límites del formulario
  POST /trabajos/upload-url   POST prefirmado de S3 para subir el PDF
  POST /trabajos              registra el trabajo (metadatos + referencia al PDF)
  GET  /trabajos              últimos trabajos cargados, con enlace temporal al PDF

Errores con formato estándar {"error": {"code", "message", "fields"?}}.
"""
from __future__ import annotations

import base64
import json
import logging
import os
from typing import Any, Callable, Dict

import carga
import db
import storage

logger = logging.getLogger()
logger.setLevel(logging.INFO)

SERVICE = "carga_documentos"
ALLOWED_ORIGINS = [
    o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()
]
MAX_BODY_BYTES = 64 * 1024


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
        "Access-Control-Allow-Headers": "Authorization,Content-Type",
        "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        "Cache-Control": "no-store",
        "Vary": "Origin",
    }


def _response(status: int, body: Any, origin: str) -> Dict[str, Any]:
    return {
        "statusCode": status,
        "headers": _cors_headers(origin),
        "body": json.dumps(body, ensure_ascii=False, default=str),
    }


def _error(status: int, code: str, message: str, origin: str, fields=None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if fields:
        err["fields"] = fields
    return _response(status, {"error": err}, origin)


def _claims(event: Dict[str, Any]) -> Dict[str, Any]:
    return (
        (event.get("requestContext") or {}).get("authorizer", {}) or {}
    ).get("claims", {}) or {}


def _json_body(event: Dict[str, Any]) -> Dict[str, Any]:
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    if len(raw.encode("utf-8")) > MAX_BODY_BYTES:
        raise BadRequest("La solicitud es demasiado grande")
    try:
        body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise BadRequest("El cuerpo debe ser JSON válido")
    if not isinstance(body, dict):
        raise BadRequest("El cuerpo debe ser un objeto JSON")
    return body


# ── Rutas ────────────────────────────────────────────────────────────────────
def _hello(event, origin, user):
    return _response(
        200,
        {
            "message": "Hola mundo desde carga_documentos",
            "service": SERVICE,
            "user": user,
            "database": db.ping(),
        },
        origin,
    )


def _catalogo(event, origin, user):
    return _response(200, carga.catalogo(), origin)


def _upload_url(event, origin, user):
    body = _json_body(event)
    nombre = body.get("nombre_archivo")
    tamano = body.get("tamano_bytes")
    if not isinstance(nombre, str) or not nombre.lower().endswith(".pdf"):
        raise BadRequest("Solo se aceptan archivos PDF")
    if not isinstance(tamano, int) or not 0 < tamano <= storage.max_bytes():
        raise BadRequest(f"El PDF debe pesar máximo {storage.max_bytes() // (1024 * 1024)} MB")
    subida = storage.nueva_subida(user["sub"] or "desconocido")
    logger.info("upload_url user_sub=%s key=%s bytes=%s", user["sub"], subida["s3_key"], tamano)
    return _response(200, subida, origin)


def _crear(event, origin, user):
    datos = carga.validar(_json_body(event))
    creado = carga.registrar(datos, creado_por=user["email"] or user["sub"] or "desconocido")
    logger.info("trabajo_creado id=%s user_sub=%s key=%s", creado["id"], user["sub"], datos["s3_key"])
    return _response(201, creado, origin)


def _recientes(event, origin, user):
    return _response(200, {"items": carga.recientes()}, origin)


ROUTES: Dict[tuple, Callable[..., Dict[str, Any]]] = {
    ("GET", "/hello"): _hello,
    ("GET", "/catalogo"): _catalogo,
    ("POST", "/trabajos/upload-url"): _upload_url,
    ("POST", "/trabajos"): _crear,
    ("GET", "/trabajos"): _recientes,
}


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    origin = _resolve_origin(event)
    method = event.get("httpMethod", "")

    if method == "OPTIONS":
        return {"statusCode": 200, "headers": _cors_headers(origin), "body": ""}

    route = ROUTES.get((method, event.get("resource", "")))
    if route is None:
        return _error(404, "NOT_FOUND", "Ruta no encontrada", origin)

    claims = _claims(event)
    user = {"email": claims.get("email"), "sub": claims.get("sub")}

    try:
        return route(event, origin, user)
    except BadRequest as exc:
        return _error(400, "BAD_REQUEST", str(exc), origin)
    except carga.ValidationError as exc:
        return _error(422, "VALIDATION_ERROR", "Revisa los campos marcados", origin, exc.errores)
    except db.DatabaseResumingError:
        logger.warning("database_resuming")
        return _error(
            503, "DATABASE_RESUMING",
            "La base de datos se está iniciando, intenta de nuevo en unos segundos",
            origin,
        )
    except Exception as exc:  # noqa: BLE001
        if "trabajos_grado_archivo_s3_key" in str(exc):
            return _error(409, "DUPLICATE_FILE", "Este PDF ya fue registrado", origin)
        logger.exception("unhandled_error resource=%s", event.get("resource"))
        return _error(500, "INTERNAL_ERROR", "No se pudo procesar la solicitud", origin)
