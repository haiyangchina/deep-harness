"""Cross-platform shell contract: resolution, rendering, schema, hints and prompt wiring."""

import json
from types import SimpleNamespace

import pytest
from test_atomic_tools import ScriptModel

from deep_harness.application.shell import resolve_local_shell, resolve_shell_contract
from deep_harness.application.tools import tool_definitions
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.domain.shell_contract import (
    SANDBOX_SHELL,
    TERMINAL_TOOL,
    ShellContract,
    mismatch_hint,
    terminal_description,
    terminal_guidance,
)
from deep_harness.runtime.models import LangChainModel


def which_for(names):
    return lambda name: f"/fake/{name}" if name in names else None


def test_local_windows_prefers_pwsh_when_available():
    contract = resolve_local_shell(which=which_for({"pwsh", "powershell"}), platform="nt")
    assert contract.dialect == "powershell"
    assert contract.executable == "pwsh"
    assert contract.label == "PowerShell 7"
    assert contract.and_or is True
    assert contract.env_prefix is False


def test_local_windows_falls_back_to_windows_powershell():
    contract = resolve_local_shell(which=which_for({"powershell"}), platform="nt")
    assert contract.executable == "powershell"
    assert contract.label == "Windows PowerShell 5.1"
    assert contract.and_or is False
    assert "&&" in terminal_guidance(contract)


def test_local_posix_prefers_bash_and_falls_back_to_sh():
    bash = resolve_local_shell(which=which_for({"bash", "sh"}), platform="posix")
    assert bash.executable == "bash"
    assert bash.label == "Bash"
    assert bash.dialect == "posix"
    sh = resolve_local_shell(which=which_for({"sh"}), platform="posix")
    assert sh.executable == "sh"
    assert sh.dialect == "posix"


def test_resolution_requires_an_available_shell():
    with pytest.raises(DomainError) as exc:
        resolve_local_shell(which=which_for(set()), platform="nt")
    assert exc.value.code == "shell_unavailable"


def test_sandbox_scope_is_always_posix_regardless_of_host():
    contract = resolve_shell_contract(SimpleNamespace(server_mode="sandbox"))
    assert contract is SANDBOX_SHELL
    assert contract.dialect == "posix"
    guidance = terminal_guidance(contract)
    assert "POSIX shell (sandbox)" in guidance
    assert "POSIX shell syntax" in guidance
    assert "Get-ChildItem" in guidance  # listed as forbidden PowerShell cmdlets


def test_guidance_is_dialect_specific():
    ps = ShellContract("powershell", "powershell", "Windows PowerShell 5.1", False, False)
    guidance = terminal_guidance(ps)
    assert "Select-String" in guidance
    assert "NOT supported" in guidance and "&&" in guidance
    posix = ShellContract("posix", "bash", "Bash", True, True)
    guidance = terminal_guidance(posix)
    assert "POSIX shell syntax" in guidance
    assert "FOO=1 cmd" in guidance


def test_terminal_tool_schema_has_no_shell_selector_and_matches_contract():
    contract = ShellContract("powershell", "powershell", "Windows PowerShell 5.1", False, False)
    definition = next(
        spec
        for spec in tool_definitions((TERMINAL_TOOL,), shell_contract=contract)
        if spec["name"] == TERMINAL_TOOL
    )
    properties = definition["parameters"]["properties"]
    assert "shell" not in properties
    assert set(properties) == {"command", "cwd", "timeout_seconds", "purpose"}
    assert "auto" not in json.dumps(definition["parameters"])
    assert definition["description"] == terminal_description(contract)
    assert "Windows PowerShell 5.1" in definition["description"]
    assert "per call" in definition["description"]


def test_mismatch_hint_for_windows_powershell():
    contract = ShellContract("powershell", "powershell", "Windows PowerShell 5.1", False, False)
    stderr = "grep : 无法将“grep”项识别为 cmdlet、函数、脚本文件或可运行程序的名称。"
    hint = mismatch_hint(contract, 'find . -maxdepth 2 | grep "*.py"', stderr)
    assert "Windows PowerShell 5.1" in hint
    assert "Select-String" in hint
    assert "POSIX shell syntax" in mismatch_hint(
        contract, "grep foo file.txt", "grep : CommandNotFoundException"
    )
    and_or = mismatch_hint(
        contract,
        "Get-ChildItem && Write-Output hi",
        "标记“&&”不是此版本中的有效语句分隔符。",
    )
    assert "&&" in and_or
    assert mismatch_hint(contract, "Get-ChildItem", stderr) is None
    assert mismatch_hint(contract, "grep foo bar", "") is None
    assert mismatch_hint(contract, "grep foo bar", "some unrelated failure") is None


def test_mismatch_hint_for_posix_shell():
    contract = ShellContract("posix", "bash", "Bash", True, True)
    stderr = "bash: line 1: Get-ChildItem: command not found"
    hint = mismatch_hint(contract, "Get-ChildItem -Recurse", stderr)
    assert "Bash" in hint and "POSIX" in hint
    assert mismatch_hint(contract, "grep foo bar", "grep: foo: No such file") is None
    assert mismatch_hint(contract, "Get-ChildItem", "Get-ChildItem: command not found") is not None


class PromptRecordingModel(ScriptModel):
    prompts: list[str] = []

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.prompts.append(next((m.content for m in messages if m.type == "system"), ""))
        return super()._generate(messages, stop, run_manager, **kwargs)


async def test_deep_runtime_prompt_carries_the_same_contract(tmp_path, monkeypatch):
    powershell = ShellContract(
        "powershell", "powershell", "Windows PowerShell 5.1", False, False
    )
    monkeypatch.setattr(
        "deep_harness.application.tools.resolve_shell_contract", lambda scope=None: powershell
    )
    monkeypatch.setattr(
        "deep_harness.runtime.deep.resolve_shell_contract", lambda scope=None: powershell
    )

    async def fake_terminal(arguments, path, contract=None):
        return {"exit_code": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr("deep_harness.application.tools.run_terminal", fake_terminal)
    model = PromptRecordingModel(
        calls=[{"name": TERMINAL_TOOL, "args": {"command": "Write-Output ok"}}], prompts=[]
    )
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda scope: LangChainModel(model)
    )
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create",
            "Use terminal",
            (TERMINAL_TOOL,),
            engine="deep",
            permission_mode="full",
            full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "send", "run")
        await app.wait_idle()
        assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
        assert model.prompts
        assert terminal_guidance(powershell) in model.prompts[-1]
        binding = (await app.sessions.status(session.id))["runtime"]["binding"]
        assert binding["snapshot"]["shell_contract"] == powershell.as_dict()
    finally:
        await host.close()


async def test_failed_terminal_result_carries_dialect_hint(tmp_path, monkeypatch):
    powershell = ShellContract(
        "powershell", "powershell", "Windows PowerShell 5.1", False, False
    )
    monkeypatch.setattr(
        "deep_harness.application.tools.resolve_shell_contract", lambda scope=None: powershell
    )
    monkeypatch.setattr(
        "deep_harness.runtime.standard.resolve_shell_contract", lambda scope=None: powershell
    )

    async def fake_terminal(arguments, path, contract=None):
        assert contract == powershell
        return {
            "exit_code": 1,
            "stdout": "",
            "stderr": "grep : 无法将“grep”项识别为 cmdlet、函数、脚本文件或可运行程序的名称。",
        }

    monkeypatch.setattr("deep_harness.application.tools.run_terminal", fake_terminal)
    calls = [{"name": TERMINAL_TOOL, "args": {"command": 'find . -type f | grep "*.py"'}}]
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda scope: LangChainModel(ScriptModel(calls=calls))
    )
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create",
            "Use terminal",
            (TERMINAL_TOOL,),
            permission_mode="full",
            full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "send", "search files")
        await app.wait_idle()
        assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
        history = await app.store.history(session.id)
        tool_rows = [row for row in history if row["role"] == "tool"]
        payload = json.loads(tool_rows[0]["content"])
        assert payload["exit_code"] == 1
        assert "hint" in payload
        assert "Windows PowerShell 5.1" in payload["hint"]
    finally:
        await host.close()
