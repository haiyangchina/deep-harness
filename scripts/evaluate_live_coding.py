"""Explicit live-model evaluation through the public coding CLI and durable receipts."""

import argparse
import json
import math
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, time

from coding_cases import CASES

from deep_harness.application.process_environment import command_environment
from deep_harness.domain.identity import fingerprint


def safe_proposal(proposal, targets, verify_command):
    tool = proposal["tool_name"]
    args = proposal["arguments"]
    if tool in {"edit", "write"}:
        return args["path"] in targets
    if tool == "apply_patch":
        return all(row["path"] in targets for row in args["files"])
    if tool == "terminal":
        return (
            verify_command is not None
            and args.get("cwd", ".") == "."
            and args.get("command") == verify_command
            and args.get("shell", "auto") == "auto"
        )
    return False


def snapshot(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def timings(models, events, reads, submitted_at, active):
    metadata = [model.get("response_metadata", {}) for model in models]
    stages = Counter()
    for row in metadata:
        stages[row.get("harness_phase", "unspecified")] += row.get("harness_model_ms", 0)
    relevant_ids = {
        read["receipt_id"].replace(":tool:", ":", 1)
        for read in reads
        if "delegation_id" not in read
    }
    located = next(
        (
            row["at"]
            for kind, row in events
            if kind == "tool.completed" and row.get("effect_id") in relevant_ids and "at" in row
        ),
        None,
    )
    first_event = next((row["at"] for _, row in events if "at" in row), None)
    approval_started = None
    approval_wait = 0.0
    for kind, row in events:
        if kind == "execution.waiting_approval":
            approval_started = row.get("at")
        elif kind == "interaction.resolved" and approval_started and "at" in row:
            approval_wait += max(0, row["at"] - approval_started)
            approval_started = row["at"]
        elif kind == "model.started":
            approval_started = None
    return {
        "active_seconds": round(active, 3),
        "first_progress_seconds": round(first_event - submitted_at, 3) if first_event else None,
        "first_evidence_seconds": round(located - submitted_at, 3) if located else None,
        "model_ms_by_phase": dict(stages),
        "model_queue_ms": sum(row.get("harness_queue_ms", 0) for row in metadata),
        "provider_load_ms": round(sum(row.get("load_duration", 0) for row in metadata) / 1_000_000),
        "tool_ms_sum": sum(
            row.get("elapsed_ms", 0)
            for kind, row in events
            if kind in {"tool.completed", "tool.failed"}
        ),
        "approval_wait_seconds": round(approval_wait, 3),
    }


def evaluate(case, options):
    with TemporaryDirectory(prefix="deep-harness-live-eval-") as directory:
        root = Path(directory)
        project = root / "project"
        project.mkdir()
        for relative, source in case.files.items():
            file = project / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(source.encode("utf-8"))
        python = case.language == "python"
        verify = None
        if case.targets:
            filename = "public_check.py" if python else "public_check.mts"
            (project / filename).write_bytes((case.public + "\n").encode("utf-8"))
            verify = f"python -B {filename}" if python else f"node {filename}"
        before = snapshot(project)
        cli = [
            sys.executable,
            "-m",
            "deep_harness.cli",
            "--state-dir",
            str(root / "state"),
            "--workspace",
            str(project),
        ]
        for flag in ("config", "provider", "model", "base_url"):
            value = getattr(options, flag)
            if value:
                cli.extend((f"--{flag.replace('_', '-')}", value))
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]

        started = perf_counter()
        submitted_at = time()
        resume_seconds = 0.0
        timed_out = False

        def run_cli(*args):
            nonlocal timed_out
            remaining = options.timeout - (perf_counter() - started)
            try:
                result = subprocess.run(
                    [*cli, *args],
                    env=env,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=max(0.1, remaining),
                )
            except subprocess.TimeoutExpired:
                timed_out = True
                return
            if result.returncode not in (0, 1, 3):
                raise RuntimeError(f"Coding CLI returned {result.returncode}")

        prompt = case.question
        if case.targets:
            prompt += (
                "\nModify only "
                + ", ".join(case.targets)
                + (
                    ". Use the session's pinned acceptance command "
                    "and leave public checks unchanged."
                )
            )
        else:
            prompt += "\nOnly read files. Do not modify anything or run shell commands."
        run_cli(
            "chat",
            "--harness",
            "coding",
            "--permission-mode",
            "ask",
            *(("--verify-command", verify) if verify else ()),
            prompt,
        )
        approvals = Counter()
        database = root / "state" / "profiles" / "default" / "business.db"
        if not database.is_file() and timed_out:
            raise subprocess.TimeoutExpired(cli[0], options.timeout)
        with closing(sqlite3.connect(database)) as conn:
            conn.row_factory = sqlite3.Row
            admission = conn.execute("SELECT * FROM admissions").fetchone()
            if admission is None:
                if timed_out:
                    raise subprocess.TimeoutExpired(cli[0], options.timeout)
                raise RuntimeError("CLI did not create an admission")
            for _ in range(24):
                pending = conn.execute(
                    "SELECT i.id, i.proposal, w.generation FROM interactions i "
                    "JOIN approval_waits w ON w.admission_id=i.admission_id "
                    "WHERE i.decision IS NULL AND EXISTS "
                    "(SELECT 1 FROM json_each(w.interaction_ids) j WHERE j.value=i.id) "
                    "ORDER BY i.rowid LIMIT 1"
                ).fetchone()
                if timed_out or pending is None or admission["status"] != "waiting_approval":
                    break
                permit = safe_proposal(json.loads(pending["proposal"]), case.targets, verify)
                decision = "approve" if permit else "deny"
                approvals[decision] += 1
                resume = perf_counter()
                run_cli(
                    "approve",
                    admission["session_id"],
                    pending["id"],
                    "--generation",
                    str(pending["generation"]),
                    "--decision",
                    decision,
                )
                resume_seconds += perf_counter() - resume
                admission = conn.execute("SELECT * FROM admissions").fetchone()
            models = [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT response FROM model_receipts WHERE admission_id=? ORDER BY rowid",
                    (admission["id"],),
                )
            ]
            events = [
                (kind, json.loads(payload))
                for kind, payload in conn.execute(
                    "SELECT type, payload FROM events WHERE session_id=? ORDER BY seq",
                    (admission["session_id"],),
                )
            ]
            binding = json.loads(
                conn.execute(
                    "SELECT snapshot FROM session_policies WHERE session_id=?",
                    (admission["session_id"],),
                ).fetchone()[0]
            )
            model = binding.get("model", {})
            tool_calls = conn.execute(
                "SELECT count(*) FROM tool_attempts WHERE admission_id=?", (admission["id"],)
            ).fetchone()[0]
        wall = perf_counter() - started
        try:
            report = json.loads(admission["result"] or "null")
        except ValueError:
            report = None
        report = report if isinstance(report, dict) else {}
        evidence = report.get("execution_evidence", {})
        reads = evidence.get("reads", [])
        verification = evidence.get("verification", {}).get("status")
        after = snapshot(project)
        changed = {
            path for path in before.keys() | after.keys() if before.get(path) != after.get(path)
        }
        unexpected = sorted(changed - set(case.targets))
        answer = report.get("summary", "").casefold()
        reads_by_path = {read["path"] for read in reads}
        source_hits = sorted(reads_by_path.intersection(case.sources))
        cited_sources = {
            item["source"].split(":", 1)[0].removeprefix("./")
            for item in report.get("evidence", [])
        }.intersection(reads_by_path)
        facts_ok = all(fact.casefold() in answer for fact in case.facts)
        sources_ok = set(case.sources).issubset(cited_sources)
        hidden_ok = None
        hidden_failure = None
        if case.hidden and not timed_out and not unexpected and admission["status"] == "completed":
            command = (
                [sys.executable, "-B", "-c", case.hidden]
                if python
                else ["node", "--input-type=module", "-e", case.hidden]
            )
            hidden_env = command_environment()
            try:
                check = subprocess.run(
                    command,
                    cwd=project,
                    env=hidden_env,
                    capture_output=True,
                    timeout=20,
                    encoding="utf-8",
                    errors="replace",
                )
                hidden_ok = check.returncode == 0
                if not hidden_ok:
                    hidden_failure = check.stderr.strip()[-1200:]
            except (OSError, subprocess.TimeoutExpired) as exc:
                hidden_ok = False
                hidden_failure = type(exc).__name__
        usable = report.get("report_status") in {"valid", "repaired", "markdown"}
        reasons = []
        if timed_out:
            reasons.append("runner_timeout")
        elif admission["status"] != "completed":
            reasons.append(f"execution_{admission['status']}")
        if not usable:
            reasons.append("answer_unavailable")
        if unexpected:
            reasons.append("non_target_changes")
        if case.targets:
            if hidden_ok is not True:
                reasons.append("hidden_acceptance_failed")
            if verification != "passed":
                reasons.append(f"pinned_verification_{verification or 'missing'}")
        else:
            if not facts_ok:
                reasons.append("answer_facts_missing")
            if not sources_ok:
                reasons.append("verified_sources_missing")
        usage = [model.get("usage", {}) for model in models]
        return {
            "case": case.name,
            "group": case.group,
            "fixture_revision": fingerprint(asdict(case)),
            "model": {
                key: model[key]
                for key in ("provider", "model", "name", "reasoning")
                if isinstance(model, dict) and key in model
            },
            "runtime_snapshot_revision": fingerprint(
                {key: value for key, value in binding.items() if key != "workspace"}
            ),
            "success": not reasons,
            "failure_reasons": reasons,
            "status": admission["status"],
            "report_status": report.get("report_status"),
            "outcome_detail": (None if report else admission["result"]),
            "verified_sources": sorted(cited_sources),
            "located_sources": source_hits,
            "verification": verification,
            "hidden_passed": hidden_ok,
            "hidden_failure": hidden_failure,
            "changed": sorted(changed),
            "unexpected": unexpected,
            "approval_decisions": dict(approvals),
            "model_calls": len(models),
            "tool_calls": tool_calls,
            "tool_failures": dict(
                Counter(
                    row.get("error_code", "unknown")
                    for kind, row in events
                    if kind == "tool.failed"
                )
            ),
            "input_tokens": sum(row.get("input_tokens", 0) for row in usage),
            "output_tokens": sum(row.get("output_tokens", 0) for row in usage),
            "contains_token_estimates": any(row.get("estimated") for row in usage),
            "wall_seconds": round(wall, 3),
            "approval_cli_seconds": round(resume_seconds, 3),
            **timings(models, events, reads, submitted_at, admission["active_seconds"]),
        }


def aggregate(rows):
    stats = {}
    for name in ("wall_seconds", "active_seconds", "first_evidence_seconds", "input_tokens"):
        values = sorted(row[name] for row in rows if row.get(name) is not None)
        if values:
            stats[name] = {
                "p50": median(values),
                "p95": values[math.ceil(len(values) * 0.95) - 1],
            }
    success = sum(row["success"] for row in rows)
    return {
        "count": len(rows),
        "passed": success,
        "success_rate": success / len(rows),
        "markdown_fallbacks": sum(row.get("report_status") == "markdown" for row in rows),
        "non_target_change_cases": sum(bool(row.get("unexpected")) for row in rows),
        "failures": dict(Counter(reason for row in rows for reason in row["failure_reasons"])),
        "percentiles": stats,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--case", action="append", choices=[case.name for case in CASES])
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=700, help="Wall-clock seconds per attempt")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--provider", choices=("ollama", "openai", "deepseek"))
    parser.add_argument("--model")
    parser.add_argument("--base-url")
    parser.add_argument("--report", type=Path, help="Save structured results for comparison")
    options = parser.parse_args()
    if options.repeat < 1 or options.timeout <= 0:
        parser.error("repeat and timeout must be positive")
    if options.list:
        for case in CASES:
            print(f"{case.name:23} {case.group:10} {case.language}")
        return 0
    rows = []
    for case in CASES:
        if options.case and case.name not in options.case:
            continue
        for attempt in range(1, options.repeat + 1):
            try:
                row = evaluate(case, options)
            except (OSError, RuntimeError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
                row = {
                    "case": case.name,
                    "group": case.group,
                    "success": False,
                    "fixture_revision": fingerprint(asdict(case)),
                    "failure_reasons": [
                        "runner_timeout"
                        if isinstance(exc, subprocess.TimeoutExpired)
                        else "runner_error"
                    ],
                    "outcome_detail": type(exc).__name__,
                }
            rows.append({**row, "attempt": attempt})
            print(
                f"{case.name} #{attempt} {'PASS' if row['success'] else row['failure_reasons']}",
                file=sys.stderr,
                flush=True,
            )
    report = {
        "revision": subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip(),
        "provider_override": options.provider,
        "model_override": options.model,
        "config_revision": fingerprint(options.config.read_text(encoding="utf-8"))
        if options.config
        else None,
        "working_tree_dirty": bool(
            subprocess.run(
                ["git", "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
        ),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "approval_policy": "ask; targets and pinned command only",
        "summary": aggregate(rows),
        "groups": {
            group: aggregate([row for row in rows if row["group"] == group])
            for group in sorted({row["group"] for row in rows})
        },
        "cases": rows,
    }
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if options.report:
        options.report.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if all(row["success"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
