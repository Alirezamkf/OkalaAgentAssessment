"""Verify the Agent Service receives its LLM settings from Docker Compose.

These tests read the repository's Compose files and configuration module only.
They never contact a provider, and they never read or print credential values
from the shared root `.env` file.
"""

from pathlib import Path

import pytest

from app.core.config import LLMConfigurationError, load_llm_settings


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.prod.yml")
LLM_VARIABLES = (
    "LLM_PROVIDER",
    "LLM_MODEL",
    "LLM_API_ENDPOINT",
    "LLM_API_KEY",
    "LLM_REQUEST_TIMEOUT_SECONDS",
)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _service_block(compose_text: str, service: str) -> list[str]:
    """Return the lines of one top-level service block, by indentation."""

    lines = compose_text.splitlines()
    header = f"  {service}:"
    for index, line in enumerate(lines):
        if line.rstrip() == header:
            block: list[str] = []
            for following in lines[index + 1 :]:
                if following.strip() and _indent(following) <= 2:
                    break
                block.append(following)
            return block
    raise AssertionError(f"Service {service!r} not found in Compose file")


def _environment_entries(compose_text: str, service: str) -> dict[str, str]:
    """Parse the `environment:` mapping of a service without a YAML dependency."""

    block = _service_block(compose_text, service)
    entries: dict[str, str] = {}
    collecting = False
    for line in block:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not collecting:
            if line.strip() == "environment:":
                collecting = True
            continue
        if _indent(line) <= 4:
            break
        key, _, value = line.strip().partition(":")
        entries[key.strip()] = value.strip()
    return entries


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_agent_service_receives_all_llm_variables(compose_file: str) -> None:
    compose_text = (REPOSITORY_ROOT / compose_file).read_text(encoding="utf-8")
    environment = _environment_entries(compose_text, "agent-service")

    for variable in LLM_VARIABLES:
        assert variable in environment, f"{variable} missing from {compose_file}"
        assert environment[variable] == f"${{{variable}:-}}" or environment[
            variable
        ].startswith(f"${{{variable}:-"), (
            f"{variable} in {compose_file} must interpolate from the environment"
        )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_agent_service_timeout_defaults_to_thirty_seconds(compose_file: str) -> None:
    compose_text = (REPOSITORY_ROOT / compose_file).read_text(encoding="utf-8")
    environment = _environment_entries(compose_text, "agent-service")

    assert environment["LLM_REQUEST_TIMEOUT_SECONDS"] == (
        "${LLM_REQUEST_TIMEOUT_SECONDS:-30}"
    )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_agent_service_keeps_existing_environment_entries(compose_file: str) -> None:
    compose_text = (REPOSITORY_ROOT / compose_file).read_text(encoding="utf-8")
    environment = _environment_entries(compose_text, "agent-service")

    assert environment["ENVIRONMENT"]
    assert environment["AGENT_SERVICE_SHARED_SECRET"] == (
        "${AGENT_SERVICE_SHARED_SECRET:-}"
    )


def test_compose_defaults_fail_safe_when_llm_values_are_absent() -> None:
    """Unset variables interpolate to empty strings; that must not crash."""

    compose_text = (REPOSITORY_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    environment = _environment_entries(compose_text, "agent-service")
    resolved = {
        variable: "" if environment[variable] == f"${{{variable}:-}}" else "30"
        for variable in LLM_VARIABLES
    }

    with pytest.raises(LLMConfigurationError) as error:
        load_llm_settings(resolved)

    assert error.value.fields == ("api_endpoint", "api_key", "model", "provider")
    assert "LLM_API_KEY" not in str(error.value)


def test_shared_root_env_is_not_excluded_by_gitignore() -> None:
    """The team tracks the root `.env`; `.gitignore` must not exclude it."""

    gitignore = (REPOSITORY_ROOT / ".gitignore").read_text(encoding="utf-8")
    active_patterns = [
        line.strip()
        for line in gitignore.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    assert ".env" not in active_patterns
    assert not any(
        pattern in {".env", "/.env", ".env*", "*.env"} for pattern in active_patterns
    )
    assert (REPOSITORY_ROOT / ".env").is_file()
