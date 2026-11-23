"""ToolsStack: the two Lambda functions behind the AgentCore Gateway.

One container image (DuckDB and the ``pa_agent`` package, linux/arm64), two functions:

* ``tools``: the seven read tools of SPEC section 6. Its role may read only the ``warehouse/``
  prefix of the data bucket.
* ``record``: ``record_decision``. Its role may ``PutItem`` on ``pa_audit`` (no update, no
  delete: append-only by IAM) and ``UpdateItem`` on ``pa_cases``. Nothing else.

Neither role can call Bedrock, read the other's data, or touch the other table. Each function
logs to its own log group (one month of retention), and ``record``'s log group carries the
metric filter that counts code-guard blocks.

Graviton (arm64) is about 20% cheaper per GB-second than x86 and builds natively on an Apple
Silicon laptop.
"""

from __future__ import annotations

from typing import Any

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from constructs import Construct

from stacks.common import DOCKER_CONTEXT, METRIC_NAMESPACE, TOOLS_DOCKERFILE, WAREHOUSE_PREFIX

HANDLERS = "pa_agent.runtime.tool_lambdas"


def _code(handler: str) -> lambda_.DockerImageCode:
    return lambda_.DockerImageCode.from_image_asset(
        DOCKER_CONTEXT,
        file=TOOLS_DOCKERFILE,
        platform=ecr_assets.Platform.LINUX_ARM64,
        cmd=[f"{HANDLERS}.{handler}"],
    )


class ToolsStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        data_bucket: s3.IBucket,
        cases_table: dynamodb.ITable,
        audit_table: dynamodb.ITable,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        def log_group(construct_id: str) -> logs.LogGroup:
            return logs.LogGroup(
                self,
                construct_id,
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=RemovalPolicy.DESTROY,
            )

        self.tools_fn = lambda_.DockerImageFunction(
            self,
            "ToolsFunction",
            description="PA agent read tools (SPEC 6) over the case warehouse in DuckDB",
            code=_code("tools_handler"),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=1024,
            # Cold start copies the warehouse from S3; warm calls take milliseconds.
            timeout=Duration.seconds(30),
            environment={"PA_DATA_BUCKET": data_bucket.bucket_name},
            log_group=log_group("ToolsLogs"),
        )
        data_bucket.grant_read(self.tools_fn, f"{WAREHOUSE_PREFIX}*")

        record_logs = log_group("RecordLogs")
        self.record_fn = lambda_.DockerImageFunction(
            self,
            "RecordFunction",
            description="record_decision: code guard, append-only audit, case update",
            code=_code("record_handler"),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=512,
            timeout=Duration.seconds(15),
            environment={
                "PA_TABLE_CASES": cases_table.table_name,
                "PA_TABLE_AUDIT": audit_table.table_name,
            },
            log_group=record_logs,
        )
        # Least privilege, spelled out instead of grant_write_data (which includes delete).
        audit_table.grant(self.record_fn, "dynamodb:PutItem")
        cases_table.grant(self.record_fn, "dynamodb:UpdateItem")

        # The code guard refused a record_decision call (log-only mode lets these reach it).
        logs.MetricFilter(
            self,
            "CodeGuardBlocks",
            log_group=record_logs,
            filter_pattern=logs.FilterPattern.string_value("$.event", "=", "policy_blocked"),
            metric_namespace=METRIC_NAMESPACE,
            metric_name="CodeGuardBlocks",
            metric_value="1",
        )

        CfnOutput(self, "ToolsFunctionName", value=self.tools_fn.function_name)
        CfnOutput(self, "RecordFunctionName", value=self.record_fn.function_name)
