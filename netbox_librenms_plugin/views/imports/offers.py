"""What an import action may write for the NetBox object that a LibreNMS row matches: the dialog and the POST read it here."""

import copy
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cached_property
from itertools import product

from dcim.models import Device, DeviceType
from django.core.exceptions import ValidationError

from netbox_librenms_plugin.identity_rule import (
    MODEL_FIELDS,
    REFUSALS,
    CheckedRow,
    Declared,
    Kind,
    Reason,
    RowFacts,
    Signal,
    Slots,
    Transfer,
    check_row,
    lacks_address,
    merge_trigger_verdict,
    recheck,
    slots_of,
    storable_pks,
)
from netbox_librenms_plugin.import_utils.device_operations import attach_basis_holds, oob_type_of_row
from netbox_librenms_plugin.import_utils.disclosure import OUT_OF_SCOPE_MERGE_MESSAGE
from netbox_librenms_plugin.import_validation_helpers import (
    LINKED_MATCHES,
    MERGE_WITHHELD,
    is_controller_by_serial,
    merge_candidate_pks,
)
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.models import RuleConfigurationError
from netbox_librenms_plugin.platform_versions import (
    PlatformFacts,
    PlatformOperation,
    PlatformState,
    assess_platform,
    attempted_label,
    platform_version_tracking_enabled,
    platform_visible,
    reason_text,
)
from netbox_librenms_plugin.serial_identity import SerialRules, direct_serial_sync_refusal
from netbox_librenms_plugin.server_mappings import (
    ContainerStatus,
    MappingRole,
    MergeGeometry,
    SameServerIdentityConflict,
    attach_oob,
    link_import,
    merge_geometry,
    merge_links,
    promote_to_host,
    read_mapping,
)
from netbox_librenms_plugin.server_selection import get_librenms_sync_device
from netbox_librenms_plugin.utils import exception_text_for, write_failure_message
from netbox_librenms_plugin.views.imports.serials import SerialState, SerialUse, serial_state, set_row_values

NOT_OFFERED = "This action is not available for this device now. Refresh and try again."
VALUE_NOT_OFFERED = "The import does not offer one of the submitted values. Refresh and try again."
NOT_CHANGEABLE = "You do not have permission to change every NetBox object that this action writes."
FORCE_REQUIRED = "This action needs a confirmation. Check the force checkbox to proceed."
CONVERT_FIRST = "Object has a legacy bare-integer librenms_id; use 'Convert mapping' to migrate it first."
INVALID_MAPPING = "The existing LibreNMS mapping has an invalid format."
ATTACH_BASIS_LOST = (
    "This LibreNMS device does not match the NetBox device as its out-of-band controller. Refresh and try again."
)
DEVICE_GONE = "One of the devices no longer exists; it may have been deleted concurrently."
SAME_SYNC_DEVICE = (
    "Winner and donor resolve to the same LibreNMS sync device (they are members of the same virtual chassis); "
    "there is nothing to merge."
)


class Step(StrEnum):
    """What a request for an operation does."""

    WRITE = "write"
    CONFIRM = "confirm"
    WITHHELD = "withheld"


class Action(StrEnum):
    """The operations without values; :class:`Promote` and :class:`Merge` are the others."""

    LINK = "link"
    UPDATE = "update"
    UPDATE_SERIAL = "update_serial"
    UPDATE_TYPE = "update_type"
    SYNC_NAME = "sync_name"
    SYNC_SERIAL = "sync_serial"
    SYNC_PLATFORM = "sync_platform"
    MIGRATE = "migrate_librenms_id"
    ATTACH_OOB = "attach_oob"


# The operations that bind the row as the host of the matched object; a match has at most one of them.
HOST_ACTIONS = (Action.LINK, Action.UPDATE, Action.UPDATE_SERIAL)
# The operations that copy one value of the linked row.
FIELD_ACTIONS = (Action.SYNC_NAME, Action.UPDATE_TYPE, Action.SYNC_SERIAL, Action.SYNC_PLATFORM)
# What each operation does with the serial of the row; the others ignore it.
SERIAL_USE = {
    Action.LINK: SerialUse.COMPARE,
    Action.UPDATE: SerialUse.STORE,
    Action.UPDATE_SERIAL: SerialUse.REQUIRE,
    Action.SYNC_SERIAL: SerialUse.REQUIRE,
    Action.UPDATE_TYPE: SerialUse.KEEP_MATCH,
}
_NAME_WRITERS = frozenset({Action.LINK, Action.UPDATE})


@dataclass(frozen=True)
class Promote:
    """Make the row the host, and its old host the controller; each value replaces the one in NetBox, None keeps it."""

    name: str | None = None
    device_type_pk: int | None = None
    platform_pk: int | None = None


@dataclass(frozen=True)
class Merge:
    """Merge the two candidates of the row into the Device *winner_pk*."""

    winner_pk: int


Operation = Action | Promote | Merge


@dataclass(frozen=True)
class OfferIntent:
    """What a request brings besides its operation; the dialog brings nothing."""

    force: bool = False
    # The host ID that the user confirmed to replace.
    replaces_host_id: int | None = None


# What the dialog asks: every offer without a request.
NO_INTENT = OfferIntent()


def _set_values(**values) -> dict:
    return {field: value for field, value in values.items() if value is not None}


@dataclass(frozen=True)
class HostPlan:
    """The checked row of the matched object, and the name, the device type and the serial that the request writes."""

    checked: CheckedRow
    # The serial of the row selected the object, so the write needs the same match.
    serial_matched: bool = False
    name: str | None = None
    device_type: DeviceType | None = None
    serial: str | None = None

    @property
    def fields(self) -> dict:
        """Return the values that replace the ones in NetBox, by field name; the serial has its own decision."""
        return _set_values(name=self.name, device_type=self.device_type)


@dataclass(frozen=True)
class AttachPlan:
    """The link owner of the matched Device, and the controller that it gets."""

    owner: Device
    checked: CheckedRow
    oob_type: str


@dataclass(frozen=True)
class PromotePlan:
    """The checked rows of the new host and of the old host, which becomes the controller."""

    checked: CheckedRow
    checked_old: CheckedRow
    old_host_id: int
    oob_type: str
    name: str | None = None
    device_type: DeviceType | None = None
    platform: object | None = None

    @property
    def fields(self) -> dict:
        """Return the values that replace the ones in NetBox, by field name."""
        return _set_values(name=self.name, device_type=self.device_type, platform=self.platform)


@dataclass(frozen=True)
class MergePlan:
    """The two Devices, the members that hold their links, where the links go, and the checked row of each move."""

    winner: Device
    donor: Device
    winner_sync: Device
    donor_sync: Device
    geometry: MergeGeometry
    checked_moves: dict


@dataclass(frozen=True)
class Offer:
    """
    What a request for one operation does.

    *force_required* says whether the request must post ``force``. *text* tells why the step is WITHHELD, and
    *reason* is the reason of the identity rule, if the rule refused.
    """

    step: Step
    force_required: bool = False
    text: str = ""
    reason: str = ""
    plan: HostPlan | AttachPlan | PromotePlan | MergePlan | None = None
    conflict: SameServerIdentityConflict | None = None

    @property
    def withheld(self) -> bool:
        """Return whether the operation writes nothing."""
        return self.step is Step.WITHHELD


def _withheld(text, reason="") -> Offer:
    return Offer(Step.WITHHELD, text=text, reason=reason or "")


def checked_import_row(
    view, obj, row, device_id, *, role=MappingRole.OWN, declared=None, slots_after=None, transfer=None
) -> CheckedRow:
    """
    Check *row*, the live LibreNMS row of *device_id*, as the host or the controller of *obj* for an import action.

    The signal comes from what is stored now, not from how the import matched *obj*: an ID that *obj* holds in
    any slot, or that *transfer* moves to it, is a stored link. The lock must find the slots that *obj* has now.
    """
    server_key = view.librenms_api.server_key
    slots = slots_of(read_mapping(obj), server_key)
    return check_row(
        obj,
        server_key,
        row,
        signal=Signal.STORED if transfer is not None or device_id in (slots.host, slots.oob) else Signal.NEW,
        kind=Kind.IMPORT,
        role=role,
        expected_slots=slots,
        requested_id=device_id,
        slots_after=slots_after,
        transfer=transfer,
        declared=declared,
    )


def _match_role_refusal(validation) -> str:
    """Return why the match of a row makes it the host of no object, else ""; the identity rule can still refuse it."""
    if validation["match_refusal"]:
        return validation["match_refusal"]
    return REFUSALS[Reason.OWN_CONTROLLER_ID] if is_controller_by_serial(validation) else ""


def host_match_refusal(validation) -> str:
    """Return why no write may bind a row as the host of its match, else ""; a withheld merge also refuses that."""
    if validation["serial_action"] == MERGE_WITHHELD:
        return OUT_OF_SCOPE_MERGE_MESSAGE
    return _match_role_refusal(validation)


def needs_declared(row, validation) -> bool:
    """Return whether the user must say what *row* is: it has no address, and it matches an object without its link."""
    linked = validation.get("existing_match_type") in LINKED_MATCHES
    return validation.get("existing_device") is not None and not linked and lacks_address(row)


def _platform_limit(device) -> str | None:
    """Return why the platform of *device* does not fit its device type, as ``Device.clean()`` decides it."""
    platform, device_type = device.platform, device.device_type
    if platform is None or not platform.manufacturer_id or platform.manufacturer_id == device_type.manufacturer_id:
        return None
    return (
        f"Can't save: the device's platform '{platform}' is limited to {platform.manufacturer} "
        f"device types, but '{device_type}' is a {device_type.manufacturer} device type. "
        "Update the platform first."
    )


def _rack_refusal(device) -> str | None:
    """Return why the device type of *device* does not fit its rack position, as ``Device.clean()`` decides it."""
    rack, position, device_type = device.rack, device.position, device.device_type
    # The space check passes for each 0U type, so this rule has its own test.
    if position and device_type.u_height == 0:
        return (
            f"Can't set device type to '{device_type}' (0U): a 0U device type cannot be assigned "
            f"to a rack position. Clear the device's position (U{position}) first."
        )
    if rack and device_type.is_child_device and (device.face or position):
        return (
            f"Can't set device type to '{device_type}': child device types cannot be assigned to "
            "a rack face or position. These are attributes of the parent device."
        )
    if not (rack and position):
        return None
    available_units = rack.get_available_units(
        u_height=device_type.u_height,
        # A full-depth type occupies both faces.
        rack_face=None if device_type.is_full_depth else device.face,
        exclude=[device.pk] if device.pk else [],
    )
    if position in available_units:
        return None
    return (
        f"Can't set device type to '{device_type}' ({device_type.u_height}U): U{position} in "
        f"rack '{rack}' is already occupied or lacks sufficient space to accommodate it."
    )


def field_refusal(row, fields) -> str | None:
    """
    Return why the changed columns *fields* of *row* cannot be saved, or None.

    A save of single columns skips ``full_clean()``, which would refuse older faults in other fields. These
    are its rules for the columns that the import writes.
    """
    if {"device_type", "platform"} & set(fields) and isinstance(row, Device):
        if refusal := _platform_limit(row):
            return refusal
    return _rack_refusal(row) if "device_type" in fields else None


def _refusal_of_values(obj, values: dict, user) -> str | None:
    """Return why the new *values* of *obj* cannot be saved, or None; *obj* does not change."""
    changed = copy.copy(obj)
    for field, value in values.items():
        setattr(changed, field, value)
    try:
        # An older fault in another field does not refuse the save of these columns.
        changed.clean_fields(exclude={field.name for field in obj._meta.fields} - set(values))
    except ValidationError as exc:
        return exception_text_for(exc, type(obj), user)
    return field_refusal(changed, values)


class ImportOffers(Mapping):
    """
    The offer of each operation that the match of one row has; a missing key is an operation it does not have.

    An offer is decided when it is read, so a request reads only what its own operation needs. That includes the
    live LibreNMS row of each other ID that a promotion or a merge moves.
    """

    def __init__(self, view, validation: dict, row: dict, *, declared: Declared | None, intent: OfferIntent):
        self._view = view
        self._validation = validation
        self._row = row
        self._declared = declared
        self._intent = intent
        self._user = view.request.user
        self._server = view.librenms_api.server_key
        self._existing = validation.get("existing_device")
        self._decided: dict[Operation, Offer] = {}
        self._serial_rules = SerialRules.load()

    def __getitem__(self, operation) -> Offer:
        if operation not in self._operations:
            raise KeyError(operation)
        if operation not in self._decided:
            self._decided[operation] = self._decide(operation)
        return self._decided[operation]

    def __iter__(self) -> Iterator[Operation]:
        return iter(self._operations)

    def __len__(self) -> int:
        return len(self._operations)

    def requested(self, operation) -> Offer:
        """Return what a request for *operation* does: its offer, or a WITHHELD one without the force it needs."""
        offer = self.get(operation)
        if offer is None:
            # A match that is not certain can hide the operation from the list.
            if refusal := self._validation["match_refusal"]:
                return _withheld(refusal)
            promotes = isinstance(operation, Promote) and Promote() in self
            return _withheld(VALUE_NOT_OFFERED if promotes else NOT_OFFERED)
        if offer.force_required and not offer.withheld and not self._intent.force:
            return _withheld(FORCE_REQUIRED)
        return offer

    @cached_property
    def device_id(self) -> int:
        """The LibreNMS ID of the row."""
        return coerce_librenms_id(self._row["device_id"])

    @cached_property
    def _operations(self) -> dict[Operation, None]:
        # A dict keeps the order, and finds a posted operation in one step.
        return dict.fromkeys(self._applicable())

    def _applicable(self) -> Iterator[Operation]:
        """Yield the operations that the match has, whatever their offer is."""
        validation, existing = self._validation, self._existing
        match = validation.get("existing_match_type")
        # The row of the linked controller says nothing about the host.
        if existing is None or match == "librenms_oob":
            return
        serial_action = validation.get("serial_action")
        if serial_action == MERGE_WITHHELD:
            return
        # The values of a controller row do not describe the matched host.
        if not is_controller_by_serial(validation):
            yield from self._field_operations()
        if validation.get("librenms_id_needs_migration"):
            yield Action.MIGRATE
        if serial_action == "merge_netbox_devices":
            yield from map(Merge, sorted(merge_candidate_pks(validation)))
            return
        if host_action := self._host_action:
            yield host_action
        if validation.get("promote_to_host"):
            yield from (Promote(*values) for values in product(*self._promotion_values))
        if match in ("hostname", "serial", "primary_ip") and self._may_be_controller:
            yield Action.ATTACH_OOB

    @property
    def _host_action(self) -> Action | None:
        """The operation that binds the row as the host of the matched object, or None."""
        match, serial_action = self._validation.get("existing_match_type"), self._validation.get("serial_action")
        if match == "hostname":
            action = Action.UPDATE_SERIAL if serial_action in ("update_serial", "conflict") else Action.LINK
        elif match == "primary_ip" or (match == "serial" and serial_action == "hostname_differs"):
            action = Action.UPDATE
        elif match == "serial" and serial_action == "link":
            action = Action.LINK
        else:
            return None
        # A chassis member gets a link only: a link writes no serial.
        return Action.LINK if self._is_chassis_member else action

    @property
    def _is_chassis_member(self) -> bool:
        """Whether the row describes the chassis of the matched Device, so it gives the member no name and no serial."""
        return isinstance(self._existing, Device) and bool(direct_serial_sync_refusal(self._existing))

    def _field_operations(self) -> Iterator[Action]:
        if self._validation.get("name_sync_available"):
            yield Action.SYNC_NAME
        if isinstance(self._existing, Device):
            if self._validation.get("device_type_mismatch"):
                yield Action.UPDATE_TYPE
            if self.serial_state.differs:
                yield Action.SYNC_SERIAL
        assessment = self.platform_assessment
        if assessment.state is PlatformState.BLOCKED or (
            assessment.state is PlatformState.PROPOSED
            and assessment.operation is not PlatformOperation.CREATE_OS_PLATFORM
        ):
            yield Action.SYNC_PLATFORM

    @cached_property
    def serial_state(self) -> SerialState:
        """How the serial of the row compares with the one of the matched object."""
        return serial_state(self._existing, self._row.get("serial"), rules=self._serial_rules, user=self._user)

    @cached_property
    def platform_assessment(self):
        """What the OS and the version of the row mean for the platform of the matched object."""
        return assess_platform(
            self._existing,
            PlatformFacts.from_librenms(self._row.get("os"), self._row.get("version")),
            tracking=platform_version_tracking_enabled(),
            actor=self._user,
        )

    @cached_property
    def _promotion_values(self) -> tuple[tuple, tuple, tuple]:
        """The names, device type pks and platform pks that a promotion can write; None keeps the one in NetBox."""
        existing = self._existing
        name = self.resolved_name
        device_type = (self._validation.get("device_type") or {}).get("device_type")
        platform = (self._validation.get("platform") or {}).get("platform")
        return (
            (None, name) if name and name != existing.name else (None,),
            (None, device_type.pk)
            if device_type is not None
            and device_type.pk != existing.device_type_id
            and DeviceType.objects.restrict(self._user, "view").filter(pk=device_type.pk).exists()
            else (None,),
            (None, platform.pk)
            if platform is not None and platform.pk != existing.platform_id and platform_visible(platform, self._user)
            else (None,),
        )

    @cached_property
    def resolved_name(self) -> str:
        """The name that LibreNMS gives the matched object."""
        return self._validation["resolved_name"]

    @property
    def _may_be_controller(self) -> bool:
        """Whether the match or the identity rule sees a controller of the matched Device in the row."""
        if not isinstance(self._existing, Device):
            return False
        verdict = self._host_check.verdict
        evidence = verdict is not None and verdict.controller_evidence
        return evidence or bool(self._validation.get("oob_candidate"))

    def _decide(self, operation) -> Offer:
        # The operation can name the wrong object, so its own rules decide nothing.
        if refusal := self._validation["match_refusal"]:
            return _withheld(refusal)
        if isinstance(operation, Promote):
            return self._promote_offer(operation)
        if isinstance(operation, Merge):
            return self._merge_offer(operation)
        if operation == Action.ATTACH_OOB:
            return self._attach_offer()
        if refused := self.refused_host:
            return refused
        serial_matched = self._validation.get("existing_match_type") == "serial" and isinstance(self._existing, Device)
        plan = HostPlan(self._host_check, serial_matched=serial_matched)
        if operation in HOST_ACTIONS:
            return self._host_offer(operation, plan)
        if operation == Action.MIGRATE:
            return self._migrate_offer(plan)
        return self._field_offer(operation, plan)

    def _is_changeable(self, *objects) -> bool:
        pks = {obj.pk for obj in objects}
        return storable_pks(self._user, type(objects[0]), pks) == pks

    def _refused_after(self, checked, values) -> Offer | None:
        """Return the refusal when the row is not the host of the matched object with the new type or platform in *values*."""
        if MODEL_FIELDS.isdisjoint(values):
            return None
        verdict = recheck(checked, self._existing, values=values)
        return None if verdict.allowed else _withheld(verdict.refusal, verdict.reason)

    @cached_property
    def _host_check(self) -> CheckedRow:
        return checked_import_row(self._view, self._existing, self._row, self.device_id, declared=self._declared)

    @property
    def row_is_host(self) -> bool:
        """Whether the row may be the host of the matched object."""
        matched_as_host = self._validation["existing_match_type"] != "librenms_oob"
        return matched_as_host and not _match_role_refusal(self._validation) and self._host_check.allowed

    @property
    def hardware_can_be_mapped(self) -> bool:
        """Whether the row can show a hardware mapping: it is no controller, or a promotion can take its device type."""
        promotion = self.get(Promote())
        if promotion is not None and not promotion.withheld:
            return True
        verdict = self._host_check.verdict
        return (
            self._validation["existing_match_type"] != "librenms_oob"
            and not _match_role_refusal(self._validation)
            and verdict is not None
            and not verdict.refused_as_controller
            and Reason.FOREIGN_CONTROLLER_ADDRESS not in verdict.reasons
        )

    @cached_property
    def refused_host(self) -> Offer | None:
        """The offer of each operation that uses the row as the host of the matched object, when it cannot be."""
        if not self._is_changeable(self._existing):
            return _withheld(NOT_CHANGEABLE)
        return self._refused_row(self._existing, self._host_check)

    def _refused_row(self, obj, checked) -> Offer | None:
        text = self._view.host_row_refusal(obj, checked)
        if text is None:
            return None
        return _withheld(text, checked.verdict.reason if checked.verdict is not None else "")

    def _host_offer(self, action, plan) -> Offer:
        existing, validation = self._existing, self._validation
        mapping = read_mapping(existing)
        if mapping.container is ContainerStatus.LEGACY:
            return _withheld(CONVERT_FIRST)
        if mapping.container is ContainerStatus.INVALID:
            return _withheld(INVALID_MAPPING)
        forced = bool(validation.get("device_type_mismatch"))
        plan = replace(
            plan,
            name=self.resolved_name if action in _NAME_WRITERS and not self._is_chassis_member else None,
            device_type=validation["device_type"]["device_type"] if forced else None,
        )
        if refused := self._refused_after(plan.checked, plan.fields):
            return refused
        if refusal := _refusal_of_values(existing, plan.fields, self._user):
            return _withheld(refusal)
        refusal, plan = self._with_serial(action, plan)
        if refusal:
            return _withheld(refusal)
        try:
            link_import(
                existing,
                self._server,
                self.device_id,
                configured_servers=self._view.librenms_api.get_available_servers(),
                verdict=plan.checked.verdict,
                confirmed_replacement_of=self._intent.replaces_host_id,
            )
        except SameServerIdentityConflict as conflict:
            return Offer(Step.CONFIRM, force_required=forced, plan=plan, conflict=conflict)
        except ValueError as exc:
            return _withheld(str(exc))
        return Offer(Step.WRITE, force_required=forced, plan=plan)

    def _with_serial(self, action, plan) -> tuple[str | None, HostPlan]:
        """Return why the serials refuse *action*, and *plan* with the serial that it stores."""
        refusal, serial = self._serial_outcome(
            SERIAL_USE.get(action, SerialUse.IGNORE), plan.fields, plan.serial_matched
        )
        return refusal, replace(plan, serial=serial)

    def _serial_outcome(self, use, fields, serial_matched) -> tuple[str | None, str | None]:
        """Return why the serials refuse *fields*, and the serial that the operation stores, as the write decides it."""
        if not isinstance(self._existing, Device):
            return None, None
        changed = copy.copy(self._existing)
        try:
            refusal, columns = set_row_values(
                changed,
                fields,
                use,
                self._row.get("serial"),
                rules=self._serial_rules,
                user=self._user,
                serial_matched=serial_matched,
            )
        except RuleConfigurationError as exc:
            return exc.shown_to(self._user).public_message, None
        return refusal, changed.serial if "serial" in columns else None

    def _migrate_offer(self, plan) -> Offer:
        # The match is the legacy ID itself; the lock reads it again.
        return Offer(Step.WRITE, force_required=not self._validation.get("legacy_id_serial_confirmed"), plan=plan)

    def _field_offer(self, action, plan) -> Offer:
        existing, validation = self._existing, self._validation
        if action == Action.SYNC_NAME:
            plan = replace(plan, name=validation["suggested_name"])
            refusal = _refusal_of_values(existing, plan.fields, self._user)
        elif action == Action.SYNC_SERIAL:
            refusal, plan = self._with_serial(action, plan)
        elif action == Action.UPDATE_TYPE:
            plan = replace(plan, device_type=validation["device_type"]["device_type"])
            if refused := self._refused_after(plan.checked, plan.fields):
                return refused
            refusal = _refusal_of_values(existing, plan.fields, self._user) or self._with_serial(action, plan)[0]
        else:
            platform = self.platform_assessment.target or self.platform_assessment.os_platform
            if platform and (refused := self._refused_after(plan.checked, {"platform": platform})):
                return refused
            refusal = self._platform_refusal()
        if refusal:
            return _withheld(refusal)
        return Offer(Step.WRITE, force_required=action == Action.UPDATE_TYPE, plan=plan)

    def _platform_refusal(self) -> str | None:
        assessment = self.platform_assessment
        if assessment.state is PlatformState.BLOCKED:
            return reason_text(assessment.reason, assessment, self._user)
        changed = copy.copy(self._existing)
        # A version platform that does not exist yet gets the manufacturer of its OS platform.
        changed.platform = assessment.target or assessment.os_platform
        try:
            # The platform write validates the whole row, so an older fault in another field refuses it too.
            changed.full_clean()
        except ValidationError as exc:
            model = type(changed)
            action = (
                f"assign platform {attempted_label(changed.platform, self._user)} to the {model._meta.verbose_name}"
            )
            return write_failure_message(exc, action, "platform", model, self._user)
        return None

    @cached_property
    def attach_owner(self) -> Device:
        """The member that holds the links of the matched Device: every reader looks for the controller there."""
        return get_librenms_sync_device(self._existing, server_key=self._server) or self._existing

    def _attach_offer(self) -> Offer:
        matched, owner = self._existing, self.attach_owner
        # The owner can be another member than the one that the user may change.
        if not self._is_changeable(matched, owner):
            return _withheld(NOT_CHANGEABLE)
        if read_mapping(owner).legacy.is_legacy:
            return _withheld(CONVERT_FIRST)
        checked = checked_import_row(
            self._view, owner, self._row, self.device_id, role=MappingRole.OOB, declared=self._declared
        )
        if refused := self._refused_row(owner, checked):
            return refused
        if not attach_basis_holds(
            matched, self._row, self._validation, self._server, self._declared, serial_rules=self._serial_rules
        ):
            return _withheld(ATTACH_BASIS_LOST)
        candidate = self._validation.get("oob_candidate") or {}
        oob_type = candidate.get("type") or oob_type_of_row(self._row, matched)
        try:
            attach_oob(owner, self._server, self.device_id, oob_type=oob_type, verdict=checked.verdict)
        except ValueError as exc:
            return _withheld(f"Invalid OOB data: {exc}")
        return Offer(Step.WRITE, plan=AttachPlan(owner=owner, checked=checked, oob_type=oob_type))

    @cached_property
    def _promotion(self) -> Offer:
        """The offer of the promotion that keeps every value in NetBox."""
        existing, promote = self._existing, self._validation["promote_to_host"]
        if not self._is_changeable(existing):
            return _withheld(NOT_CHANGEABLE)
        if read_mapping(existing).legacy.is_legacy:
            return _withheld(CONVERT_FIRST)
        old_host_id = promote["existing_libre_id"]
        slots_after = Slots(host=self.device_id, oob=old_host_id)
        checked = checked_import_row(
            self._view, existing, self._row, self.device_id, declared=self._declared, slots_after=slots_after
        )
        if refused := self._refused_row(existing, checked):
            return refused
        # The old host becomes the controller, so its own live row decides that role.
        old_row, text = self._view.read_live_row(old_host_id)
        if text is not None:
            return _withheld(text)
        checked_old = checked_import_row(
            self._view, existing, old_row, old_host_id, role=MappingRole.OOB, slots_after=slots_after
        )
        if refused := self._refused_row(existing, checked_old):
            return refused
        plan = PromotePlan(checked, checked_old, old_host_id, promote["existing_oob_type"])
        try:
            promote_to_host(
                existing,
                self._server,
                self.device_id,
                expected_host=old_host_id,
                oob_type=plan.oob_type,
                verdicts=[checked.verdict, checked_old.verdict],
            )
        except ValueError as exc:
            return _withheld(f"Invalid promotion data: {exc}")
        return Offer(Step.WRITE, plan=plan)

    def _promote_offer(self, promote: Promote) -> Offer:
        offer = self._promotion
        if offer.withheld:
            return offer
        plan = replace(
            offer.plan,
            name=promote.name,
            device_type=self._validation["device_type"]["device_type"] if promote.device_type_pk else None,
            platform=self._validation["platform"]["platform"] if promote.platform_pk else None,
        )
        if refused := self._refused_after(plan.checked, plan.fields):
            return refused
        if refusal := _refusal_of_values(self._existing, plan.fields, self._user):
            return _withheld(refusal)
        # The serial selected the Device, so the new type must keep the match.
        refusal, _serial = self._serial_outcome(SerialUse.COMPARE, plan.fields, True)
        return _withheld(refusal) if refusal else replace(offer, plan=plan)

    def _merge_offer(self, merge: Merge) -> Offer:
        pks = merge_candidate_pks(self._validation)
        devices = Device.objects.in_bulk(pks)
        if devices.keys() != pks:
            return _withheld(DEVICE_GONE)
        if not self._is_changeable(*devices.values()):
            return _withheld(NOT_CHANGEABLE)
        winner = devices.pop(merge.winner_pk)
        [donor] = devices.values()
        # A chassis is one LibreNMS device, so its links move between the members that hold them.
        winner_sync = get_librenms_sync_device(winner, server_key=self._server) or winner
        donor_sync = get_librenms_sync_device(donor, server_key=self._server) or donor
        if not self._is_changeable(winner_sync, donor_sync):
            return _withheld(NOT_CHANGEABLE)
        if any(read_mapping(device).legacy.is_legacy for device in (winner_sync, donor_sync)):
            return _withheld(CONVERT_FIRST)
        if winner_sync.pk == donor_sync.pk:
            return _withheld(SAME_SYNC_DEVICE)
        trigger = merge_trigger_verdict(
            RowFacts.from_row(self._row), (winner, donor), self._server, declared=self._declared
        )
        if not trigger.allowed:
            return _withheld(trigger.refusal, trigger.reason)
        try:
            geometry = merge_geometry(winner_sync, donor_sync, self._server)
        except ValueError as exc:
            return _withheld(str(exc))
        checked_moves = {}
        for move in geometry.moves:
            row, text = self._live_row(move.device_id)
            if text is not None:
                return _withheld(text)
            checked = checked_import_row(
                self._view,
                winner_sync,
                row,
                move.device_id,
                role=move.to_role,
                slots_after=Slots(host=geometry.host_after, oob=geometry.oob_after),
                transfer=Transfer(Device, donor_sync.pk, move.device_id, move.from_role),
            )
            if refused := self._refused_row(winner_sync, checked):
                return refused
            checked_moves[move] = checked
        try:
            merge_links(winner_sync, donor_sync, self._server, verdicts=[row.verdict for row in checked_moves.values()])
        except ValueError as exc:
            return _withheld(str(exc))
        return Offer(Step.WRITE, plan=MergePlan(winner, donor, winner_sync, donor_sync, geometry, checked_moves))

    def _live_row(self, device_id):
        """Return the live row of a moved ID; both merge directions can move the same one."""
        if device_id == self.device_id:
            return self._row, None
        if device_id not in self._live_rows:
            self._live_rows[device_id] = self._view.read_live_row(device_id)
        return self._live_rows[device_id]

    @cached_property
    def _live_rows(self) -> dict:
        return {}


def import_offers(view, validation, row, *, declared, intent=NO_INTENT) -> ImportOffers:
    """
    Return the offer of each operation for the object that *validation* matched to the live LibreNMS row *row*.

    The dialog shows exactly these offers, and a request writes only what its own offer allows. *validation* is
    already limited to what the user may see. A write decides the identity again under its locks.
    """
    return ImportOffers(view, validation, row, declared=declared, intent=intent)
