"""Explicit shell commands with bounded output and owned process-tree cleanup."""

import asyncio
import base64
import codecs
import ctypes
import os
import shutil
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from deep_harness.application.process_environment import command_environment
from deep_harness.domain.models import DomainError
from deep_harness.domain.shell_contract import SANDBOX_SHELL, ShellContract
from deep_harness.infrastructure.windows_job import WindowsJob
from deep_harness.server_config import number


class TerminalArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str = Field(min_length=1, max_length=number("shell.command_max_length"))
    cwd: str = Field(default=".", min_length=1)
    timeout_seconds: float = Field(
        default=number("shell.timeout_seconds"), ge=1, le=number("shell.timeout_seconds_max")
    )
    purpose: Literal["general", "reproduce", "verify"] = Field(
        default="general",
        description="Use reproduce for baseline tests and verify for tests after changes.",
    )


def resolve_local_shell(which=shutil.which, *, platform=None) -> ShellContract:
    """Resolve the host-local terminal contract; the model never chooses a shell."""
    platform = platform or os.name
    if platform == "nt":
        for name, label, and_or in (
            ("pwsh", "PowerShell 7", True),
            ("powershell", "Windows PowerShell 5.1", False),
        ):
            if which(name):
                return ShellContract(
                    dialect="powershell",
                    executable=name,
                    label=label,
                    and_or=and_or,
                    env_prefix=False,
                )
        raise DomainError("shell_unavailable", "PowerShell is not installed or not on PATH")
    for name, label in (("bash", "Bash"), ("sh", "POSIX shell (sh)")):
        if which(name):
            return ShellContract(
                dialect="posix", executable=name, label=label, and_or=True, env_prefix=True
            )
    raise DomainError("shell_unavailable", "No POSIX shell is installed or on PATH")


def resolve_shell_contract(scope=None) -> ShellContract:
    """Resolve the contract for an execution scope.

    A server sandbox is always a Linux container with a POSIX shell, even when
    the host desktop runs Windows. Local workspaces use the host-native shell.
    """
    if scope is not None and getattr(scope, "server_mode", None) == "sandbox":
        return SANDBOX_SHELL
    return resolve_local_shell()


def shell_command(arguments, workspace_path, contract: ShellContract | None = None):
    cwd = workspace_path(arguments.cwd)
    if not cwd.is_dir():
        raise DomainError("command_cwd", "Command working directory does not exist")
    if "\x00" in arguments.command:
        raise DomainError("command_argument", "Command contains a NUL character")
    contract = contract or resolve_local_shell()
    executable = shutil.which(contract.executable)
    if executable is None:
        raise DomainError(
            "shell_unavailable", f"{contract.label} is not installed or not on PATH"
        )
    if contract.dialect == "powershell":
        flags = ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
    elif Path(executable).name.lower().startswith("bash"):
        flags = ["--noprofile", "--norc", "-c"]
    else:
        flags = ["-c"]
    command = arguments.command
    payload = None
    if contract.dialect == "powershell":
        # Use stdin so encoding does not expand the command beyond the OS argv limit.
        payload = base64.b64encode(command.encode("utf-8"))
        # Parse user syntax only after the console can emit UTF-8 diagnostics.
        command = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()\n"
            "$OutputEncoding = [Console]::OutputEncoding\n"
            "$ErrorActionPreference = 'Stop'\n"
            "$commandBytes = [Convert]::FromBase64String([Console]::In.ReadToEnd())\n"
            ". ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString($commandBytes)))\n"
            "if (-not $?) { exit 1 }; exit $LASTEXITCODE"
        )
    return [executable, *flags, command], cwd, payload


def windows_output_encodings():
    if os.name != "nt":
        return ()
    kernel = ctypes.windll.kernel32
    codepages = dict.fromkeys((kernel.GetOEMCP(), kernel.GetACP()))
    return tuple(f"cp{page}" for page in codepages if page and page != 65001)


def decode_output(data, decoder, fallback_encodings, *, final=False):
    pending = decoder.getstate()[0]
    try:
        return decoder.decode(data, final=final), decoder
    except UnicodeDecodeError:
        # Keep any bytes buffered at a pipe boundary when switching encodings.
        data = pending + data
    for encoding in fallback_encodings:
        try:
            candidate = codecs.getincrementaldecoder(encoding)(errors="strict")
            return candidate.decode(data, final=final), candidate
        except (LookupError, UnicodeDecodeError):
            continue
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    return decoder.decode(data, final=final), decoder


async def drain_output(stream, on_output=None, *, live=False, fallback_encodings=()):
    data = bytearray()
    total = 0
    previews = 0
    utf8 = codecs.getincrementaldecoder("utf-8")
    errors = "strict" if fallback_encodings else "replace"
    decoder = utf8(errors=errors)
    while chunk := await stream.read(number("streams.read_chunk_bytes")):
        if on_output is not None and (live or (total < 4096 and previews < 8)):
            preview, decoder = decode_output(
                chunk if live else chunk[: 4096 - total], decoder, fallback_encodings
            )
            if preview:
                await on_output(preview)
                previews += 1
        total += len(chunk)
        data.extend(chunk[: max(0, number("shell.stream_limit_bytes") - len(data))])
    if on_output is not None and (live or (total <= 4096 and previews < 8)):
        tail, _ = decode_output(b"", decoder, fallback_encodings, final=True)
        if tail:
            await on_output(tail)
    truncated = total > len(data)
    output, _ = decode_output(
        bytes(data), utf8(errors=errors), fallback_encodings, final=not truncated
    )
    return output, truncated


async def stop_tree(process):
    if os.name == "nt":
        # taskkill /T covers shell-launched children as well as the shell itself.
        killer = await asyncio.create_subprocess_exec(
            str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
            "/PID",
            str(process.pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        await killer.wait()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode is None:
        process.kill()
    await process.wait()


async def run_terminal(
    arguments: TerminalArgs,
    workspace_path,
    contract: ShellContract | None = None,
    *,
    on_output=None,
    live=False,
    git_ceiling=None,
):
    contract = contract or resolve_local_shell()
    argv, cwd, payload = shell_command(arguments, workspace_path, contract)
    environment = command_environment()
    if git_ceiling is not None:
        environment["GIT_CEILING_DIRECTORIES"] = str(git_ceiling)
    options = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=environment,
        stdin=asyncio.subprocess.DEVNULL if payload is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **options,
    )
    async def output(channel, text):
        await on_output(channel, text)

    fallback_encodings = windows_output_encodings()
    readers = asyncio.gather(
        drain_output(
            process.stdout,
            (lambda text: output("stdout", text)) if on_output else None,
            live=live,
            fallback_encodings=fallback_encodings,
        ),
        drain_output(
            process.stderr,
            (lambda text: output("stderr", text)) if on_output else None,
            live=live,
            fallback_encodings=fallback_encodings,
        ),
    )
    job = None
    try:
        if os.name == "nt":
            job = WindowsJob(process.pid)
        async with asyncio.timeout(arguments.timeout_seconds):
            if payload is not None:
                try:
                    with suppress(BrokenPipeError, ConnectionResetError):
                        process.stdin.write(payload)
                        await process.stdin.drain()
                finally:
                    process.stdin.close()
            stdout, stderr = await asyncio.shield(readers)
            code = await process.wait()
    finally:
        # Also reap descendants left behind after a successful shell exit.
        if job is not None:
            job.close()
            await process.wait()
        else:
            await stop_tree(process)
        await readers
    return {
        "exit_code": code,
        "stdout": stdout[0],
        "stderr": stderr[0],
        "stdout_truncated": stdout[1],
        "stderr_truncated": stderr[1],
    }
