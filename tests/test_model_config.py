"""Model routing defaults and explicit offline/remote overrides."""

import os
import subprocess
import sys

import pytest

from deep_harness.application.config import (
    load_execution_settings,
    load_model_settings,
    load_web_settings,
)
from deep_harness.cli import build_host, parser
from deep_harness.runtime.models import DiagnosticModel


def arguments(tmp_path, *options):
    return parser().parse_args(
        [
            "--state-dir",
            str(tmp_path / "state"),
            "--workspace",
            str(tmp_path),
            *options,
            "chat",
            "hello",
        ]
    )


async def test_default_cli_routes_to_local_ollama_without_cloud_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    host = build_host(arguments(tmp_path))
    try:
        app = await host.application("default")
        assert app.model.model.model == "qwen3.5:9b"
        assert app.model.model.base_url == "http://127.0.0.1:11434"
        assert app.model.request_timeout == 420
        # qwen3.5 is a thinking model; reasoning must be explicitly off or the
        # answer lands in Ollama's `thinking` field and content comes back empty.
        assert app.model.model.reasoning is False
    finally:
        await host.close()


def test_local_long_run_defaults_are_unlimited_tokens_with_bounded_calls():
    from deep_harness.application.config import ExecutionSettings
    from deep_harness.application.jobs import JobBudget

    execution = ExecutionSettings()
    assert execution.max_run_tokens == 0
    assert execution.max_model_calls == 500
    assert execution.max_tool_calls == 512
    assert execution.wall_seconds == 7200
    assert JobBudget().max_run_tokens == 0
    assert JobBudget().max_model_calls == 500
    model = load_model_settings()
    assert model.request_timeout_seconds == 420
    assert model.context_window_tokens == 40960
    assert model.max_output_tokens == 8192


def test_finalization_uses_model_output_cap_and_normal_request_timeout():
    from deep_harness.server_config import number, setting

    assert number("model.request_timeout_seconds") == 420
    assert number("harness_report.finalization_timeout_seconds") == 420
    # The closing call shares model.max_output_tokens instead of a tiny override.
    with pytest.raises(KeyError):
        setting("harness_report.finalization_output_tokens")


@pytest.mark.parametrize("provider", ["ollama"])
def test_ollama_default_call_caps_output_tokens(provider):
    from deep_harness.runtime.models import ollama_model

    model = ollama_model(model="test", base_url="http://127.0.0.1:11434")
    assert model.model.num_predict == 8192
    assert model.identity["max_output_tokens"] == 8192


def test_reasoning_defaults_off_and_is_explicitly_opt_in(tmp_path):
    assert load_model_settings().reasoning is False
    path = tmp_path / "model.toml"
    path.write_text("[model]\nreasoning = true\n", encoding="utf-8")
    assert load_model_settings(path).reasoning is True


def test_ollama_keep_alive_defaults_and_overrides(tmp_path):
    from deep_harness.runtime.models import ollama_model

    assert load_model_settings().keep_alive == "30m"
    model = ollama_model(model="test", base_url="http://127.0.0.1:11434")
    assert model.model.keep_alive == "30m"
    path = tmp_path / "model.toml"
    path.write_text('[model]\nkeep_alive = "-1"\n', encoding="utf-8")
    assert load_model_settings(path).keep_alive == "-1"
    custom = ollama_model(
        model="test", base_url="http://127.0.0.1:11434", keep_alive=600
    )
    assert custom.model.keep_alive == 600


def test_keep_alive_does_not_change_model_revision(tmp_path):
    from deep_harness.runtime.model_factory import CatalogEntry, ModelCatalog

    def catalog(settings):
        entry = CatalogEntry(
            label="local", settings=settings, secret_env=None, capabilities=frozenset()
        )
        return ModelCatalog({"local": entry}, "local")

    baseline = catalog(load_model_settings()).revision("local")
    path = tmp_path / "model.toml"
    path.write_text('[model]\nkeep_alive = "2h"\n', encoding="utf-8")
    assert catalog(load_model_settings(path)).revision("local") == baseline


async def test_offline_diagnostic_remains_an_explicit_opt_in(tmp_path):
    host = build_host(arguments(tmp_path, "--provider", "diagnostic"))
    try:
        app = await host.application("default")
        assert isinstance(app.model, DiagnosticModel)
    finally:
        await host.close()


def test_openai_override_does_not_inherit_ollama_endpoint(tmp_path, monkeypatch):
    settings = load_model_settings(provider="openai", name="test-cloud-model")
    assert settings.base_url is None
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="missing"):
        build_host(arguments(tmp_path, "--provider", "openai", "--model", "test-cloud-model"))


def test_explicit_toml_and_cli_model_overrides_are_applied(tmp_path):
    path = tmp_path / "model.toml"
    path.write_text(
        '[model]\nname = "another-local-model"\nbase_url = "http://127.0.0.1:22000"\n',
        encoding="utf-8",
    )
    settings = load_model_settings(path, name="cli-model")
    assert settings.name == "cli-model"
    assert settings.base_url == "http://127.0.0.1:22000"


@pytest.mark.parametrize(
    ("url", "bypasses_proxy"),
    [
        ("http://127.0.0.1:11434", True),
        ("http://[::1]:11434", True),
        ("http://localhost:11434", True),
        ("https://ollama.example.org", False),
    ],
)
def test_ollama_bypasses_environment_proxy_only_for_loopback(url, bypasses_proxy):
    from deep_harness.runtime.models import ollama_model

    model = ollama_model(model="test", base_url=url)
    assert (model.model.client_kwargs.get("trust_env") is False) is bypasses_proxy


def test_ollama_response_error_surfaces_safe_http_status():
    from ollama import ResponseError

    from deep_harness.domain.models import DomainError
    from deep_harness.runtime.models import model_errors

    with pytest.raises(DomainError, match="HTTP 502") as error, model_errors():
        raise ResponseError("upstream details", status_code=502)
    assert error.value.code == "ollama_response_error"
    assert "upstream details" not in str(error.value)


def test_yaml_runtime_config_can_contain_only_execution_settings(tmp_path):
    path = tmp_path / "runtime.yaml"
    path.write_text("execution:\n  max_model_calls: 24\n", encoding="utf-8")
    assert load_execution_settings(path).max_model_calls == 24
    assert load_model_settings(path).name == "qwen3.5:9b"
    assert load_web_settings(path).request_timeout_seconds == 15
    assert load_model_settings(path, name="cli-priority").name == "cli-priority"


def test_server_yaml_overrides_both_defaults_and_tool_validation(tmp_path):
    path = tmp_path / "server.yml"
    path.write_text(
        "model:\n  base_url: null\n"
        "execution:\n  max_model_calls: 30\n"
        "shell:\n  timeout_seconds: 7\n  timeout_seconds_max: 9\n"
        "pagination:\n  page_size: 42\n"
        "workspace:\n  skip_directories: [.git, vendor]\n"
        "web:\n  routing: [bing_cn]\n  tavily_api_key_env: CUSTOM_TAVILY_KEY\n",
        encoding="utf-8",
    )
    probe = """
from pydantic import ValidationError
from deep_harness.application.config import ExecutionSettings, load_model_settings
from deep_harness.application.shell import TerminalArgs
from deep_harness.application.workspace import SKIP_DIRECTORIES
from deep_harness.cli import parser
from deep_harness.infrastructure.web.settings import WebSettings

assert "vendor" in SKIP_DIRECTORIES
assert load_model_settings().base_url is None
assert WebSettings().routing == ("bing_cn",)
assert WebSettings().tavily_api_key_env == "CUSTOM_TAVILY_KEY"
assert ExecutionSettings().max_model_calls == 30
assert TerminalArgs(command="hello").timeout_seconds == 7
assert parser().parse_args(["--state-dir", "unused", "sessions"]).limit == 42
try:
    TerminalArgs(command="hello", timeout_seconds=10)
except ValidationError:
    pass
else:
    raise AssertionError("The YAML limit was ignored")
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        env={**os.environ, "DEEP_HARNESS_SERVER_CONFIG": str(path)},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
