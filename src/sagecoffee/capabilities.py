"""Conservative command checks based on an appliance state report."""

from typing import Any


class RemoteWakeDisabledError(ValueError):
    """Wake would leave a pending command in the cloud."""

    def __init__(self) -> None:
        super().__init__("Remote power-on is disabled on the machine. No wake request was sent.")


class ReportUnavailableError(ValueError):
    """The target's current status cannot be verified."""

    def __init__(self) -> None:
        super().__init__("Could not check the machine's status. No command was sent.")


def remote_wake_permission(reported: dict[str, Any]) -> bool | None:
    """Return None only for a report with no explicit pairing permission."""
    pairing = reported.get("pairing", {})
    if not isinstance(pairing, dict):
        raise ReportUnavailableError
    if "remote_wake" not in pairing:
        cfg = reported.get("cfg")
        defaults = cfg.get("default") if isinstance(cfg, dict) else None
        defaults = defaults or reported.get("cfg.default")
        if not isinstance(defaults, dict) or not defaults:
            raise ReportUnavailableError
        return None
    value = pairing["remote_wake"]
    if not isinstance(value, bool):
        raise ReportUnavailableError
    return value


def pending_change(desired: Any) -> bool:
    """Ignore only idle firmware metadata present even when no write is pending."""
    if not isinstance(desired, dict):
        return True
    return bool(desired.keys() - {"REQUEST", "REQUESTID", "PACKAGE_VERSION"}) or desired.get(
        "REQUEST"
    ) not in (None, "None")
