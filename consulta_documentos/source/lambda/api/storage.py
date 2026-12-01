"""Documentos de los trabajos: descarga desde S3 o enlace a Google Drive.

  - Trabajos cargados desde la nueva UI: PDF privado en S3. Se entrega una URL
    prefirmada de corta duración que fuerza la descarga (Content-Disposition:
    attachment) con un nombre de archivo legible.
  - Trabajos históricos: enlace de Google Drive (se normaliza y se valida que
    sea un dominio de Google para no redirigir a sitios arbitrarios).

Config por variables de entorno: DOCS_BUCKET, AWS_REGION.
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Optional

import boto3
from botocore.config import Config

# Solo debe alcanzar para que el navegador INICIE la descarga (S3 valida la
# firma al empezar; una descarga larga no se corta). Corto = menos reutilización.
DOWNLOAD_EXPIRES = 10
KEY_RE = re.compile(r"^trabajos/\d{4}/\d{2}/[0-9a-f]{32}\.pdf$")
DRIVE_RE = re.compile(r"^https://(drive|docs)\.google\.com/[^\s\"'<>]+$")

_client: Optional[Any] = None


def _s3():
    global _client
    if _client is None:
        region = os.environ.get("AWS_REGION", "us-east-2")
        # Endpoint regional: evita redirecciones 307 en buckets nuevos.
        _client = boto3.client(
            "s3",
            region_name=region,
            endpoint_url=f"https://s3.{region}.amazonaws.com",
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
    return _client


def enlace_drive(link: Optional[str]) -> Optional[str]:
    """Normaliza el enlace histórico ('usp%3Dsharing' -> 'usp=sharing') y lo valida."""
    if not link:
        return None
    url = link.strip().replace("%3D", "=").replace("%3d", "=")
    return url if DRIVE_RE.match(url) else None


def nombre_archivo(trabajo_id: int, titulo: Optional[str]) -> str:
    """Nombre ASCII seguro para la descarga: 'trabajo-3136-prueba-numero-uno.pdf'."""
    base = unicodedata.normalize("NFKD", titulo or "").encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")[:80].rstrip("-")
    return f"trabajo-{trabajo_id}{'-' + slug if slug else ''}.pdf"


def url_descarga(key: str, filename: str) -> str:
    """URL temporal que descarga el PDF de S3 con el nombre indicado."""
    if not KEY_RE.match(key):
        raise ValueError("clave de archivo inválida")
    return _s3().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": os.environ["DOCS_BUCKET"],
            "Key": key,
            "ResponseContentType": "application/pdf",
            "ResponseContentDisposition": f'attachment; filename="{filename}"',
        },
        ExpiresIn=DOWNLOAD_EXPIRES,
    )
