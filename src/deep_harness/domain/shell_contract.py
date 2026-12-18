"""Frozen shell dialect contract shared by prompts, tool schemas, executors and hints.

The contract is resolved once per execution scope (local workspace or server
sandbox) and rendered into every model-facing surface from this single source.
It is pure data plus pure text functions, independent of frameworks and I/O.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Literal

TERMINAL_TOOL = "terminal"

Dialect = Literal["posix", "powershell"]


@dataclass(frozen=True)
class ShellContract:
    dialect: Dialect
    executable: str
    label: str
    and_or: bool
    env_prefix: bool

    def as_dict(self) -> dict:
        return asdict(self)


SANDBOX_SHELL = ShellContract(
    dialect="posix",
    executable="sh",
    label="POSIX shell (sandbox)",
    and_or=True,
    env_prefix=True,
)


def terminal_guidance(contract: ShellContract) -> str:
    """The system-prompt section describing the active terminal dialect."""
    if contract.dialect == "powershell":
        rules = (
            f"Active terminal: {contract.label} ({contract.executable}), PowerShell syntax. "
            "The terminal tool always runs this shell; do not write POSIX shell syntax for it. "
            "Use Get-ChildItem instead of find/ls flags, Select-String instead of grep, "
            "Get-Content instead of cat/head/tail, and $env:NAME='value' instead of FOO=1 cmd "
            "or export. Do not use grep, find, sed, awk, cat, head, tail, wc, export, or "
            "FOO=1 cmd."
        )
        if contract.and_or:
            rules += " && and || are supported in PowerShell 7."
        else:
            rules += (
                " && and || are NOT supported in Windows PowerShell 5.1; chain with ';' and "
                "check $LASTEXITCODE, for example: cmd1; if ($LASTEXITCODE -eq 0) { cmd2 }."
            )
    else:
        rules = (
            f"Active terminal: {contract.label} ({contract.executable}), POSIX shell syntax. "
            "Use POSIX commands, pipes and FOO=1 cmd environment prefixes. Do not use "
            "PowerShell cmdlets such as Get-ChildItem, Select-String, Get-Content, "
            "Write-Output or $env:NAME syntax."
        )
    return (
        f" {rules} Prefer list_files, search_files and read_files for code exploration; "
        "use the terminal for builds, tests, git and explicitly requested commands. "
        "If a command fails with a missing command, rewrite it in this dialect instead of "
        "retrying the same syntax."
    ).strip()


def terminal_description(contract: ShellContract) -> str:
    """The model-facing tool description generated from the contract."""
    return (
        f"Execute a command in the active terminal ({contract.label}, {contract.dialect} "
        "syntax) in workspace-relative cwd, subject to the session approval mode. "
        f"{terminal_guidance(contract)} "
        "Supports pipes, redirects and PATH commands. Returns exit_code, stdout/stderr, "
        "truncation flags (64 KiB per stream) and a hint when the command looks like a "
        "dialect mismatch. Timeout 1-120 seconds. Runs as the current OS user, without "
        "ambient secret env vars; the shell is not a filesystem sandbox. A timeout has an "
        "unknown effect outcome. Every command follows the session approval mode: per call "
        "in ask and auto, and exempt in full."
    )


_POSIX_ONLY = re.compile(
    r"(?im)(?:^|[|;&]\s*)(?:sudo\s+)?"
    r"(?:grep|egrep|fgrep|sed|awk|cat|head|tail|wc|export)\b"
    r"|(?:^|[|;&]\s*)find\s+[^|;&]*\s-(?:maxdepth|mindepth|type|name|exec|print)\b"
    r"|^\s*[A-Za-z_][A-Za-z0-9_]*=\S+\s+\S"
)
_AND_OR = re.compile(r"&&|\|\|")
_POWERSHELL_ONLY = re.compile(
    r"(?i)\b(?:Get-ChildItem|Select-String|Get-Content|Get-Item|Test-Path|Write-Output|"
    r"Set-Location|Get-Location)\b|\$env:"
)
_POWERSHELL_NOT_FOUND = re.compile(
    r"CommandNotFoundException"
    r"|not recognized as (?:an internal or external command|the name of a cmdlet"
    r"|the name of a cmdlet, function|a cmdlet)",
    re.I,
)
_POWERSHELL_NOT_FOUND_ZH = re.compile(
    r"无法将.{0,80}?项识别为.{0,10}?cmdlet|不是内部或外部命令",
)
_POWERSHELL_SYNTAX = re.compile(
    r"not a valid statement separator|不是此版本中的有效语句分隔符|"
    r"ParserError|Missing expression after|意外的标记|未能识别",
    re.I,
)
_POSIX_NOT_FOUND = re.compile(
    r"(?:^|:\s*)(?:[^:\r\n]*:\s*)?(?:command not found|未找到命令)",
    re.I,
)


def mismatch_hint(contract: ShellContract, command: str, stderr: str) -> str | None:
    """Return an actionable hint when a failed command looks like the wrong dialect."""
    if not stderr:
        return None
    if contract.dialect == "powershell":
        posix_syntax = bool(_POSIX_ONLY.search(command))
        unsupported_and_or = not contract.and_or and bool(_AND_OR.search(command))
        if not (posix_syntax or unsupported_and_or):
            return None
        not_found = bool(
            _POWERSHELL_NOT_FOUND.search(stderr) or _POWERSHELL_NOT_FOUND_ZH.search(stderr)
        )
        if not (not_found or _POWERSHELL_SYNTAX.search(stderr)):
            return None
        details = []
        if posix_syntax:
            details.append("The command uses POSIX shell syntax.")
        if unsupported_and_or:
            details.append(
                "Windows PowerShell 5.1 does not support && or ||; chain commands with ';' "
                "and check $LASTEXITCODE."
            )
        return (
            f"Hint: the active terminal is {contract.label} (PowerShell syntax). "
            f"{' '.join(details)} Rewrite it with PowerShell cmdlets (Get-ChildItem, "
            "Select-String, Get-Content), set variables with $env:NAME='value', and use "
            "list_files/search_files/read_files for code exploration instead of shell search "
            "tools."
        )
    if _POSIX_NOT_FOUND.search(stderr) and _POWERSHELL_ONLY.search(command):
        return (
            f"Hint: the active terminal is {contract.label} (POSIX shell syntax). "
            "The command uses PowerShell syntax; rewrite it with POSIX commands and pipes "
            "(ls, grep, cat, export) or use list_files/search_files/read_files."
        )
    return None
