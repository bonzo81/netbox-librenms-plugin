"""
Test fixture helpers for the stored object server mapping.

Tests seed and inspect the stored mapping only through these helpers. This is the one test module
that reaches the private storage adapter of ``server_mappings``.
"""

import copy
from dataclasses import replace

from netbox_librenms_plugin.identity_rule import (
    Kind,
    RowFacts,
    Signal,
    Slots,
    Transfer,
    check_row,
    host_verdict,
    oob_verdict,
    slots_of,
)
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.server_mappings import (
    MIGRATED_TO_FIELD,
    ChangeOutcome,
    IdentitySpace,
    MappingRole,
    assign_own,
    assign_port,
    attach_oob,
    convert_legacy,
    link_import,
    merge_geometry,
    merge_links,
    promote_to_host,
    read_mapping,
    set_preference,
)

# The reviewed test seam to the raw storage adapter.
# nosemgrep: no-stored-mapping-access-private  # noqa: ERA001
from netbox_librenms_plugin.server_mappings import (
    _MAPPING_KEY,
    _STORAGE_FIELDS,
    _put_on,
    _put_stored_value,
    _space_of,
    _stored_value,
)

_SEEDABLE_OUTCOMES = frozenset({ChangeOutcome.APPLIED, ChangeOutcome.UNCHANGED})


def _save(obj, fields):
    if obj.pk is None:
        obj.save()
    else:
        obj.save(update_fields=[*sorted(fields), "last_updated"])


def _seed(obj, change):
    if change.outcome not in _SEEDABLE_OUTCOMES:
        raise ValueError(f"The builder skipped the seed: {change.outcome}.")
    _put_on(obj, change)


def apply_mapping_change(obj, change):
    """Put a built mapping change on *obj*, with no claim, no owner check and no save; return *obj*."""
    _put_on(obj, change)
    return obj


# A documentation address that no fixture gives to a Device.
_SEED_ADDRESS = "2001:db8:ffff:ffff::1"


def _verdict(decide, obj, server, identity, **kwargs):
    device_id = coerce_librenms_id(identity)
    if device_id is None:
        return None
    facts = RowFacts.from_row({"device_id": device_id, "ip": _SEED_ADDRESS})
    return decide(obj, server, facts, signal=Signal.NEW, **kwargs)


def own_id_verdict(obj, server, identity, **kwargs):
    """Return the real verdict of a row that shows no controller, or None for an invalid *identity*."""
    return _verdict(host_verdict, obj, server, identity, **kwargs)


def oob_id_verdict(obj, server, identity, **kwargs):
    """Return the real verdict of the OOB role for a row at a free address, or None for an invalid *identity*."""
    return _verdict(oob_verdict, obj, server, identity, **kwargs)


def checked_host(obj, server="default", device_id=9_000_001):
    """Return the checked LibreNMS row *device_id* of *obj* that shows no controller, for a writer that needs one."""
    row = {"device_id": device_id, "ip": _SEED_ADDRESS}
    slots = slots_of(read_mapping(obj), server)
    return check_row(obj, server, row, signal=Signal.NEW, kind=Kind.IMPORT, expected_slots=slots)


def own_id_change(obj, server, identity):
    """Build the change of :func:`assign_own` with :func:`own_id_verdict`."""
    return assign_own(obj, server, identity, verdict=own_id_verdict(obj, server, identity))


def import_change(obj, server, identity, **kwargs):
    """Build the change of :func:`link_import` with :func:`own_id_verdict`."""
    return link_import(obj, server, identity, verdict=own_id_verdict(obj, server, identity), **kwargs)


def oob_change(obj, server, identity, *, oob_type):
    """Build the change of :func:`attach_oob` with :func:`oob_id_verdict`."""
    return attach_oob(obj, server, identity, oob_type=oob_type, verdict=oob_id_verdict(obj, server, identity))


def legacy_change(obj, server):
    """Build the change of :func:`convert_legacy` with :func:`own_id_verdict`."""
    legacy_id = read_mapping(obj).legacy.readable_id
    return convert_legacy(obj, server, verdict=own_id_verdict(obj, server, legacy_id))


def promote_change(obj, server, new_host, *, expected_host, oob_type):
    """Build the change of :func:`promote_to_host` with the verdicts of both IDs."""
    after = Slots(host=coerce_librenms_id(new_host), oob=coerce_librenms_id(expected_host))
    verdicts = [
        own_id_verdict(obj, server, new_host, slots_after=after),
        oob_id_verdict(obj, server, expected_host, slots_after=after),
    ]
    return promote_to_host(obj, server, new_host, expected_host=expected_host, oob_type=oob_type, verdicts=verdicts)


def merge_verdicts(winner, donor, server):
    """Return the real verdict of each ID that the merge of *donor* into *winner* moves."""
    geometry = merge_geometry(winner, donor, server)
    after = Slots(host=geometry.host_after, oob=geometry.oob_after)
    return [
        (own_id_verdict if move.to_role is MappingRole.OWN else oob_id_verdict)(
            winner,
            server,
            move.device_id,
            slots_after=after,
            transfer=Transfer(type(donor), donor.pk, move.device_id, move.from_role),
        )
        for move in geometry.moves
    ]


def merge_change(winner, donor, server, **kwargs):
    """Build the change of :func:`merge_links` with :func:`merge_verdicts`."""
    return merge_links(winner, donor, server, verdicts=merge_verdicts(winner, donor, server), **kwargs)


def accepted(verdict):
    """Return *verdict* without its reasons, to seed a state that the identity rule refuses, for example a split chassis."""
    return verdict and replace(verdict, reasons=frozenset())


def _seed_own_id(obj, server, identity):
    return assign_own(obj, server, identity, verdict=accepted(own_id_verdict(obj, server, identity)))


def _seed_oob(obj, server, identity, oob_type):
    verdict = accepted(oob_id_verdict(obj, server, identity))
    return attach_oob(obj, server, identity, oob_type=oob_type, verdict=verdict)


def seed_mapping(obj, server="default", *, own=None, oob=None, oob_type="oob", preferred=False, save=True):
    """
    Seed the mapping of *obj* on *server* through the real builders; return *obj*.

    *own* is the own LibreNMS ID, *oob* the OOB controller ID with *oob_type*, and *preferred* stores
    *server* as the preferred server. A builder that skips the write fails the setup. With *save*,
    save *obj*.
    """
    if own is None and oob is None and not preferred:
        raise ValueError("seed_mapping() needs own, oob or preferred.")
    if own is not None:
        assign = assign_port if _space_of(type(obj)) is IdentitySpace.PORT else _seed_own_id
        _seed(obj, assign(obj, server, own))
    if oob is not None:
        _seed(obj, _seed_oob(obj, server, oob, oob_type))
    if preferred:
        _seed(obj, set_preference(obj, server))
    if save:
        # An unchanged build writes no field, but the object can hold an unsaved seed.
        _save(obj, _STORAGE_FIELDS)
    return obj


def seed_stored_mapping(obj, value, *, save=False):
    """
    Store a copy of the raw mapping *value* on *obj*, for a legacy, malformed or duplicate state.

    With *save*, save *obj*. Returns *obj*.
    """
    fields = _put_stored_value(obj, value)
    if save:
        _save(obj, fields)
    return obj


def migration_marker(winner, server):
    """Return the marker that a merge into *winner* on *server* writes to its donor."""
    return {"device_id": winner.pk, "server_key": server, "at": "2026-01-01T00:00:00Z"}


def retire_into(donor, winner, server, **entry):
    """Save *donor* as the donor of an earlier merge into *winner* on *server*, beside *entry*; return *donor*."""
    marked = {MIGRATED_TO_FIELD: migration_marker(winner, server), **entry}
    return seed_stored_mapping(donor, {server: marked}, save=True)


def seed_stored_mapping_row(obj, value):
    """
    Write the raw mapping *value* to the database row of *obj* only, as a concurrent writer does.

    *obj* keeps the value that it loaded. The write sends no signal and records no change. The other
    custom fields of the row stay. Returns *obj*.
    """
    row = type(obj).objects.get(pk=obj.pk)
    fields = _put_stored_value(row, value)
    type(obj).objects.filter(pk=obj.pk).update(**{field: getattr(row, field) for field in fields})
    return obj


def stored_mapping_for_test(obj):
    """Return a copy of the raw mapping that *obj* stores, or None when it stores none."""
    return copy.deepcopy(_stored_value(obj))


def mapping_from_change_record(change, *, before):
    """
    Return the raw stored mapping in the before-state (*before*) or the after-state of an ObjectChange.

    Raises:
        ValueError: The record has no data for that side, for example the before-state of a create.

    """
    data = change.prechange_data if before else change.postchange_data
    if data is None:
        raise ValueError(f"The change record has no {'before' if before else 'after'}-state.")
    return data["custom_fields"].get(_MAPPING_KEY)


def custom_fields_without_mapping(custom_fields):
    """Return a copy of a custom field container without the stored mapping, to compare the other fields."""
    rest = copy.deepcopy(custom_fields)
    rest.pop(_MAPPING_KEY, None)
    return rest
