"""Sweep, identify, record: one scan, shared by every caller."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Callable, Sequence

from fleetctl.core.discovery.claim import Claim, claim_hosts, device_id_for
from fleetctl.core.discovery.sweep import Host, Sweeper, arp_table
from fleetctl.core.errors import FleetError
from fleetctl.core.inventory.store import DeviceStore
from fleetctl.core.transport.base import Transport

if TYPE_CHECKING:
    from fleetctl.core.registry import DevicePack

LOGGER = logging.getLogger(__name__)

Connector = Callable[[str, str], Transport]
Sweep = Callable[[str], list[Host]]

APPROVAL_WINDOW_S = 60.0
"""How long a re-authorization holds the handshake open for someone to accept the key prompt.

A sweep gives each host seconds, because most hosts are strangers and the
scan must not stall on them. That is too short to walk from wherever the
button was pressed to the screen showing the prompt, which is how a device
stayed `unauthorized` after a scan that did put the prompt up.
"""


@dataclass(frozen=True, slots=True)
class ScanOutcome:
    """What a scan found and what it changed.

    **PARAMETERS:**
        `subnet` (str): What was swept.  <br>
        `claims` (tuple[Claim, ...]): One per host that answered, in sweep order.  <br>
        `added` (int): Devices new to the inventory.  <br>
        `updated` (int): Existing devices whose details changed.  <br>
        `collapsed` (int): Stored records folded into a device already in the inventory. Explains a total that fell without anything being forgotten.  <br>
        `total` (int): Devices in the inventory afterwards.  <br>
        `written` (bool): Whether the inventory was written; false for a dry run.  <br>
    """

    subnet: str
    claims: tuple[Claim, ...] = ()
    added: int = 0
    updated: int = 0
    collapsed: int = 0
    total: int = 0
    written: bool = False

    @property
    def responded(self) -> int:
        """RETURNS: int: How many hosts answered the sweep."""
        return len(self.claims)

    @property
    def identified(self) -> tuple[Claim, ...]:
        """RETURNS: tuple[Claim, ...]: Hosts a pack recognized and that are usable."""
        return tuple(claim for claim in self.claims if claim.claimed)

    @property
    def recordable(self) -> tuple[Claim, ...]:
        """RETURNS: tuple[Claim, ...]: Hosts that belong in the inventory, including ones flagged unusable."""
        return tuple(claim for claim in self.claims if claim.recordable)

    @property
    def unauthorized(self) -> tuple[str, ...]:
        """RETURNS: tuple[str, ...]: Addresses that answered but refused this key. Actionable, unlike the merely unrecognized."""
        return tuple(claim.host.address for claim in self.claims if not claim.claimed and claim.unauthorized)

    @property
    def unrecognized(self) -> tuple[str, ...]:
        """RETURNS: tuple[str, ...]: Addresses no installed pack claimed. On a real subnet these are the overwhelming majority."""
        return tuple(claim.host.address for claim in self.claims if not claim.claimed and not claim.unauthorized)

    def summary(self) -> str:
        """RETURNS: str: One line describing the scan."""
        if not self.recordable:
            return f"{self.responded} host(s) answered on {self.subnet}; none were recognized"
        if not self.written:
            return f"{len(self.recordable)} device(s) found on {self.subnet}; inventory not written"
        line = f"{len(self.recordable)} device(s) on {self.subnet}: {self.added} added, {self.updated} updated"
        return f"{line}, {self.collapsed} duplicate(s) collapsed" if self.collapsed else line

    def facts(self) -> dict[str, object]:
        """RETURNS: dict[str, object]: The scan as structured values for a caller that is not a terminal."""
        return {
            "subnet": self.subnet,
            "responded": self.responded,
            "identified": [claim.device.id for claim in self.identified if claim.device is not None],
            "unauthorized": list(self.unauthorized),
            "unrecognized": len(self.unrecognized),
            "added": self.added,
            "updated": self.updated,
            "collapsed": self.collapsed,
            "total": self.total,
            "written": self.written,
        }


@dataclass(frozen=True, slots=True)
class Scanner:
    """Runs a scan and merges the result into an inventory.

    **PARAMETERS:**
        `packs` (Sequence[DevicePack]): Installed packs, in probe order.  <br>
        `connect` (Connector): Opens a transport for an address and platform.  <br>
        `inventory` (DeviceStore): Where recognized devices are recorded.  <br>
        `sweep` (Sweep): How to find hosts. Defaults to an ICMP sweep.  <br>
        `approval_connect` (Connector | None): Opens a transport that waits `APPROVAL_WINDOW_S` for the device to approve this key, for `authorize`. Defaults to ``None``, which falls back to `connect`.  <br>
        `arp` (Callable[[], dict[str, str]]): Reads the local ARP cache, address to MAC. Used by `authorize`, which has no sweep to learn a MAC from. Defaults to `arp_table`.  <br>
    """

    packs: Sequence[DevicePack]
    connect: Connector
    inventory: DeviceStore
    sweep: Sweep = field(default_factory=lambda: Sweeper().sweep)
    approval_connect: Connector | None = None
    arp: Callable[[], dict[str, str]] = arp_table

    def authorize(self, address: str, *, mac: str = "", log: Callable[[str], None] | None = None) -> ScanOutcome:
        """Re-probe one address, holding the handshake open for its key prompt, and record the result.

        A scan of one host, minus the sweep. The sweep is skipped on purpose:
        it is an ICMP ping, and a device can listen on its management port
        while ignoring pings, so a device that refused the key once could
        never be found again to be asked a second time.

        **PARAMETERS:**
            `address` (str): The host to ask.  <br>
            `mac` (str): Its MAC, when already known, so the result matches the stored record by interface rather than by lease. Defaults to ``""``.  <br>
            `log` (Callable[[str], None] | None): Progress sink. Defaults to ``None``.  <br>

        **RETURNS:**
            `ScanOutcome`: As for `run`, over a single host. `unauthorized` still lists the address if the prompt was not accepted in time.  <br>

        **RAISES:**
            `FleetError`: If no device packs are installed.  <br>
        """
        if not self.packs:
            raise FleetError("No device packs are installed, so nothing can be identified.")
        patient = replace(self, connect=self.approval_connect or self.connect)
        return patient._identify_and_record(
            f"{address}/32", [Host(address=address, mac=mac)], dry_run=False, note=log or (lambda message: None), resolve_macs=True
        )

    def _with_arp_macs(self, claims: tuple[Claim, ...], note: Callable[[str], None]) -> tuple[Claim, ...]:
        """Fill in MACs the ARP cache learned while the hosts were being claimed.

        Read after claiming, not before: connecting is what puts the host in
        the cache. A sweep reads it the same way, after pinging. Without it a
        device recorded through `authorize` had no MAC, so reconciliation
        could only match it by address, and a new DHCP lease would have made
        it a second device.
        """
        if all(claim.host.mac for claim in claims):
            return claims
        table = self.arp()
        filled: list[Claim] = []
        for claim in claims:
            mac = claim.host.mac or table.get(claim.host.address, "")
            if not mac or mac == claim.host.mac:
                if not claim.host.mac:
                    note(f"No ARP entry for {claim.host.address}; recorded without a MAC")
                filled.append(claim)
                continue
            host = replace(claim.host, mac=mac)
            device = claim.device
            if device is not None:
                update: dict[str, str] = {"mac": mac}
                # An id that was derived from the address (nothing better was
                # known) is re-derived; one a pack derived from the device's
                # own name or serial is left alone.
                if device.id == device_id_for({}, claim.host):
                    update["id"] = device_id_for({}, host)
                device = device.model_copy(update=update)
            note(f"MAC for {claim.host.address} read from the ARP table")
            filled.append(replace(claim, host=host, device=device))
        return tuple(filled)

    def run(self, subnet: str, *, dry_run: bool = False, log: Callable[[str], None] | None = None) -> ScanOutcome:
        """Sweep `subnet`, identify what answered, and record it.

        Unauthorized devices are recorded too, flagged rather than dropped:
        you can see something is there and what to do about it.

        **PARAMETERS:**
            `subnet` (str): CIDR block to sweep.  <br>
            `dry_run` (bool): Report findings without writing the inventory. Defaults to ``False``.  <br>
            `log` (Callable[[str], None] | None): Progress sink. Defaults to ``None``.  <br>

        **RETURNS:**
            `ScanOutcome`: What answered, what was identified, and what changed.  <br>

        **RAISES:**
            `FleetError`: If `subnet` is unusable or no device packs are installed.  <br>
        """
        if not self.packs:
            raise FleetError("No device packs are installed, so nothing can be identified.")

        note = log or (lambda message: None)
        hosts = self.sweep(subnet)
        note(f"{len(hosts)} host(s) responded on {subnet}")
        return self._identify_and_record(subnet, hosts, dry_run=dry_run, note=note)

    def _identify_and_record(self, subnet: str, hosts: list[Host], *, dry_run: bool, note: Callable[[str], None], resolve_macs: bool = False) -> ScanOutcome:
        """Claim `hosts` and merge what was recognized into the inventory; the half of a scan after the sweep."""
        claims = tuple(claim_hosts(hosts, self.packs, self.connect))
        if resolve_macs:
            claims = self._with_arp_macs(claims, note)
        outcome = ScanOutcome(subnet=subnet, claims=claims)
        for claim in outcome.identified:
            if claim.device is not None:
                note(f"{claim.device.id} ({claim.pack_id}) at {claim.host.address}")

        if not outcome.recordable or dry_run:
            return outcome

        devices = [claim.device for claim in outcome.recordable if claim.device is not None]
        inconclusive = {claim.host.address for claim in outcome.recordable if claim.unauthorized and not claim.key_refused}
        result = self.inventory.reconcile(devices, inconclusive=inconclusive)
        note(f"{result.added} added, {result.updated} updated")
        if result.collapsed:
            note(f"{result.collapsed} duplicate record(s) collapsed")
        return ScanOutcome(
            subnet=subnet,
            claims=claims,
            added=result.added,
            updated=result.updated,
            collapsed=result.collapsed,
            total=len(result.devices),
            written=True,
        )
