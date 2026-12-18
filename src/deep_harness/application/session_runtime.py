"""Session configuration and branching authority, independent of transport entry points."""

from deep_harness.application.capabilities import CAPABILITY_VERSION, WEB_TOOLS
from deep_harness.application.config import ContextSettings
from deep_harness.application.shell import resolve_shell_contract
from deep_harness.application.tools import assert_tool_schemas_supported, tool_definitions
from deep_harness.domain.context_policy import KERNEL_VERSION
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure.branches import BranchLedger
from deep_harness.infrastructure.policies import PolicyLedger
from deep_harness.runtime.harnesses import harness_contract

SNAPSHOT_VERSION = 7


def freeze_context_settings(
    settings: ContextSettings | None = None, *, model_identity: dict | None = None,
) -> dict:
    """Freeze the context policy into the session binding snapshot."""
    resolved = settings or ContextSettings()
    payload = {
        "version": KERNEL_VERSION,
        "settings": resolved.model_dump(mode="json"),
        "capability_version": CAPABILITY_VERSION,
    }
    if model_identity is not None:
        payload["model"] = dict(model_identity)
    return payload


class SessionRuntime:
    def __init__(
        self,
        store,
        scope,
        model,
        limits,
        mcp=None,
        web_settings=None,
        models=None,
        context_settings=None,
    ):
        self.store = store
        self.scope = scope
        self.model = model
        self.models = models
        self.limits = limits
        self.context_settings = context_settings or ContextSettings()
        self.mcp = mcp
        self.web_settings = web_settings
        self.policies = PolicyLedger(store)
        self.branches = BranchLedger(store)

    def snapshot(
        self,
        tools,
        *,
        engine="standard",
        harness="general",
        knowledge=None,
        mcp_catalog=None,
        model_id=None,
        coding_task=None,
        context_projection=None,
    ):
        model = self.select_model(model_id, tools)
        frozen_context = context_projection or freeze_context_settings(
            self.context_settings, model_identity=dict(model.identity)
        )
        if "model" not in frozen_context:
            frozen_context = {**frozen_context, "model": dict(model.identity)}
        shell_contract = resolve_shell_contract(self.scope)
        result = {
            "version": SNAPSHOT_VERSION,
            "engine": engine,
            "workspace": str(self.scope.workspace),
            "model": dict(model.identity),
            "tools": tool_definitions(tools, mcp_catalog, shell_contract=shell_contract),
            "shell_contract": shell_contract.as_dict(),
            "execution": self.limits.model_dump(),
            "context_projection": frozen_context,
            "model_request_timeout": model.request_timeout,
        }
        if self.models is not None:
            result["model_id"] = model_id or self.models.default
            result["model_revision"] = self.models.revision(result["model_id"])
        if self.scope.server_mode:
            result["server_mode"] = self.scope.server_mode
            result["executor_revision"] = self.scope.executor_revision
        if coding_task is not None:
            result["coding_task"] = coding_task
        if self.web_settings is not None and set(tools).intersection(WEB_TOOLS):
            result["web"] = {
                key: value
                for key, value in self.web_settings.model_dump(mode="json").items()
                if not key.endswith("_env") and key not in {"searxng_url", "firecrawl_url"}
            }
            result["web"]["endpoint_hash"] = fingerprint(
                [self.web_settings.searxng_url, self.web_settings.firecrawl_url]
            )
            if "pi" not in self.web_settings.routing:
                result["web"].pop("pi_providers", None)
        if knowledge is not None:
            result["knowledge"] = knowledge
        if harness != "general":
            result["harness"] = harness
            result["harness_contract"] = harness_contract(harness)
        mcp_names = [name for name in tools if name.startswith("mcp__")]
        if mcp_names:
            result["mcp_bindings"] = {name: mcp_catalog[name] for name in mcp_names}
        return result

    def select_model(self, model_id, tools):
        if self.models is None:
            if model_id is not None:
                raise DomainError("model_not_found", "This host uses its launch model")
            return self.model
        return self.models.get(model_id, tools=bool(tools))

    def supports_vision(self, model_id=None):
        if self.models is not None:
            return "vision" in self.models.capabilities(model_id)
        return getattr(self.model, "vision", False)

    async def session_vision(self, session_id):
        if self.models is None:
            return self.supports_vision()
        binding = await self.policies.get(session_id)
        return self.supports_vision(binding["snapshot"].get("model_id") if binding else None)

    async def require_vision(self, session):
        if not await self.session_vision(session.id):
            raise DomainError("model_capability", "The selected model cannot accept images")

    async def catalog_for(self, tools):
        if any(name.startswith("mcp__") for name in tools):
            if self.mcp is None:
                raise DomainError("mcp_unavailable", "MCP registry is not configured")
            servers = set()
            for name in tools:
                if name.startswith("mcp__"):
                    parts = name.split("__", 2)
                    if len(parts) != 3 or not parts[1] or not parts[2]:
                        raise DomainError(
                            "mcp_not_found", "MCP tool name must be mcp__server__tool"
                        )
                    servers.add(parts[1])
            return await self.mcp.discover(servers)
        return None

    async def validate(self, session):
        if session.permission_mode not in {"ask", "auto", "full"}:
            raise DomainError("runtime_mismatch", "Session permission mode is unsupported")
        binding = await self.policies.get(session.id)
        if binding is None:
            raise DomainError("runtime_unbound", "Session has no runtime binding")
        saved = binding["snapshot"]
        version = saved.get("version")
        if version != SNAPSHOT_VERSION:
            raise DomainError(
                "runtime_mismatch",
                f"Unsupported session snapshot version {version}; create a new session",
            )
        assert_tool_schemas_supported(saved.get("tools") or ())
        knowledge = saved.get("knowledge")
        catalog = await self.catalog_for(session.tools)
        projected = saved.get("context_projection")
        if not isinstance(projected, dict) or projected.get("version") != KERNEL_VERSION:
            raise DomainError("runtime_mismatch", "Session context policy is unsupported")
        current = self.snapshot(
            session.tools,
            engine=session.engine,
            harness=session.harness,
            knowledge=knowledge,
            mcp_catalog=catalog,
            model_id=saved.get("model_id"),
            coding_task=saved.get("coding_task"),
            context_projection=projected,
        )
        current["tools"] = saved.get("tools")
        if saved.get("mcp_bindings"):
            current["mcp_bindings"] = {
                name: catalog[name] for name in saved["mcp_bindings"] if catalog and name in catalog
            }
        await self.policies.assert_matches(session.id, current)

    async def status(self, session_id):
        status = await self.store.session_status(session_id, "operator")
        binding = await self.policies.get(session_id)
        saved = binding["snapshot"] if binding else {}
        knowledge = saved.get("knowledge")
        catalog = await self.catalog_for(status["session"].tools)
        status["vision"] = self.supports_vision(saved.get("model_id"))
        try:
            projected = saved.get("context_projection")
            current = self.snapshot(
                status["session"].tools,
                engine=status["session"].engine,
                harness=status["session"].harness,
                knowledge=knowledge,
                mcp_catalog=catalog,
                model_id=saved.get("model_id"),
                coding_task=saved.get("coding_task"),
                context_projection=projected if isinstance(projected, dict) else None,
            )
            current["tools"] = saved.get("tools")
        except DomainError as exc:
            if exc.code not in {"model_not_found", "model_secret_missing", "model_capability"}:
                raise
            status["runtime"] = {"binding": binding, "compatible": False, "error": exc.code}
            return status
        supported = True
        try:
            assert_tool_schemas_supported(saved.get("tools") or ())
        except DomainError:
            supported = False
        status["runtime"] = {
            "binding": binding,
            "current_snapshot": current,
            "current_fingerprint": fingerprint(current),
            "compatible": (
                binding is not None
                and supported
                and binding["fingerprint"] == fingerprint(current)
            ),
            "changed_fields": sorted(
                key for key in saved.keys() | current.keys() if saved.get(key) != current.get(key)
            ),
        }
        return status
