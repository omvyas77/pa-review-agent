"""One place that builds boto3 sessions, for laptops and for AWS alike.

Locally the project uses the ``pa-dev`` profile (``AWS_PROFILE``, pinned by the Makefile). On
Lambda and AgentCore Runtime there is no ``~/.aws/config`` and no named profile: credentials
come from the function's or runtime's IAM role through the default credential chain. So the
profile from ``Settings`` is used only when it exists on this machine.

That fallback can't silently pick the wrong account on a laptop: if ``AWS_PROFILE`` names a
profile that doesn't exist, ``boto3.Session()`` itself raises ``ProfileNotFound``.

boto3 is imported inside the functions so that importing ``pa_agent`` never needs AWS set up,
and business code receives clients through constructors (project rule: inject AWS clients).
"""

from __future__ import annotations

from typing import Any

from pa_agent.config import Settings


def boto_session(settings: Settings) -> Any:
    """A boto3 session in the project's region, with the local profile if there is one."""
    import boto3

    available = boto3.Session().available_profiles
    profile = settings.aws_profile if settings.aws_profile in available else None
    return boto3.Session(profile_name=profile, region_name=settings.aws_region)


def client(settings: Settings, service: str, **config: Any) -> Any:
    """A boto3 client with standard retries (3 attempts) and short timeouts.

    The read timeout is generous enough for a Knowledge Base query or a guardrail check, and
    short enough that the agent's 120-second budget (SPEC section 12) isn't eaten by one hang.
    """
    from botocore.config import Config

    defaults: dict[str, Any] = {
        "retries": {"mode": "standard", "total_max_attempts": 3},
        "connect_timeout": 5,
        "read_timeout": 30,
    }
    defaults.update(config)
    return boto_session(settings).client(service, config=Config(**defaults))
