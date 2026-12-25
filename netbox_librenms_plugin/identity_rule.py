"""
Decide whether a LibreNMS row can be the host of a NetBox Device or VM.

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
    LIBRENMS_ID_OWNED_MESSAGE,
    LibreNMSIDConflictError,
    LibreNMSLookupError,
    stored_librenms_id,
)
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.server_mappings import (
    CHASSIS_LINK_HELD_ELSEWHERE,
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
    """How the object and the LibreNMS ID came together."""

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
        if requested_id is not None and device_id != coerce_librenms_id(requested_id):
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
    """Why a row is not the host of an object."""

    CHASSIS_SPLIT = "chassis_split"
    LINK_HELD_ELSEWHERE = "link_held_elsewhere"
    IDENTITY_OWNED = "identity_owned"
    OWN_CONTROLLER_ID = "own_controller_id"
    ADDRESS_UNKNOWN = "address_unknown"
    OWN_CONTROLLER_ADDRESS = "own_controller_address"
    FOREIGN_CONTROLLER_ADDRESS = "foreign_controller_address"
    CONTROLLER_TYPE = "controller_type"
    IDENTITY_CHANGED = "identity_changed"


# The first reason in this order is the one a user sees.
PRECEDENCE = (
    Reason.IDENTITY_CHANGED,
    Reason.CHASSIS_SPLIT,
    Reason.LINK_HELD_ELSEWHERE,
    Reason.IDENTITY_OWNED,
    Reason.OWN_CONTROLLER_ID,
    Reason.FOREIGN_CONTROLLER_ADDRESS,
    Reason.OWN_CONTROLLER_ADDRESS,
    Reason.CONTROLLER_TYPE,
    Reason.ADDRESS_UNKNOWN,
)

# No text names an object, a pk or a LibreNMS ID: the viewer may not see what the rule found.
REFUSALS: Mapping[Reason, str] = MappingProxyType(
    {
        Reason.CHASSIS_SPLIT: (
            "More than one member of this virtual chassis holds a LibreNMS link. An administrator must remove the "
            "extra link in the LibreNMS custom field of that member."
        ),
        Reason.LINK_HELD_ELSEWHERE: CHASSIS_LINK_HELD_ELSEWHERE,
        Reason.IDENTITY_OWNED: LIBRENMS_ID_OWNED_MESSAGE,
        Reason.OWN_CONTROLLER_ID: (
            "This LibreNMS device is the out-of-band controller of this object, so it is not the object itself."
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

ANOTHER_DEVICE_ROW = "LibreNMS did not answer with the requested device."


@dataclass(frozen=True)
class Verdict:
    """Whether one LibreNMS device may be the host of one object, decided for one state of its mapping."""

    model: type
    pk: int | None
    instance_id: int | None
    server: str
    device_id: int
    signal: Signal
    slots_after: Slots
    mapping_seen: MappingState
    reasons: frozenset[Reason]
    controller_evidence: bool
    declared: Declared | None

    @property
    def allowed(self) -> bool:
        """Return whether no reason speaks against the binding."""
        return not self.reasons

    @property
    def reason(self) -> Reason | None:
        """Return the reason a user sees, or None."""
        return next((reason for reason in PRECEDENCE if reason in self.reasons), None)

    @property
    def refusal(self) -> str:
        """Return the fixed text of :attr:`reason`, or "" for an allowed binding."""
        return REFUSALS[self.reason] if self.reasons else ""

    def covers(self, obj, server: str, device_id, slots_after: Slots) -> bool:
        """Return whether this verdict was decided for exactly this binding, on the mapping that *obj* holds now."""
        return (
            (self.model, self.pk, self.instance_id) == _target_of(obj)
            and (self.server, self.device_id) == (server, coerce_librenms_id(device_id))
            and self.slots_after == slots_after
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
    signal: Signal
    kind: Kind
    # IMPORT: the slots that the offer saw. RESOLVE: the ID that the next lock must find, None for none.
    expected_slots: Slots | None
    expected_binding: int | None
    device_id: int | None
    row: dict | None
    facts: RowFacts | None
    verdict: Verdict | None
    message: str | None

    @property
    def host_id(self) -> int | None:
        """Return the ID that the rule accepts as the host of the source, or None."""
        return self.device_id if self.verdict is not None and self.verdict.allowed else None


def _is_saved(obj) -> bool:
    return obj.pk is not None and not obj._state.adding


def _target_of(obj) -> tuple:
    """Return the model, and the pk of a saved object or the identity of an unsaved one."""
    return (type(obj), obj.pk, None) if _is_saved(obj) else (type(obj), None, id(obj))


def _require_device_or_vm(obj) -> None:
    from dcim.models import Device
    from virtualization.models import VirtualMachine

    if not isinstance(obj, (Device, VirtualMachine)):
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

    if type(obj) is not Device or not _is_saved(obj):
        return frozenset()
    scope, found = set(), {obj.pk}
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


def _foreign_name_types(obj, names: Iterable[str]) -> set[str]:
    """Return the OOB types in the row names that are not the own name of *obj*, with or without its domain."""
    own_full, own_short = (obj.name or "").lower(), _short_name(obj.name or "")
    types = {
        normalize_oob_type(name)
        for name in names
        if own_full not in (name.lower(), _short_name(name)) and name.lower() != own_short
    }
    return types - {None}


def host_verdict(obj, server: str, facts: RowFacts, *, signal: Signal, declared: Declared | None = None) -> Verdict:
    """
    Decide whether the LibreNMS device of *facts* may be the host of *obj* on *server*.

    Every rule is evaluated, so the verdict holds each reason. ``controller_evidence`` tells whether the row
    looks like a controller, whatever the chassis and the owners say. *declared* answers only a missing address.
    """
    _require_device_or_vm(obj)
    server = require_server_key(server)
    declared = None if declared is None else Declared(declared)
    mapping = read_mapping(obj)
    slots_after = replace(slots_of(mapping, server), host=facts.device_id)
    links = chassis_links(obj, server)
    owner = get_librenms_sync_device(obj, server) or obj

    reasons, evidence = set(), set()
    if len(links.holders) > 1:
        reasons.add(Reason.CHASSIS_SPLIT)
    if chassis_holder_refusal(links, obj.pk) and mapping.own_id(server) != facts.device_id:
        reasons.add(Reason.LINK_HELD_ELSEWHERE)
    if identity_owners(server, facts.device_id, exclude=[(type(obj), obj.pk)] if _is_saved(obj) else ()):
        reasons.add(Reason.IDENTITY_OWNED)
    if facts.device_id in (slots_after.oob, read_mapping(owner).oob_id(server)):
        evidence.add(Reason.OWN_CONTROLLER_ID)

    # A confirmed link needs no address: a missing one contradicts nothing.
    unknown_address = not facts.addresses and signal is Signal.NEW
    if unknown_address and declared is None:
        reasons.add(Reason.ADDRESS_UNKNOWN)
    if holders := _oob_ip_holders(facts.addresses):
        scope = address_scope(obj, server)
        if any(pk not in scope for pk, _also_primary in holders):
            reasons.add(Reason.FOREIGN_CONTROLLER_ADDRESS)
        # An OOB IP that is also the primary IP of the same Device is a management port, not a controller.
        if signal is Signal.NEW and any(pk in scope and not also_primary for pk, also_primary in holders):
            evidence.add(Reason.OWN_CONTROLLER_ADDRESS)

    name_types = _foreign_name_types(obj, facts.names) if signal is Signal.NEW else set()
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
        signal=signal,
        slots_after=slots_after,
        mapping_seen=mapping,
        reasons=frozenset(reasons | evidence),
        controller_evidence=bool(evidence) or looks_like_controller,
        declared=declared,
    )


def log_refusal(verdict: Verdict) -> None:
    """Record a refused binding for the administrator; the user sees only the fixed text."""
    logger.info(
        "LibreNMS device %s on server %r is not the host of %s pk=%s (%s): %s",
        verdict.device_id,
        verdict.server,
        verdict.model.__name__,
        verdict.pk,
        verdict.signal,
        ", ".join(sorted(verdict.reasons)),
    )


def _not_found(obj, server, signal, *, verdict=None, message=None) -> CheckedRow:
    model, pk, _instance_id = _target_of(obj)
    return CheckedRow(
        source_model=model,
        source_pk=pk,
        server=server,
        signal=signal,
        kind=Kind.RESOLVE,
        expected_slots=None,
        expected_binding=None,
        device_id=None,
        row=None,
        facts=None,
        verdict=verdict,
        message=message,
    )


def _checked(
    obj, server, row, facts, *, signal, kind, expected_slots=None, expected_binding=None, declared=None
) -> CheckedRow:
    verdict = host_verdict(obj, server, facts, signal=signal, declared=declared)
    return CheckedRow(
        source_model=verdict.model,
        source_pk=verdict.pk,
        server=verdict.server,
        signal=signal,
        kind=kind,
        expected_slots=expected_slots,
        expected_binding=expected_binding,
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
    expected_slots: Slots | None = None,
    requested_id=None,
    declared: Declared | None = None,
) -> CheckedRow:
    """
    Check a row that the caller already read from LibreNMS, without a request.

    A row for another device ID than *requested_id* gives a ``CheckedRow`` without an ID and with a message.
    A RESOLVE of a stored or cached ID expects to find that ID again under the lock.
    """
    try:
        facts = RowFacts.from_row(row, requested_id=requested_id)
    except ValueError:
        return _not_found(obj, server, signal, message=ANOTHER_DEVICE_ROW)
    return _checked(
        obj,
        server,
        row,
        facts,
        signal=signal,
        kind=kind,
        expected_slots=expected_slots,
        expected_binding=facts.device_id if kind is Kind.RESOLVE and signal is not Signal.NEW else None,
        declared=declared,
    )


def _bound_id(obj, server: str) -> int | None:
    """Return the ID that *obj* holds now: the stored one, or the cached one of an object that stores none."""
    return coerce_librenms_id(stored_librenms_id(obj, server))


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
    else:
        unchanged = _bound_id(locked_source, checked.server) == checked.expected_binding
    declared = checked.verdict.declared if checked.verdict is not None else None

    def decide(obj) -> Verdict:
        return host_verdict(obj, checked.server, checked.facts, signal=checked.signal, declared=declared)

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


def discover_host(api, obj, *, store: bool) -> CheckedRow:
    """
    Find the LibreNMS row of an object that holds no ID, and store its ID when *store* and the rule allow it.

    The evidence for one device ID adds up over the lookups, and a refused ID stays refused. When LibreNMS
    has only refused rows, the result has no ID and carries the first refusal.
    """
    server = api.server_key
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
    found, row = api.get_device_info(device_id, use_cache=not live)
    if not found:
        message = row.message if isinstance(row, LibreNMSLookupError) else None
        return _not_found(obj, server, signal, message=message)
    return check_row(obj, server, row, signal=signal, kind=Kind.RESOLVE, requested_id=device_id)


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
