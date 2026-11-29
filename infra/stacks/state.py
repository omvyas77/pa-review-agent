"""StateStack: the two DynamoDB tables of SPEC section 9.

* ``pa_cases``: one item per case, updated as the case moves (RECEIVED -> ... -> a decision).
  The GSI ``status-created_at`` feeds the clinician review queue (Phase 6).
* ``pa_audit``: append-only events, keyed by case and ``<timestamp>#<event id>``. Append-only is
  enforced by IAM, not by convention: writers get ``dynamodb:PutItem`` on this table and nothing
  else (see ToolsStack), and each put is conditional so it can't overwrite an event.

Both are on-demand (no idle cost), encrypted with an AWS-managed key, and keep point-in-time
recovery (35 days of restore points), so even a buggy writer can be rolled back.

A third, tiny table (Phase 6, owner decision 2026-11-23), ``pa_counters``, holds the API's daily
caps: one item per cap and day, incremented atomically, deleted by DynamoDB's TTL two days
later. It has no point-in-time recovery: losing a day's count only resets a cap.

Deleted with the stack because all data is synthetic; a production deployment would retain the
audit table and turn on deletion protection.
"""

from __future__ import annotations

from typing import Any

from aws_cdk import CfnOutput, RemovalPolicy, Stack
from aws_cdk import aws_dynamodb as dynamodb
from constructs import Construct

from pa_agent.config import Settings

STRING = dynamodb.AttributeType.STRING


def _table(scope: Construct, construct_id: str, name: str, sort_key: str | None) -> dynamodb.Table:
    return dynamodb.Table(
        scope,
        construct_id,
        table_name=name,
        partition_key=dynamodb.Attribute(name="case_id", type=STRING),
        sort_key=None if sort_key is None else dynamodb.Attribute(name=sort_key, type=STRING),
        billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
        encryption=dynamodb.TableEncryption.AWS_MANAGED,
        point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
            point_in_time_recovery_enabled=True
        ),
        removal_policy=RemovalPolicy.DESTROY,
    )


class StateStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        # The settings' defaults, not the environment: a local PA_TABLE_* must not rename tables.
        cases_name = Settings.model_fields["pa_table_cases"].default
        audit_name = Settings.model_fields["pa_table_audit"].default
        self.cases = _table(self, "Cases", cases_name, sort_key=None)
        self.cases.add_global_secondary_index(
            index_name="status-created_at",
            partition_key=dynamodb.Attribute(name="status", type=STRING),
            sort_key=dynamodb.Attribute(name="created_at", type=STRING),
        )
        self.audit = _table(self, "Audit", audit_name, sort_key="ts_event")
        self.counters = dynamodb.Table(
            self,
            "Counters",
            table_name=Settings.model_fields["pa_table_counters"].default,
            partition_key=dynamodb.Attribute(name="counter_id", type=STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            time_to_live_attribute="expires_at",
            removal_policy=RemovalPolicy.DESTROY,
        )
        CfnOutput(self, "CasesTable", value=self.cases.table_name)
        CfnOutput(self, "AuditTable", value=self.audit.table_name)
        CfnOutput(self, "CountersTable", value=self.counters.table_name)
