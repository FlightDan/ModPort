"""Compact semantic preservation invariant for ModPort code-authoring roles."""

AUTHORING_STAGES = frozenset({
    "architect",
    "coder",
})

CORE_REQUIREMENTS = (
    "Port faithfully to the target platform: preserve observable behavior, public APIs, "
    "registrations, resources, persistence, networking, frozen IDs and assertions; never "
    "stub, comment out, or disable gameplay features to pass compilation."
)
