"""What an import action does with the serials of a Device: the dialog and the locked write decide it here."""

import copy
import logging
from dataclasses import dataclass
from enum import StrEnum

from dcim.models import Device, DeviceType
from django.core.exceptions import ValidationError

from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
from netbox_librenms_plugin.models import RuleConfigurationError
from netbox_librenms_plugin.serial_identity import (
    DEVICE_TYPE_GONE,
    RETYPE_HELD,
    Comparison,
    Resolution,
    ResolutionKind,
    RetypeScope,
    SerialRules,
    assignment_lock,
    compare,
    device_assignment,
    direct_serial_sync_refusal,
    display,
    follows_plan,
    is_identity,
    locked_context,
    locked_device_type,
    message_text,
    other_device_holder,
    read_lock_rules,
    retype_conflict,
    retype_held,
    retype_lock,
    retype_scope,
    stored_form_differs,
)
from netbox_librenms_plugin.utils import exception_text_for

logger = logging.getLogger(__name__)

SERIAL_MATCH_LOST = "The serial no longer identifies this device alone. Refresh the validation and retry."
SERIAL_PLAN_CHANGED = "What this action does with the LibreNMS serial changed. Open the details again."
NO_VALID_SERIAL = "No valid serial from LibreNMS"
# The serial has an identity only under the current type, and the action saves another type.
FORCED_TYPE_SERIAL_NO_IDENTITY = (
    "Under the device type that the update saves, the LibreNMS serial identifies no hardware, "
    "so the update cannot store it."
)


class SerialUse(StrEnum):
    """What an operation does with the serial of the row."""

    IGNORE = "ignore"
    # Writes no serial and no link; is refused when the Device loses the serial that matched the row.
    KEEP_MATCH = "keep_match"
    # Binds the row to the Device, and stores no serial.
    COMPARE = "compare"
    # Stores the serial when it identifies hardware.
    STORE = "store"
    # Is refused without a serial to store.
    REQUIRE = "require"


@dataclass(frozen=True)
class SerialState:
    """How the serial of a row compares with the one that the Device stores."""

    same: bool = False
    differs: bool = False
    unavailable: str = ""


def serial_state(device, incoming, *, rules: SerialRules, user) -> SerialState:
    """Return the state of the LibreNMS serial *incoming* for *device*; a VM has none."""
    if not isinstance(device, Device) or not display(incoming):
        return SerialState()
    try:
        context = rules.for_device(device)
    except RuleConfigurationError as exc:
        return SerialState(differs=True, unavailable=exc.shown_to(user).public_message)
    if context.unavailable:
        return SerialState(differs=True, unavailable=context.unavailable)
    same = compare(device.serial, incoming, context) is Comparison.SAME
    # A legacy stored form names the same hardware, and a sync stores the LibreNMS text.
    differs = is_identity(incoming, context) and (not same or stored_form_differs(device.serial, incoming, context))
    return SerialState(same=same, differs=differs)


def serial_contexts(device, device_type, incoming, *, rules: SerialRules) -> list[str] | None:
    """Return the fingerprints of what decides *incoming* on *device* now and with *device_type*; None without a decision."""
    if not isinstance(device, Device) or not display(incoming):
        return None
    changed = copy.copy(device)
    if device_type is not None:
        changed.device_type = device_type
    try:
        return [rules.for_device(obj).fingerprint for obj in (device, changed)]
    except RuleConfigurationError:
        return None


def lock_serials(device, incoming, *, rules: SerialRules, retypes: bool) -> RetypeScope | None:
    """Take the serial identity locks of a write on *device*, before its claim and row locks; return the retype scope."""
    if retypes:
        scope = retype_scope(device)
        retype_lock(scope, rules=rules, serials=[incoming])
        return scope
    assignment_lock([incoming], model=Device, rules=rules)
    return None


def set_row_values(
    device,
    fields,
    use,
    incoming,
    *,
    rules: SerialRules,
    user,
    serial_matched=False,
    locked=False,
    scope=None,
    planned=None,
) -> tuple[str | None, list[str]]:
    """
    Set *fields* and the serial *incoming* on *device*, and return why the serials refuse it, and the changed columns.

    The dialog decides on a copy. A writer passes the *locked* row, the *scope* of :func:`lock_serials`, and the
    serial that its offer *planned* to store: the write stores no other one.
    """
    if not locked and use is not SerialUse.IGNORE:
        read_lock_rules([incoming], rules=rules)
    # Read before the new type is set: the type that the Device has now selected the action.
    admitted = use is not SerialUse.IGNORE and display(incoming) and is_identity(incoming, rules.for_device(device))
    device_type = fields.get("device_type")
    if locked and device_type is not None:
        try:
            device_type = locked_device_type(device_type)
        except DeviceType.DoesNotExist:
            return DEVICE_TYPE_GONE, []
        fields = {**fields, "device_type": device_type}
    for field, value in fields.items():
        setattr(device, field, value)
    refusal, serial = _serial_decision(
        device, use, incoming, admitted, rules=rules, user=user, serial_matched=serial_matched, locked=locked
    )
    if refusal:
        return refusal, []
    if locked and not follows_plan(device, serial, planned):
        return SERIAL_PLAN_CHANGED, []
    if serial is not None:
        device.serial = serial
    if device_type is not None and (
        retype_conflict(device, device_type, rules=rules, scope=scope)
        if locked
        else retype_held(device, device_type, rules=rules)
    ):
        return RETYPE_HELD, []
    return None, [*fields, *(["serial"] if serial is not None else [])]


def _serial_decision(
    device, use, incoming, admitted, *, rules, user, serial_matched, locked
) -> tuple[str | None, str | None]:
    """Return why the serial refuses the operation, and the text to store; None for each that there is not."""
    if use is SerialUse.IGNORE:
        return None, None
    if not display(incoming):
        return (NO_VALID_SERIAL if use is SerialUse.REQUIRE else None), None
    # Only the VC Serials dialog assigns the serial of a chassis member.
    if use in (SerialUse.STORE, SerialUse.REQUIRE) and (refusal := direct_serial_sync_refusal(device)):
        return refusal, None
    context = locked_context(device, rules=rules) if locked else rules.for_device(device)
    if use is SerialUse.KEEP_MATCH:
        lost = serial_matched and compare(device.serial, incoming, context) is not Comparison.SAME
        return (SERIAL_MATCH_LOST if lost else None), None
    value = None
    if use is SerialUse.COMPARE:
        if context.unavailable:
            return _conflict_text(
                Resolution(ResolutionKind.UNAVAILABLE, reason=context.unavailable), incoming, user
            ), None
        same = compare(device.serial, incoming, context) is Comparison.SAME
        if serial_matched and not same:
            return SERIAL_MATCH_LOST, None
        # A new type can give the incoming serial an identity that validation could not look up.
        newly_admitted = not admitted and is_identity(incoming, context)
        conflict = other_device_holder(device, incoming, rules=rules) if same or newly_admitted else None
    else:
        try:
            assignment = device_assignment(device, incoming, rules=rules, context=context)
        except ValidationError as exc:
            return f"Validation error: {exception_text_for(exc, Device, user)}", None
        if assignment.absent:
            if admitted:
                return FORCED_TYPE_SERIAL_NO_IDENTITY, None
            return (NO_VALID_SERIAL if use is SerialUse.REQUIRE else None), None
        value, conflict = assignment.value, assignment.conflict
        if conflict is None and value is None:
            # An unchanged serial writes nothing, but another holder of it still refuses the action.
            conflict = other_device_holder(device, incoming, rules=rules)
    if conflict is not None:
        return _conflict_text(conflict, incoming, user), None
    return None, value


def _conflict_text(conflict, incoming, user) -> str:
    # The log names no identity: the serial alone lets an operator find the owner.
    unavailable = conflict.kind is ResolutionKind.UNAVAILABLE
    reason = "cannot be matched" if unavailable else "is already assigned to another device"
    logger.warning("Serial assignment blocked: '%s' %s", message_text(incoming), reason)
    return serial_conflict_text(conflict, display(incoming), user)
