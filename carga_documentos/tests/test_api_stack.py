"""Tests del ApiStack de carga_documentos (CDK assertions).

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
    stack = ApiStack(app, "TestCargaApi", env_name="prod", config=cfg, env=ENV)
    return app, Template.from_stack(stack)


class CargaApiStackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.t = _synth()
        cls.body = next(
            r["Properties"]["Body"]
            for r in cls.t.to_json()["Resources"].values()
            if r["Type"] == "AWS::ApiGateway::RestApi"
        )

    def test_every_route_requires_cognito(self):
        scheme = self.body["components"]["securitySchemes"]["CognitoAuth"]
        self.assertEqual(scheme["x-amazon-apigateway-authtype"], "cognito_user_pools")
        expected = {
            "/hello": {"get"},
            "/catalogo": {"get"},
            "/trabajos/upload-url": {"post"},
            "/trabajos": {"get", "post"},
        }
        for path, methods in expected.items():
            ops = self.body["paths"][path]
            self.assertEqual(set(ops) - {"options"}, methods, path)
            for m in methods:
                self.assertEqual(ops[m]["security"], [{"CognitoAuth": []}], f"{m} {path}")

    def test_preflight_has_no_auth(self):
        for path, ops in self.body["paths"].items():
            self.assertNotIn("security", ops["options"], path)

    def test_bucket_private_encrypted_ssl(self):
        self.t.has_resource_properties(
            "AWS::S3::Bucket",
            {
                "BucketName": "prod-unipaz-repositorio-documentos-041391475423",
                "PublicAccessBlockConfiguration": {
                    "BlockPublicAcls": True,
                    "BlockPublicPolicy": True,
                    "IgnorePublicAcls": True,
                    "RestrictPublicBuckets": True,
                },
                "BucketEncryption": Match.object_like({}),
                "VersioningConfiguration": {"Status": "Enabled"},
                "CorsConfiguration": {
                    "CorsRules": [
                        Match.object_like(
                            {
                                "AllowedMethods": ["POST"],
                                "AllowedOrigins": [
                                    "https://d1t9mcia31luca.cloudfront.net",
                                    "http://localhost:5173",
                                ],
                            }
                        )
                    ]
                },
            },
        )
        self.t.has_resource("AWS::S3::Bucket", {"DeletionPolicy": "Retain"})
        policy = json.dumps(self.t.find_resources("AWS::S3::BucketPolicy"))
        self.assertIn("aws:SecureTransport", policy)

    def test_lambda_s3_access_limited_to_prefix_without_delete(self):
        policies = json.dumps(self.t.find_resources("AWS::IAM::Policy"))
        self.assertIn('"s3:PutObject"', policies)
        self.assertIn("/trabajos/*", policies)
        self.assertNotIn("s3:DeleteObject", policies)
        self.assertNotIn('"s3:*"', policies)

    def test_lambda_env_has_bucket(self):
        fn = next(
            r for r in self.t.find_resources("AWS::Lambda::Function").values()
            if r["Properties"].get("FunctionName") == "prod-Unipaz-Carga-Api"
        )
        env = fn["Properties"]["Environment"]["Variables"]
        self.assertIn("DOCS_BUCKET", env)
        self.assertEqual(env["MAX_PDF_MB"], "50")

    def test_publishes_bucket_name(self):
        self.t.has_resource_properties(
            "AWS::SSM::Parameter",
            {"Name": "/unipaz/prod/repositorio/documentos/bucket-name"},
        )

    def test_gateway_responses_have_cors(self):
        gr = self.body["x-amazon-apigateway-gateway-responses"]
        for key in ("DEFAULT_4XX", "DEFAULT_5XX"):
            self.assertIn(
                "gatewayresponse.header.Access-Control-Allow-Origin",
                gr[key]["responseParameters"],
            )

    def test_stage_throttling(self):
        self.t.has_resource_properties(
            "AWS::ApiGateway::Stage",
            {
                "StageName": "prod",
                "MethodSettings": Match.array_with(
                    [Match.object_like({"ThrottlingRateLimit": 5, "ThrottlingBurstLimit": 10})]
                ),
            },
        )

    def test_lambda_python_arm(self):
        self.t.has_resource_properties(
            "AWS::Lambda::Function",
            {
                "FunctionName": "prod-Unipaz-Carga-Api",
                "Runtime": "python3.12",
                "Architectures": ["arm64"],
                "Handler": "handler.handler",
            },
        )

    def test_reads_cognito_and_database_from_ssm(self):
        for name in (
            "/unipaz/prod/repositorio/cognito/user-pool-arn",
            "/unipaz/prod/repositorio/database/cluster-arn",
            "/unipaz/prod/repositorio/database/master-secret-arn",
            "/unipaz/prod/repositorio/database/db-name",
        ):
            self.assertEqual(len(self.t.find_parameters("*", {"Default": name})), 1, name)

    def test_publishes_url(self):
        self.t.has_resource_properties(
            "AWS::SSM::Parameter", {"Name": "/unipaz/prod/repositorio/api-carga/url"}
        )

    def test_no_context_lookups(self):
        manifest = json.loads(
            (Path(self.app.synth().directory) / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual([m["key"] for m in manifest.get("missing", [])], [])


if __name__ == "__main__":
    unittest.main()
