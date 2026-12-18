"""Explicit model configuration without ambient provider auto-selection."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from deep_harness.infrastructure.web.settings import WebSettings
from deep_harness.server_config import defaults_for, number, read_operator_config


class ModelSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)
    vision: bool | None = None
    provider: Literal["ollama", "openai", "deepseek", "diagnostic"]
    name: str = Field(min_length=1)
    base_url: str | None = None
    request_timeout_seconds: float = Field(gt=0, le=number("model.request_timeout_seconds_max"))
    context_window_tokens: int = Field(
        default=number("model.context_window_tokens"),
        ge=number("model.context_window_tokens_min"),
        le=number("model.context_window_tokens_max"),
    )
    # Single-call output cap forwarded to the provider (Ollama num_predict).
    max_output_tokens: int = Field(
        default=number("model.max_output_tokens"),
        ge=number("model.max_output_tokens_min"),
        le=number("model.max_output_tokens_max"),
    )
    # Thinking-enabled Ollama models (qwen3.5 and friends) put the answer in a
    # separate `thinking` field when reasoning is on. langchain-ollama does not
    # surface that streamed text in AIMessageChunk.content, so the adapter sees
    # an empty final answer while the provider still bills output tokens. Keep
    # reasoning off by default; set `reasoning = true` in [model] to opt in.
    reasoning: bool = False
    # Ollama unloads an idle model after ~5 minutes, so each later request pays
    # a multi-second reload. ChatOllama forwards keep_alive to /api/chat; keep
    # the local model resident between turns. Accepts durations like "30m" or
    # -1 (keep forever). Performance-only: excluded from the model revision.
    keep_alive: int | str | None = None


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    max_model_calls: int = Field(
        default=number("execution.max_model_calls"),
        ge=1,
        le=number("execution.max_model_calls_max"),
    )
    max_tool_calls: int = Field(
        default=number("execution.max_tool_calls"), ge=1, le=number("execution.max_tool_calls_max")
    )
    # 0 means unlimited: only the per-call context/output caps, model-call and
    # wall-clock limits bound the run.
    max_run_tokens: int = Field(
        default=number("execution.max_run_tokens"),
        ge=number("execution.max_run_tokens_min"),
        le=number("execution.max_run_tokens_max"),
    )
    wall_seconds: float = Field(
        default=number("execution.wall_seconds"), ge=1, le=number("execution.wall_seconds_max")
    )
    # Ceiling for a single tool await. Without this, one stuck tool call can
    # hang the whole admission until the global wall budget expires, with no
    # progress events emitted in between. Kept below wall_seconds on purpose.
    tool_execution_timeout_seconds: float = Field(
        default=number("execution.tool_execution_timeout_seconds"),
        ge=number("execution.tool_execution_timeout_seconds_min"),
        le=number("execution.tool_execution_timeout_seconds_max"),
    )


class ContextSettings(BaseModel):
    """Frozen context-window policy for a session (kernel-v3)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    token_budget_ratio: float = Field(
        default=number("context.token_budget_ratio"),
        ge=number("context.token_budget_ratio_min"),
        le=number("context.token_budget_ratio_max"),
    )
    soft_ratio: float = Field(
        default=number("context.soft_ratio"),
        ge=number("context.soft_ratio_min"),
        le=number("context.soft_ratio_max"),
    )
    compact_ratio: float = Field(
        default=number("context.compact_ratio"),
        ge=number("context.compact_ratio_min"),
        le=number("context.compact_ratio_max"),
    )
    keep_recent_turns: int = Field(
        default=number("context.keep_recent_turns"),
        ge=number("context.keep_recent_turns_min"),
        le=number("context.keep_recent_turns_max"),
    )
    keep_recent_tool_outputs: int = Field(
        default=number("context.keep_recent_tool_outputs"),
        ge=number("context.keep_recent_tool_outputs_min"),
        le=number("context.keep_recent_tool_outputs_max"),
    )
    skeleton_head_chars: int = Field(
        default=number("context.skeleton_head_chars"),
        ge=number("context.skeleton_head_chars_min"),
        le=number("context.skeleton_head_chars_max"),
    )
    skeleton_tail_chars: int = Field(
        default=number("context.skeleton_tail_chars"),
        ge=number("context.skeleton_tail_chars_min"),
        le=number("context.skeleton_tail_chars_max"),
    )
    summary_max_tokens: int = Field(
        default=number("context.summary_max_tokens"),
        ge=number("context.summary_max_tokens_min"),
        le=number("context.summary_max_tokens_max"),
    )
    summary_mode: Literal["extractive", "hybrid"] = "extractive"
    summary_model_calls_per_compaction: int = Field(
        default=number("context.summary_model_calls_per_compaction"),
        ge=0,
        le=number("context.summary_model_calls_per_compaction_max"),
    )
    summary_max_tokens_per_run: int = Field(
        default=number("context.summary_max_tokens_per_run"),
        ge=0,
        le=number("context.summary_max_tokens_per_run_max"),
    )
    pinned_facts_max_tokens: int = Field(
        default=number("context.pinned_facts_max_tokens"),
        ge=number("context.pinned_facts_max_tokens_min"),
        le=number("context.pinned_facts_max_tokens_max"),
    )
    estimated_safety_margin: float = Field(
        default=number("context.estimated_safety_margin"),
        ge=number("context.estimated_safety_margin_min"),
        le=number("context.estimated_safety_margin_max"),
    )
    max_context_characters: int = Field(
        default=number("context.max_context_characters"),
        ge=number("context.max_context_characters_min"),
        le=number("context.max_context_characters_max"),
    )
    max_snippet_lines: int = Field(
        default=number("context.max_snippet_lines"),
        ge=number("context.max_snippet_lines_min"),
        le=number("context.max_snippet_lines_max"),
    )

    @model_validator(mode="after")
    def ratios_ordered(self):
        if not self.soft_ratio < self.compact_ratio <= 1.0:
            raise ValueError("context.soft_ratio must be below compact_ratio")
        if self.max_snippet_lines < 1:
            raise ValueError("context.max_snippet_lines must be positive")
        return self


class ContinuationSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    handoff_ratio: float = Field(
        default=number("continuation.handoff_ratio"),
        ge=number("continuation.handoff_ratio_min"),
        le=number("continuation.handoff_ratio_max"),
    )
    max_attempts_per_stage: int = Field(
        default=number("continuation.max_attempts_per_stage"),
        ge=number("continuation.max_attempts_per_stage_min"),
        le=number("continuation.max_attempts_per_stage_max"),
    )
    max_same_failure: int = Field(
        default=number("continuation.max_same_failure"),
        ge=number("continuation.max_same_failure_min"),
        le=number("continuation.max_same_failure_max"),
    )
    min_attempt_model_calls: int = Field(
        default=number("continuation.min_attempt_model_calls"), ge=1
    )
    min_attempt_tool_calls: int = Field(
        default=number("continuation.min_attempt_tool_calls"), ge=0
    )
    min_attempt_run_tokens: int = Field(
        default=number("continuation.min_attempt_run_tokens"), ge=0
    )
    package_max_tokens: int = Field(
        default=number("continuation.package_max_tokens"),
        ge=number("continuation.package_max_tokens_min"),
        le=number("continuation.package_max_tokens_max"),
    )
    package_max_chars: int = Field(default=number("continuation.package_max_chars"), ge=200)
    interactive_auto_continue: bool = False


class StopGateSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    max_rejections: int = Field(
        default=number("stop_gate.max_rejections"),
        ge=number("stop_gate.max_rejections_min"),
        le=number("stop_gate.max_rejections_max"),
    )
    require_open_steps_closed: bool = True
    require_verification: bool = True
    feedback_max_chars: int = Field(
        default=number("stop_gate.feedback_max_chars"),
        ge=number("stop_gate.feedback_max_chars_min"),
        le=number("stop_gate.feedback_max_chars_max"),
    )


class WorkspaceIndexSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    max_files: int = Field(
        default=number("workspace_index.max_files"),
        ge=number("workspace_index.max_files_min"),
        le=number("workspace_index.max_files_max"),
    )
    max_file_bytes: int = Field(
        default=number("workspace_index.max_file_bytes"),
        ge=number("workspace_index.max_file_bytes_min"),
        le=number("workspace_index.max_file_bytes_max"),
    )
    max_total_bytes: int = Field(
        default=number("workspace_index.max_total_bytes"),
        ge=number("workspace_index.max_total_bytes_min"),
        le=number("workspace_index.max_total_bytes_max"),
    )
    batch_files: int = Field(
        default=number("workspace_index.batch_files"),
        ge=number("workspace_index.batch_files_min"),
        le=number("workspace_index.batch_files_max"),
    )
    refresh_debounce_seconds: float = Field(
        default=number("workspace_index.refresh_debounce_seconds"), ge=0
    )
    manifest_ttl_seconds: float = Field(
        default=number("workspace_index.manifest_ttl_seconds"), ge=0
    )
    max_refs_per_file: int = Field(
        default=number("workspace_index.max_refs_per_file"),
        ge=number("workspace_index.max_refs_per_file_min"),
        le=number("workspace_index.max_refs_per_file_max"),
    )
    context_pack_default_tokens: int = Field(
        default=number("workspace_index.context_pack_default_tokens"), ge=300
    )
    context_pack_max_tokens: int = Field(
        default=number("workspace_index.context_pack_max_tokens"), ge=300
    )
    context_pack_context_lines: int = Field(
        default=number("workspace_index.context_pack_context_lines"),
        ge=number("workspace_index.context_pack_context_lines_min"),
        le=number("workspace_index.context_pack_context_lines_max"),
    )

    @model_validator(mode="after")
    def pack_bounds(self):
        if self.context_pack_default_tokens > self.context_pack_max_tokens:
            raise ValueError("context_pack_default_tokens must not exceed context_pack_max_tokens")
        return self


class TelemetrySettings(BaseModel):
    """Read-side observability policy. Disabled and content-free by default.

    Traces are derived from the durable event ledger; enabling telemetry never
    changes execution, only whether a derived trace is retained for inspection.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = False
    capture_content: bool = False
    semconv_version: str = Field(default="genai-1.0", min_length=1, max_length=32)


def load_telemetry_settings(path: Path | None = None) -> TelemetrySettings:
    settings = defaults_for("telemetry", TelemetrySettings.model_fields)
    settings.update(_operator_section(path, "telemetry", TelemetrySettings))
    return TelemetrySettings.model_validate(settings)


def _operator_section(path, section, model):
    values = read_operator_config(path).get(section, {})
    shared = defaults_for(section, values)
    return {
        key: value
        for key, value in values.items()
        if key in model.model_fields or key not in shared
    }


def load_execution_settings(path: Path | None = None) -> ExecutionSettings:
    return ExecutionSettings.model_validate(_operator_section(path, "execution", ExecutionSettings))


def load_context_settings(path: Path | None = None) -> ContextSettings:
    return ContextSettings.model_validate(_operator_section(path, "context", ContextSettings))


def load_continuation_settings(path: Path | None = None) -> ContinuationSettings:
    return ContinuationSettings.model_validate(
        _operator_section(path, "continuation", ContinuationSettings)
    )


def load_stop_gate_settings(path: Path | None = None) -> StopGateSettings:
    return StopGateSettings.model_validate(_operator_section(path, "stop_gate", StopGateSettings))


def load_workspace_index_settings(path: Path | None = None) -> WorkspaceIndexSettings:
    return WorkspaceIndexSettings.model_validate(
        _operator_section(path, "workspace_index", WorkspaceIndexSettings)
    )


def load_model_settings(path: Path | None = None, **overrides) -> ModelSettings:
    settings = defaults_for("model", ModelSettings.model_fields)
    file_settings = _operator_section(path, "model", ModelSettings)
    provider = overrides.get("provider") or file_settings.get("provider", settings["provider"])
    if provider != settings["provider"]:
        settings["base_url"] = None
    settings.update(file_settings)
    settings.update({key: value for key, value in overrides.items() if value is not None})
    return ModelSettings.model_validate(settings)


def load_web_settings(path: Path | None = None) -> WebSettings:
    """Overlay per-launch settings on the common YAML defaults."""
    settings = defaults_for("web", WebSettings.model_fields)
    settings.update(_operator_section(path, "web", WebSettings))
    return WebSettings.model_validate(settings)
