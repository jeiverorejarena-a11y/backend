"""Tests de métricas de uso (metricas.py + rutas /metricas, /abrir, conteo de vistas).

DynamoDB falsa en memoria con la semántica que usa metricas.py: transacciones
condicionales, ADD, Query por pk (tabla e índice por_n) y BatchGetItem.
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
    DOCS_BUCKET="bucket-docs", DESCARGAS_TABLE="descargas", METRICAS_TABLE="metricas",
    EVENTOS_POR_IP_DIA="1000",
)

import db  # noqa: E402
import handler  # noqa: E402
import limites  # noqa: E402
import metricas  # noqa: E402
import storage  # noqa: E402

VID = "3f2b8c1e-4a5d-4e6f-8a7b-1c2d3e4f5a6b"
VID2 = "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0"
T0 = 1796137200.0  # 2026-12-01 10:00 hora Colombia


class _Cancelled(Exception):
    def __init__(self, reasons):
        super().__init__("TransactionCanceledException")
        self.response = {"Error": {"Code": "TransactionCanceledException"}, "CancellationReasons": reasons}


class FakeDynamo:
    def __init__(self):
        self.items = {}
        self.lock = threading.Lock()

    @staticmethod
    def _key(k):
        return (k["pk"]["S"], k["sk"]["S"])

    def _ok(self, op, item):
        cond = op.get("ConditionExpression")
        vals = op.get("ExpressionAttributeValues", {})
        if not cond:
            return True
        if cond == "attribute_not_exists(pk)":
            return item is None
        if cond.startswith("attribute_not_exists(n)"):
            return item is None or int(item["n"]["N"]) < int(vals[":tope"]["N"])
        raise AssertionError(cond)

    def _apply_update(self, key, op):
        cur = self.items.get(key, {"pk": {"S": key[0]}, "sk": {"S": key[1]}})
        vals = op["ExpressionAttributeValues"]
        cur["n"] = {"N": str(int(cur.get("n", {"N": "0"})["N"]) + int(vals[":uno"]["N"]))}
        if ":expira" in vals:
            cur["expira"] = vals[":expira"]
        if ":id" in vals:
            cur["trabajo_id"] = vals[":id"]
        self.items[key] = cur

    def transact_write_items(self, TransactItems):
        with self.lock:
            reasons, ok = [], True
            for t in TransactItems:
                op = t.get("Put") or t.get("Update")
                key = self._key(op.get("Item") or op.get("Key"))
                good = self._ok(op, self.items.get(key))
                ok &= good
                reasons.append({"Code": "None" if good else "ConditionalCheckFailed"})
            if not ok:
                raise _Cancelled(reasons)
            for t in TransactItems:
                if "Put" in t:
                    it = t["Put"]["Item"]
                    self.items[self._key(it)] = dict(it)
                else:
                    self._apply_update(self._key(t["Update"]["Key"]), t["Update"])

    def update_item(self, TableName, Key, UpdateExpression, ExpressionAttributeValues):
        with self.lock:
            self._apply_update(self._key(Key), {"ExpressionAttributeValues": ExpressionAttributeValues})

    def query(self, TableName, KeyConditionExpression, ExpressionAttributeValues,
              IndexName=None, ScanIndexForward=True, Limit=None):
        pk = ExpressionAttributeValues[":pk"]["S"]
        rows = [v for (p, _), v in self.items.items() if p == pk]
        if IndexName == "por_n":
            rows = [r for r in rows if "n" in r]
            rows.sort(key=lambda r: int(r["n"]["N"]), reverse=not ScanIndexForward)
        else:
            desde = ExpressionAttributeValues[":desde"]["S"]
            hasta = ExpressionAttributeValues[":hasta"]["S"]
            rows = sorted((r for r in rows if desde <= r["sk"]["S"] <= hasta), key=lambda r: r["sk"]["S"])
        return {"Items": rows[:Limit] if Limit else rows}

    def batch_get_item(self, RequestItems):
        (table, req), = RequestItems.items()
        found = [self.items[self._key(k)] for k in req["Keys"] if self._key(k) in self.items]
        return {"Responses": {table: found}}


class MetricasTest(unittest.TestCase):
    def setUp(self):
        self.ddb = FakeDynamo()
        metricas._client = self.ddb

    def n(self, pk, sk):
        it = self.ddb.items.get((pk, sk))
        return int(it["n"]["N"]) if it else 0

    def test_vista_cuenta_mes_total_y_serie(self):
        self.assertTrue(metricas.registrar_evento("vistas", 7, VID, "1.1.1.1", UA, ahora=T0))
        self.assertEqual(self.n("rank#vistas#2026-12", "t#7"), 1)
        self.assertEqual(self.n("rank#vistas#total", "t#7"), 1)
        self.assertEqual(self.n("mensual", "2026-12#vistas"), 1)

    def test_misma_persona_mismo_dia_cuenta_una_vez(self):
        for s in range(5):
            metricas.registrar_evento("vistas", 7, VID, "1.1.1.1", UA, ahora=T0 + s)
        self.assertEqual(self.n("rank#vistas#total", "t#7"), 1)
        # Al día siguiente vuelve a contar.
        metricas.registrar_evento("vistas", 7, VID, "1.1.1.1", UA, ahora=T0 + 86_400)
        self.assertEqual(self.n("rank#vistas#total", "t#7"), 2)

    def test_vista_y_descarga_se_cuentan_por_separado(self):
        metricas.registrar_evento("vistas", 7, VID, "1.1.1.1", UA, ahora=T0)
        metricas.registrar_evento("descargas", 7, VID, "1.1.1.1", UA, ahora=T0)
        self.assertEqual(self.n("rank#vistas#total", "t#7"), 1)
        self.assertEqual(self.n("rank#descargas#total", "t#7"), 1)

    def test_bots_y_ids_invalidos_no_cuentan(self):
        casos = [
            (VID, "Mozilla/5.0 (compatible; Googlebot/2.1)"),
            (VID, "python-requests/2.32"),
            (VID, None),
            ("no-es-uuid", UA),
            (None, UA),
        ]
        for vid, ua in casos:
            self.assertFalse(metricas.registrar_evento("vistas", 7, vid, "1.1.1.1", ua, ahora=T0), (vid, ua))
        self.assertEqual(self.ddb.items, {})

    def test_tope_por_ip(self):
        os.environ["EVENTOS_POR_IP_DIA"] = "3"
        try:
            for i in range(5):
                metricas.registrar_evento("vistas", 100 + i, VID, "6.6.6.6", UA, ahora=T0)
            self.assertEqual(self.n("mensual", "2026-12#vistas"), 3)
        finally:
            os.environ["EVENTOS_POR_IP_DIA"] = "1000"

    def test_usuarios_mensuales_unicos_y_visitas(self):
        for _ in range(3):
            metricas.registrar_visita(VID, "1.1.1.1", UA, ahora=T0)
        metricas.registrar_visita(VID2, "1.1.1.1", UA, ahora=T0)  # misma IP (campus), otro navegador
        self.assertEqual(self.n("mensual", "2026-12#usuarios"), 2)
        self.assertEqual(self.n("mensual", "2026-12#visitas"), 4)
        # El mes siguiente el mismo visitante vuelve a contar como usuario de ese mes.
        metricas.registrar_visita(VID, "1.1.1.1", UA, ahora=T0 + 31 * 86_400)
        self.assertEqual(self.n("mensual", "2027-01#usuarios"), 1)

    def test_ranking_top_ordenado(self):
        for i, veces in enumerate([3, 9, 1, 5]):
            for d in range(veces):  # cada día cuenta una vez por visitante
                metricas.registrar_evento("vistas", 10 + i, VID, "1.1.1.1", UA, ahora=T0 + d * 86_400)
        top = metricas.ranking("vistas", "total", top=3)
        self.assertEqual([r["id"] for r in top], [11, 13, 10])
        self.assertEqual(top[0]["total"], 9)

    def test_serie_mensual_rellena_meses_vacios(self):
        metricas.registrar_visita(VID, "1.1.1.1", UA, ahora=T0)
        serie = metricas.serie_mensual("2026-12")
        self.assertEqual(len(serie), 12)
        self.assertEqual(serie[0]["mes"], "2026-01")
        self.assertEqual(serie[-1], {"mes": "2026-12", "usuarios": 1, "visitas": 1, "vistas": 0, "descargas": 0})

    def test_error_de_dynamo_no_rompe(self):
        metricas._client = mock.Mock(transact_write_items=mock.Mock(side_effect=RuntimeError("caido")))
        self.assertFalse(metricas.registrar_evento("vistas", 7, VID, "1.1.1.1", UA, ahora=T0))
        self.assertFalse(metricas.registrar_visita(VID, "1.1.1.1", UA, ahora=T0))


class RutasMetricasTest(unittest.TestCase):
    def setUp(self):
        self.ddb = FakeDynamo()
        metricas._client = self.ddb
        limites._client = mock.Mock()
        self.rds = mock.Mock()
        db._client = self.rds
        storage._client = mock.Mock(generate_presigned_url=mock.Mock(return_value="https://s3/x"))

    def _event(self, resource, method="GET", path=None, qs=None, body=None, ua=UA):
        return {
            "httpMethod": method,
            "resource": resource,
            "headers": {"origin": "http://localhost:5173", "User-Agent": ua},
            "pathParameters": path,
            "queryStringParameters": qs,
            "body": body,
            "requestContext": {"identity": {"sourceIp": "1.1.1.1"}},
        }

    def _rds(self, rows):
        self.rds.execute_statement.return_value = {"formattedRecords": json.dumps(rows)}

    def test_ficha_cuenta_vista_y_devuelve_contadores(self):
        self._rds([{"id": 7, "titulo": "T", "archivo_s3_key": None, "link_drive": None}])
        res = handler.handler(self._event("/trabajos/{id}", path={"id": "7"}, qs={"v": VID}), None)
        body = json.loads(res["body"])
        self.assertEqual(body["metricas"], {"vistas": 1, "descargas": 0})
        self.assertIn("private", res["headers"]["Cache-Control"])

    def test_abrir_drive_redirige_y_cuenta_descarga(self):
        self._rds([{"link_drive": "https://drive.google.com/file/d/abc/view?usp%3Dsharing"}])
        res = handler.handler(self._event("/trabajos/{id}/abrir", path={"id": "7"}, qs={"v": VID}), None)
        self.assertEqual(res["statusCode"], 302)
        self.assertEqual(res["headers"]["Location"], "https://drive.google.com/file/d/abc/view?usp=sharing")
        self.assertEqual(metricas.conteos(7)["descargas"], 1)

    def test_abrir_sin_drive_404(self):
        self._rds([{"link_drive": None}])
        res = handler.handler(self._event("/trabajos/{id}/abrir", path={"id": "7"}), None)
        self.assertEqual(res["statusCode"], 404)

    def test_descarga_s3_cuenta(self):
        self._rds([{"titulo": "T", "archivo_s3_key": "trabajos/2026/12/" + "a" * 32 + ".pdf"}])
        res = handler.handler(self._event("/trabajos/{id}/descarga", path={"id": "3136"}, qs={"v": VID}), None)
        self.assertEqual(res["statusCode"], 200)
        self.assertEqual(metricas.conteos(3136)["descargas"], 1)

    def test_visita_text_plain_204(self):
        res = handler.handler(self._event("/metricas/visita", "POST", body=json.dumps({"v": VID})), None)
        self.assertEqual(res["statusCode"], 204)
        self.assertEqual(metricas.serie_mensual(metricas.mes_actual())[-1]["usuarios"], 1)
        # Cuerpo inválido: se ignora sin error.
        res = handler.handler(self._event("/metricas/visita", "POST", body="{{"), None)
        self.assertEqual(res["statusCode"], 204)

    def test_metricas_rankings_con_titulos(self):
        ahora = None
        metricas.registrar_evento("vistas", 7, VID, "1.1.1.1", UA, ahora=ahora)
        metricas.registrar_evento("vistas", 8, VID, "1.1.1.1", UA, ahora=ahora)
        metricas.registrar_evento("vistas", 8, VID2, "1.1.1.1", UA, ahora=ahora)
        metricas.registrar_evento("descargas", 8, VID, "1.1.1.1", UA, ahora=ahora)
        self._rds([{"id": 7, "titulo": "SIETE"}, {"id": 8, "titulo": "OCHO"}])
        res = handler.handler(self._event("/metricas"), None)
        body = json.loads(res["body"])
        self.assertEqual(res["statusCode"], 200)
        self.assertEqual([t["titulo"] for t in body["mas_consultados"]["mes"]], ["OCHO", "SIETE"])
        self.assertEqual(body["mas_consultados"]["total"][0]["total"], 2)
        self.assertEqual(body["mas_descargados"]["mes"][0]["id"], 8)
        self.assertEqual(len(body["serie"]), 12)
        self.assertEqual(body["actual"]["vistas"], 3)
        # Una sola consulta a Aurora para los títulos, parametrizada.
        sql = self.rds.execute_statement.call_args.kwargs["sql"]
        self.assertIn("IN (:i0, :i1)", sql)

    def test_metricas_sin_datos_no_consulta_aurora(self):
        body = json.loads(handler.handler(self._event("/metricas"), None)["body"])
        self.assertEqual(body["mas_consultados"], {"mes": [], "total": []})
        self.rds.execute_statement.assert_not_called()


if __name__ == "__main__":
    unittest.main()
