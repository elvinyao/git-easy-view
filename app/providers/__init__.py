from .base import (
    AuthenticationError,
    EnvironmentDeployment,
    PR,
    Pipeline,
    ProviderError,
    RateLimitError,
    Repo,
    is_production_environment,
    validate_remote_url,
)
from .gitlab import GitLabProvider


def get_provider(connection, token, client=None):
    if connection.kind == "gitlab":
        return GitLabProvider(connection, token, client)
    raise ProviderError("Unsupported provider kind")


__all__ = [
    "get_provider",
    "GitLabProvider",
    "Repo",
    "PR",
    "Pipeline",
    "EnvironmentDeployment",
    "ProviderError",
    "AuthenticationError",
    "RateLimitError",
    "validate_remote_url",
    "is_production_environment",
]
