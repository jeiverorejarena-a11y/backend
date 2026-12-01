"""Tests del ApiStack de consulta_documentos (CDK assertions).

Ejecutar desde la raíz del repo:
    python -m unittest discover -s tests -v
"""
import json
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import aws_cdk as cdk  # noqa: E402
from aws_cdk.assertions import Match, Template  # noqa: E402

from stacks.api_stack import ApiStack  # noqa: E402

ENV = cdk.Environment(account="041391475423", region="us-east-2")


def _synth():
    cfg = yaml.safe_load((ROOT / "configs" / "api.yaml").read_text(encoding="utf-8"))
    app = cdk.App()
    stack = ApiStack(app, "TestConsultaApi", env_name="prod", config=cfg, env=ENV)
    return app, Template.from_stack(stack)


class ConsultaApiStackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.t = _synth()
        cls.body = next(
            r["Properties"]["Body"]
            for r in cls.t.to_json()["Resources"].values()
            if r["Type"] == "AWS::ApiGateway::RestApi"
        )

    def test_hello_is_public(self):
        self.assertNotIn("security", self.body["paths"]["/hello"]["get"])
        self.assertNotIn("securitySchemes", self.body.get("components", {}))

    def test_no_cognito_dependency(self):
        params = self.t.find_parameters(
            "*", {"Default": "/unipaz/prod/repositorio/cognito/user-pool-arn"}
        )
        self.assertEqual(params, {})

    def test_gateway_responses_have_cors(self):
        gr = self.body["x-amazon-apigateway-gateway-responses"]
        for key in ("DEFAULT_4XX", "DEFAULT_5XX"):
            self.assertIn(
                "gatewayresponse.header.Access-Control-Allow-Origin",
                gr[key]["responseParameters"],
            )

    def test_all_routes_public_with_preflight(self):
        for path in ("/hello", "/trabajos", "/trabajos/{id}", "/trabajos/{id}/descarga", "/filtros", "/estadisticas"):
            self.assertIn(path, self.body["paths"], path)
            self.assertNotIn("security", self.body["paths"][path]["get"], path)
            self.assertIn("options", self.body["paths"][path], path)
            integ = self.body["paths"][path]["get"]["x-amazon-apigateway-integration"]
            self.assertEqual(integ["type"], "aws_proxy")

    def test_only_get_methods_except_visit_beacon(self):
        for path, ops in self.body["paths"].items():
            permitidos = {"post", "options"} if path == "/metricas/visita" else {"get", "options"}
            self.assertEqual(set(ops) - permitidos, set(), path)

    def test_stage_throttling(self):
        self.t.has_resource_properties(
            "AWS::ApiGateway::Stage",
            {
                "StageName": "prod",
                "MethodSettings": Match.array_with(
                    [Match.object_like({"ThrottlingRateLimit": 20, "ThrottlingBurstLimit": 40})]
                ),
            },
        )

    def test_lambda_python_arm(self):
        self.t.has_resource_properties(
            "AWS::Lambda::Function",
            {
                "FunctionName": "prod-Unipaz-Consulta-Api",
                "Runtime": "python3.12",
                "Architectures": ["arm64"],
            },
        )

    def test_lambda_s3_read_only_on_pdf_prefix(self):
        policies = json.dumps(self.t.find_resources("AWS::IAM::Policy"))
        self.assertIn('"s3:GetObject"', policies)
        self.assertIn("/trabajos/*", policies)
        for forbidden in ("s3:PutObject", "s3:DeleteObject", '"s3:*"', "BatchExecuteStatement"):
            self.assertNotIn(forbidden, policies)

    def test_reads_docs_bucket_from_ssm(self):
        params = self.t.find_parameters(
            "*", {"Default": "/unipaz/prod/repositorio/documentos/bucket-name"}
        )
        self.assertEqual(len(params), 1)

    def test_descargas_table_ttl_on_demand(self):
        self.t.has_resource_properties(
            "AWS::DynamoDB::Table",
            {
                "TableName": "prod-unipaz-repositorio-descargas",
                "BillingMode": "PAY_PER_REQUEST",
                "TimeToLiveSpecification": {"AttributeName": "expira", "Enabled": True},
                "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}],
            },
        )

    def test_lambda_only_writes_descargas_table(self):
        policies = json.dumps(self.t.find_resources("AWS::IAM::Policy"))
        self.assertIn("dynamodb:PutItem", policies)
        self.assertIn("dynamodb:UpdateItem", policies)
        for forbidden in ("dynamodb:DeleteItem", "dynamodb:Scan", '"dynamodb:*"'):
            self.assertNotIn(forbidden, policies)

    def test_lambda_env_limits(self):
        fn = next(
            r for r in self.t.find_resources("AWS::Lambda::Function").values()
            if r["Properties"].get("FunctionName") == "prod-Unipaz-Consulta-Api"
        )
        env = fn["Properties"]["Environment"]["Variables"]
        self.assertEqual(env["MISMO_ARCHIVO_SEGUNDOS"], "60")
        self.assertEqual(env["DESCARGAS_POR_IP_DIA"], "20")
        self.assertEqual(env["DESCARGAS_GLOBAL_DIA"], "2000")
        self.assertIn("DESCARGAS_TABLE", env)

    def test_global_limit_alarm_emails(self):
        self.t.has_resource_properties(
            "AWS::Logs::MetricFilter",
            {"FilterPattern": "limite_global_alcanzado"},
        )
        self.t.has_resource_properties(
            "AWS::CloudWatch::Alarm",
            {
                "AlarmName": "prod-Unipaz-Descargas-LimiteGlobal",
                "MetricName": "LimiteGlobalDescargas",
                "Threshold": 1,
                "TreatMissingData": "notBreaching",
            },
        )
        self.t.has_resource_properties(
            "AWS::SNS::Subscription",
            {"Protocol": "email", "Endpoint": "jeiver.orejarena@unipaz.edu.co"},
        )

    def test_metricas_table_with_ranking_index(self):
        self.t.has_resource_properties(
            "AWS::DynamoDB::Table",
            {
                "TableName": "prod-unipaz-repositorio-metricas",
                "BillingMode": "PAY_PER_REQUEST",
                "TimeToLiveSpecification": {"AttributeName": "expira", "Enabled": True},
                "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
                "GlobalSecondaryIndexes": [
                    Match.object_like(
                        {
                            "IndexName": "por_n",
                            "KeySchema": [
                                {"AttributeName": "pk", "KeyType": "HASH"},
                                {"AttributeName": "n", "KeyType": "RANGE"},
                            ],
                        }
                    )
                ],
            },
        )
        self.t.has_resource("AWS::DynamoDB::Table", {"DeletionPolicy": "Retain"})

    def test_metricas_routes_public(self):
        self.assertEqual(set(self.body["paths"]["/metricas"]), {"get", "options"})
        self.assertEqual(set(self.body["paths"]["/metricas/visita"]), {"post", "options"})
        self.assertEqual(set(self.body["paths"]["/trabajos/{id}/abrir"]), {"get", "options"})
        for path in ("/metricas", "/metricas/visita", "/trabajos/{id}/abrir"):
            for op in self.body["paths"][path].values():
                self.assertNotIn("security", op)

    def test_download_route_is_public_get(self):
        ops = self.body["paths"]["/trabajos/{id}/descarga"]
        self.assertEqual(set(ops), {"get", "options"})
        self.assertNotIn("security", ops["get"])

    def test_reads_database_from_ssm(self):
        for name in (
            "/unipaz/prod/repositorio/database/cluster-arn",
            "/unipaz/prod/repositorio/database/master-secret-arn",
            "/unipaz/prod/repositorio/database/db-name",
        ):
            self.assertEqual(len(self.t.find_parameters("*", {"Default": name})), 1, name)

    def test_publishes_url(self):
        self.t.has_resource_properties(
            "AWS::SSM::Parameter", {"Name": "/unipaz/prod/repositorio/api-consulta/url"}
        )

    def test_no_context_lookups(self):
        manifest = json.loads(
            (Path(self.app.synth().directory) / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual([m["key"] for m in manifest.get("missing", [])], [])


if __name__ == "__main__":
    unittest.main()
