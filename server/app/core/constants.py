# Supported dataset file extensions
ALLOWED_EXTENSIONS = {"csv", "xlsx", "json", "db", "sqlite"}

# Sandbox configuration limits
SANDBOX_TIMEOUT_SECONDS = 10.0
SANDBOX_MAX_MEMORY_MB = 2048

# Release policy. Re-enabling custom Python requires a reviewed code change.
CUSTOM_PYTHON_ENABLED = False
CUSTOM_PYTHON_UNAVAILABLE = (
    "This request requires custom Python execution, which is unavailable in this release. "
    "You can still ask for a supported table calculation, summary, or chart."
)

# Default analysis parameters
PREVIEW_ROW_COUNT = 100
