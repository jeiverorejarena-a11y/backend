"""Acceso a Aurora PostgreSQL vía RDS Data API (HTTPS, sin VPC ni driver).

Config por variables de entorno: CLUSTER_ARN, SECRET_ARN, DB_NAME.
Las filas se devuelven como dicts (formatRecordsAs=JSON).
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Mapping, Optional

import boto3

_client: Optional[Any] = None


class DatabaseResumingError(Exception):
    """Aurora Serverless v2 está saliendo de auto-pause; reintentar en segundos."""


def _rds_data():
    global _client
    if _client is None:
        _client = boto3.client("rds-data")
    return _client


def _param(name: str, value: Any) -> Dict[str, Any]:
    if value is None:
        return {"name": name, "value": {"isNull": True}}
    if isinstance(value, bool):
        return {"name": name, "value": {"booleanValue": value}}
    if isinstance(value, int):
        return {"name": name, "value": {"longValue": value}}
    return {"name": name, "value": {"stringValue": str(value)}}


def query(sql: str, params: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """Ejecuta una sentencia parametrizada (:nombre) y devuelve las filas como dicts."""
    try:
        result = _rds_data().execute_statement(
            resourceArn=os.environ["CLUSTER_ARN"],
            secretArn=os.environ["SECRET_ARN"],
            database=os.environ["DB_NAME"],
            sql=sql,
            parameters=[_param(k, v) for k, v in (params or {}).items()],
            formatRecordsAs="JSON",
        )
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "DatabaseResumingException":
            raise DatabaseResumingError() from exc
        raise
    return json.loads(result.get("formattedRecords") or "[]")


def ping() -> Dict[str, str]:
    """Consulta mínima para validar la conexión: base, hora del servidor y versión."""
    row = query("SELECT current_database() AS name, now()::text AS server_time, version() AS version")[0]
    return {"name": row["name"], "server_time": row["server_time"], "version": row["version"]}
