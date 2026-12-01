"""Límites anti-abuso para la descarga de PDF desde S3 (cada descarga cuesta).

Tres reglas, evaluadas en UNA transacción atómica de DynamoDB (todo o nada,
así 100 peticiones simultáneas de un script no pueden colarse):

  1. Misma IP + mismo trabajo: 1 descarga cada `MISMO_ARCHIVO_SEGUNDOS` (60 s).
  2. Misma IP: máximo `POR_IP_DIA` descargas al día (20), entre todos los archivos.
  3. Global: máximo `GLOBAL_DIA` descargas al día (2000) entre todos los usuarios.
     Al alcanzarlo se registra `limite_global_alcanzado` (dispara alerta por correo).

El "día" es el calendario de Colombia (UTC-5, sin horario de verano).
Los registros expiran solos (TTL en el atributo `expira`); como DynamoDB borra
los vencidos con retraso, las condiciones también comparan `expira` con la hora.

Config por variables de entorno: DESCARGAS_TABLE, MISMO_ARCHIVO_SEGUNDOS,
DESCARGAS_POR_IP_DIA, DESCARGAS_GLOBAL_DIA.
"""
from __future__ import annotations

import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import boto3

logger = logging.getLogger()

COLOMBIA = timezone(timedelta(hours=-5))
MAX_INTENTOS = 3  # reintentos ante TransactionConflict (peticiones simultáneas)
_client: Optional[Any] = None


class LimiteExcedido(Exception):
    """La descarga no se permite. `codigo` y `retry_after` (segundos) para la respuesta 429."""

    def __init__(self, codigo: str, mensaje: str, retry_after: int):
        super().__init__(mensaje)
        self.codigo = codigo
        self.retry_after = max(1, int(retry_after))


def _ddb():
    global _client
    if _client is None:
        _client = boto3.client("dynamodb")
    return _client


def _cfg(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _fin_del_dia(ahora: float) -> tuple[str, int]:
    """Fecha de hoy en Colombia y epoch de la medianoche siguiente."""
    hoy = datetime.fromtimestamp(ahora, COLOMBIA)
    manana = (hoy + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return hoy.strftime("%Y-%m-%d"), int(manana.timestamp())


def _contador(pk: str, limite: int, expira: int) -> dict:
    """Incrementa un contador diario solo si no ha llegado al límite.

    La fecha va en la clave: cada día empieza un contador nuevo.
    """
    return {
        "Update": {
            "TableName": os.environ["DESCARGAS_TABLE"],
            "Key": {"pk": {"S": pk}},
            "UpdateExpression": "ADD n :uno SET expira = :expira",
            "ConditionExpression": "attribute_not_exists(n) OR n < :limite",
            "ExpressionAttributeValues": {
                ":uno": {"N": "1"},
                ":limite": {"N": str(limite)},
                ":expira": {"N": str(expira)},
            },
        }
    }


def registrar_descarga(ip: str, trabajo_id: int, ahora: Optional[float] = None) -> None:
    """Reserva la descarga o lanza LimiteExcedido. No hace nada parcial."""
    ahora = time.time() if ahora is None else ahora
    now = int(ahora)
    ventana = _cfg("MISMO_ARCHIVO_SEGUNDOS", 60)
    por_ip = _cfg("DESCARGAS_POR_IP_DIA", 20)
    global_dia = _cfg("DESCARGAS_GLOBAL_DIA", 2000)
    fecha, medianoche = _fin_del_dia(ahora)
    # Los contadores diarios viven un día más por si hay desfase de reloj.
    expira_dia = medianoche + 86_400
    table = os.environ["DESCARGAS_TABLE"]

    items = [
        {
            "Put": {
                "TableName": table,
                "Item": {
                    "pk": {"S": f"ip#{ip}#t#{trabajo_id}"},
                    "expira": {"N": str(now + ventana)},
                },
                "ConditionExpression": "attribute_not_exists(pk) OR expira < :ahora",
                "ExpressionAttributeValues": {":ahora": {"N": str(now)}},
                "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
            }
        },
        _contador(f"ip#{ip}#d#{fecha}", por_ip, expira_dia),
        _contador(f"global#d#{fecha}", global_dia, expira_dia),
    ]

    for intento in range(1, MAX_INTENTOS + 1):
        try:
            _ddb().transact_write_items(TransactItems=items)
            return
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code != "TransactionCanceledException":
                raise
            razones = getattr(exc, "response", {}).get("CancellationReasons", [])
            _explicar(razones, now, medianoche, ip, trabajo_id)
            # Sin condición fallida: otra transacción tocó los mismos registros al
            # mismo tiempo (TransactionConflict). Se reintenta con una pausa aleatoria;
            # en el reintento la condición se evalúa con el estado ya confirmado.
            if not any(r.get("Code") == "TransactionConflict" for r in razones):
                raise
            if intento < MAX_INTENTOS:
                time.sleep(random.uniform(0.03, 0.15))

    logger.warning("descarga_conflicto_persistente ip=%s trabajo=%s", ip, trabajo_id)
    raise LimiteExcedido(
        "DEMASIADAS_SOLICITUDES",
        "Hay muchas solicitudes en este momento. Intenta de nuevo en unos segundos.",
        3,
    )


def _explicar(razones: list, now: int, medianoche: int, ip: str, trabajo_id: int) -> None:
    """Convierte el motivo de la cancelación en LimiteExcedido."""
    falla = [r.get("Code") == "ConditionalCheckFailed" for r in razones] + [False] * 3

    if falla[0]:
        item = razones[0].get("Item") or {}
        expira = int(item.get("expira", {}).get("N", now + 60))
        espera = expira - now
        raise LimiteExcedido(
            "DESCARGA_REPETIDA",
            f"Ya descargaste este documento. Podrás descargarlo de nuevo en {max(1, espera)} segundos.",
            espera,
        )
    if falla[1]:
        logger.warning("limite_ip_dia ip=%s trabajo=%s", ip, trabajo_id)
        raise LimiteExcedido(
            "LIMITE_DIARIO",
            "Alcanzaste el límite de descargas por hoy. Podrás descargar más documentos mañana.",
            medianoche - now,
        )
    if falla[2]:
        # Este texto exacto lo vigila una alarma de CloudWatch (alerta por correo).
        logger.error("limite_global_alcanzado ip=%s trabajo=%s", ip, trabajo_id)
        raise LimiteExcedido(
            "DESCARGAS_SUSPENDIDAS",
            "Las descargas están suspendidas temporalmente por alta demanda. Intenta mañana.",
            medianoche - now,
        )
