"""What an import dialog shows, so that a request writes only what its user saw."""

import json
from dataclasses import astuple

from dcim.models import Device
from django.utils.crypto import constant_time_compare, salted_hmac

from netbox_librenms_plugin.import_plan import ImportRowIntent, import_row_fields
from netbox_librenms_plugin.import_validation_helpers import LINKED_MATCHES, merge_candidate_pks
from netbox_librenms_plugin.platform_versions import platform_version_tracking_enabled
from netbox_librenms_plugin.serial_identity import SerialRules
from netbox_librenms_plugin.server_selection import get_librenms_sync_device
from netbox_librenms_plugin.views.imports.oob_ip import decide_oob_ip
from netbox_librenms_plugin.views.imports.serials import serial_contexts, serial_state

SHOWN_FIELD = "shown_digest"
SHOWN_CHANGED = "The LibreNMS or NetBox data changed since the details were opened. Open the details again."

# The facts of a LibreNMS row that an import action matches on or writes. A fact that changes by itself stays out.
SHOWN_FACTS = ("hostname", "sysName", "hardware", "os", "version", "serial", "ip", "location")


def _shown_states(validation, server_key) -> list:
    """Return the state of the matched object, of both merge candidates, and of the member with the links of each."""
    matched = [] if validation["existing_device"] is None else [validation["existing_device"]]
    candidates = Device.objects.filter(pk__in=merge_candidate_pks(validation)).order_by("pk")
    return [
        [shown._meta.model_name, shown.pk, str(shown.last_updated)]
        for obj in (*matched, *candidates)
        for shown in (obj, get_librenms_sync_device(obj, server_key) or obj)
    ]


def _shown_oob_ip(request, row, validation, server_key) -> list | None:
    """Return what an attach does with the OOB IP of the matched Device, or None for a match that has no attach."""
    device = validation["existing_device"]
    if not isinstance(device, Device) or validation["existing_match_type"] in LINKED_MATCHES:
        return None
    owner = get_librenms_sync_device(device, server_key) or device
    decision = decide_oob_ip(request, owner, row.get("ip"))
    return [decision.reason, decision.text]


def shown_digest(request, row, validation, server_key) -> str:
    """
    Return the digest of the facts of the LibreNMS *row*, and of the NetBox objects that *validation* found for it.

    The names depend on the naming preferences, which a request repeats from its form. The digest has no host or
    controller answer: the request brings its own.
    """
    device_type, platform = validation["device_type"]["device_type"], validation["platform"]["platform"]
    serial_rules = SerialRules.load()
    shown = [
        # Only None is a missing fact: LibreNMS sends an all-digit serial as a JSON number, also 0.
        ["" if (value := row.get(fact)) is None else str(value).strip() for fact in SHOWN_FACTS],
        _shown_states(validation, server_key),
        # The name also names a version platform that a request creates.
        [obj and [obj.pk, str(obj)] for obj in (device_type, platform)],
        # The naming pattern of a virtual chassis is a part of these names.
        [validation["resolved_name"], validation["suggested_name"]],
        platform_version_tracking_enabled(),
        _shown_oob_ip(request, row, validation, server_key),
        astuple(serial_state(validation["existing_device"], row.get("serial"), rules=serial_rules, user=request.user)),
        # A forced type change stores the serial under the rules that the new type gives.
        serial_contexts(validation["existing_device"], device_type, row.get("serial"), rules=serial_rules),
    ]
    # Keyed, because the match can include an object that the user may not view.
    return salted_hmac(__name__, json.dumps(shown), algorithm="sha256").hexdigest()


def shown_is_current(data, digest) -> bool:
    """Return whether the submitted *data* carries *digest*."""
    return constant_time_compare(data.get(SHOWN_FIELD, ""), digest)


def shown_fields(digest, intent: ImportRowIntent, *, use_sysname, strip_domain) -> dict[str, str]:
    """Return what each form of a dialog posts: its digest, and the choices that the dialog was validated with."""
    return {
        SHOWN_FIELD: digest,
        "use-sysname-toggle": "on" if use_sysname else "off",
        "strip-domain-toggle": "on" if strip_domain else "off",
        **import_row_fields(intent),
    }
