"""Tests de la Lambda api (carga_documentos).

Ejecutar desde backend/carga_documentos:
    python -m unittest discover -s tests -v

boto3/botocore se stubean en sys.modules: no hace falta instalarlos ni tener
credenciales AWS. Data API y S3 son Mocks.
"""
import io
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
    CLUSTER_ARN="arn:cluster", SECRET_ARN="arn:secret", DB_NAME="testdb",
    DOCS_BUCKET="bucket-docs", MAX_PDF_MB="50",
)

import carga  # noqa: E402
import db  # noqa: E402
import handler  # noqa: E402
import storage  # noqa: E402

KEY = "trabajos/2026/05/" + "a" * 32 + ".pdf"
CLAIMS = {"email": "cdi@unipaz.edu.co", "sub": "user-123"}


class _ClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _event(resource, method="GET", body=None):
    return {
        "httpMethod": method,
        "resource": resource,
        "headers": {"origin": "http://localhost:5173"},
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": CLAIMS}},
    }


def _records(rows):
    return {"formattedRecords": json.dumps(rows)}


def _body(res):
    return json.loads(res["body"])


def _valid_form(**over):
    form = {
        "escuela": "ESCUELA DE INGENIERÍAS",
        "programa": "INGENIERÍA INFORMÁTICA",
        "titulo": "  Sistema de   gestión documental para el CDI  ",
        "autores": ["Ana Pérez", " Luis Gómez ", "María Ruiz", ""],
        "anio": 2025,
        "resumen": "R" * 60,
        "palabras_clave": "repositorio, gestión documental; AWS, repositorio",
        "s3_key": KEY,
    }
    form.update(over)
    return form


class BaseTest(unittest.TestCase):
    def setUp(self):
        self.rds = mock.Mock()
        self.s3 = mock.Mock()
        db._client = self.rds
        storage._client = self.s3
        self.s3.head_object.return_value = {"ContentLength": 1234}
        self.s3.get_object.return_value = {"Body": io.BytesIO(b"%PDF-")}

    def sql_calls(self):
        return [c.kwargs["sql"] for c in self.rds.execute_statement.call_args_list]

    def params_of(self, call_index):
        call = self.rds.execute_statement.call_args_list[call_index]
        return {p["name"]: next(iter(p["value"].values())) for p in call.kwargs["parameters"]}


class CrearTrabajoTest(BaseTest):
    def test_crea_trabajo_normalizado(self):
        self.rds.execute_statement.side_effect = [
            _records([{"ok": 1}]),  # escuela/programa existe
            _records([{"id": 3122, "codigo": "T63", "nivel": "PREGRADO", "creado_en": "2026-05-01"}]),
        ]
        res = handler.handler(_event("/trabajos", "POST", _valid_form()), None)

        self.assertEqual(res["statusCode"], 201, res["body"])
        self.assertEqual(_body(res)["id"], 3122)
        p = self.params_of(1)
        self.assertEqual(p["titulo"], "SISTEMA DE GESTIÓN DOCUMENTAL PARA EL CDI")
        self.assertEqual(p["autor"], "ANA PÉREZ, LUIS GÓMEZ Y MARÍA RUIZ")
        self.assertEqual(p["palabras_clave"], "repositorio, gestión documental, AWS")
        self.assertEqual(p["nivel"], "PREGRADO")
        self.assertEqual(p["anio"], 2025)
        self.assertEqual(p["s3_key"], KEY)
        self.assertEqual(p["creado_por"], "cdi@unipaz.edu.co")
        insert = self.sql_calls()[1]
        self.assertIn("INSERT INTO unipaz_repositorio.trabajos_grado", insert)
        self.assertNotIn("SISTEMA", insert)  # valores siempre parametrizados
        self.s3.get_object.assert_called_once_with(Bucket="bucket-docs", Key=KEY, Range="bytes=0-4")

    def test_posgrado_por_escuela(self):
        self.assertEqual(carga.nivel_de("ESCUELA DE POSGRADOS"), "POSGRADO")
        self.assertEqual(carga.nivel_de("ESCUELA DE CIENCIAS"), "PREGRADO")

    def test_unir_autores(self):
        self.assertEqual(carga.unir_autores(["A"]), "A")
        self.assertEqual(carga.unir_autores(["A", "B"]), "A Y B")
        self.assertEqual(carga.unir_autores(["A", "B", "C"]), "A, B Y C")

    def test_campos_invalidos_422_con_detalle(self):
        form = _valid_form(titulo="corto", autores=[], anio=1800, resumen="x",
                           palabras_clave="", s3_key="../otro.pdf", escuela="")
        res = handler.handler(_event("/trabajos", "POST", form), None)
        self.assertEqual(res["statusCode"], 422)
        fields = _body(res)["error"]["fields"]
        for f in ("escuela", "titulo", "autores", "anio", "resumen", "palabras_clave", "archivo"):
            self.assertIn(f, fields)
        self.rds.execute_statement.assert_not_called()

    def test_programa_de_otra_escuela_422(self):
        self.rds.execute_statement.return_value = _records([])
        res = handler.handler(_event("/trabajos", "POST", _valid_form()), None)
        self.assertEqual(res["statusCode"], 422)
        self.assertIn("programa", _body(res)["error"]["fields"])

    def test_archivo_que_no_es_pdf_422(self):
        self.rds.execute_statement.return_value = _records([{"ok": 1}])
        self.s3.get_object.return_value = {"Body": io.BytesIO(b"MZ\x90\x00\x03")}
        res = handler.handler(_event("/trabajos", "POST", _valid_form()), None)
        self.assertEqual(res["statusCode"], 422)
        self.assertIn("archivo", _body(res)["error"]["fields"])
        self.assertEqual(len(self.sql_calls()), 1)  # no se insertó

    def test_pdf_no_subido_422(self):
        self.rds.execute_statement.return_value = _records([{"ok": 1}])
        self.s3.head_object.side_effect = _ClientError("404")
        res = handler.handler(_event("/trabajos", "POST", _valid_form()), None)
        self.assertEqual(res["statusCode"], 422)

    def test_pdf_duplicado_409(self):
        self.rds.execute_statement.side_effect = [
            _records([{"ok": 1}]),
            Exception('duplicate key value violates unique constraint "trabajos_grado_archivo_s3_key"'),
        ]
        res = handler.handler(_event("/trabajos", "POST", _valid_form()), None)
        self.assertEqual(res["statusCode"], 409)

    def test_cuerpo_no_json_400(self):
        ev = _event("/trabajos", "POST")
        ev["body"] = "no-json"
        self.assertEqual(handler.handler(ev, None)["statusCode"], 400)


class UploadUrlTest(BaseTest):
    def test_post_prefirmado_con_limites(self):
        self.s3.generate_presigned_post.return_value = {"url": "https://s3/x", "fields": {"key": "k"}}
        res = handler.handler(
            _event("/trabajos/upload-url", "POST", {"nombre_archivo": "tesis.PDF", "tamano_bytes": 2048}),
            None,
        )
        self.assertEqual(res["statusCode"], 200)
        body = _body(res)
        self.assertRegex(body["s3_key"], storage.KEY_RE)
        kwargs = self.s3.generate_presigned_post.call_args.kwargs
        self.assertEqual(kwargs["Bucket"], "bucket-docs")
        self.assertIn(["content-length-range", 1, 50 * 1024 * 1024], kwargs["Conditions"])
        self.assertIn({"Content-Type": "application/pdf"}, kwargs["Conditions"])
        self.assertEqual(kwargs["Fields"]["x-amz-meta-subido-por"], "user-123")

    def test_rechaza_no_pdf_y_tamano(self):
        for body in (
            {"nombre_archivo": "virus.exe", "tamano_bytes": 10},
            {"nombre_archivo": "a.pdf", "tamano_bytes": 51 * 1024 * 1024},
            {"nombre_archivo": "a.pdf", "tamano_bytes": 0},
            {"nombre_archivo": "a.pdf"},
        ):
            res = handler.handler(_event("/trabajos/upload-url", "POST", body), None)
            self.assertEqual(res["statusCode"], 400, body)
        self.s3.generate_presigned_post.assert_not_called()


class LecturaTest(BaseTest):
    def test_catalogo_agrupa_programas(self):
        self.rds.execute_statement.return_value = _records([
            {"escuela": "E1", "programa": "P1"},
            {"escuela": "E1", "programa": "P2"},
            {"escuela": "E2", "programa": "P3"},
        ])
        body = _body(handler.handler(_event("/catalogo"), None))
        self.assertEqual(body["escuelas"][0], {"nombre": "E1", "programas": ["P1", "P2"]})
        self.assertEqual(body["max_pdf_mb"], 50)

    def test_recientes_con_url_temporal_sin_clave(self):
        self.rds.execute_statement.return_value = _records(
            [{"id": 1, "titulo": "T", "archivo_s3_key": KEY}]
        )
        self.s3.generate_presigned_url.return_value = "https://s3/firmada"
        body = _body(handler.handler(_event("/trabajos"), None))
        self.assertEqual(body["items"][0]["pdf_url"], "https://s3/firmada")
        self.assertNotIn("archivo_s3_key", body["items"][0])

    def test_database_resuming_503(self):
        self.rds.execute_statement.side_effect = _ClientError("DatabaseResumingException")
        self.assertEqual(handler.handler(_event("/catalogo"), None)["statusCode"], 503)

    def test_error_inesperado_500_sin_detalles(self):
        self.rds.execute_statement.side_effect = _ClientError("BadRequestException")
        res = handler.handler(_event("/catalogo"), None)
        self.assertEqual(res["statusCode"], 500)
        self.assertNotIn("BadRequestException", res["body"])

    def test_preflight_sin_base(self):
        res = handler.handler(_event("/trabajos", "OPTIONS"), None)
        self.assertEqual(res["statusCode"], 200)
        self.assertIn("POST", res["headers"]["Access-Control-Allow-Methods"])
        self.rds.execute_statement.assert_not_called()

    def test_ruta_desconocida_404(self):
        self.assertEqual(handler.handler(_event("/x", "DELETE"), None)["statusCode"], 404)


if __name__ == "__main__":
    unittest.main()
