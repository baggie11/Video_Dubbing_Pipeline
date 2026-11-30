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
from .auth import OidcIntrospectionProvider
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
from .stages import (
    build_stage_tasks,
    finalize_handler,
    language_handler,
    source_asr_handler,
    source_prep_handler,
)
from .postgres import PostgresJobStore, PostgresRateLimiter, PostgresTaskClock
from .r2 import R2ObjectStore, R2StorageError
from .rabbitmq import RabbitMQJobQueue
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
    "build_stage_tasks",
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
    "finalize_handler",
    "language_handler",
    "InvalidTransitionError",
    "Job",
    "JobEvent",
    "JobQueue",
    "JobStatus",
    "JobStore",
    "LocalJobStore",
    "LocalObjectStore",
    "LocalQueue",
    "OidcIntrospectionProvider",
    "ObjectStore",
    "QueueStats",
    "RateLimiter",
    "ServiceConfig",
    "ServiceDeps",
    "source_asr_handler",
    "source_prep_handler",
    "Task",
    "TaskKind",
    "TaskStatus",
    "TempBudgetExceeded",
    "Worker",
    "can_transition",
    "create_app",
    "log_event",
    "PostgresJobStore",
    "PostgresRateLimiter",
    "PostgresTaskClock",
    "RabbitMQJobQueue",
    "R2ObjectStore",
    "R2StorageError",
    "pipeline_handler",
    "validate_identifier",
    "validate_object_key",
]
