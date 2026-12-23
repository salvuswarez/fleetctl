"""Exception hierarchy, rooted at one base so callers can catch by layer."""

from __future__ import annotations


class FleetError(Exception):
    """Base for every error raised by fleetctl."""


class TransportError(FleetError):
    """A device could not be reached, or an operation against it failed.

    **PARAMETERS:**
        `message` (str): Human-readable description.  <br>
        `target` (str): Address or id of the device involved.  <br>
    """

    def __init__(self, message: str, *, target: str = "") -> None:
        super().__init__(message)
        self.target = target


class CommandFailedError(TransportError):
    """A command ran but reported failure.

    **PARAMETERS:**
        `message` (str): Human-readable description.  <br>
        `target` (str): Address or id of the device involved.  <br>
        `command` (str): The command that failed.  <br>
        `exit_code` (int | None): Exit status, when the transport reports one.  <br>
    """

    def __init__(self, message: str, *, target: str = "", command: str = "", exit_code: int | None = None) -> None:
        super().__init__(message, target=target)
        self.command = command
        self.exit_code = exit_code


class DeviceUnauthorizedError(TransportError):
    """The device is reachable but rejected our credentials.

    **PARAMETERS:**
        `target` (str): Address or id of the device involved.  <br>
        `detail` (str): What the underlying transport reported.  <br>
    """

    # Whether the device turned the key down, as opposed to the exchange ending
    # before it could say. Only a refusal is evidence against a device that
    # accepted this key before.
    key_refused = True

    def __init__(self, target: str, detail: str = "") -> None:
        super().__init__(f"{target} is reachable but did not authorize this key" + (f": {detail}" if detail else ""), target=target)
        self.detail = detail


class DeviceHandshakeTimeoutError(DeviceUnauthorizedError):
    """The device answered on its port, but the auth handshake ran out of time.

    Two causes look identical from this side: a key prompt on the device's
    screen that nobody has accepted yet, or a network too slow to finish the
    exchange. Reporting either as "did not authorize this key" sent a deploy's
    reader to the device's settings while every Wi-Fi device on the network
    was answering pings in 300-600ms. Still a `DeviceUnauthorizedError`, so
    discovery goes on flagging a new device that is waiting at its prompt.

    When the transport can tell which stage ran out — before the device asked
    for a key, or while its prompt was up — `prompted` says so and the message
    names the one cause instead of offering both.

    **PARAMETERS:**
        `target` (str): Address or id of the device involved.  <br>
        `timeout_s` (float): How long the stage that ran out was given.  <br>
        `detail` (str): What the underlying transport reported.  <br>
        `prompted` (bool | None): ``True`` if the device had been sent the key and could show its prompt, ``False`` if it never got that far, ``None`` if unknown. Defaults to ``None``.  <br>
    """

    def __init__(self, target: str, timeout_s: float, detail: str = "", *, prompted: bool | None = None) -> None:
        if prompted is True:
            cause = f"it was sent this key, but its prompt was not accepted within {timeout_s:g}s"
        elif prompted is False:
            cause = f"it did not answer the opening exchange within {timeout_s:g}s, before any key prompt; the network is likely too slow (check its ping)"
        else:
            cause = f"timed out after {timeout_s:g}s: either it is showing a key prompt nobody has accepted, or the network is too slow (check its ping)"
        # Skips DeviceUnauthorizedError's message, which is the misleading one.
        TransportError.__init__(self, f"{target} answered but the auth handshake failed: {cause}" + (f" ({detail})" if detail else ""), target=target)
        self.detail = detail
        self.timeout_s = timeout_s
        self.prompted = prompted
        # Being shown the prompt means the signature was already refused.
        self.key_refused = prompted is True


class DeviceClosedHandshakeError(DeviceUnauthorizedError):
    """The device accepted the connection, then closed it before asking for a key.

    No key prompt can appear, whoever connects. The cause found on real
    hardware was not a broken device: a Fire TV serves one debugging session
    at a time, and another client (Home Assistant's Android TV integration)
    was holding it, so every other connection was accepted and dropped before
    a byte was read — the official `adb` client got "failed to connect" and
    "offline" too. It was recorded as having refused this key, then reported
    as a prompt nobody accepted. Still a `DeviceUnauthorizedError`, so
    discovery goes on recording a host that answered and needs a person.

    **PARAMETERS:**
        `target` (str): Address or id of the device involved.  <br>
        `detail` (str): What the underlying transport reported.  <br>
        `likely_cause` (str): What to check first, in the platform's own terms. Defaults to a generic sentence; a transport that knows its protocol names the client and the setting.  <br>
    """

    def __init__(self, target: str, detail: str = "", *, likely_cause: str = "") -> None:
        cause = likely_cause or (
            "Most likely another client already holds its only debugging session: disconnect that client and retry. "
            "If nothing else connects to it, turn debugging off and on again on the device, or restart it"
        )
        TransportError.__init__(
            self,
            f"{target} accepted the connection and closed it before asking for a key, so no prompt can appear. {cause}" + (f" ({detail})" if detail else ""),
            target=target,
        )
        self.detail = detail
        self.likely_cause = cause
        self.key_refused = False


class UnsupportedCapabilityError(TransportError):
    """A transport was asked for something it does not implement.

    **PARAMETERS:**
        `capability` (str): The capability that was required.  <br>
        `target` (str): Address or id of the device involved.  <br>
    """

    def __init__(self, capability: str, *, target: str = "") -> None:
        super().__init__(f"Transport for {target or 'device'} does not support {capability!r}", target=target)
        self.capability = capability


class ArtifactError(FleetError):
    """An artifact could not be stored, retrieved, or referenced.

    **PARAMETERS:**
        `message` (str): Human-readable description.  <br>
        `ref` (str): The artifact reference involved, when known.  <br>
    """

    def __init__(self, message: str, *, ref: str = "") -> None:
        super().__init__(message)
        self.ref = ref


class ConfigError(FleetError):
    """Configuration was missing, malformed, or failed validation.

    **PARAMETERS:**
        `message` (str): Human-readable description.  <br>
        `key` (str): Dotted path of the offending config key, when known.  <br>
    """

    def __init__(self, message: str, *, key: str = "") -> None:
        super().__init__(message)
        self.key = key


class SecretResolutionError(ConfigError):
    """A `!ref` pointer could not be resolved to a value.

    **PARAMETERS:**
        `reference` (str): The unresolved reference, e.g. ``env:FLEETCTL_SMB_PASS``.  <br>
    """

    def __init__(self, reference: str) -> None:
        super().__init__(f"Could not resolve secret reference {reference!r}", key=reference)
        self.reference = reference


class OperationCancelled(FleetError):
    """Raised inside a step body when its operation has been cancelled."""
