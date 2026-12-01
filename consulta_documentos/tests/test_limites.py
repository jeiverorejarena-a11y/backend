"""Tests de los límites anti-abuso de descargas (limites.py + ruta /descarga).

Usa una DynamoDB falsa en memoria que evalúa las condiciones de forma atómica
(con un lock), suficiente para probar la lógica y la concurrencia sin AWS.
"""
import json
import os
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

LAMBDA_DIR = Path(__file__).resolve().parent.parent / "source" / "lambda" / "api"
sys.path.insert(0, str(LAMBDA_DIR))
sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *_a, **_k: None))
_botocore = types.ModuleType("botocore")
_botocore_config = types.ModuleType("botocore.config")
_botocore_config.Config = lambda **_k: None
sys.modules.setdefault("botocore", _botocore)
sys.modules.setdefault("botocore.config", _botocore_config)
os.environ.update(
    CLUSTER_ARN="arn:cluster", SECRET_ARN="arn:secret", DB_NAME="testdb",
    DOCS_BUCKET="bucket-docs", DESCARGAS_TABLE="descargas",
    MISMO_ARCHIVO_SEGUNDOS="60", DESCARGAS_POR_IP_DIA="20", DESCARGAS_GLOBAL_DIA="2000",
)

import db  # noqa: E402
import handler  # noqa: E402
import limites  # noqa: E402
import storage  # noqa: E402

KEY = "trabajos/2026/12/" + "a" * 32 + ".pdf"
# 2026-12-01 10:00 hora Colombia (15:00 UTC)
T0 = 1796137200.0


class _Cancelled(Exception):
    def __init__(self, reasons):
        super().__init__("TransactionCanceledException")
        self.response = {
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": reasons,
        }


class FakeDynamo:
    """Implementa solo lo que usa limites.py: Put/Update condicionales en transacción."""

    def __init__(self):
        self.items = {}
        self.lock = threading.Lock()

    @staticmethod
    def _n(v):
        return int(v["N"])

    def _check(self, op, item):
        cond = op["ConditionExpression"]
        vals = op.get("ExpressionAttributeValues", {})
        if cond.startswith("attribute_not_exists(pk)"):
            return item is None or self._n(item["expira"]) < self._n(vals[":ahora"])
        if cond.startswith("attribute_not_exists(n)"):
            return item is None or self._n(item["n"]) < self._n(vals[":limite"])
        raise AssertionError(cond)

    def transact_write_items(self, TransactItems):
        with self.lock:
            reasons, ok = [], True
            for t in TransactItems:
                op = t.get("Put") or t.get("Update")
                pk = (op.get("Item") or op.get("Key"))["pk"]["S"]
                item = self.items.get(pk)
                if self._check(op, item):
                    reasons.append({"Code": "None"})
                else:
                    ok = False
                    r = {"Code": "ConditionalCheckFailed"}
                    if op.get("ReturnValuesOnConditionCheckFailure") == "ALL_OLD" and item:
                        r["Item"] = item
                    reasons.append(r)
            if not ok:
                raise _Cancelled(reasons)
            for t in TransactItems:
                if "Put" in t:
                    it = t["Put"]["Item"]
                    self.items[it["pk"]["S"]] = dict(it)
                else:
                    u = t["Update"]
                    pk = u["Key"]["pk"]["S"]
                    cur = self.items.get(pk, {"pk": {"S": pk}, "n": {"N": "0"}})
                    cur["n"] = {"N": str(self._n(cur["n"]) + 1)}
                    cur["expira"] = u["ExpressionAttributeValues"][":expira"]
                    self.items[pk] = cur


class LimitesTest(unittest.TestCase):
    def setUp(self):
        self.ddb = FakeDynamo()
        limites._client = self.ddb

    def test_mismo_archivo_una_vez_por_minuto(self):
        limites.registrar_descarga("1.1.1.1", 7, ahora=T0)
        with self.assertRaises(limites.LimiteExcedido) as ctx:
            limites.registrar_descarga("1.1.1.1", 7, ahora=T0 + 15)
        self.assertEqual(ctx.exception.codigo, "DESCARGA_REPETIDA")
        self.assertEqual(ctx.exception.retry_after, 45)
        self.assertIn("45 segundos", str(ctx.exception))
        # Pasado el minuto vuelve a poder (aunque el TTL aún no haya borrado el registro).
        limites.registrar_descarga("1.1.1.1", 7, ahora=T0 + 61)

    def test_otro_usuario_u_otro_archivo_no_se_bloquean(self):
        limites.registrar_descarga("1.1.1.1", 7, ahora=T0)
        limites.registrar_descarga("2.2.2.2", 7, ahora=T0 + 1)  # otra IP, mismo archivo
        limites.registrar_descarga("1.1.1.1", 8, ahora=T0 + 2)  # misma IP, otro archivo

    def test_rechazo_no_consume_cuota(self):
        limites.registrar_descarga("1.1.1.1", 7, ahora=T0)
        for s in range(1, 10):
            with self.assertRaises(limites.LimiteExcedido):
                limites.registrar_descarga("1.1.1.1", 7, ahora=T0 + s)
        self.assertEqual(self.ddb.items["ip#1.1.1.1#d#2026-12-01"]["n"]["N"], "1")
        self.assertEqual(self.ddb.items["global#d#2026-12-01"]["n"]["N"], "1")

    def test_limite_diario_por_ip(self):
        for i in range(20):
            limites.registrar_descarga("1.1.1.1", 100 + i, ahora=T0 + i)
        with self.assertRaises(limites.LimiteExcedido) as ctx:
            limites.registrar_descarga("1.1.1.1", 999, ahora=T0 + 30)
        self.assertEqual(ctx.exception.codigo, "LIMITE_DIARIO")
        # retry_after = segundos hasta la medianoche de Colombia (14 h desde las 10:00)
        self.assertEqual(ctx.exception.retry_after, 14 * 3600 - 30)
        # Otra IP sí puede.
        limites.registrar_descarga("2.2.2.2", 999, ahora=T0 + 31)

    def test_nuevo_dia_reinicia_contadores(self):
        for i in range(20):
            limites.registrar_descarga("1.1.1.1", 100 + i, ahora=T0 + i)
        limites.registrar_descarga("1.1.1.1", 999, ahora=T0 + 15 * 3600)  # 01:00 del día siguiente

    def test_tope_global_y_log_de_alerta(self):
        os.environ["DESCARGAS_GLOBAL_DIA"] = "3"
        try:
            for i in range(3):
                limites.registrar_descarga(f"10.0.0.{i}", 7, ahora=T0)
            with self.assertLogs(level="ERROR") as logs, self.assertRaises(limites.LimiteExcedido) as ctx:
                limites.registrar_descarga("10.0.0.99", 7, ahora=T0)
            self.assertEqual(ctx.exception.codigo, "DESCARGAS_SUSPENDIDAS")
            self.assertTrue(any("limite_global_alcanzado" in m for m in logs.output))
        finally:
            os.environ["DESCARGAS_GLOBAL_DIA"] = "2000"

    def test_peticiones_simultaneas_solo_una_pasa(self):
        resultados, barrera = [], threading.Barrier(50)

        def intento():
            barrera.wait()
            try:
                limites.registrar_descarga("6.6.6.6", 7, ahora=T0)
                resultados.append("ok")
            except limites.LimiteExcedido:
                resultados.append("bloqueado")

        hilos = [threading.Thread(target=intento) for _ in range(50)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join()
        self.assertEqual(resultados.count("ok"), 1)
        self.assertEqual(resultados.count("bloqueado"), 49)

    def test_conflicto_simultaneo_se_reintenta(self):
        """DynamoDB real cancela con TransactionConflict si dos transacciones chocan."""
        real = self.ddb.transact_write_items
        llamadas = {"n": 0}

        def con_conflicto(TransactItems):
            llamadas["n"] += 1
            if llamadas["n"] == 1:
                raise _Cancelled([{"Code": "TransactionConflict"}, {"Code": "None"}, {"Code": "None"}])
            return real(TransactItems=TransactItems)

        self.ddb.transact_write_items = con_conflicto
        with mock.patch.object(limites.time, "sleep"):
            limites.registrar_descarga("1.1.1.1", 7, ahora=T0)  # pasa en el reintento
        self.assertEqual(llamadas["n"], 2)

    def test_conflicto_persistente_429_no_500(self):
        def siempre_conflicto(TransactItems):
            raise _Cancelled([{"Code": "TransactionConflict"}, {"Code": "None"}, {"Code": "None"}])

        self.ddb.transact_write_items = siempre_conflicto
        with mock.patch.object(limites.time, "sleep"), self.assertRaises(limites.LimiteExcedido) as ctx:
            limites.registrar_descarga("1.1.1.1", 7, ahora=T0)
        self.assertEqual(ctx.exception.codigo, "DEMASIADAS_SOLICITUDES")

    def test_otros_errores_de_dynamo_se_propagan(self):
        err = Exception("boom")
        err.response = {"Error": {"Code": "ProvisionedThroughputExceededException"}}
        limites._client = mock.Mock(transact_write_items=mock.Mock(side_effect=err))
        with self.assertRaises(Exception) as ctx:
            limites.registrar_descarga("1.1.1.1", 7, ahora=T0)
        self.assertNotIsInstance(ctx.exception, limites.LimiteExcedido)


class RutaDescargaTest(unittest.TestCase):
    def setUp(self):
        self.rds = mock.Mock()
        db._client = self.rds
        self.s3 = mock.Mock()
        self.s3.generate_presigned_url.return_value = "https://s3/firmada"
        storage._client = self.s3
        limites._client = FakeDynamo()
        self.rds.execute_statement.return_value = {
            "formattedRecords": json.dumps([{"titulo": "T", "archivo_s3_key": KEY}])
        }

    def _event(self, ip):
        return {
            "httpMethod": "GET",
            "resource": "/trabajos/{id}/descarga",
            "headers": {"origin": "http://localhost:5173", "X-Forwarded-For": "9.9.9.9"},
            "pathParameters": {"id": "3136"},
            "requestContext": {"identity": {"sourceIp": ip}},
        }

    def test_segunda_descarga_429_con_retry_after(self):
        primero = handler.handler(self._event("5.5.5.5"), None)
        self.assertEqual(primero["statusCode"], 200)
        self.assertEqual(json.loads(primero["body"])["expires_in"], 10)

        segundo = handler.handler(self._event("5.5.5.5"), None)
        self.assertEqual(segundo["statusCode"], 429)
        err = json.loads(segundo["body"])["error"]
        self.assertEqual(err["code"], "DESCARGA_REPETIDA")
        self.assertGreater(err["retry_after"], 0)
        self.assertEqual(segundo["headers"]["Retry-After"], str(err["retry_after"]))
        self.assertIn("Access-Control-Allow-Origin", segundo["headers"])
        self.assertEqual(self.s3.generate_presigned_url.call_count, 1)

    def test_usa_ip_real_no_x_forwarded_for(self):
        handler.handler(self._event("5.5.5.5"), None)
        # Falsificar X-Forwarded-For no evita el límite: la IP real es la misma.
        self.assertEqual(handler.handler(self._event("5.5.5.5"), None)["statusCode"], 429)
        self.assertIn("ip#5.5.5.5#t#3136", limites._client.items)

    def test_trabajo_sin_pdf_no_consume_cuota(self):
        self.rds.execute_statement.return_value = {"formattedRecords": "[]"}
        self.assertEqual(handler.handler(self._event("5.5.5.5"), None)["statusCode"], 404)
        self.assertEqual(limites._client.items, {})


if __name__ == "__main__":
    unittest.main()
