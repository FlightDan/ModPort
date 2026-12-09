"""The single version selector for newly compiled and upgraded workflows."""

NEWEST_WORKFLOW_VERSION = 1


def newest_workflow_version() -> int:
    """Return the newest workflow shipped by this imported source tree."""
    return NEWEST_WORKFLOW_VERSION
