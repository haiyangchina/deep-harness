"""Business schema, separate from graph checkpoints."""

import time

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

metadata = MetaData()
profile_bindings = Table(
    "profile_bindings",
    metadata,
    Column("profile_id", String, primary_key=True),
    Column("workspace", Text, nullable=False),
)
sessions = Table(
    "sessions",
    metadata,
    Column("id", String, primary_key=True),
    Column("profile_id", String, nullable=False),
    Column("principal", String, nullable=False),
    Column("request_id", String, nullable=False),
    Column("payload_hash", String, nullable=False),
    Column("prompt", Text, nullable=False),
    Column("tools", JSON, nullable=False),
    Column("engine", String, nullable=False),
    Column("permission_mode", String, nullable=False, default="ask"),
    Column("permission_revision", Integer, nullable=False, default=0),
    Column("created_at", Float, nullable=False, default=time.time),
    Column("updated_at", Float, nullable=False, default=time.time),
    UniqueConstraint("profile_id", "principal", "request_id"),
)
admissions = Table(
    "admissions",
    metadata,
    Column("ordinal", Integer, primary_key=True, autoincrement=True),
    Column("id", String, nullable=False, unique=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("principal", String, nullable=False),
    Column("submission_id", String, nullable=False),
    Column("payload_hash", String, nullable=False),
    Column("text", Text, nullable=False),
    Column("status", String, nullable=False),
    Column("generation", Integer, nullable=False, default=0),
    Column("owner", String),
    Column("result", Text),
    Column("active_seconds", Float, nullable=False, server_default="0"),
    UniqueConstraint("session_id", "principal", "submission_id"),
)
delegations = Table(
    "delegations",
    metadata,
    Column("id", String, primary_key=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("admission_id", String, nullable=False),
    Column("parent_tool_call_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("mode", String, nullable=False, default="sync"),
    Column("task_hash", String, nullable=False),
    Column("status", String, nullable=False),
    Column("result", Text),
    Column("child_session_id", ForeignKey("sessions.id")),
    Column("child_admission_id", String),
    Column("stop_requested", Integer, nullable=False, default=0),
    UniqueConstraint("admission_id", "parent_tool_call_id"),
)
jobs = Table(
    "jobs",
    metadata,
    Column("id", String, primary_key=True),
    Column("request_id", String, nullable=False, unique=True),
    Column("request_hash", String, nullable=False),
    Column("goal", Text, nullable=False),
    Column("engine", String, nullable=False),
    Column("runtime_hash", String, nullable=False),
    Column("status", String, nullable=False),
    Column("budget", JSON, nullable=False),
    Column("parallelism", Integer, nullable=False),
    Column("deadline", Float),
    Column("notice", Text),
)
job_stages = Table(
    "job_stages",
    metadata,
    Column("job_id", ForeignKey("jobs.id"), primary_key=True),
    Column("position", Integer, primary_key=True),
    Column("definition", JSON, nullable=False),
    Column("accepted_evidence", Text),
)
job_stage_attempts = Table(
    "job_stage_attempts",
    metadata,
    Column("job_id", String, primary_key=True),
    Column("position", Integer, primary_key=True),
    Column("attempt", Integer, primary_key=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False, unique=True),
    Column("limits", JSON, nullable=False),
    Column("status", String, nullable=False, server_default="attached"),
    Column("failure_fingerprint", String),
    Column("continuation_reason", Text),
    Column("started_at", Float),
    Column("ended_at", Float),
    ForeignKeyConstraint(["job_id", "position"], ["job_stages.job_id", "job_stages.position"]),
)
delegation_tool_receipts = Table(
    "delegation_tool_receipts",
    metadata,
    Column("id", String, primary_key=True),
    Column("delegation_id", ForeignKey("delegations.id"), nullable=False),
    Column("name", String, nullable=False),
    Column("arguments_hash", String, nullable=False),
    Column("result", Text, nullable=False),
)
messages = Table(
    "messages",
    metadata,
    Column("ordinal", Integer, primary_key=True, autoincrement=True),
    Column("id", String, nullable=False, unique=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("admission_id", String, nullable=False),
    Column("payload", JSON, nullable=False),
)
events = Table(
    "events",
    metadata,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("type", String, nullable=False),
    Column("payload", JSON, nullable=False),
)
effects = Table(
    "effects",
    metadata,
    Column("id", String, primary_key=True),
    Column("admission_id", String, nullable=False),
    Column("proposal_hash", String, nullable=False),
    Column("status", String, nullable=False),
    Column("result", Text),
)
interactions = Table(
    "interactions",
    metadata,
    Column("id", String, primary_key=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("admission_id", String, nullable=False),
    Column("proposal_hash", String, nullable=False),
    Column("proposal", JSON, nullable=False),
    Column("decision", String),
)
tool_attempts = Table(
    "tool_attempts",
    metadata,
    Column("admission_id", ForeignKey("admissions.id"), primary_key=True),
    Column("call_id", String, primary_key=True),
)
approval_waits = Table(
    "approval_waits",
    metadata,
    Column("admission_id", ForeignKey("admissions.id"), primary_key=True),
    Column("generation", Integer, nullable=False),
    Column("interaction_ids", JSON, nullable=False),
)
approval_decisions = Table(
    "approval_decisions",
    metadata,
    Column("interaction_id", ForeignKey("interactions.id"), primary_key=True),
    Column("generation", Integer, nullable=False),
)
approval_revocations = Table(
    "approval_revocations",
    metadata,
    Column("admission_id", String, primary_key=True),
)
model_receipts = Table(
    "model_receipts",
    metadata,
    Column("id", String, primary_key=True),
    Column("admission_id", String, nullable=False),
    Column("request_hash", String, nullable=False),
    Column("response", JSON, nullable=False),
    Column("kind", String, nullable=False, server_default="main"),
)
session_policies = Table(
    "session_policies",
    metadata,
    Column("session_id", ForeignKey("sessions.id"), primary_key=True),
    Column("fingerprint", String, nullable=False),
    Column("snapshot", JSON, nullable=False),
)
session_branches = Table(
    "session_branches",
    metadata,
    Column("session_id", ForeignKey("sessions.id"), primary_key=True),
    Column("parent_id", ForeignKey("sessions.id"), nullable=False),
    Column("copied_admissions", JSON, nullable=False),
)
resolutions = Table(
    "resolutions",
    metadata,
    Column("admission_id", ForeignKey("admissions.id"), primary_key=True),
    Column("request_hash", String, nullable=False),
    Column("evidence", Text, nullable=False),
    Column("effects", JSON, nullable=False),
)
context_heads = Table(
    "context_heads",
    metadata,
    Column("session_id", ForeignKey("sessions.id"), primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("dropped_ids", JSON, nullable=False),
    Column("summary", Text, nullable=False),
    Column("summary_version", Integer, nullable=False, server_default="2"),
    Column("policy_version", String, nullable=False, server_default="kernel-v3"),
    Column("compaction_level", String),
    Column("summary_json", JSON),
    Column("summary_digest", String),
    Column("facts_digest", String),
    Column("updated_at", Float),
)
context_archives = Table(
    "context_archives",
    metadata,
    Column("id", String, primary_key=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("messages", JSON, nullable=False),
    Column("summary", Text, nullable=False),
)
skills = Table(
    "skills",
    metadata,
    Column("id", String, primary_key=True),
    Column("profile_id", String, nullable=False),
    Column("name", String, nullable=False),
    Column("description", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("active", Integer, nullable=False),
    Column("content_hash", String, nullable=False),
    UniqueConstraint("profile_id", "name", "version"),
)
memories = Table(
    "memories",
    metadata,
    Column("id", String, primary_key=True),
    Column("profile_id", String, nullable=False),
    Column("content", Text, nullable=False),
    Column("source", String, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("active", Integer, nullable=False),
    Column("content_hash", String, nullable=False),
)
curator_runs = Table(
    "curator_runs",
    metadata,
    Column("id", String, primary_key=True),
    Column("profile_id", String, nullable=False),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("history_hash", String, nullable=False),
    Column("model_hash", String, nullable=False),
    Column("usage", JSON),
    Column("created_at", Text, nullable=False),
)
memory_candidates = Table(
    "memory_candidates",
    metadata,
    Column("id", String, primary_key=True),
    Column("run_id", ForeignKey("curator_runs.id"), nullable=False),
    Column("profile_id", String, nullable=False),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("content", Text, nullable=False),
    Column("status", String, nullable=False),
    Column("created_at", Text, nullable=False),
)

context_compactions = Table(
    "context_compactions",
    metadata,
    Column("id", String, primary_key=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("admission_id", String),
    Column("level", String, nullable=False),
    Column("reason", String, nullable=False),
    Column("policy_version", String, nullable=False),
    Column("tokens_before", Integer, nullable=False),
    Column("tokens_after", Integer, nullable=False),
    Column("estimated", Integer, nullable=False, server_default="1"),
    Column("archived_messages", Integer, nullable=False, server_default="0"),
    Column("summary_digest", String),
    Column("facts_digest", String),
    Column("summary_json", JSON),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("session_id", "revision"),
)
task_states = Table(
    "task_states",
    metadata,
    Column("id", String, primary_key=True),
    Column("job_id", ForeignKey("jobs.id"), nullable=True),
    Column("session_id", ForeignKey("sessions.id"), nullable=True),
    Column("status", String, nullable=False, server_default="active"),
    Column("goal", Text, nullable=False),
    Column("acceptance", JSON, nullable=False),
    Column("plan", JSON, nullable=False),
    Column("facts", JSON, nullable=False),
    Column("revision", Integer, nullable=False, server_default="0"),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    CheckConstraint(
        "(job_id IS NOT NULL) + (session_id IS NOT NULL) = 1",
        name="ck_task_states_owner",
    ),
)
task_step_attempts = Table(
    "task_step_attempts",
    metadata,
    Column("task_id", ForeignKey("task_states.id"), primary_key=True),
    Column("step_id", String, primary_key=True),
    Column("attempt", Integer, primary_key=True),
    Column("admission_id", String),
    Column("session_id", String),
    Column("status", String, nullable=False),
    Column("reason", Text),
    Column("failure_fingerprint", String),
    Column("evidence", JSON),
    Column("started_at", Float, nullable=False),
    Column("ended_at", Float),
)
schedules = Table(
    "schedules",
    metadata,
    Column("id", String, primary_key=True),
    Column("target_type", String, nullable=False),
    Column("target_id", String, nullable=False),
    Column("text", Text, nullable=False),
    Column("spec", JSON, nullable=False),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("last_fire", Float),
    Column("next_fire", Float),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    CheckConstraint("target_type IN ('session','job')", name="ck_schedules_target_type"),
)
schema_migrations = Table(
    "schema_migrations",
    metadata,
    Column("version", Integer, primary_key=True),
    Column("checksum", String, nullable=False),
    Column("applied_at", Float, nullable=False),
    Column("backup_path", Text),
)
