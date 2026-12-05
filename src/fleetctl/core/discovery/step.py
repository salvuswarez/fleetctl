"""The scan step: discovery as something a workflow or an agent can run."""

from __future__ import annotations

import ipaddress
import logging

from fleetctl.core.discovery.scan import APPROVAL_WINDOW_S
from fleetctl.core.effects import Effect
from fleetctl.core.errors import FleetError
from fleetctl.core.registry import RegisteredStep
from fleetctl.core.workflow.step import DiscoveryStepContext, StepResult, StepSpec

LOGGER = logging.getLogger(__name__)

PROVIDER = "core"

SCAN = StepSpec(
    id="fleet.scan",
    summary="Sweep a subnet and merge the devices that answer into the inventory.",
    effect=Effect.MUTATING,
    requires=frozenset(),
    scope="discovery",
)

AUTHORIZE = StepSpec(
    id="fleet.authorize",
    summary="Ask one device to approve this key, waiting for someone to accept its prompt, and record what it turns out to be.",
    # The device stores the key for good once it is accepted, and the
    # inventory record is rewritten: both outlive the operation.
    effect=Effect.MUTATING,
    requires=frozenset(),
    scope="discovery",
)


def scan(context: DiscoveryStepContext) -> StepResult:
    """Discover devices on a subnet and record them.

    **PARAMETERS:**
        `context` (DiscoveryStepContext): Carries the scanner and the resolved config. `subnet` is required; `dry_run` reports without writing.  <br>

    **RETURNS:**
        `StepResult`: Facts carry what answered, what was identified, what refused this key, and what changed.  <br>

    **RAISES:**
        `FleetError`: If no subnet was given, or no device packs are installed.  <br>
    """
    subnet = str(context.config.get("subnet", "")).strip()
    if not subnet:
        raise FleetError("fleet.scan needs a subnet, e.g. --set subnet=192.168.1.0/24")

    outcome = context.scanner.run(subnet, dry_run=bool(context.config.get("dry_run", False)), log=context.handle.log)

    # Refused keys are the one discovery result a user can act on, so they go
    # in the timeline rather than only in the facts.
    if outcome.unauthorized:
        context.handle.log(f"{len(outcome.unauthorized)} host(s) reachable but refused this key: {', '.join(outcome.unauthorized)}")

    return StepResult(summary=outcome.summary(), facts=outcome.facts())


def authorize(context: DiscoveryStepContext) -> StepResult:
    """Re-authorize one device that refused this key, then record it as whatever it is.

    The one way out of `unauthorized` that does not depend on luck. A scan
    puts the key prompt up but gives each host seconds, and its ping sweep
    never reaches a device that ignores ICMP, so the next scan may not ask
    again at all. This goes straight to the address and waits for a person.

    **PARAMETERS:**
        `context` (DiscoveryStepContext): Carries the scanner and the resolved config. `address` is required.  <br>

    **RETURNS:**
        `StepResult`: Facts as for `fleet.scan`, over the one host.  <br>

    **RAISES:**
        `FleetError`: If `address` is missing or not an IPv4 address, if the prompt was not accepted in time, or if nothing on the host was recognized.  <br>
    """
    raw = str(context.config.get("address", "")).strip()
    try:
        address = str(ipaddress.IPv4Address(raw))
    except ValueError as exc:
        raise FleetError(f"fleet.authorize needs an IPv4 address, e.g. --set address=192.168.1.50; got {raw!r}") from exc

    known = context.scanner.inventory.get_by_address(address)
    context.handle.log(f"Asking {address} to approve this key: accept the debugging prompt on its screen within {APPROVAL_WINDOW_S:.0f}s")
    outcome = context.scanner.authorize(address, mac=known.mac if known is not None else "", log=context.handle.log)

    if outcome.identified:
        # Named from the inventory, not the claim: reconciling keeps a stored
        # record's id, so the id a probe proposes may not be the one written.
        recorded = context.scanner.inventory.get_by_address(address)
        label = f"{recorded.id} ({recorded.type})" if recorded is not None else "a new device"
        return StepResult(summary=f"{address} authorized: recorded as {label}", facts=outcome.facts())
    refused = [claim for claim in outcome.claims if claim.unauthorized]
    if refused:
        # The transport's own words, not a guess: "did not approve" was once
        # reported here for a device that hung up before it could prompt.
        raise FleetError(refused[0].detail or f"{address} refused this key")
    raise FleetError(f"{address} did not answer on any installed pack's transport, or answered as nothing a pack recognizes")


def steps() -> list[RegisteredStep]:
    """RETURNS: list[RegisteredStep]: Steps that belong to no pack, because every fleet has them."""
    return [RegisteredStep(spec=SCAN, run=scan, provider=PROVIDER), RegisteredStep(spec=AUTHORIZE, run=authorize, provider=PROVIDER)]
