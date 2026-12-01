"""Métricas de uso del repositorio en DynamoDB (nunca en Aurora: dejaría de pausarse).

Qué se mide (solo contadores agregados; no se guardan IPs ni datos personales):
  - Vistas: apertura de la ficha de un trabajo.
  - Descargas: descarga del PDF desde S3 o apertura del documento en Drive.
  - Usuarios mensuales: visitantes únicos por mes, identificados por un ID
    aleatorio que genera el navegador (no es la IP ni un dato personal).
  - Visitas mensuales: sesiones (una por pestaña abierta).

Anti-inflado:
  - Un visitante suma como máximo 1 vista y 1 descarga por trabajo al día.
  - Máximo `EVENTOS_POR_IP_DIA` eventos contados por IP al día (la IP solo se
    usa como parte de la clave de un contador que expira en 2 días).
  - Se ignoran bots/rastreadores (por User-Agent) y peticiones sin ID válido.

Modelo (tabla con pk + sk; índice `por_n` = pk + n para los rankings):
  rank#{vistas|descargas}#{YYYY-MM|total}  t#{id}          n            ranking
  mensual                                   {YYYY-MM}#{m}   n            serie mensual
  visitante#{YYYY-MM}#{vid}                 -               expira       único por mes
  dedup#{fecha}#{vid}#{v|d}#{id}            -               expira       1 por día
  cap#{fecha}#{ip}                          -               n, expira    tope por IP

Los fallos de métricas nunca rompen la respuesta principal (se registran en el log).
Config: METRICAS_TABLE, EVENTOS_POR_IP_DIA.
"""
from __future__ import annotations

import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import boto3

logger = logging.getLogger()

COLOMBIA = timezone(timedelta(hours=-5))
VID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|bingpreview|facebookexternalhit|embedly|headless|"
    r"python-requests|curl|wget|httpclient|scrapy|okhttp|go-http",
    re.I,
)
TIPOS = {"vistas": "v", "descargas": "d"}
TOP = 10
MESES_HISTORICO = 12
MAX_INTENTOS = 3

_client: Optional[Any] = None


def _ddb():
    global _client
    if _client is None:
        _client = boto3.client("dynamodb")
    return _client


def _table() -> str:
    return os.environ["METRICAS_TABLE"]


def _ahora(ahora: Optional[float]) -> datetime:
    return datetime.fromtimestamp(time.time() if ahora is None else ahora, COLOMBIA)


def mes_actual(ahora: Optional[float] = None) -> str:
    return _ahora(ahora).strftime("%Y-%m")


def es_contable(vid: Optional[str], user_agent: Optional[str]) -> bool:
    """Solo navegadores reales con un ID de visitante válido."""
    return bool(vid and VID_RE.match(vid) and user_agent and not BOT_RE.search(user_agent))


# ── Escritura ────────────────────────────────────────────────────────────────
def _transaccion(items: List[dict]) -> bool:
    """True si se aplicó; False si una condición falló. Reintenta conflictos simultáneos."""
    for intento in range(1, MAX_INTENTOS + 1):
        try:
            _ddb().transact_write_items(TransactItems=items)
            return True
        except Exception as exc:  # noqa: BLE001
            resp = getattr(exc, "response", {})
            if resp.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            razones = [r.get("Code") for r in resp.get("CancellationReasons", [])]
            if "ConditionalCheckFailed" in razones:
                return False
            if "TransactionConflict" not in razones or intento == MAX_INTENTOS:
                raise
            time.sleep(random.uniform(0.03, 0.15))
    return False


def _sumar(pk: str, sk: str, extra_id: Optional[int] = None) -> None:
    expr = "ADD n :uno"
    vals: Dict[str, Any] = {":uno": {"N": "1"}}
    if extra_id is not None:
        expr += " SET trabajo_id = :id"
        vals[":id"] = {"N": str(extra_id)}
    _ddb().update_item(
        TableName=_table(),
        Key={"pk": {"S": pk}, "sk": {"S": sk}},
        UpdateExpression=expr,
        ExpressionAttributeValues=vals,
    )


def _cap(ip: str, fecha: str, expira: int) -> dict:
    tope = int(os.environ.get("EVENTOS_POR_IP_DIA", "1000"))
    return {
        "Update": {
            "TableName": _table(),
            "Key": {"pk": {"S": f"cap#{fecha}#{ip}"}, "sk": {"S": "-"}},
            "UpdateExpression": "ADD n :uno SET expira = :expira",
            "ConditionExpression": "attribute_not_exists(n) OR n < :tope",
            "ExpressionAttributeValues": {
                ":uno": {"N": "1"},
                ":tope": {"N": str(tope)},
                ":expira": {"N": str(expira)},
            },
        }
    }


def registrar_evento(
    tipo: str,
    trabajo_id: int,
    vid: Optional[str],
    ip: str,
    user_agent: Optional[str],
    ahora: Optional[float] = None,
) -> bool:
    """Cuenta una vista o descarga si es válida y no repetida. True si se contó."""
    try:
        if tipo not in TIPOS or not es_contable(vid, user_agent):
            return False
        dt = _ahora(ahora)
        fecha, mes = dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m")
        expira = int(dt.timestamp()) + 2 * 86_400
        contado = _transaccion([
            {
                "Put": {
                    "TableName": _table(),
                    "Item": {
                        "pk": {"S": f"dedup#{fecha}#{vid}#{TIPOS[tipo]}#{trabajo_id}"},
                        "sk": {"S": "-"},
                        "expira": {"N": str(expira)},
                    },
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            },
            _cap(ip, fecha, expira),
        ])
        if not contado:
            return False
        for periodo in (mes, "total"):
            _sumar(f"rank#{tipo}#{periodo}", f"t#{trabajo_id}", extra_id=trabajo_id)
        _sumar("mensual", f"{mes}#{tipo}")
        return True
    except Exception:  # noqa: BLE001
        logger.exception("metricas_error tipo=%s trabajo=%s", tipo, trabajo_id)
        return False


def registrar_visita(
    vid: Optional[str], ip: str, user_agent: Optional[str], ahora: Optional[float] = None
) -> bool:
    """Cuenta una visita (sesión) y, si es la primera del mes, un usuario mensual."""
    try:
        if not es_contable(vid, user_agent):
            return False
        dt = _ahora(ahora)
        fecha, mes = dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m")
        if not _transaccion([_cap(ip, fecha, int(dt.timestamp()) + 2 * 86_400)]):
            return False
        _sumar("mensual", f"{mes}#visitas")
        nuevo = _transaccion([
            {
                "Put": {
                    "TableName": _table(),
                    "Item": {
                        "pk": {"S": f"visitante#{mes}#{vid}"},
                        "sk": {"S": "-"},
                        # Se conserva hasta que termine el mes (+ margen).
                        "expira": {"N": str(int(dt.timestamp()) + 40 * 86_400)},
                    },
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            }
        ])
        if nuevo:
            _sumar("mensual", f"{mes}#usuarios")
        return True
    except Exception:  # noqa: BLE001
        logger.exception("metricas_error tipo=visita")
        return False


# ── Lectura ──────────────────────────────────────────────────────────────────
def ranking(tipo: str, periodo: str, top: int = TOP) -> List[Dict[str, int]]:
    """Top de trabajos por vistas o descargas: [{'id', 'total'}] de mayor a menor."""
    res = _ddb().query(
        TableName=_table(),
        IndexName="por_n",
        KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": {"S": f"rank#{tipo}#{periodo}"}},
        ScanIndexForward=False,
        Limit=top,
    )
    return [
        {"id": int(i["sk"]["S"].split("#", 1)[1]), "total": int(i["n"]["N"])}
        for i in res.get("Items", [])
    ]


def _meses(hasta: str, cantidad: int) -> List[str]:
    y, m = map(int, hasta.split("-"))
    out = []
    for _ in range(cantidad):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return list(reversed(out))


def serie_mensual(mes: str, meses: int = MESES_HISTORICO) -> List[Dict[str, Any]]:
    """Usuarios, visitas, vistas y descargas de los últimos `meses` meses (incluye vacíos)."""
    lista = _meses(mes, meses)
    res = _ddb().query(
        TableName=_table(),
        KeyConditionExpression="pk = :pk AND sk BETWEEN :desde AND :hasta",
        ExpressionAttributeValues={
            ":pk": {"S": "mensual"},
            ":desde": {"S": f"{lista[0]}#"},
            ":hasta": {"S": f"{lista[-1]}#~"},
        },
    )
    datos = {m: {"mes": m, "usuarios": 0, "visitas": 0, "vistas": 0, "descargas": 0} for m in lista}
    for i in res.get("Items", []):
        m, metrica = i["sk"]["S"].split("#", 1)
        if m in datos and metrica in datos[m]:
            datos[m][metrica] = int(i["n"]["N"])
    return [datos[m] for m in lista]


def conteos(trabajo_id: int) -> Dict[str, int]:
    """Vistas y descargas totales de un trabajo."""
    keys = [
        {"pk": {"S": f"rank#{tipo}#total"}, "sk": {"S": f"t#{trabajo_id}"}} for tipo in TIPOS
    ]
    res = _ddb().batch_get_item(RequestItems={_table(): {"Keys": keys}})
    out = {tipo: 0 for tipo in TIPOS}
    for i in res.get("Responses", {}).get(_table(), []):
        out[i["pk"]["S"].split("#")[1]] = int(i["n"]["N"])
    return out
