"""Known Oracle water faults. Keep unrecognised codes intact."""

_LABELS = {29120: "Tank empty or missing", 31102: "Low water"}


def fault_label(code: int) -> str | None:
    """Look up a display label without changing the raw error report."""
    return _LABELS.get(code)
