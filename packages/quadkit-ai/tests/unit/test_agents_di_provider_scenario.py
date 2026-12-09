"""Scenario tests: ``AgentsProvider`` register/boot DI lifecycle.

Covers the agents DI provider against a dict-backed fake container:

- ``register`` — disabled short-circuit (config only), enabled path
  (shared ``ToolRegistryImpl`` bound under both concrete and protocol
  tokens, executor/observability/strategy-registry/speculation
  singletons),
- ``boot`` — required LLM resolution, every optional integration
  (governance, guard pipeline, memory, metrics recorder, tracer,
  event bus, module graph, working memory, session manager, skill
  executor/registry) wired into the constructed
  ``AgentExecutorImpl`` and re-bound under both tokens, missing
  optional dependencies degrading to ``None``,
- ``from_config`` / ``shutdown`` / ``health_check``.

No real LLM, network, or storage is touched.
"""

from __future__ import annotations

from types import SimpleNamespace

from quadkit.ai.agents.config import AgentConfig
from quadkit.ai.agents.di.provider import AgentsProvider
from quadkit.ai.agents.executor.executor import AgentExecutorImpl
from quadkit.ai.agents.observability import AgentMetrics, AgentTracer
from quadkit.ai.agents.tools.registry import ToolRegistryImpl
from quadkit.contracts.core.health import HealthStatus
from quadkit.contracts.core.provider import ProviderPriority


class _FakeContainer:
    """Dict-backed container implementing the registrar + resolver surface."""

    def __init__(self) -> None:
        self._store: dict[object, object] = {}
        self.binds: list[tuple[object, object]] = []

    def singleton(self, key, value):
        self._store[key] = value

    def transient(self, key, factory):
        self._store[key] = factory

    def bind(self, key, value):
        self.binds.append((key, value))
        self._store[key] = value

    def has(self, key) -> bool:
        return key in self._store

    async def resolve(self, key):
        if key not in self._store:
            raise KeyError(f"unresolvable: {key}")
        return self._store[key]

    async def resolve_optional(self, key):
        return self._store.get(key)


def _llm() -> SimpleNamespace:
    return SimpleNamespace(model="gpt-5", provider="openai")


class _Recorder:
    def __init__(self) -> None:
        self.records: list = []


class TestRegister:
    async def test_disabled_registers_config_only(self):
        container = _FakeContainer()
        provider = AgentsProvider(AgentConfig(enabled=False))
        await provider.register(container)
        assert container._store[AgentConfig].enabled is False  # noqa: SLF001
        assert container._store.get(ToolRegistryImpl) is None  # noqa: SLF001
        assert container._store.get(AgentMetrics) is None  # noqa: SLF001

    async def test_enabled_registers_infrastructure(self):
        container = _FakeContainer()
        provider = AgentsProvider(AgentConfig(enabled=True))
        await provider.register(container)

        registry = container._store[ToolRegistryImpl]  # noqa: SLF001
        from quadkit.contracts.ai import ToolRegistryProtocol

        # shared instance under both tokens
        assert container._store[ToolRegistryProtocol] is registry  # noqa: SLF001
        assert isinstance(registry, ToolRegistryImpl)

        from quadkit.contracts.ai import AgentExecutorProtocol

        # classes bound at register time; boot rebinds constructed instances
        assert container._store[AgentExecutorImpl] is AgentExecutorImpl  # noqa: SLF001
        assert (
            container._store[AgentExecutorProtocol] is AgentExecutorImpl  # noqa: SLF001
        )
        assert container._store[AgentMetrics] is AgentMetrics  # noqa: SLF001
        assert container._store[AgentTracer] is AgentTracer  # noqa: SLF001

        from quadkit.ai.agents.strategies.strategy_registry import (
            AgentStrategyRegistry,
        )

        registry_instance = container._store[AgentStrategyRegistry]  # noqa: SLF001
        assert isinstance(registry_instance, AgentStrategyRegistry)

        from quadkit.ai.agents.speculation.draft_verify import DraftVerifyExecutor
        from quadkit.ai.agents.speculation.predictor import (
            KeywordToolCallPredictor,
        )
        from quadkit.ai.agents.speculation.prefetcher import (
            SpeculativeToolPreFetcher,
        )

        assert container._store[KeywordToolCallPredictor] is (  # noqa: SLF001
            KeywordToolCallPredictor
        )
        assert container._store[SpeculativeToolPreFetcher] is (  # noqa: SLF001
            SpeculativeToolPreFetcher
        )
        assert container._store[DraftVerifyExecutor] is DraftVerifyExecutor  # noqa: SLF001

    async def test_default_config_is_enabled(self):
        container = _FakeContainer()
        provider = AgentsProvider()
        await provider.register(container)
        assert container._store[AgentConfig].enabled is True  # noqa: SLF001


class TestBoot:
    async def test_disabled_boot_is_noop(self):
        container = _FakeContainer()
        provider = AgentsProvider(AgentConfig(enabled=False))
        await provider.boot(container)
        assert container.binds == []

    async def test_boot_requires_llm(self):
        container = _FakeContainer()
        provider = AgentsProvider(AgentConfig(enabled=True))
        await provider.register(container)
        # no LLMClientProtocol registered
        try:
            await provider.boot(container)
            raised = False
        except KeyError:
            raised = True
        assert raised
        assert container.binds == []

    async def test_boot_full_integration(self):
        container = _FakeContainer()
        provider = AgentsProvider(AgentConfig(enabled=True))
        await provider.register(container)

        from quadkit.contracts.ai import AgentExecutorProtocol
        from quadkit.contracts.ai.governance import AIGovernanceProtocol
        from quadkit.contracts.ai.guards import GuardPipelineProtocol
        from quadkit.contracts.ai.llm import LLMClientProtocol
        from quadkit.contracts.ai.memory import WorkingMemoryProtocol
        from quadkit.contracts.ai.session import SessionManagerProtocol
        from quadkit.contracts.ai.skills import (
            SkillExecutorProtocol,
            SkillRegistryProtocol,
        )
        from quadkit.contracts.events import EventBusProtocol
        from quadkit.contracts.observability.metrics import (
            MetricsRecorderProtocol,
        )
        from quadkit.contracts.observability.tracing import TracerProtocol
        from quadkit.di.module import CompiledModuleGraph

        llm = _llm()
        governance = SimpleNamespace(tag="governance")
        guards = SimpleNamespace(tag="guards")
        memory = SimpleNamespace(tag="memory")
        recorder = _Recorder()
        tracer = SimpleNamespace(tag="tracer")
        bus = SimpleNamespace(tag="bus")
        graph = SimpleNamespace(tag="graph")
        session = SimpleNamespace(tag="session")
        skill_exec = SimpleNamespace(tag="skill-exec")
        skill_reg = SimpleNamespace(tag="skill-reg")

        container.singleton(LLMClientProtocol, llm)
        container.singleton(AIGovernanceProtocol, governance)
        container.singleton(GuardPipelineProtocol, guards)
        container.singleton(WorkingMemoryProtocol, memory)
        container.singleton(MetricsRecorderProtocol, recorder)
        container.singleton(TracerProtocol, tracer)
        container.singleton(EventBusProtocol, bus)
        container.singleton(CompiledModuleGraph, graph)
        container.singleton(SessionManagerProtocol, session)
        container.singleton(SkillExecutorProtocol, skill_exec)
        container.singleton(SkillRegistryProtocol, skill_reg)

        await provider.boot(container)

        bound = dict(container.binds)
        executor = bound[AgentExecutorImpl]
        assert bound[AgentExecutorProtocol] is executor
        assert isinstance(executor, AgentExecutorImpl)
        assert executor._llm is llm  # noqa: SLF001
        assert executor._memory is memory  # noqa: SLF001
        assert executor._working_memory is memory  # noqa: SLF001
        assert executor._session_manager is session  # noqa: SLF001
        assert executor._skill_executor is skill_exec  # noqa: SLF001
        assert executor._skill_registry is skill_reg  # noqa: SLF001
        assert (
            executor._governance is governance  # noqa: SLF001
        )
        assert executor._guard_pipeline is guards  # noqa: SLF001
        assert executor._event_bus is bus  # noqa: SLF001
        assert isinstance(executor._metrics, AgentMetrics)  # noqa: SLF001
        assert isinstance(executor._tracer, AgentTracer)  # noqa: SLF001
        # observability composites wired with the resolved recorder/tracer
        assert executor._metrics._recorder is recorder  # noqa: SLF001
        assert executor._tracer._tracer is tracer  # noqa: SLF001
        # module graph wired into the shared tool registry
        shared_registry = container._store[ToolRegistryImpl]  # noqa: SLF001
        assert shared_registry._module_graph is graph  # noqa: SLF001

    async def test_boot_missing_optionals_degrade_to_none(self):
        container = _FakeContainer()
        provider = AgentsProvider(AgentConfig(enabled=True))
        await provider.register(container)

        from quadkit.contracts.ai import AgentExecutorProtocol
        from quadkit.contracts.ai.llm import LLMClientProtocol

        llm = _llm()
        container.singleton(LLMClientProtocol, llm)
        await provider.boot(container)

        bound = dict(container.binds)
        executor = bound[AgentExecutorImpl]
        assert bound[AgentExecutorProtocol] is executor
        assert executor._governance is None  # noqa: SLF001
        assert executor._guard_pipeline is None  # noqa: SLF001
        assert executor._memory is None  # noqa: SLF001
        assert executor._working_memory is None  # noqa: SLF001
        assert executor._session_manager is None  # noqa: SLF001
        assert executor._skill_executor is None  # noqa: SLF001
        assert executor._skill_registry is None  # noqa: SLF001
        assert executor._event_bus is None  # noqa: SLF001


class TestProviderSurface:
    def test_identity(self):
        provider = AgentsProvider()
        assert provider.name == "ai-agents"
        assert provider.priority is ProviderPriority.DOMAIN
        assert provider.config_model is AgentConfig

    def test_from_config(self):
        config = AgentConfig(enabled=False)
        provider = AgentsProvider.from_config(config)
        assert provider._config is config  # noqa: SLF001
        assert provider.enable_multi_agent is False

    async def test_shutdown(self):
        provider = AgentsProvider()
        await provider.shutdown()  # logs only, must not raise

    async def test_health_check_healthy(self):
        provider = AgentsProvider()
        result = await provider.health_check()
        assert result.component == "ai-agents"
        assert result.status is HealthStatus.HEALTHY
