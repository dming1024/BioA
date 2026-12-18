TASK_STATES = (
    "created", "understanding", "data_discovery", "interview",
    "context_validation", "planning", "awaiting_plan_approval",
    "plan_approved", "script_preparation", "awaiting_execution_approval",
    "executing", "validating_results", "completed", "failed", "blocked",
    "cancelled",
)
CONTEXT_STATUSES = ("file_verified", "user_confirmed", "agent_inferred", "missing")
MESSAGE_ROLES = ("user", "agent", "tool", "system")
MESSAGE_TYPES = ("text", "question", "approval_request", "progress", "error", "result")
INSPECTION_STATUSES = ("ok", "warn", "blocked")
PLAN_STATUSES = ("draft", "current", "superseded", "invalidated")
INFERENCE_TYPES = ("confirmatory", "exploratory")
APPROVAL_TYPES = ("plan", "execution")
DECISIONS = ("approved", "rejected")
EXECUTION_STATUSES = ("prepared", "running", "succeeded", "failed", "cancelled")
ARTIFACT_KINDS = ("table", "figure", "report", "log", "other")
SKILL_STATUSES = ("draft", "validated", "registered")


def sql_in(values: tuple[str, ...]) -> str:
    """Render a SQL IN (...) literal for CheckConstraint."""
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"
