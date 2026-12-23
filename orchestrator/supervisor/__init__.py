"""Phase 0 Universal Supervisor contracts and facade."""

from orchestrator.supervisor.artifact_bus import ArtifactBus, ArtifactRecord
from orchestrator.supervisor.env_caps import (
    format_install_hint,
    get_app_data_dir,
    get_browser_profile_dir,
    get_user_profile_path,
    get_workspace_dir,
    probe_local_capabilities,
)
from orchestrator.supervisor.envelope import EnvelopeStatus, TaskEnvelope
from orchestrator.supervisor.graph import Supervisor
from orchestrator.supervisor.job_queue import AsyncJobQueue, JobRecord
from orchestrator.supervisor.planner import (
    DAGPlanner,
    ExecutionPlan,
    PlanStep,
    validate_and_sort_dag,
)
from orchestrator.supervisor.recovery import (
    CircuitBreaker,
    FALLBACK_CHAINS,
    execute_with_recovery,
    is_retryable_capability,
    select_fallback_engines,
)
from orchestrator.supervisor.router import CapabilityRouter
from orchestrator.supervisor.scheduler import LocalScheduler
from orchestrator.supervisor.telemetry import LocalTelemetry
from orchestrator.supervisor.verifier import RollupStatus, Verifier
from orchestrator.supervisor.voice_bridge import format_reply, format_spoken_reply, should_use_dag_planner

__all__ = [
    "ArtifactBus",
    "ArtifactRecord",
    "AsyncJobQueue",
    "CapabilityRouter",
    "CircuitBreaker",
    "DAGPlanner",
    "EnvelopeStatus",
    "ExecutionPlan",
    "FALLBACK_CHAINS",
    "JobRecord",
    "LocalScheduler",
    "LocalTelemetry",
    "PlanStep",
    "RollupStatus",
    "Supervisor",
    "TaskEnvelope",
    "Verifier",
    "execute_with_recovery",
    "format_reply",
    "format_spoken_reply",
    "get_app_data_dir",
    "get_browser_profile_dir",
    "get_user_profile_path",
    "get_workspace_dir",
    "is_retryable_capability",
    "probe_local_capabilities",
    "select_fallback_engines",
    "should_use_dag_planner",
    "validate_and_sort_dag",
    "format_install_hint",
]
