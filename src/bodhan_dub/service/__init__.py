"""Phase 2 service foundation: adapters, API, and worker."""

from .adapters import (
    AuthContext,
    AuthProvider,
    InvalidObjectKeyError,
    JobQueue,
    JobStore,
    ObjectStore,
    RateLimiter,
    validate_object_key,
    validate_identifier,
)
from .api import ServiceDeps, create_app
from .cloudflare import (
    CloudflareJobStore,
    CloudflareObjectStore,
    CloudflareQueue,
    CloudflareSecrets,
    CloudflareShimError,
)
from .config import ServiceConfig, log_event
from .local import (
    DevAuthProvider,
    InMemoryRateLimiter,
    LocalJobStore,
    LocalObjectStore,
    LocalQueue,
)
from .models import (
    ALLOWED_TRANSITIONS,
    InvalidTransitionError,
    Job,
    JobEvent,
    JobStatus,
    QueueStats,
    Task,
    TaskKind,
    TaskStatus,
    can_transition,
)
from .worker import (
    CancelledError,
    HandlerContext,
    TempBudgetExceeded,
    Worker,
    pipeline_handler,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "AuthContext",
    "AuthProvider",
    "CancelledError",
    "CloudflareJobStore",
    "CloudflareObjectStore",
    "CloudflareQueue",
    "CloudflareSecrets",
    "CloudflareShimError",
    "DevAuthProvider",
    "HandlerContext",
    "InMemoryRateLimiter",
    "InvalidObjectKeyError",
    "InvalidTransitionError",
    "Job",
    "JobEvent",
    "JobQueue",
    "JobStatus",
    "JobStore",
    "LocalJobStore",
    "LocalObjectStore",
    "LocalQueue",
    "ObjectStore",
    "QueueStats",
    "RateLimiter",
    "ServiceConfig",
    "ServiceDeps",
    "Task",
    "TaskKind",
    "TaskStatus",
    "TempBudgetExceeded",
    "Worker",
    "can_transition",
    "create_app",
    "log_event",
    "pipeline_handler",
    "validate_identifier",
    "validate_object_key",
]
