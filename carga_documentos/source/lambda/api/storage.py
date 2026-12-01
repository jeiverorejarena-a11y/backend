"""PDFs en S3 (bucket privado). El navegador sube directo con un POST prefirmado.

Config por variables de entorno: DOCS_BUCKET, MAX_PDF_MB, AWS_REGION.

Flujo:
  1. La UI pide `nueva_subida()` -> URL + campos de un POST prefirmado (5 min)
     que S3 solo acepta si es application/pdf y pesa <= MAX_PDF_MB.
  2. La UI sube el archivo directo a S3 (no pasa por API Gateway, límite 10 MB).
  3. Al registrar el trabajo, `validar_pdf()` confirma que el objeto existe y
     que empieza con la firma '%PDF-'.
"""
from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import boto3
from botocore.config import Config

PREFIX = "trabajos/"
KEY_RE = re.compile(r"^trabajos/\d{4}/\d{2}/[0-9a-f]{32}\.pdf$")
UPLOAD_EXPIRES = 300
VIEW_EXPIRES = 300

_client: Optional[Any] = None


class InvalidPdf(Exception):
    pass


def _s3():
    global _client
    if _client is None:
        region = os.environ.get("AWS_REGION", "us-east-2")
        # Endpoint regional: evita redirecciones 307 (que rompen CORS) en buckets nuevos.
        _client = boto3.client(
            "s3",
            region_name=region,
            endpoint_url=f"https://s3.{region}.amazonaws.com",
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
    return _client


def _bucket() -> str:
    return os.environ["DOCS_BUCKET"]


def max_bytes() -> int:
    return int(os.environ.get("MAX_PDF_MB", "50")) * 1024 * 1024


def nueva_subida(usuario_sub: str) -> Dict[str, Any]:
    """POST prefirmado para subir un PDF a una clave nueva y única."""
    now = datetime.now(timezone.utc)
    key = f"{PREFIX}{now:%Y}/{now:%m}/{uuid.uuid4().hex}.pdf"
    fields = {"Content-Type": "application/pdf", "x-amz-meta-subido-por": usuario_sub}
    post = _s3().generate_presigned_post(
        Bucket=_bucket(),
        Key=key,
        Fields=fields,
        Conditions=[
            {"Content-Type": "application/pdf"},
            {"x-amz-meta-subido-por": usuario_sub},
            ["content-length-range", 1, max_bytes()],
        ],
        ExpiresIn=UPLOAD_EXPIRES,
    )
    return {"url": post["url"], "fields": post["fields"], "s3_key": key, "expires_in": UPLOAD_EXPIRES}


def validar_pdf(key: str) -> int:
    """Verifica que el objeto exista, no exceda el máximo y sea un PDF. Devuelve el tamaño."""
    if not KEY_RE.match(key or ""):
        raise InvalidPdf("La referencia del archivo no es válida")
    try:
        head = _s3().head_object(Bucket=_bucket(), Key=key)
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            raise InvalidPdf("No se encontró el PDF; súbelo de nuevo") from exc
        raise
    size = int(head["ContentLength"])
    if size <= 0 or size > max_bytes():
        raise InvalidPdf("El tamaño del PDF no es válido")
    firma = _s3().get_object(Bucket=_bucket(), Key=key, Range="bytes=0-4")["Body"].read()
    if firma != b"%PDF-":
        raise InvalidPdf("El archivo no es un PDF válido")
    return size


def url_lectura(key: str) -> str:
    """URL temporal para que un usuario autenticado vea el PDF que cargó."""
    return _s3().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": _bucket(),
            "Key": key,
            "ResponseContentType": "application/pdf",
            "ResponseContentDisposition": "inline",
        },
        ExpiresIn=VIEW_EXPIRES,
    )
