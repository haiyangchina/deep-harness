"""Deep Agents registration and prompts for the active runtimes."""

from deepagents.middleware import FilesystemMiddleware
from deepagents.profiles import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    register_harness_profile,
)

from deep_harness.runtime.kernel import system_prompt


def register_profile(provider: str, model_name: str) -> None:
    """Register the harness profile once per model identity.

    deepagents' native subagents, memory and summarisation are intentionally
    disabled: the project's own ledger-backed delegation and guard own those
    concerns. Keeping native capabilities off is what lets the same graph honour
    approval / receipt / generation-fencing / crash-recovery contracts.
    """
    register_harness_profile(
        f"{provider}:{model_name}",
        HarnessProfile(
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
            excluded_tools=frozenset({"read_file"}),
            excluded_middleware=frozenset({"SummarizationMiddleware"}),
        ),
    )


def system_prompt_for(base_prompt: str) -> str:
    return system_prompt(base_prompt)


def filesystem_middleware(backend) -> FilesystemMiddleware:
    """The virtual read_file middleware, kept on the boundary-aware backend."""
    return FilesystemMiddleware(backend=backend, tools=["read_file"])


SUBAGENT_GUIDES: dict[str, str] = {
    "review": (
        "Review the supplied change set as a read-only code reviewer. Return concise findings "
        "with file paths, line references and a concrete impact. Say when no issues were found."
    ),
    "research": (
        "Research this bounded question using only the granted sources. "
        "State uncertainty clearly and cite paths or source identifiers."
    ),
    "coding": (
        "Complete this bounded coding task using only granted tools. "
        "Inspect before editing, request approval for changes and commands, "
        "and report actual changes and test results."
    ),
}


def specialist_guide(kind: str) -> str:
    """The frozen child prompt for a delegation kind (research/coding/review)."""
    return SUBAGENT_GUIDES[kind]
