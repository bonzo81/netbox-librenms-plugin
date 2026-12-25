"""The digest of what an import dialog shows, so that a request writes only what its user saw."""

import json

from django.utils.crypto import constant_time_compare, salted_hmac

from netbox_librenms_plugin.import_validation_helpers import MERGE_CANDIDATE_SLOTS
from netbox_librenms_plugin.platform_versions import platform_version_tracking_enabled

SHOWN_FIELD = "shown_digest"
SHOWN_CHANGED = "The LibreNMS or NetBox data changed since the details were opened. Open the details again."

# The facts of a LibreNMS row that an import action matches on or writes. A fact that changes by itself stays out.
SHOWN_FACTS = ("hostname", "sysName", "hardware", "os", "version", "serial", "ip", "location")


def _shown_object(obj):
    return None if obj is None else [obj._meta.model_name, obj.pk]


def shown_digest(row, validation) -> str:
    """
    Return the digest of the facts of the LibreNMS *row*, and of the NetBox objects that *validation* found for it.

    It has no naming preference and no host or controller answer: a request repeats both from its form.
    """
    candidates = validation["merge_candidates"] or {}
    shown = [
        [str(row.get(fact) or "").strip() for fact in SHOWN_FACTS],
        _shown_object(validation["existing_device"]),
        validation["existing_librenms_link"],
        [[candidates[slot]["pk"], candidates[slot]["librenms_link"]] for slot in MERGE_CANDIDATE_SLOTS if candidates],
        _shown_object(validation["device_type"]["device_type"]),
        _shown_object(validation["platform"]["platform"]),
        platform_version_tracking_enabled(),
    ]
    # Keyed, because the match can include an object that the user may not view.
    return salted_hmac(__name__, json.dumps(shown, sort_keys=True), algorithm="sha256").hexdigest()


def shown_is_current(data, row, validation) -> bool:
    """Return whether the submitted *data* carries the digest of the live *row* and its *validation*."""
    return constant_time_compare(data.get(SHOWN_FIELD, ""), shown_digest(row, validation))
