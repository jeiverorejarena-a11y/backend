"""Tests de la Lambda api (consulta_documentos).

Ejecutar desde backend/consulta_documentos:
    python -m unittest discover -s tests -v

boto3 se stubea en sys.modules, así que no hace falta instalarlo ni tener
credenciales AWS. El cliente de Data API es un Mock.
"""
import json
import os
import sys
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
    CLUSTER_ARN="arn:cluster", SECRET_ARN="arn:secret", DB_NAME="testdb", DOCS_BUCKET="bucket-docs"
)

import db  # noqa: E402
import handler  # noqa: E402
import limites  # noqa: E402
import metricas  # noqa: E402
import storage  # noqa: E402
import trabajos  # noqa: E402

os.environ.setdefault("DESCARGAS_TABLE", "descargas")
os.environ.setdefault("METRICAS_TABLE", "metricas")
KEY = "trabajos/2026/12/" + "a" * 32 + ".pdf"
DRIVE = "https://drive.google.com/file/d/1iHlsBtJVPyIDZPuQJqZyJEvFPv6gvEY9/view?usp%3Dsharing"


class _ClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _event(resource, method="GET", qs=None, path=None):
    return {
        "httpMethod": method,
        "resource": resource,
        "headers": {"origin": "http://localhost:5173"},
        "queryStringParameters": qs,
        "pathParameters": path,
    }


def _records(rows):
    return {"formattedRecords": json.dumps(rows)}


def _body(res):
    return json.loads(res["body"])


class BaseTest(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        db._client = self.client
        self.s3 = mock.Mock()
        storage._client = self.s3
        # Límites siempre permiten (se prueban aparte en test_limites.py).
        limites._client = mock.Mock()
        # Métricas sin datos (se prueban aparte en test_metricas.py).
        metricas._client = mock.Mock(batch_get_item=mock.Mock(return_value={"Responses": {}}))

    def last_sql(self):
        return self.client.execute_statement.call_args.kwargs["sql"]

    def last_params(self):
        return {
            p["name"]: next(iter(p["value"].values()))
            for p in self.client.execute_statement.call_args.kwargs["parameters"]
        }


class ListarTest(BaseTest):
    def test_lista_paginada_sin_columnas_de_archivo(self):
        self.client.execute_statement.return_value = _records(
            [{"id": 7, "titulo": "T", "autor": "A", "anio": 2020, "total": 23}]
        )
        res = handler.handler(_event("/trabajos", qs={"page": "2", "page_size": "10"}), None)

        self.assertEqual(res["statusCode"], 200)
        body = _body(res)
        self.assertEqual(body["total"], 23)
        self.assertEqual(body["total_pages"], 3)
        self.assertEqual(body["items"][0], {"id": 7, "titulo": "T", "autor": "A", "anio": 2020})
        self.assertEqual(self.last_params()["offset"], 10)
        sql = self.last_sql()
        self.assertIn("AS tiene_documento", sql)
        # Las columnas de archivo solo se usan para calcular tiene_documento, no se devuelven.
        columnas = sql.replace(trabajos.TIENE_DOCUMENTO, "")
        self.assertNotIn("link_drive", columnas)
        self.assertNotIn("archivo_s3_key", columnas)
        self.assertNotIn("abstract", sql)
        self.assertNotIn("keywords", sql)

    def test_busqueda_y_filtros_parametrizados(self):
        self.client.execute_statement.return_value = _records([{"id": 1, "total": 1}])
        handler.handler(
            _event("/trabajos", qs={
                "q": 'agua "calidad del agua" 50%',
                "escuela": "ESCUELA DE INGENIERÍAS",
                "anio": "2021",
            }),
            None,
        )
        params = self.last_params()
        self.assertEqual(params["t0"], "agua")
        self.assertEqual(params["t1"], "calidad del agua")
        self.assertEqual(params["t2"], "50\\%")
        self.assertEqual(params["escuela"], "ESCUELA DE INGENIERÍAS")
        self.assertEqual(params["anio"], 2021)
        sql = self.last_sql()
        self.assertIn("f_unaccent(lower(:t0))", sql)
        self.assertNotIn("agua", sql)  # el texto nunca se interpola en el SQL

    def test_pagina_vacia_consulta_total(self):
        self.client.execute_statement.side_effect = [_records([]), _records([{"n": 5}])]
        body = _body(handler.handler(_event("/trabajos", qs={"page": "9"}), None))
        self.assertEqual(body["items"], [])
        self.assertEqual(body["total"], 5)

    def test_parametros_invalidos_400(self):
        for qs in ({"page": "x"}, {"page_size": "500"}, {"anio": "abc"}, {"q": "a" * 201}):
            res = handler.handler(_event("/trabajos", qs=qs), None)
            self.assertEqual(res["statusCode"], 400, qs)
            self.assertEqual(_body(res)["error"]["code"], "BAD_REQUEST")
        self.client.execute_statement.assert_not_called()


class ParseTermsTest(unittest.TestCase):
    def test_frases_y_palabras(self):
        self.assertEqual(
            trabajos.parse_terms('"plan de negocios" citricos a'),
            ["plan de negocios", "citricos"],
        )

    def test_maximo_de_terminos(self):
        self.assertEqual(len(trabajos.parse_terms("aa bb cc dd ee ff gg hh")), trabajos.MAX_TERMS)


class DetalleTest(BaseTest):
    def test_detalle_historico_con_enlace_drive_normalizado(self):
        self.client.execute_statement.return_value = _records(
            [{"id": 3, "titulo": "X", "archivo_s3_key": None, "link_drive": DRIVE}]
        )
        res = handler.handler(_event("/trabajos/{id}", path={"id": "3"}), None)
        self.assertEqual(res["statusCode"], 200)
        self.assertEqual(self.last_params()["id"], 3)
        body = _body(res)
        self.assertEqual(body["documento"]["tipo"], "enlace")
        self.assertTrue(body["documento"]["url"].endswith("/view?usp=sharing"))
        self.assertNotIn("link_drive", body)
        self.assertNotIn("archivo_s3_key", body)

    def test_detalle_s3_sin_exponer_clave(self):
        self.client.execute_statement.return_value = _records(
            [{"id": 4, "titulo": "X", "archivo_s3_key": KEY, "link_drive": None}]
        )
        body = _body(handler.handler(_event("/trabajos/{id}", path={"id": "4"}), None))
        self.assertEqual(body["documento"], {"tipo": "descarga"})
        self.assertNotIn(KEY, json.dumps(body))

    def test_enlace_que_no_es_de_google_se_descarta(self):
        for malo in ("https://evil.example.com/x", "javascript:alert(1)", "http://drive.google.com/x"):
            self.client.execute_statement.return_value = _records(
                [{"id": 5, "titulo": "X", "archivo_s3_key": None, "link_drive": malo}]
            )
            body = _body(handler.handler(_event("/trabajos/{id}", path={"id": "5"}), None))
            self.assertIsNone(body["documento"], malo)

    def test_detalle_no_existe_404(self):
        self.client.execute_statement.return_value = _records([])
        res = handler.handler(_event("/trabajos/{id}", path={"id": "99"}), None)
        self.assertEqual(res["statusCode"], 404)

    def test_id_invalido_400(self):
        res = handler.handler(_event("/trabajos/{id}", path={"id": "abc"}), None)
        self.assertEqual(res["statusCode"], 400)


class DescargaTest(BaseTest):
    def test_url_temporal_que_fuerza_descarga(self):
        self.client.execute_statement.return_value = _records(
            [{"titulo": "PRUEBA NÚMERO UNO: Análisis", "archivo_s3_key": KEY}]
        )
        self.s3.generate_presigned_url.return_value = "https://s3/firmada"
        res = handler.handler(_event("/trabajos/{id}/descarga", path={"id": "3136"}), None)

        self.assertEqual(res["statusCode"], 200)
        self.assertEqual(_body(res), {"url": "https://s3/firmada", "expires_in": 10})
        self.assertEqual(res["headers"]["Cache-Control"], "no-store")
        params = self.s3.generate_presigned_url.call_args.kwargs["Params"]
        self.assertEqual(params["Bucket"], "bucket-docs")
        self.assertEqual(params["Key"], KEY)
        self.assertEqual(
            params["ResponseContentDisposition"],
            'attachment; filename="trabajo-3136-prueba-numero-uno-analisis.pdf"',
        )

    def test_sin_pdf_en_s3_404(self):
        self.client.execute_statement.return_value = _records([])
        res = handler.handler(_event("/trabajos/{id}/descarga", path={"id": "1"}), None)
        self.assertEqual(res["statusCode"], 404)
        self.s3.generate_presigned_url.assert_not_called()

    def test_nombre_archivo_sin_titulo(self):
        self.assertEqual(storage.nombre_archivo(7, None), "trabajo-7.pdf")


class FiltrosEstadisticasTest(BaseTest):
    def test_filtros_agrupa_programas_por_escuela(self):
        self.client.execute_statement.side_effect = [
            _records([
                {"escuela": "E1", "programa": "P1", "total": 2},
                {"escuela": "E1", "programa": "P2", "total": 3},
                {"escuela": "E2", "programa": "P3", "total": 1},
            ]),
            _records([{"anio": 2024}, {"anio": 2020}]),
            _records([{"nombre": "PREGRADO", "total": 6}]),
        ]
        body = _body(handler.handler(_event("/filtros"), None))
        self.assertEqual(body["escuelas"][0]["total"], 5)
        self.assertEqual([p["nombre"] for p in body["escuelas"][0]["programas"]], ["P1", "P2"])
        self.assertEqual(body["anios"], [2024, 2020])

    def test_estadisticas(self):
        self.client.execute_statement.side_effect = [
            _records([{"total": 10, "programas": 3, "escuelas": 2, "anio_min": 2001,
                       "anio_max": 2026, "ultimos_30_dias": 1}]),
            _records([{"nombre": "PROG", "escuela": "E1", "total": 4}]),
            _records([{"nombre": "E1", "total": 7}]),
            _records([{"nombre": "PREGRADO", "total": 9}]),
            _records([{"nombre": 2020, "total": 5}]),
        ]
        res = handler.handler(_event("/estadisticas"), None)
        self.assertEqual(res["statusCode"], 200)
        body = _body(res)
        self.assertEqual(body["total"], 10)
        self.assertIn("max-age", res["headers"]["Cache-Control"])
        for key in ("por_escuela", "por_nivel", "por_anio", "por_programa"):
            self.assertIn(key, body)


class ErroresTest(BaseTest):
    def test_database_resuming_503(self):
        self.client.execute_statement.side_effect = _ClientError("DatabaseResumingException")
        res = handler.handler(_event("/trabajos"), None)
        self.assertEqual(res["statusCode"], 503)
        self.assertEqual(_body(res)["error"]["code"], "DATABASE_RESUMING")

    def test_otros_errores_500_sin_detalles(self):
        self.client.execute_statement.side_effect = _ClientError("BadRequestException")
        res = handler.handler(_event("/estadisticas"), None)
        self.assertEqual(res["statusCode"], 500)
        self.assertNotIn("BadRequestException", res["body"])

    def test_ruta_desconocida_404(self):
        self.assertEqual(handler.handler(_event("/nada"), None)["statusCode"], 404)

    def test_preflight_no_toca_la_base(self):
        res = handler.handler(_event("/trabajos", method="OPTIONS"), None)
        self.assertEqual(res["statusCode"], 200)
        self.assertIn("Access-Control-Allow-Origin", res["headers"])
        self.client.execute_statement.assert_not_called()

    def test_hello(self):
        self.client.execute_statement.return_value = _records(
            [{"name": "testdb", "server_time": "t", "version": "PostgreSQL 17"}]
        )
        body = _body(handler.handler(_event("/hello"), None))
        self.assertEqual(body["database"]["name"], "testdb")


if __name__ == "__main__":
    unittest.main()
