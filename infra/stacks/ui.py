"""UiStack: the Streamlit review console on ECS Express Mode, with no container image to build.

The owner asked for no Docker in anything deployed (2026-11-22), and Express Mode runs
containers, so the console uses two *stock* public images and ships its code as a zip, the same
way the agent and the Lambdas do (owner decision 2026-11-23):

    task (Fargate, arm64, 0.5 vCPU, 1 GB)
      Fetch  public.ecr.aws/aws-cli/aws-cli:2.32.0
             aws s3 cp s3://<cdk assets>/<ui zip> /app/ui.zip      then exits (SUCCESS)
      Main   public.ecr.aws/docker/library/python:3.12.12-slim-bookworm
             starts after Fetch succeeds: unzip /app/ui.zip, run Streamlit on port 8501

Both containers share an ephemeral volume at ``/app``. The zip (``infra/ui_bundle.py``) holds
the console code, a few demo request Bundles and Streamlit's Linux arm64 libraries; CDK
uploads it as a file asset. The task role may read that one object and nothing else: the
console reaches the system only through the API, with the password the reviewer types.

**Express Mode** (``AWS::ECS::ExpressGatewayService``, an L1 construct) creates the
internet-facing Application Load Balancer with HTTPS, a URL on ``*.ecs.<region>.on.aws``, the
target group (health check ``/_stcore/health``), security groups and scaling. One task, always
on. With ``taskDefinitionArn`` the task definition must have a container named ``Main`` with a
single named TCP port. By default the service uses the account's default VPC; set the CDK
context ``uiSubnetIds`` (comma-separated public subnets) if the account has none.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, RemovalPolicy, Stack
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3_assets as s3_assets
from constructs import Construct

FETCH_IMAGE = "public.ecr.aws/aws-cli/aws-cli:2.32.0"
PYTHON_IMAGE = "public.ecr.aws/docker/library/python:3.12.12-slim-bookworm"
PORT = 8501
HEALTH_PATH = "/_stcore/health"
SERVICE_NAME = "pa-review-console"
INFRASTRUCTURE_POLICY = "service-role/AmazonECSInfrastructureRoleforExpressGatewayServices"

# Unzip with the standard library (the slim image has no unzip), then run Streamlit with the
# zip's libraries on the path. `exec` makes Streamlit PID 1, so ECS's stop signal reaches it.
# `global.developmentMode false` is required: Streamlit turns development mode on whenever its
# own files are not under a folder named site-packages (here /app/site), and in development
# mode it refuses --server.port. The first two console deploys crashed on exactly that
# (2026-11-24, "server.port does not work when global.developmentMode is true").
# Streamlit starts from ui/ because it reads .streamlit/config.toml (the console's theme) from
# the folder it starts in, the same folder `make ui` uses.
START_COMMAND = (
    "cd /app && python -m zipfile -e ui.zip . && cd ui && "
    "PYTHONPATH=/app/site exec python -m streamlit run app.py "
    "--global.developmentMode false "
    f"--server.port {PORT} --server.address 0.0.0.0 --server.headless true "
    "--browser.gatherUsageStats false"
)


class UiStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        ui_bundle_dir: Path,
        api_url: str,
        subnet_ids: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        bundle = s3_assets.Asset(self, "UiBundle", path=str(ui_bundle_dir))

        # Retained when the stack is deleted or rolled back: the first two console deploys
        # failed inside the container and each rollback deleted the only logs that could say
        # why (2026-11-24). One month of retention keeps the cost at cents.
        log_group = logs.LogGroup(
            self,
            "ConsoleLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.RETAIN,
        )
        task = ecs.FargateTaskDefinition(
            self,
            "Task",
            cpu=512,
            memory_limit_mib=1024,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
        )
        task.add_volume(name="app")
        app_mount = ecs.MountPoint(container_path="/app", source_volume="app", read_only=False)

        fetch = task.add_container(
            "Fetch",
            container_name="Fetch",
            image=ecs.ContainerImage.from_registry(FETCH_IMAGE),
            command=["s3", "cp", bundle.s3_object_url, "/app/ui.zip"],
            essential=False,
            logging=ecs.LogDrivers.aws_logs(stream_prefix="fetch", log_group=log_group),
        )
        fetch.add_mount_points(app_mount)
        # Only the console zip. `bundle.grant_read` would allow the whole CDK assets bucket
        # (every stack's code); the bucket's AWS-managed KMS key decrypts for S3 readers.
        task.task_role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="ReadConsoleBundle",
                actions=["s3:GetObject"],
                resources=[bundle.bucket.arn_for_objects(bundle.s3_object_key)],
            )
        )

        main = task.add_container(
            "Main",
            container_name="Main",
            image=ecs.ContainerImage.from_registry(PYTHON_IMAGE),
            entry_point=["sh", "-c"],
            command=[START_COMMAND],
            environment={"PA_API_URL": api_url},
            port_mappings=[
                ecs.PortMapping(container_port=PORT, name="streamlit", protocol=ecs.Protocol.TCP)
            ],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="console", log_group=log_group),
        )
        main.add_mount_points(app_mount)
        main.add_container_dependencies(
            ecs.ContainerDependency(
                container=fetch, condition=ecs.ContainerDependencyCondition.SUCCESS
            )
        )

        # Express Mode manages the load balancer, certificate, security groups and scaling with
        # this role (the AWS managed policy for Express Mode).
        infrastructure_role = iam.Role(
            self,
            "ExpressInfrastructureRole",
            assumed_by=iam.ServicePrincipal("ecs.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(INFRASTRUCTURE_POLICY)
            ],
        )
        # The managed policy (v6, edited 2026-02-12) allows DescribeVpcs, DescribeSubnets and
        # DescribeRouteTables but not DescribeInternetGateways, which Express Mode calls to check
        # that the default VPC's subnets are public. The first deploy failed on exactly that
        # denial (2026-11-24, seen in CloudTrail via `cdk diagnose`). Read-only, and EC2
        # Describe calls don't support resource-level permissions, hence "*".
        gateway_lookup = iam.Policy(
            self,
            "ExpressInternetGatewayLookup",
            roles=[infrastructure_role],
            statements=[
                iam.PolicyStatement(
                    sid="DescribeInternetGateways",
                    actions=["ec2:DescribeInternetGateways"],
                    resources=["*"],
                )
            ],
        )
        # An L1 cluster: the L2 `ecs.Cluster` would create a whole new VPC.
        cluster = ecs.CfnCluster(self, "Cluster", cluster_name="pa-review")
        network = (
            ecs.CfnExpressGatewayService.ExpressGatewayServiceNetworkConfigurationProperty(
                subnets=subnet_ids
            )
            if subnet_ids
            else None
        )
        self.service = ecs.CfnExpressGatewayService(
            self,
            "Console",
            service_name=SERVICE_NAME,
            cluster=cluster.ref,
            infrastructure_role_arn=infrastructure_role.role_arn,
            task_definition_arn=task.task_definition_arn,
            health_check_path=HEALTH_PATH,
            network_configuration=network,
            scaling_target=ecs.CfnExpressGatewayService.ExpressGatewayScalingTargetProperty(
                min_task_count=1, max_task_count=1
            ),
        )
        # The role's ARN alone doesn't make CloudFormation wait for the extra policy.
        self.service.node.add_dependency(gateway_lookup)
        CfnOutput(self, "ConsoleUrl", value=self.service.attr_endpoint)
        CfnOutput(self, "ConsoleLogGroup", value=log_group.log_group_name)
