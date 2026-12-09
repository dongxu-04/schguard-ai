"""Multi-vendor AI Agent orchestration package."""

from .datasheet import (
    DatasheetLearnOutput,
    extract_datasheet_excerpts,
    find_local_datasheet,
    learn_chip_spec_card,
    validate_learned_spec,
)
from .loop import (
    AgentEcoDecision,
    AgentIntent,
    AgentRunResult,
    RejectedOpNote,
    TraceStep,
    run_agent,
)
from .providers import (
    PROVIDER_PRESETS,
    LlmClient,
    LlmResponse,
    ProviderConfig,
    ProviderError,
    build_provider_config,
    extract_json_object,
)

__all__ = [
    "AgentEcoDecision",
    "AgentIntent",
    "AgentRunResult",
    "DatasheetLearnOutput",
    "LlmClient",
    "LlmResponse",
    "PROVIDER_PRESETS",
    "ProviderConfig",
    "ProviderError",
    "RejectedOpNote",
    "TraceStep",
    "build_provider_config",
    "extract_datasheet_excerpts",
    "extract_json_object",
    "find_local_datasheet",
    "learn_chip_spec_card",
    "run_agent",
    "validate_learned_spec",
]
