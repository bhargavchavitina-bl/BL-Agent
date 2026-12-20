"""Universal 4-Layer Observe-Plan-Act-Verify Execution Engine for Desktop Agent."""

from orchestrator.engine.agent_loop import (
    AgentLoopEngine,
    AgentLoopResult,
    GeminiLoopPlanner,
    IndexedElement,
    LoopAction,
    PageObservation,
    PinnedTarget,
)
from orchestrator.engine.four_layer_engine import (
    EXECUTION_LAYERS,
    FourLayerExecutionEngine,
    GeminiVisionPlanner,
    VisionAction,
    VisionObservation,
    choose_execution_layer,
)

__all__ = [
    "EXECUTION_LAYERS",
    "AgentLoopEngine",
    "AgentLoopResult",
    "FourLayerExecutionEngine",
    "GeminiLoopPlanner",
    "GeminiVisionPlanner",
    "IndexedElement",
    "LoopAction",
    "PageObservation",
    "PinnedTarget",
    "VisionAction",
    "VisionObservation",
    "choose_execution_layer",
]
