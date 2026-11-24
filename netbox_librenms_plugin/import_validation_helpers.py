"""
Helper functions for validation state mutation during import workflow.

These functions centralize the logic for updating validation dictionaries
when users select roles, clusters, or racks during the device import process.
"""

import logging

logger = logging.getLogger(__name__)

# The two slots a Stage-2 merge_candidates payload carries (the hostname-matched device and the
# serial-matched device). Centralised so the merge view, collision detection, and any future
# reader agree on the slot names rather than each hard-coding the strings.
MERGE_CANDIDATE_SLOTS = ("host_named", "oob_named")

# The match types of a row whose LibreNMS ID the matched object already holds.
LINKED_MATCHES = ("librenms_id", "librenms_oob")

# The ``serial_action`` of a row that matches two objects, when the viewer may not see both of them.
MERGE_WITHHELD = "merge_withheld"

# The serial actions of a row that the role decision names as the OOB controller of the matched Device.
OOB_CONTROLLER_ROLES = ("oob_candidate", "oob_already_linked")

# The issue of a new Device row without a role; a role selection removes exactly this issue.
ROLE_SELECTION_ISSUE = "Device role must be manually selected before import"

# The issue of a VM row with matched-site placement and no Site that the viewer may place it on.
VM_SITE_PLACEMENT_ISSUE = "VM placement requires a LibreNMS location that matches a NetBox site"
# The other create-time blockers that a selection removes. A removal matches the start of an issue: other issues
# can quote LibreNMS text, which can contain any word.
VM_PLACEMENT_ISSUE = "VM placement requires a matching site, selected cluster, or selected host device"
VM_HOST_CLUSTER_ISSUE = "NetBox requires a clustered host device for VM placement"
VM_PLACEMENT_ISSUES = ("VM placement requires", VM_HOST_CLUSTER_ISSUE)
SITE_ISSUE_PREFIX = "No matching site found for location:"
DEVICE_TYPE_ISSUES = ("No matching device type found for hardware:", "Multiple device types match hardware")


def shows_vm_setup(validation: dict) -> bool:
    """Return whether the row shows the VM setup: the submitted intent decides, else the validated mode."""
    intent = validation.get("_import_intent")
    return bool(intent.is_vm if intent is not None else validation.get("import_as_vm", False))


def merge_candidate_pks(validation: dict) -> set:
    """
    Return the set of NetBox device pks a row's ``merge_candidates`` would touch.

    Args:
        validation (dict): A per-row validation dict (or None).

    Returns:
        set: The non-None ``pk`` values from the ``host_named`` / ``oob_named`` slots.

    """
    from netbox_librenms_plugin.utils import coerce_positive_int

    if not isinstance(validation, dict):
        return set()
    merge = validation.get("merge_candidates") or {}
    if not isinstance(merge, dict):
        return set()
    pks = set()
    for slot in MERGE_CANDIDATE_SLOTS:
        entry = merge.get(slot) or {}
        # Coerce to a positive int (a NetBox pk) before adding: a corrupt payload like
        # {"pk": []} is unhashable and would crash set.add(), breaking the safe-extraction
        # contract instead of failing closed on the bad slot.
        pk = coerce_positive_int(entry.get("pk")) if isinstance(entry, dict) else None
        if pk is not None:
            pks.add(pk)
    return pks


def fetch_model_by_id(model_class, pk):
    """
    Fetch a model instance by primary key.

    Args:
        model_class: Django model class (e.g., DeviceRole, Cluster, Rack)
        pk: Primary key value (int, str, or None)

    Returns:
        Model instance if found and valid, None otherwise

    Example:
        >>> from dcim.models import DeviceRole
        >>> role = fetch_model_by_id(DeviceRole, "5")
        >>> role.name
        'Router'

    """
    if pk is None:
        return None

    try:
        return model_class.objects.get(pk=int(pk))
    except (model_class.DoesNotExist, ValueError, TypeError):
        return None


def apply_role_to_validation(validation: dict, role, is_vm: bool = False) -> None:
    """
    Update validation state after device/VM role selection.

    Args:
        validation: Validation dict from validate_device_for_import()
        role: DeviceRole instance selected by user
        is_vm: True if importing as VM, False for device

    Modifies validation dict in-place:
        - Sets device_role["found"] = True
        - Sets device_role["role"] = role
        - Removes the ROLE_SELECTION_ISSUE
        - Recalculates can_import and is_ready flags

    """
    validation["device_role"]["found"] = True
    validation["device_role"]["role"] = role
    validation["issues"] = [issue for issue in validation["issues"] if issue != ROLE_SELECTION_ISSUE]
    recalculate_validation_status(validation, is_vm)


def apply_cluster_to_validation(validation: dict, cluster) -> None:
    """
    Update validation state after cluster selection (VM import only).

    Args:
        validation: Validation dict from validate_device_for_import()
        cluster: Cluster instance selected by user

    Modifies validation dict in-place:
        - Sets cluster["found"] = True
        - Sets cluster["cluster"] = cluster
        - Removes "cluster" related issues
        - Recalculates can_import and is_ready flags (as VM)

    """
    validation["cluster"]["found"] = True
    validation["cluster"]["cluster"] = cluster
    validation["vm_placement"] = {
        "method": "cluster",
        "found": True,
        "host_device": None,
    }
    remove_validation_issue(validation, *VM_PLACEMENT_ISSUES)
    recalculate_validation_status(validation, is_vm=True)


def vm_host_placement_issue(host_device) -> str | None:
    """Return the compatibility error for a selected VM host, if any."""
    from netbox_librenms_plugin.utils import netbox_allows_standalone_vm_host

    if host_device.cluster_id or netbox_allows_standalone_vm_host():
        return None
    return VM_HOST_CLUSTER_ISSUE


def apply_host_to_validation(validation: dict, host_device) -> str | None:
    """Apply a compatible NetBox host Device as virtual-machine placement."""
    issue = vm_host_placement_issue(host_device)
    validation["vm_placement"] = {
        "method": "host",
        "found": issue is None,
        "host_device": host_device,
    }
    if host_device.cluster_id:
        validation["cluster"]["found"] = True
        validation["cluster"]["cluster"] = host_device.cluster
    else:
        reset_cluster(validation)
    remove_validation_issue(validation, *VM_PLACEMENT_ISSUES)
    if issue is not None:
        validation["issues"].append(issue)
    recalculate_validation_status(validation, is_vm=True)
    return issue


def apply_rack_to_validation(validation: dict, rack) -> None:
    """
    Update validation state after rack selection (device import only).

    Args:
        validation: Validation dict from validate_device_for_import()
        rack: Rack instance selected by user

    Modifies validation dict in-place:
        - Sets rack["found"] = True
        - Sets rack["rack"] = rack

    Note: Rack is optional, so this doesn't affect can_import/is_ready.

    """
    validation.setdefault("rack", {})
    validation["rack"]["found"] = True
    validation["rack"]["rack"] = rack


def remove_validation_issue(validation: dict, *prefixes: str) -> None:
    """
    Remove the validation issues that start with one of *prefixes*.

    Args:
        validation: Validation dict
        prefixes: The start of each issue text to remove, for example ``ROLE_SELECTION_ISSUE``

    """
    validation["issues"] = [issue for issue in validation["issues"] if not issue.startswith(prefixes)]


def is_controller_by_serial(validation) -> bool:
    """Return whether only the serial match makes the row the controller; the identity rule decides the other matches."""
    return validation["existing_match_type"] == "serial" and validation["serial_action"] in OOB_CONTROLLER_ROLES


def apply_oob_detection_result(
    result: dict,
    *,
    serial_action: "str | None",
    oob_candidate: "dict | None",
    promote_to_host: "dict | None",
    serial_role_choice_available: bool,
    warnings: "list | None" = None,
) -> None:
    """
    Apply OOB/promote-to-host serial detection results to the validation dict.

    Call this after computing all OOB/promote-to-host flags from the LibreNMS
    and NetBox data.  All mutations to ``result["oob_candidate"]``,
    ``result["promote_to_host"]``, ``result["serial_action"]``,
    ``result["serial_role_choice_available"]``, and their associated warnings
    are routed through here so the mutation pattern stays consistent and
    testable independently of the DB-heavy computation in device_operations.

    Args:
        result: Validation dict produced by validate_device_for_import()
        serial_action: The resolved action string, or None
        oob_candidate: Dict {device, type, version, ip} when OOB role is available
        promote_to_host: Dict {existing_libre_id, existing_oob_type, existing_device}
            when host-promotion is available
        serial_role_choice_available: True when both oob_candidate and
            promote_to_host are feasible and the UI should offer a toggle
        warnings: Optional list of warning strings to append to result["warnings"]

    """
    result["serial_action"] = serial_action
    result["oob_candidate"] = oob_candidate
    # Honor the "absent otherwise" contract: only carry promote_to_host when a real
    # promotion target exists, clearing any stale key rather than storing a None sentinel.
    if promote_to_host is None:
        result.pop("promote_to_host", None)
    else:
        result["promote_to_host"] = promote_to_host
    result["serial_role_choice_available"] = serial_role_choice_available
    # Clear merge-only state: this is the non-merge path, so if the same result
    # dict was previously marked a merge candidate, the stale merge UI data must
    # not linger (apply_merge_candidates is the only writer of merge_candidates).
    result["merge_candidates"] = None
    result.setdefault("warnings", [])
    for warning in warnings or []:
        result["warnings"].append(warning)


def apply_merge_candidates(
    result: dict,
    *,
    host_named: dict,
    oob_named: dict,
    warning: str,
) -> None:
    """
    Apply merge-candidates detection results to the validation dict.

    Called when the hostname-matched and serial-matched NetBox devices are
    different objects and at least one already has a LibreNMS linkage,
    indicating they likely represent the two sides of a single physical box.

    Sets ``serial_action`` to ``"merge_netbox_devices"``, populates
    ``merge_candidates``, sets ``can_import`` to False, and appends the
    supplied warning so callers do not need to know the dict shape.

    Args:
        result: Validation dict produced by validate_device_for_import()
        host_named: Dict {pk, name, model_name} for the hostname-matched device
        oob_named: Dict {pk, name, model_name} for the serial-matched device
        warning: Warning string describing the merge situation

    """
    result["serial_action"] = "merge_netbox_devices"
    result["merge_candidates"] = {
        "host_named": host_named,
        "oob_named": oob_named,
    }
    result["can_import"] = False
    # Keep readiness in lockstep with can_import: an earlier path (e.g. hostname-first row
    # processing) may have set is_ready=True, which would otherwise leave contradictory state
    # (is_ready=True while merge mode blocks import).
    result["is_ready"] = False
    result["oob_candidate"] = None
    # Clear earlier serial-conflict state so the merge path is the single source of truth: a
    # hostname-first row may have already set serial_duplicate / serial_confirmed / serial_conflict,
    # which would otherwise leave a stale "serial conflict" signal alongside "merge these devices"
    # (serial_conflict would also make the display gate render its warning back into the reset list).
    result["serial_duplicate"] = False
    result["serial_confirmed"] = False
    result["serial_conflict"] = None
    # "absent otherwise" contract — the merge path has no promotion target.
    result.pop("promote_to_host", None)
    result["serial_role_choice_available"] = False
    # Merge supersedes the serial/hostname-detection signals that ran earlier in this
    # validation pass, so their warnings (e.g. "hostname differs", "already has an OOB
    # controller linked", "serial conflict") would now contradict the merge guidance.
    # Reset to just the merge warning; later validation stages (role/platform/cluster)
    # append their own warnings after this point, so nothing actionable is lost.
    result["warnings"] = [warning]


def clear_match_derived_action_fields(validation: dict) -> None:
    """
    Reset the action/name fields derived from a hostname/serial match.

    Shared by ``device_operations``' terminal-ambiguity teardown and the
    disclosure scope, so the clearing paths can't drift on the common field
    set. Context-specific state (match-type demotion, linkage, migration and
    device-type flags) stays with the callers.

    ``promote_to_host`` follows the "absent otherwise" contract (see
    :func:`apply_oob_detection_result`) and is popped; ``merge_candidates``
    and ``serial_conflict`` are always present, defaulting to ``None``, and
    are reset in place.
    """
    validation["serial_action"] = None
    validation["oob_candidate"] = None
    validation["serial_confirmed"] = False
    validation["serial_duplicate"] = False
    validation["serial_conflict"] = None
    validation["serial_role_choice_available"] = False
    validation["name_matches"] = False
    validation["name_sync_available"] = False
    validation["suggested_name"] = None
    validation.pop("promote_to_host", None)
    validation["merge_candidates"] = None


def reset_device_role(validation: dict) -> None:
    """
    Reset the row's role selection to "not found", preserving available_roles.

    One shape shared by every branch that drops a device match (deleted device, vanished link,
    late cross-model rebind, a match withheld from this viewer), so the copies can't drift.

    Args:
        validation (dict): The import-row validation dict, mutated in place.

    Returns:
        None

    """
    validation["device_role"] = {
        "found": False,
        "role": None,
        "available_roles": validation.get("device_role", {}).get("available_roles", []),
    }


def reset_cluster(validation: dict) -> None:
    """
    Reset the row's cluster selection to "not found", preserving available_clusters.

    Cluster is optional VM placement. This helper clears stale cluster display state.

    Args:
        validation (dict): The import-row validation dict, mutated in place.

    Returns:
        None

    """
    validation["cluster"] = {
        "found": False,
        "cluster": None,
        "available_clusters": validation.get("cluster", {}).get("available_clusters", []),
    }


def set_missing_vm_placement(validation: dict, method: str, issue: str) -> None:
    """Set an incomplete VM placement of *method* with *issue*, and keep the row non-executable."""
    reset_cluster(validation)
    validation["vm_placement"] = {"method": method, "found": False, "host_device": None}
    remove_validation_issue(validation, *VM_PLACEMENT_ISSUES)
    validation["issues"].append(issue)
    recalculate_validation_status(validation, is_vm=True)


def recalculate_validation_status(validation: dict, is_vm: bool = False) -> None:
    """
    Recalculate can_import and is_ready flags based on current validation state.

    Args:
        validation: Validation dict
        is_vm: True if importing as VM, False for device

    Updates:
        - can_import: True if no blocking issues remain
        - is_ready: True if can_import AND all required fields are found

    Required fields for devices:
        - site, device_type, device_role

    Required fields for VMs:
        - matched site, selected cluster, or selected host device

    """
    # Merge mode is a hard block that does not live in ``issues`` — apply_merge_candidates()
    # sets can_import=False directly. Without this guard a later mutation (e.g. applying a role
    # selection, which calls back here) would recompute can_import purely from ``issues`` and
    # silently re-enable importing a merge-candidate row, bypassing the merge resolution.
    if validation.get("serial_action") == "merge_netbox_devices" or validation.get("merge_candidates"):
        validation["can_import"] = False
        validation["is_ready"] = False
        return

    validation["can_import"] = len(validation["issues"]) == 0

    if is_vm:
        validation["is_ready"] = validation["can_import"] and bool(validation.get("vm_placement", {}).get("found"))
    else:
        validation["is_ready"] = (
            validation["can_import"]
            and validation["site"]["found"]
            and validation["device_type"]["found"]
            and validation["device_role"]["found"]
        )
