"""ObservabilityStack: one dashboard, two alarms and a monthly budget.

Metrics come from three places:

* our own JSON log lines, turned into ``PaReviewAgent`` metrics by metric filters in AgentStack
  (cases, outcome mix, latency, cost per case, errors, guardrail interventions, refused records)
  and ToolsStack (code-guard blocks);
* AgentCore's built-in runtime and gateway metrics (invocations, errors, throttles);
* Lambda's built-in metrics for the two tool functions.

Alarms (to an SNS topic that emails the owner; confirm the subscription email once):

* **errors**: any case that ended with an error, or a tool Lambda error, in 5 minutes;
* **policy blocks**: any refused ``record_decision``. The engine never produces a call the
  rules refuse, so a single block means something upstream is wrong.

Budget: $200 a month for the whole account, alerting at 25% ($50), 50% ($100) and 100% ($200)
of actual spend, and when the month's forecast passes $200. The email address comes from the
``budgetEmail`` CDK context (``~/.cdk.json`` or ``-c``), never from the repository.
"""

from __future__ import annotations

from typing import Any

from aws_cdk import Duration, Stack
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_sns as sns
from constructs import Construct

from stacks.common import METRIC_NAMESPACE

BUDGET_USD = 200
ACTUAL_ALERT_PERCENTS = (25, 50, 100)  # $50, $100, $200
FORECAST_ALERT_PERCENT = 100
OUTCOMES = ("APPROVE", "PEND_INFO", "ROUTE_TO_CLINICIAN")
FIVE_MINUTES = Duration.minutes(5)


def custom(name: str, statistic: str = "Sum", **dimensions: str) -> cloudwatch.Metric:
    return cloudwatch.Metric(
        namespace=METRIC_NAMESPACE,
        metric_name=name,
        statistic=statistic,
        period=FIVE_MINUTES,
        dimensions_map=dimensions or None,
    )


class ObservabilityStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        runtime: agentcore.IBedrockAgentRuntime,
        gateway: agentcore.IGateway,
        tools_fn: lambda_.IFunction,
        record_fn: lambda_.IFunction,
        api_fn: lambda_.IFunction,
        runner_fn: lambda_.IFunction,
        budget_email: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        topic = sns.Topic(self, "AlarmTopic", display_name="PA review agent alarms")
        # A fixed construct id: `topic.add_subscription(EmailSubscription(email))` would name
        # the resource after the address, putting it in the logical id that anyone who can read
        # CloudFormation in the account sees (and replacing the subscription if it changes).
        sns.Subscription(
            self,
            "AlarmEmail",
            topic=topic,
            protocol=sns.SubscriptionProtocol.EMAIL,
            endpoint=budget_email,
        )

        errors = cloudwatch.MathExpression(
            label="Case, tool, API and runner errors",
            expression="cases + tools + record + api + runner",
            using_metrics={
                "cases": custom("CaseErrors"),
                "tools": tools_fn.metric_errors(period=FIVE_MINUTES),
                "record": record_fn.metric_errors(period=FIVE_MINUTES),
                "api": api_fn.metric_errors(period=FIVE_MINUTES),
                "runner": runner_fn.metric_errors(period=FIVE_MINUTES),
            },
            period=FIVE_MINUTES,
        )
        blocks = cloudwatch.MathExpression(
            label="Refused record_decision calls",
            expression="gateway + code",
            using_metrics={"gateway": custom("RecordRefused"), "code": custom("CodeGuardBlocks")},
            period=FIVE_MINUTES,
        )
        for construct_id_, metric, description in (
            ("ErrorsAlarm", errors, "A case ended with an error, or a Lambda failed"),
            ("PolicyBlocksAlarm", blocks, "record_decision was refused (Cedar or the code guard)"),
        ):
            alarm = cloudwatch.Alarm(
                self,
                construct_id_,
                alarm_description=description,
                metric=metric,
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            alarm.add_alarm_action(cw_actions.SnsAction(topic))

        dashboard = cloudwatch.Dashboard(
            self, "Dashboard", dashboard_name="pa-review-agent", default_interval=Duration.days(1)
        )
        dashboard.add_widgets(
            cloudwatch.GraphWidget(
                title="Cases by outcome",
                left=[custom("CasesByOutcome", Outcome=outcome) for outcome in OUTCOMES],
                stacked=True,
                width=12,
            ),
            cloudwatch.GraphWidget(
                title="Latency per case (ms)",
                left=[custom("CaseLatencyMs", "p50"), custom("CaseLatencyMs", "p95")],
                width=12,
            ),
        )
        dashboard.add_widgets(
            cloudwatch.GraphWidget(
                title="Model cost (USD)",
                left=[custom("CaseCostUsd", "Average")],
                right=[custom("CaseCostUsd", "Sum")],
                left_y_axis=cloudwatch.YAxisProps(label="per case"),
                right_y_axis=cloudwatch.YAxisProps(label="total"),
                width=12,
            ),
            cloudwatch.SingleValueWidget(
                title="Cases (period)", metrics=[custom("Cases")], width=6
            ),
            cloudwatch.SingleValueWidget(
                title="Guardrail interventions", metrics=[custom("GuardrailInterventions")], width=6
            ),
        )
        dashboard.add_widgets(
            cloudwatch.GraphWidget(title="Errors", left=[errors], width=8),
            cloudwatch.GraphWidget(title="Policy blocks", left=[blocks], width=8),
            cloudwatch.GraphWidget(
                title="AgentCore runtime and gateway",
                left=[
                    runtime.metric_invocations(period=FIVE_MINUTES),
                    gateway.metric_invocations(period=FIVE_MINUTES),
                ],
                right=[
                    runtime.metric_system_errors(period=FIVE_MINUTES),
                    gateway.metric_system_errors(period=FIVE_MINUTES),
                    gateway.metric_throttles(period=FIVE_MINUTES),
                ],
                width=8,
            ),
        )

        notifications = [
            self._notification("ACTUAL", percent, budget_email) for percent in ACTUAL_ALERT_PERCENTS
        ]
        notifications.append(self._notification("FORECASTED", FORECAST_ALERT_PERCENT, budget_email))
        budgets.CfnBudget(
            self,
            "MonthlyBudget",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_name="pa-review-agent-monthly",
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(amount=BUDGET_USD, unit="USD"),
            ),
            notifications_with_subscribers=notifications,
        )

    @staticmethod
    def _notification(
        kind: str, percent: int, email: str
    ) -> budgets.CfnBudget.NotificationWithSubscribersProperty:
        return budgets.CfnBudget.NotificationWithSubscribersProperty(
            notification=budgets.CfnBudget.NotificationProperty(
                notification_type=kind,
                comparison_operator="GREATER_THAN",
                threshold=percent,
                threshold_type="PERCENTAGE",
            ),
            subscribers=[
                budgets.CfnBudget.SubscriberProperty(subscription_type="EMAIL", address=email)
            ],
        )
