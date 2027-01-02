"""
Decide whether a LibreNMS row can be the host, or the out-of-band controller, of a NetBox Device or VM.

A LibreNMS row that answers for an object can describe something else: its out-of-band controller, the
controller of another Device, or a device that another object already holds. This module is the only place
that decides it. It reads the row's facts and the database, writes nothing and takes no lock.

A caller gets a :class:`Verdict` that names every reason, or a :class:`CheckedRow` that binds the row to the
object and server it was read for. Both values are built only here.
"""

import copy
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType

from netbox_librenms_plugin.constants import OOB_TYPES, PERM_CHANGE_PLUGIN, normalize_oob_type
from netbox_librenms_plugin.ip_addressing import parse_host_address
from netbox_librenms_plugin.librenms_api import (
    ANOTHER_DEVICE_ROW,
    LIBRENMS_ID_OWNED_MESSAGE,
    LibreNMSIDConflictError,
    LibreNMSLookupError,
    bound_librenms_id,
)
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id, row_identity_matches
from netbox_librenms_plugin.server_mappings import (
    CHASSIS_LINK_HELD_ELSEWHERE,
    MappingRole,
    MappingState,
    chassis_holder_refusal,
    chassis_links,
    identity_owners,
    read_mapping,
    require_server_key,
    retired_donor_pks,
)
from netbox_librenms_plugin.server_selection import get_librenms_sync_device

logger = logging.getLogger(__name__)

GENERIC_OOB_TYPE = "oob"
VENDOR_OOB_TYPES = tuple(token for token in OOB_TYPES if token != GENERIC_OOB_TYPE)


class Signal(StrEnum):
    """How the object and the LibreNMS ID came together; STORED also for a link that a merge moves."""

    STORED = "stored"
    CACHED = "cached"
    NEW = "new"


class Discovery(StrEnum):
    """Whether a reader may look for the row of an object without a stored ID, and store what it finds."""

    NONE = "none"
    READ = "read"
    STORE = "store"


class Kind(StrEnum):
    """Which request made a checked row: a resolution of the object's own ID, or an import operation."""

    RESOLVE = "resolve"
    IMPORT = "import"


class Declared(StrEnum):
    """What a user says a new LibreNMS row without an address is."""

    HOST = "host"
    CONTROLLER = "controller"


@dataclass(frozen=True)
class Slots:
    """The host ID and the OOB controller ID that an object holds on one server."""

    host: int | None
    oob: int | None


def slots_of(mapping: MappingState, server: str) -> Slots:
    """Return the slots of *mapping* on *server*."""
    return Slots(host=mapping.own_id(server), oob=mapping.oob_id(server))


@dataclass(frozen=True)
class Transfer:
    """A LibreNMS ID that a merge moves out of its donor in the same change, with its role there."""

    releasing_model: type
    releasing_pk: int
    device_id: int
    role: MappingRole


def _address_text(value) -> str | None:
    """Return the canonical host address of *value*, or None when it is no address."""
    try:
        return str(parse_host_address(value))
    except ValueError:
        return None


def _text(value) -> str:
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class RowFacts:
    """The facts of one LibreNMS device row that decide an identity. No address means that it is unknown."""

    device_id: int
    addresses: frozenset[str]
    names: tuple[str, ...]
    os: str
    hardware: str

    @classmethod
    def from_row(cls, row: dict, *, requested_id=None, lookup_address=None) -> "RowFacts":
        """
        Read the facts of *row*.

        *lookup_address* is the address or name that LibreNMS answered with this row; an address is a fact.

        Raises:
            ValueError: The row names no device ID, or another one than *requested_id*.

        """
        device_id = coerce_librenms_id(row.get("device_id"))
        if device_id is None:
            raise ValueError("The LibreNMS row names no device ID.")
        if requested_id is not None and not row_identity_matches(row, requested_id):
            raise ValueError("The LibreNMS row belongs to another device ID.")
        hostname, sys_name = _text(row.get("hostname")), _text(row.get("sysName"))
        addresses = {_address_text(value) for value in (row.get("ip"), hostname, lookup_address)}
        return cls(
            device_id=device_id,
            addresses=frozenset(addresses - {None}),
            names=tuple(name for name in (hostname, sys_name) if name),
            os=_text(row.get("os")),
            hardware=_text(row.get("hardware")),
        )

    def merged(self, other: "RowFacts") -> "RowFacts":
        """Return these facts with the addresses and names of an earlier answer for the same device ID."""
        if other.device_id != self.device_id:
            raise ValueError("Facts of two LibreNMS devices do not merge.")
        return replace(
            self,
            addresses=self.addresses | other.addresses,
            names=tuple(dict.fromkeys((*self.names, *other.names))),
        )


def lacks_address(row: dict) -> bool:
    """Return whether *row* is a LibreNMS device without an address, so an import needs a :class:`Declared`."""
    try:
        return not RowFacts.from_row(row).addresses
    except ValueError:
        return False


class Reason(StrEnum):
    """Why a row is not the host, or not the OOB controller, of an object."""

    MERGED = "merged"
    CHASSIS_SPLIT = "chassis_split"
    LINK_HELD_ELSEWHERE = "link_held_elsewhere"
    IDENTITY_OWNED = "identity_owned"
    OWN_CONTROLLER_ID = "own_controller_id"
    OWN_HOST_ID = "own_host_id"
    OOB_SLOT_TAKEN = "oob_slot_taken"
    ADDRESS_UNKNOWN = "address_unknown"
    OWN_CONTROLLER_ADDRESS = "own_controller_address"
    FOREIGN_CONTROLLER_ADDRESS = "foreign_controller_address"
    CONTROLLER_TYPE = "controller_type"
    IDENTITY_CHANGED = "identity_changed"


CONTROLLER_REASONS = frozenset({Reason.OWN_CONTROLLER_ID, Reason.OWN_CONTROLLER_ADDRESS, Reason.CONTROLLER_TYPE})

# The first reason in this order is the one a user sees.
PRECEDENCE = (
    Reason.IDENTITY_CHANGED,
    Reason.MERGED,
    Reason.CHASSIS_SPLIT,
    Reason.LINK_HELD_ELSEWHERE,
    Reason.IDENTITY_OWNED,
    Reason.OWN_CONTROLLER_ID,
    Reason.OWN_HOST_ID,
    Reason.OOB_SLOT_TAKEN,
    Reason.FOREIGN_CONTROLLER_ADDRESS,
    Reason.OWN_CONTROLLER_ADDRESS,
    Reason.CONTROLLER_TYPE,
    Reason.ADDRESS_UNKNOWN,
)

# No text names an object, a pk or a LibreNMS ID: the viewer may not see what the rule found.
REFUSALS: Mapping[Reason, str] = MappingProxyType(
    {
        Reason.MERGED: (
            "This device, or a member of its virtual chassis, was merged into another NetBox device on this LibreNMS "
            "server, so it gets no LibreNMS link."
        ),
        Reason.CHASSIS_SPLIT: (
            "More than one member of this virtual chassis holds a LibreNMS link. An administrator must remove the "
            "extra link in the LibreNMS custom field of that member."
        ),
        Reason.LINK_HELD_ELSEWHERE: CHASSIS_LINK_HELD_ELSEWHERE,
        Reason.IDENTITY_OWNED: LIBRENMS_ID_OWNED_MESSAGE,
        Reason.OWN_CONTROLLER_ID: (
            "This LibreNMS device is the out-of-band controller of this object, so it is not the object itself."
        ),
        Reason.OWN_HOST_ID: (
            "This LibreNMS device is the host link of this object, so it is not also its out-of-band controller."
        ),
        Reason.OOB_SLOT_TAKEN: (
            "This object already has another out-of-band controller link. Remove that link before you add a new one."
        ),
        Reason.ADDRESS_UNKNOWN: (
            "LibreNMS reports no IP address for this device, so the plugin cannot tell it from an out-of-band "
            "controller."
        ),
        Reason.OWN_CONTROLLER_ADDRESS: (
            "This LibreNMS device answers at the out-of-band IP address of this object, so it is the controller and "
            "not the object itself."
        ),
        Reason.FOREIGN_CONTROLLER_ADDRESS: (
            "This LibreNMS device answers at the out-of-band IP address of another NetBox device."
        ),
        Reason.CONTROLLER_TYPE: (
            "LibreNMS shows an out-of-band controller here, but NetBox does not model this object as one. If it is a "
            "controller, give it a platform or a device type that has one of these words in its name: "
            f"{', '.join(VENDOR_OOB_TYPES)}."
        ),
        Reason.IDENTITY_CHANGED: "The LibreNMS link of this object changed. Refresh and try again.",
    }
)


@dataclass(frozen=True)
class Decision:
    """The reasons that the rule found, and the one text that a user sees."""

    reasons: frozenset[Reason]

    @property
    def allowed(self) -> bool:
        """Return whether the rule found no reason to refuse."""
        return not self.reasons

    @property
    def reason(self) -> Reason | None:
        """Return the reason a user sees, or None."""
        return next((reason for reason in PRECEDENCE if reason in self.reasons), None)

    @property
    def refusal(self) -> str:
        """Return the fixed text of :attr:`reason`, or "" for an allowed binding."""
        return REFUSALS[self.reason] if self.reasons else ""


@dataclass(frozen=True)
class Verdict(Decision):
    """Whether one LibreNMS device may have one role for one object, decided for one state of its mapping."""

    model: type
    pk: int | None
    instance_id: int | None
    server: str
    device_id: int
    role: MappingRole
    signal: Signal
    slots_after: Slots
    transfer: Transfer | None
    mapping_seen: MappingState
    # Of a host verdict: the row looks like a controller, whatever the chassis and the owners say.
    controller_evidence: bool
    declared: Declared | None

    @property
    def refused_as_controller(self) -> bool:
        """Return whether the row cannot be the host because it is a controller."""
        return bool(self.reasons & CONTROLLER_REASONS)

    def covers(
        self, obj, server: str, device_id, role: MappingRole, slots_after: Slots, transfer: Transfer | None = None
    ) -> bool:
        """Return whether this verdict was decided for exactly this binding, on the mapping that *obj* holds now."""
        return (
            (self.model, self.pk, self.instance_id) == _target_of(obj)
            and (self.server, self.device_id, self.role) == (server, coerce_librenms_id(device_id), role)
            and (self.slots_after, self.transfer) == (slots_after, transfer)
            and self.mapping_seen == read_mapping(obj)
        )


@dataclass(frozen=True)
class CheckedRow:
    """
    One LibreNMS row, read for one object, with its verdict.

    ``device_id`` None with no ``message`` means that LibreNMS has no row for the object.
    """

    source_model: type
    source_pk: int | None
    server: str
    role: MappingRole
    signal: Signal
    kind: Kind
    # IMPORT: the slots that the offer saw. RESOLVE: the ID that the next lock must find, None for none.
    expected_slots: Slots | None
    expected_binding: int | None
    # The slots that the write leaves, when they are not the slots of the source with this ID in its role.
    slots_after: Slots | None
    device_id: int | None
    row: dict | None
    facts: RowFacts | None
    verdict: Verdict | None
    message: str | None

    @property
    def host_id(self) -> int | None:
        """Return the ID that the rule accepts as the host of the source, or None."""
        return self.device_id if self.role is MappingRole.OWN and self.allowed else None

    @property
    def allowed(self) -> bool:
        """Return whether the rule accepts the row in :attr:`role`."""
        return self.verdict is not None and self.verdict.allowed


def _is_saved(obj) -> bool:
    return obj.pk is not None and not obj._state.adding


def _target_of(obj) -> tuple:
    """Return the model, and the pk of a saved object or the identity of an unsaved one."""
    return (type(obj), obj.pk, None) if _is_saved(obj) else (type(obj), None, id(obj))


def _is_device_or_vm(obj) -> bool:
    from dcim.models import Device
    from virtualization.models import VirtualMachine

    return isinstance(obj, (Device, VirtualMachine))


def _require_device_or_vm(obj) -> None:
    if not _is_device_or_vm(obj):
        raise TypeError(f"A {type(obj).__name__} has no LibreNMS device identity.")


def _names_vendor_type(*names) -> bool:
    return any(normalize_oob_type(name) not in (None, GENERIC_OOB_TYPE) for name in names if name)


def modelled_as_controller(obj) -> bool:
    """
    Return whether the device type of *obj*, its platform or an ancestor of that platform names a vendor controller type.

    The generic "oob" does not count: an out-of-band switch can carry it. The object's name is no evidence.
    """
    platform = getattr(obj, "platform", None)
    if _names_vendor_type(getattr(getattr(obj, "device_type", None), "model", None), getattr(platform, "name", None)):
        return True
    # A version platform can have only the version as its name.
    return getattr(platform, "parent_id", None) is not None and _names_vendor_type(
        *platform.get_ancestors().values_list("name", flat=True)
    )


def address_scope(obj, server: str) -> frozenset[int]:
    """
    Return the pks of the Devices whose OOB IP belongs to *obj*: its chassis and every device merged into it.

    A merge can leave the OOB IP on the retired donor, so a donor's chassis is in the scope too.
    """
    from dcim.models import Device

    return _scope_of(obj.pk, server) if type(obj) is Device and _is_saved(obj) else frozenset()


def _scope_of(pk: int, server: str) -> frozenset[int]:
    """Return the :func:`address_scope` of the Device *pk*."""
    from dcim.models import Device

    scope, found = set(), {pk}
    while found:
        chassis = Device.objects.filter(pk__in=found, virtual_chassis__isnull=False).values("virtual_chassis")
        found |= set(Device.objects.filter(virtual_chassis__in=chassis).values_list("pk", flat=True))
        found -= scope
        scope |= found
        found = set(retired_donor_pks(found, server)) - scope if found else set()
    return frozenset(scope)


def _oob_ip_holders(addresses: Iterable[str]) -> list[tuple[int, bool]]:
    """Return ``(pk, also_primary)`` of each Device whose OOB IP is at one of *addresses*."""
    from dcim.models import Device
    from ipam.models import IPAddress

    holders = []
    for address in sorted(addresses):
        # One address can have several rows, for example in two VRFs.
        rows = set(IPAddress.objects.filter(address__net_host=address).values_list("pk", flat=True))
        devices = Device.objects.filter(oob_ip__in=rows).values_list("pk", "primary_ip4_id", "primary_ip6_id")
        holders.extend((pk, bool({primary4, primary6} & rows)) for pk, primary4, primary6 in devices)
    return holders


def _short_name(name: str) -> str:
    """Return *name* in lower case without its domain; an IP address stays whole."""
    return name.lower() if _address_text(name) else name.split(".")[0].lower()


def foreign_name_types(obj, names: Iterable[str]) -> set[str]:
    """Return the OOB types in the row names that are not the own name of *obj*, with or without its domain."""
    own_full, own_short = (obj.name or "").lower(), _short_name(obj.name or "")
    types = {
        normalize_oob_type(name)
        for name in names
        if own_full not in (name.lower(), _short_name(name)) and name.lower() != own_short
    }
    return types - {None}


def _scope_of_transfer(transfer: Transfer | None, server: str) -> frozenset[int]:
    """Return the :func:`address_scope` of the donor of *transfer*, or nothing without one."""
    return _scope_of(transfer.releasing_pk, server) if transfer is not None else frozenset()


def _owned_elsewhere(obj, server: str, device_id: int, transfer: Transfer | None) -> bool:
    """Return whether an object other than *obj*, and than the donor that releases the ID, holds *device_id*."""
    exclude = [(type(obj), obj.pk)] if _is_saved(obj) else []
    if transfer is not None:
        exclude.append((transfer.releasing_model, transfer.releasing_pk))
    return bool(identity_owners(server, device_id, exclude=exclude))


def _transfer_of(transfer: Transfer | None, device_id: int) -> Transfer | None:
    if transfer is not None and transfer.device_id != device_id:
        raise ValueError("The merge moves another LibreNMS ID than the one of this row.")
    return transfer


def host_verdict(
    obj,
    server: str,
    facts: RowFacts,
    *,
    signal: Signal,
    slots_after: Slots | None = None,
    transfer: Transfer | None = None,
    declared: Declared | None = None,
) -> Verdict:
    """
    Decide whether the LibreNMS device of *facts* may be the host of *obj* on *server*.

    Every rule is evaluated, so the verdict holds each reason. ``controller_evidence`` tells whether the row
    looks like a controller, whatever the chassis and the owners say. *slots_after* defaults to the slots of
    *obj* with this ID as the host. *transfer* names the merge donor that releases the ID in the same change.
    *declared* answers only a missing address.
    """
    _require_device_or_vm(obj)
    server = require_server_key(server)
    transfer = _transfer_of(transfer, facts.device_id)
    declared = None if declared is None else Declared(declared)
    mapping = read_mapping(obj)
    slots_after = slots_after or replace(slots_of(mapping, server), host=facts.device_id)
    links = chassis_links(obj, server)
    owner = get_librenms_sync_device(obj, server) or obj

    reasons, evidence = set(), set()
    if links.is_merged:
        reasons.add(Reason.MERGED)
    if links.is_split:
        reasons.add(Reason.CHASSIS_SPLIT)
    if chassis_holder_refusal(links, obj.pk) and mapping.own_id(server) != facts.device_id:
        reasons.add(Reason.LINK_HELD_ELSEWHERE)
    if _owned_elsewhere(obj, server, facts.device_id, transfer):
        reasons.add(Reason.IDENTITY_OWNED)
    if facts.device_id in (slots_after.oob, read_mapping(owner).oob_id(server)):
        evidence.add(Reason.OWN_CONTROLLER_ID)

    # A confirmed link needs no address: a missing one contradicts nothing.
    unknown_address = not facts.addresses and signal is Signal.NEW
    if unknown_address and declared is None:
        reasons.add(Reason.ADDRESS_UNKNOWN)
    if holders := _oob_ip_holders(facts.addresses):
        scope, donor_scope = address_scope(obj, server), _scope_of_transfer(transfer, server)
        if any(pk not in scope | donor_scope for pk, _also_primary in holders):
            reasons.add(Reason.FOREIGN_CONTROLLER_ADDRESS)
        # An OOB IP that is also the primary IP of the same Device is a management port, not a controller.
        own_ports = {pk for pk, also_primary in holders if not also_primary} & (scope - donor_scope)
        if own_ports and (signal is Signal.NEW or transfer is not None):
            evidence.add(Reason.OWN_CONTROLLER_ADDRESS)

    name_types = foreign_name_types(obj, facts.names) if signal is Signal.NEW else set()
    typed = normalize_oob_type(facts.os, facts.hardware) is not None
    typed = typed or (unknown_address and declared is Declared.CONTROLLER)
    # A switch can have "oob" in its management name, so the generic word there is evidence but no refusal.
    refused_type = typed or bool(name_types - {GENERIC_OOB_TYPE})
    looks_like_controller = (typed or bool(name_types)) and not modelled_as_controller(obj)
    if looks_like_controller and refused_type:
        evidence.add(Reason.CONTROLLER_TYPE)

    model, pk, instance_id = _target_of(obj)
    return Verdict(
        model=model,
        pk=pk,
        instance_id=instance_id,
        server=server,
        device_id=facts.device_id,
        role=MappingRole.OWN,
        signal=signal,
        slots_after=slots_after,
        transfer=transfer,
        mapping_seen=mapping,
        reasons=frozenset(reasons | evidence),
        controller_evidence=bool(evidence) or looks_like_controller,
        declared=declared,
    )


def oob_verdict(
    owner,
    server: str,
    facts: RowFacts,
    *,
    signal: Signal,
    slots_after: Slots | None = None,
    transfer: Transfer | None = None,
    declared: Declared | None = None,
) -> Verdict:
    """
    Decide whether the LibreNMS device of *facts* may be the OOB controller of *owner* on *server*.

    *owner* is the member that holds the links of its chassis. The arguments are those of :func:`host_verdict`.
    The verdict does not say that the row is a controller: an attach needs its own evidence for that.
    """
    _require_device_or_vm(owner)
    server = require_server_key(server)
    transfer = _transfer_of(transfer, facts.device_id)
    declared = None if declared is None else Declared(declared)
    mapping = read_mapping(owner)
    slots_after = slots_after or replace(slots_of(mapping, server), oob=facts.device_id)
    links = chassis_links(owner, server)

    reasons = set()
    if links.is_merged:
        reasons.add(Reason.MERGED)
    if links.is_split:
        reasons.add(Reason.CHASSIS_SPLIT)
    if chassis_holder_refusal(links, owner.pk) and mapping.oob_id(server) != facts.device_id:
        reasons.add(Reason.LINK_HELD_ELSEWHERE)
    if mapping.has_oob(server) and mapping.oob_id(server) != facts.device_id:
        reasons.add(Reason.OOB_SLOT_TAKEN)
    if facts.device_id == slots_after.host:
        reasons.add(Reason.OWN_HOST_ID)
    if _owned_elsewhere(owner, server, facts.device_id, transfer):
        reasons.add(Reason.IDENTITY_OWNED)
    if not facts.addresses and signal is Signal.NEW and declared is not Declared.CONTROLLER:
        reasons.add(Reason.ADDRESS_UNKNOWN)
    if holders := _oob_ip_holders(facts.addresses):
        scope = address_scope(owner, server) | _scope_of_transfer(transfer, server)
        if any(pk not in scope for pk, _also_primary in holders):
            reasons.add(Reason.FOREIGN_CONTROLLER_ADDRESS)

    model, pk, instance_id = _target_of(owner)
    return Verdict(
        model=model,
        pk=pk,
        instance_id=instance_id,
        server=server,
        device_id=facts.device_id,
        role=MappingRole.OOB,
        signal=signal,
        slots_after=slots_after,
        transfer=transfer,
        mapping_seen=mapping,
        reasons=frozenset(reasons),
        controller_evidence=False,
        declared=declared,
    )


_VERDICTS = MappingProxyType({MappingRole.OWN: host_verdict, MappingRole.OOB: oob_verdict})


def merge_trigger_verdict(
    facts: RowFacts, candidates: Iterable, server: str, *, declared: Declared | None = None
) -> Decision:
    """
    Decide whether the row of *facts* may suggest the merge of the Devices *candidates*.

    The merge does not bind this row, so no builder accepts the result. The controller of another Device proves
    nothing about the pair, and neither does a row without an address, unless the user *declared* what it is. No
    link of a split chassis is the one of the chassis, so such a chassis takes and gives none. The donor of an
    earlier merge takes part in no other one.
    """
    candidates, reasons = tuple(candidates), set()
    links = [chassis_links(candidate, server) for candidate in candidates]
    if any(side.is_merged for side in links):
        reasons.add(Reason.MERGED)
    if any(side.is_split for side in links):
        reasons.add(Reason.CHASSIS_SPLIT)
    if not facts.addresses and declared is None:
        reasons.add(Reason.ADDRESS_UNKNOWN)
    if holders := _oob_ip_holders(facts.addresses):
        scope = frozenset().union(*(address_scope(candidate, server) for candidate in candidates))
        if any(pk not in scope for pk, _also_primary in holders):
            reasons.add(Reason.FOREIGN_CONTROLLER_ADDRESS)
    return Decision(reasons=frozenset(reasons))


def log_refusal(verdict: Verdict) -> None:
    """Record a refused binding for the administrator; the user sees only the fixed text."""
    logger.info(
        "LibreNMS device %s on server %r is not the %s of %s pk=%s (%s): %s",
        verdict.device_id,
        verdict.server,
        "host" if verdict.role is MappingRole.OWN else "OOB controller",
        verdict.model.__name__,
        verdict.pk,
        verdict.signal,
        ", ".join(sorted(verdict.reasons)),
    )


def _not_found(obj, server, signal, *, role=MappingRole.OWN, verdict=None, message=None) -> CheckedRow:
    model, pk, _instance_id = _target_of(obj)
    return CheckedRow(
        source_model=model,
        source_pk=pk,
        server=server,
        role=role,
        signal=signal,
        kind=Kind.RESOLVE,
        expected_slots=None,
        expected_binding=None,
        slots_after=None,
        device_id=None,
        row=None,
        facts=None,
        verdict=verdict,
        message=message,
    )


def _checked(
    obj,
    server,
    row,
    facts,
    *,
    signal,
    kind,
    role=MappingRole.OWN,
    expected_slots=None,
    expected_binding=None,
    slots_after=None,
    transfer=None,
    declared=None,
) -> CheckedRow:
    verdict = _VERDICTS[role](
        obj, server, facts, signal=signal, slots_after=slots_after, transfer=transfer, declared=declared
    )
    return CheckedRow(
        source_model=verdict.model,
        source_pk=verdict.pk,
        server=verdict.server,
        role=role,
        signal=signal,
        kind=kind,
        expected_slots=expected_slots,
        expected_binding=expected_binding,
        slots_after=slots_after,
        device_id=facts.device_id,
        row=row,
        facts=facts,
        verdict=verdict,
        message=verdict.refusal or None,
    )


def check_row(
    obj,
    server: str,
    row: dict,
    *,
    signal: Signal,
    kind: Kind,
    role: MappingRole = MappingRole.OWN,
    expected_slots: Slots | None = None,
    requested_id=None,
    slots_after: Slots | None = None,
    transfer: Transfer | None = None,
    declared: Declared | None = None,
) -> CheckedRow:
    """
    Check a row that the caller already read from LibreNMS, without a request.

    *role* selects :func:`host_verdict` or :func:`oob_verdict`, which take the last three arguments.

    A row for another device ID than *requested_id* gives a ``CheckedRow`` without an ID and with a message.
    A RESOLVE of a stored or cached ID expects to find that ID again under the lock.
    """
    try:
        facts = RowFacts.from_row(row, requested_id=requested_id)
    except ValueError:
        return _not_found(obj, server, signal, role=role, message=ANOTHER_DEVICE_ROW)
    return _checked(
        obj,
        server,
        row,
        facts,
        signal=signal,
        kind=kind,
        role=role,
        expected_slots=expected_slots,
        expected_binding=facts.device_id if kind is Kind.RESOLVE and signal is not Signal.NEW else None,
        slots_after=slots_after,
        transfer=transfer,
        declared=declared,
    )


def _bound_id(obj, server: str) -> int | None:
    """Return the ID that *obj* holds now: the stored one, or the cached one of an object that stores none."""
    return coerce_librenms_id(bound_librenms_id(obj, server))


def checked_cached_id(obj, server: str) -> CheckedRow | None:
    """
    Check the cached ID of a Device or VM that stores none, from the database alone; None when there is none.

    The database can refuse an ID that it allowed when a discovery cached it.
    """
    if not _is_device_or_vm(obj) or read_mapping(obj).own_id(server) is not None:
        return None
    device_id = _bound_id(obj, server)
    if device_id is None:
        return None
    return check_row(obj, server, {"device_id": device_id}, signal=Signal.CACHED, kind=Kind.RESOLVE)


def _in_scope_of(source, destination, server: str) -> bool:
    """Return whether a row of *source* may write *destination*: itself, or a member of the chassis it links."""
    if (type(destination), destination.pk) == (type(source), source.pk):
        return True
    chassis = getattr(source, "virtual_chassis_id", None)
    if type(destination) is not type(source) or chassis is None or destination.virtual_chassis_id != chassis:
        return False
    owner = get_librenms_sync_device(source, server)
    return owner is not None and owner.pk == source.pk


# The fields that decide modelled_as_controller().
MODEL_FIELDS = frozenset({"device_type", "platform"})


def recheck(
    checked: CheckedRow, locked_source, *, destinations: Iterable = (), values: Mapping[str, object] | None = None
) -> Verdict:
    """
    Decide again, on the locked source and without a LibreNMS request, that *checked* still holds.

    *destinations* are the locked rows that the caller writes. The verdict gets IDENTITY_CHANGED when the source
    no longer holds the ID (or the slots) that the check saw, or when a destination left its scope. *values* are
    what the write gives the source, by field name. A new device type or platform can end what the rule allows, so
    the verdict has the reasons of the state before the write and of the state after it.
    """
    if checked.facts is None:
        raise ValueError("Only a checked row with a LibreNMS device can be checked again.")
    if (type(locked_source), locked_source.pk) != (checked.source_model, checked.source_pk):
        raise ValueError("The locked row is not the object that the LibreNMS row was read for.")
    if checked.kind is Kind.IMPORT:
        unchanged = slots_of(read_mapping(locked_source), checked.server) == checked.expected_slots
    elif checked.role is MappingRole.OOB:
        unchanged = read_mapping(locked_source).oob_id(checked.server) == checked.expected_binding
    else:
        unchanged = _bound_id(locked_source, checked.server) == checked.expected_binding

    def decide(obj) -> Verdict:
        return _VERDICTS[checked.role](
            obj,
            checked.server,
            checked.facts,
            signal=checked.signal,
            slots_after=checked.slots_after,
            transfer=checked.verdict.transfer,
            declared=checked.verdict.declared,
        )

    verdict = decide(locked_source)
    if modelled := {field: value for field, value in (values or {}).items() if field in MODEL_FIELDS}:
        after = copy.copy(locked_source)
        for field, value in modelled.items():
            setattr(after, field, value)
        verdict = replace(verdict, reasons=verdict.reasons | decide(after).reasons)
    if unchanged and all(_in_scope_of(locked_source, row, checked.server) for row in destinations):
        return verdict
    return replace(verdict, reasons=verdict.reasons | {Reason.IDENTITY_CHANGED})


def _lookup_values(obj) -> list[str]:
    """Return what LibreNMS can know *obj* by: its primary IP, the DNS name of that IP, and its name."""
    primary_ip = getattr(obj, "primary_ip", None)
    address = getattr(getattr(primary_ip, "address", None), "ip", None)
    names = [getattr(primary_ip, "dns_name", None), getattr(obj, "name", None)]
    # LibreNMS reads a value of only digits as a device ID, and a URL path drops a segment of only dots.
    names = [name for name in names if name and name.strip(".") and not (name.isascii() and name.isdigit())]
    return list(dict.fromkeys(([str(address)] if address else []) + names))


def discover_host(api, obj, *, store: bool, merged: bool | None = None) -> CheckedRow:
    """
    Find the LibreNMS row of an object that holds no ID, and store its ID when *store* and the rule allow it.

    The evidence for one device ID adds up over the lookups, and a refused ID stays refused. When LibreNMS
    has only refused rows, the result has no ID and carries the first refusal. An object that a merge retired
    has no row, so LibreNMS gets no request for it. *merged* is that fact from a caller that read it for a list
    (``merged_pks``).
    """
    server = api.server_key
    if chassis_links(obj, server).is_merged if merged is None else merged:
        return _not_found(obj, server, Signal.NEW)
    evidence: dict[int, RowFacts] = {}
    first_refusal, refused = None, set()
    for value in _lookup_values(obj):
        row = api._device_row(value)
        if row is None:
            continue
        try:
            facts = RowFacts.from_row(row, lookup_address=value)
        except ValueError:
            logger.info("LibreNMS answered a device lookup on server %r with a row without a device ID", server)
            continue
        if facts.device_id in evidence:
            facts = facts.merged(evidence[facts.device_id])
        evidence[facts.device_id] = facts
        if facts.device_id in refused:
            continue
        checked = _checked(obj, server, row, facts, signal=Signal.NEW, kind=Kind.RESOLVE)
        if checked.verdict.allowed and store:
            try:
                verdict = api._store_librenms_id(obj, checked)
            except LibreNMSIDConflictError as exc:
                # Another session deleted the object, or two objects claim the ID.
                return _not_found(obj, server, Signal.NEW, message=str(exc))
            checked = replace(
                checked,
                verdict=verdict,
                expected_binding=checked.device_id if verdict.allowed else None,
            )
        if checked.verdict.allowed:
            return checked
        refused.add(facts.device_id)
        first_refusal = first_refusal or checked.verdict
    if first_refusal is None:
        return _not_found(obj, server, Signal.NEW)
    log_refusal(first_refusal)
    return _not_found(obj, server, Signal.NEW, verdict=first_refusal, message=first_refusal.refusal)


def checked_host_row(api, obj, *, live: bool, discovery: Discovery) -> CheckedRow:
    """
    Return the LibreNMS row of *obj* on the server of *api*, with its verdict.

    A refused stored or cached ID is final: it never becomes a discovery. *live* skips the short read cache;
    a caller that writes from the row needs it.
    """
    server = api.server_key
    stored = read_mapping(obj).own_id(server)
    signal = Signal.CACHED if stored is None else Signal.STORED
    device_id = _bound_id(obj, server)
    if device_id is None:
        if discovery is Discovery.NONE:
            return _not_found(obj, server, Signal.NEW)
        return discover_host(api, obj, store=discovery is Discovery.STORE)
    return _bound_row(api, obj, device_id, signal=signal, role=MappingRole.OWN, live=live)


def checked_oob_row(api, owner, *, live: bool) -> CheckedRow:
    """Return the LibreNMS row of the controller that *owner* stores on the server of *api*, with its verdict."""
    device_id = read_mapping(owner).oob_id(api.server_key)
    if device_id is None:
        return _not_found(owner, api.server_key, Signal.NEW, role=MappingRole.OOB)
    return _bound_row(api, owner, device_id, signal=Signal.STORED, role=MappingRole.OOB, live=live)


def _bound_row(api, obj, device_id, *, signal, role, live) -> CheckedRow:
    """Read the row of *device_id*, which *obj* holds in *role*, and check it."""
    found, row = api.get_device_info(device_id, use_cache=not live)
    if not found:
        message = row.message if isinstance(row, LibreNMSLookupError) else None
        return _not_found(obj, api.server_key, signal, role=role, message=message)
    return check_row(obj, api.server_key, row, signal=signal, kind=Kind.RESOLVE, role=role, requested_id=device_id)


def storable_pks(user, model, pks: Iterable[int]) -> set[int]:
    """Return which of *pks* get a discovered ID stored for *user*: plugin write permission and object change."""
    if not user.has_perm(PERM_CHANGE_PLUGIN):
        return set()
    return set(model.objects.restrict(user, "change").filter(pk__in=pks).values_list("pk", flat=True))


def can_store(user, obj) -> bool:
    """Return whether a discovery for *user* may store the ID on *obj*; without it, discovery only reads."""
    return obj.pk in storable_pks(user, type(obj), [obj.pk])


def discovery_for(user, obj) -> Discovery:
    """Return how a request of *user* discovers the row of *obj*."""
    return Discovery.STORE if can_store(user, obj) else Discovery.READ
