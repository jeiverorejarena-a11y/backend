"""API Stack — consulta_documentos (REST API OpenAPI-driven, PÚBLICA).

Crea la Lambda `api` (búsqueda, ficha, filtros y estadísticas sobre Aurora por
Data API; /hello como health check) y la API REST a partir de
`api/openapi.yaml` (SpecRestApi), sin authorizer, con CORS y throttling a nivel
de stage.

Consume por SSM: cluster ARN / secret ARN / nombre de base (database).
Publica la URL de la API en SSM.
"""
from pathlib import Path
from typing import Any, Dict

import yaml
from aws_cdk import (
    CfnOutput,
    Duration,
    Stack,
    Tags,
    aws_apigateway as apigw,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_sns as sns,
    aws_sns_subscriptions as subs,
    aws_ssm as ssm,
)
from constructs import Construct

from configs.env_resolver import is_prod, prefixed_name, removal_config, ssm_param_name

COMPONENT = "api-consulta"
LAMBDA_DIR = Path(__file__).resolve().parent.parent / "source" / "lambda" / "api"


class ApiStack(Stack):
    """Lambda api + REST API pública desde OpenAPI + throttling."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        env_name: str,
        config: dict,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        api_cfg = config["api"]
        desc_cfg = config["descargas"]
        cors_origins = api_cfg["cors_allow_origins"]
        throttling = api_cfg["throttling"]

        # ── Valores desde SSM (repo database) ──────────────────────────────
        cluster_arn = ssm.StringParameter.value_for_string_parameter(
            self, ssm_param_name(env_name, "database", "cluster-arn")
        )
        secret_arn = ssm.StringParameter.value_for_string_parameter(
            self, ssm_param_name(env_name, "database", "master-secret-arn")
        )
        db_name = ssm.StringParameter.value_for_string_parameter(
            self, ssm_param_name(env_name, "database", "db-name")
        )
        # Bucket de PDFs (lo crea el stack de carga_documentos).
        docs_bucket = ssm.StringParameter.value_for_string_parameter(
            self, ssm_param_name(env_name, "documentos", "bucket-name")
        )

        # ── Límites de descarga (DynamoDB, registros que expiran solos) ────
        descargas_table = dynamodb.Table(
            self,
            "DescargasTable",
            table_name=prefixed_name(env_name, "unipaz-repositorio-descargas"),
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expira",
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=removal_config(env_name),
        )

        # ── Métricas de uso (contadores agregados; sin datos personales) ────
        metricas_table = dynamodb.Table(
            self,
            "MetricasTable",
            table_name=prefixed_name(env_name, "unipaz-repositorio-metricas"),
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expira",
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            # Histórico de métricas: se conserva (y con PITR en prod).
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=is_prod(env_name)
            ),
            removal_policy=removal_config(env_name),
        )
        # Rankings: dentro de cada pk (p. ej. rank#vistas#2026-12), ordenados por n.
        metricas_table.add_global_secondary_index(
            index_name="por_n",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="n", type=dynamodb.AttributeType.NUMBER),
            projection_type=dynamodb.ProjectionType.KEYS_ONLY,
        )

        # ── Lambda api (todas las rutas públicas) ──────────────────────────
        fn_name = prefixed_name(env_name, "Unipaz-Consulta-Api")
        log_group = logs.LogGroup(
            self,
            "ApiFnLogs",
            log_group_name=f"/aws/lambda/{fn_name}",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=removal_config(env_name),
        )
        fn = lambda_.Function(
            self,
            "ApiFn",
            function_name=fn_name,
            description="API pública consulta_documentos (trabajos, filtros, estadísticas)",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                str(LAMBDA_DIR),
                exclude=["__pycache__", "*.pyc", "test_*.py"],
            ),
            timeout=Duration.seconds(int(api_cfg["timeout_seconds"])),
            memory_size=int(api_cfg["memory_mb"]),
            log_group=log_group,
            environment={
                "CLUSTER_ARN": cluster_arn,
                "SECRET_ARN": secret_arn,
                "DB_NAME": db_name,
                "CORS_ORIGINS": ",".join(cors_origins),
                "DOCS_BUCKET": docs_bucket,
                "DESCARGAS_TABLE": descargas_table.table_name,
                "MISMO_ARCHIVO_SEGUNDOS": str(int(desc_cfg["mismo_archivo_segundos"])),
                "DESCARGAS_POR_IP_DIA": str(int(desc_cfg["por_ip_dia"])),
                "DESCARGAS_GLOBAL_DIA": str(int(desc_cfg["global_dia"])),
                "METRICAS_TABLE": metricas_table.table_name,
                "EVENTOS_POR_IP_DIA": str(int(config["metricas"]["eventos_por_ip_dia"])),
            },
        )
        # Métricas: escribir contadores y leer rankings/series. Sin borrado ni Scan.
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:GetItem",
                    "dynamodb:BatchGetItem",
                    "dynamodb:Query",
                ],
                resources=[metricas_table.table_arn, f"{metricas_table.table_arn}/index/por_n"],
            )
        )
        # Solo escribir registros de límites (TransactWriteItems usa Put/Update).
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["dynamodb:PutItem", "dynamodb:UpdateItem"],
                resources=[descargas_table.table_arn],
            )
        )

        # ── Alerta: tope global de descargas alcanzado ─────────────────────
        alertas = sns.Topic(
            self,
            "AlertasTopic",
            topic_name=prefixed_name(env_name, "unipaz-repositorio-alertas"),
            display_name="Repositorio UNIPAZ - alertas",
        )
        if desc_cfg.get("alert_email"):
            alertas.add_subscription(subs.EmailSubscription(desc_cfg["alert_email"]))
        log_group.add_metric_filter(
            "LimiteGlobalFilter",
            metric_namespace="Unipaz/Repositorio",
            metric_name="LimiteGlobalDescargas",
            filter_pattern=logs.FilterPattern.literal("limite_global_alcanzado"),
            metric_value="1",
        )
        alarma = cloudwatch.Alarm(
            self,
            "LimiteGlobalAlarm",
            alarm_name=prefixed_name(env_name, "Unipaz-Descargas-LimiteGlobal"),
            alarm_description=(
                "Se alcanzó el tope diario global de descargas de PDF: las descargas "
                "quedan suspendidas hasta la medianoche (hora Colombia). Revisar si es un ataque."
            ),
            metric=cloudwatch.Metric(
                namespace="Unipaz/Repositorio",
                metric_name="LimiteGlobalDescargas",
                statistic="Sum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        alarma.add_alarm_action(cw_actions.SnsAction(alertas))

        # IAM: Data API sobre el cluster + lectura del secreto.
        # TODO: cuando exista un usuario de solo lectura (database/secrets),
        # usar su secreto aquí en lugar del master.
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["rds-data:ExecuteStatement"],
                resources=[cluster_arn],
            )
        )
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue"],
                resources=[secret_arn],
            )
        )
        # IAM: solo lectura de los PDF (firma de la URL temporal de descarga).
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["s3:GetObject"],
                resources=[f"arn:{self.partition}:s3:::{docs_bucket}/trabajos/*"],
            )
        )

        # ── REST API desde la spec OpenAPI ─────────────────────────────────
        api = apigw.SpecRestApi(
            self,
            "RestApi",
            rest_api_name=prefixed_name(env_name, "Unipaz-Consulta-Api"),
            api_definition=apigw.ApiDefinition.from_inline(
                self._load_openapi(region=self.region, lambda_arn=fn.function_arn)
            ),
            # Evita crear el AWS::ApiGateway::Account (singleton de la cuenta).
            cloud_watch_role=False,
            deploy_options=apigw.StageOptions(
                stage_name=env_name,
                throttling_rate_limit=float(throttling["rate_limit"]),
                throttling_burst_limit=int(throttling["burst_limit"]),
            ),
        )

        fn.add_permission(
            "ApiGatewayInvoke",
            principal=iam.ServicePrincipal("apigateway.amazonaws.com"),
            source_arn=api.arn_for_execute_api(),
        )

        # ── Publicar URL de la API en SSM ──────────────────────────────────
        ssm.StringParameter(
            self,
            "ApiUrlParam",
            parameter_name=ssm_param_name(env_name, COMPONENT, "url"),
            string_value=api.url,
        )

        Tags.of(self).add("component", COMPONENT)
        CfnOutput(self, "ApiUrl", value=api.url)

    def _load_openapi(self, region: str, lambda_arn: str) -> Dict[str, Any]:
        """Carga api/openapi.yaml y resuelve los placeholders ${...}."""
        spec_path = Path(__file__).resolve().parent.parent / "api" / "openapi.yaml"
        raw = spec_path.read_text(encoding="utf-8")
        raw = raw.replace("${region}", region)
        raw = raw.replace("${lambda_arn}", lambda_arn)
        return yaml.safe_load(raw)
