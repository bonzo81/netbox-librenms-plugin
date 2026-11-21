"""Virtual machine creation and import operations."""

import logging

from dcim.models import Device, DeviceRole, Site
from django.utils import timezone
from virtualization.models import Cluster, VirtualMachine

from ..import_plan import VMPlacementMethod
from ..import_validation_helpers import (
    apply_cluster_to_validation,
    apply_host_to_validation,
    apply_role_to_validation,
    vm_host_placement_issue,
)
from ..librenms_api import LIBRENMS_ID_OWNED_MESSAGE, LibreNMSAPI
from ..platform_versions import PlatformFacts, import_platform, platform_version_tracking_enabled
from ..librenms_ids import row_identity_matches
from ..server_mappings import (
    IDENTITY_BUSY_MESSAGE,
    IdentityBusy,
    assign_own,
    lock_librenms_id_assignment,
    persist_mapping,
)
from ..serial_identity import SerialRules
from ..transactions import atomic_with_events
from ..utils import exception_text_for
from .bulk_import import _is_job_cancelled
from .device_operations import (
    _determine_device_name,
    _validate_and_insert,
    get_librenms_device_by_id,
    import_platform_warnings,
    new_object_verdict,
    validate_device_for_import,
)
from .permissions import require_permissions

logger = logging.getLogger(__name__)


def _apply_vm_placement(validation: dict, mappings: dict, user) -> str | None:
    """Resolve one explicit placement into validation, or return its failure message."""
    placement_method = mappings.get("placement")
    cluster_id = mappings.get("cluster_id")
    host_device_id = mappings.get("host_device_id")

    if placement_method == VMPlacementMethod.SITE:
        if cluster_id or host_device_id:
            return "Matched-site placement cannot include a cluster or host"
        site_match = validation.get("site", {})
        matched_site = site_match.get("site")
        if not site_match.get("found") or matched_site is None:
            return "Matched site is unavailable"
        site = Site.objects.restrict(user, "view").filter(pk=matched_site.pk).first()
        if site is None:
            return "Matched site is unavailable"
        site_match["site"] = site
        return None

    if placement_method == VMPlacementMethod.CLUSTER:
        if not cluster_id or host_device_id:
            return "Cluster placement requires one cluster and no host"
        cluster = Cluster.objects.restrict(user, "view").filter(id=cluster_id).first()
        if cluster is None:
            return "Selected cluster is unavailable"
        apply_cluster_to_validation(validation, cluster)
        return None

    if placement_method == VMPlacementMethod.HOST:
        if not host_device_id or cluster_id:
            return "Host placement requires one host and no cluster selection"
        host_device = (
            Device.objects.restrict(user, "view").select_related("cluster", "site").filter(id=host_device_id).first()
        )
        if host_device is None:
            return "Selected host device is unavailable"
        return apply_host_to_validation(validation, host_device)

    return "Select a valid virtual-machine placement method"


def create_vm_from_librenms(
    libre_device: dict,
    validation: dict,
    server_key: str = "default",
    use_sysname: bool = True,
    strip_domain: bool = False,
    role=None,
    actor=None,
    text_viewer=None,
    declared=None,
):
    """
    Create a NetBox VirtualMachine from LibreNMS device data.

    Args:
        libre_device: Device data from LibreNMS.
        validation: Validation result from ``validate_device_for_import()`` with
            ``import_as_vm=True``.
        use_sysname: If True, prefer sysName. If False, use hostname.
        server_key: LibreNMS server key used to store the ``librenms_id`` custom field.
        strip_domain: If True, remove the domain suffix from the VM name.
        role: Optional NetBox device role. The validated role is used when this is None.
        actor: The synchronization actor; a missing version platform is created when they may add platforms.
        text_viewer: The user who reads the warning text, or None for saved text.
        declared: What the user says a row without an address is.

    Returns:
        tuple: The created VirtualMachine, and the warnings of its platform (a list of str).

    Raises:
        ValueError: If the VM cannot be created from the validated data.
        IdentityBusy: If another open transaction holds the LibreNMS identity claim.

    """
    from virtualization.models import VirtualMachine

    if not validation["can_import"]:
        raise ValueError(f"VM cannot be imported: {', '.join(validation['issues'])}")

    # Extract matched objects from validation.
    placement = validation.get("vm_placement") or {}
    placement_method = placement.get("method")
    host_device = placement.get("host_device") if placement_method == VMPlacementMethod.HOST else None
    if host_device is not None and (issue := vm_host_placement_issue(host_device)) is not None:
        raise ValueError(f"VM cannot be imported: {issue}")
    if placement_method == VMPlacementMethod.SITE:
        site = validation.get("site", {}).get("site")
    elif host_device is not None:
        site = host_device.site
    else:
        site = None
    cluster = validation.get("cluster", {}).get("cluster") if placement_method != VMPlacementMethod.SITE else None
    role = role if role is not None else validation.get("device_role", {}).get("role")

    # Determine VM name - use pre-computed name if available (handles strip_domain),
    # falling back to the validated resolved_name before recomputing from raw fields.
    vm_name = libre_device.get("_computed_name") or validation.get("resolved_name")
    if not vm_name:
        vm_name = _determine_device_name(
            libre_device,
            use_sysname=use_sysname,
            strip_domain=strip_domain,
            device_id=libre_device.get("device_id"),
        )

    # Generate import timestamp comment
    import_time = timezone.now().strftime("%Y-%m-%d %H:%M:%S %Z")

    # Validate device_id before creating the VM so a missing/invalid value
    # never leaves a VM without a librenms_id (partial persistence).
    raw_device_id = libre_device["device_id"]
    # Reject bool (a subclass of int → int(True) == 1) AND floats/Decimals (int(1.9) would truncate
    # to a valid-looking but WRONG pk), accepting only a real int or a plain digit string. Without
    # this a numeric-like device_id would create a VM with a truncated/garbage librenms_id mapping.
    if isinstance(raw_device_id, bool) or not (
        isinstance(raw_device_id, int) or (isinstance(raw_device_id, str) and raw_device_id.strip().isdecimal())
    ):
        raise ValueError(f"device_id {raw_device_id!r} is not a valid integer id")
    librenms_device_id = int(raw_device_id)
    if librenms_device_id <= 0:
        raise ValueError(f"device_id {raw_device_id!r} must be a positive integer")

    # Create the VM and assign its LibreNMS ID atomically, so no failure leaves a VM without a mapping.
    with atomic_with_events():
        _locked_owner, conflict = lock_librenms_id_assignment(librenms_device_id, server_key)
        if conflict is not None:
            # The claim search is unrestricted and this helper takes no user, so it cannot check
            # who may see the owner. Naming it here would disclose an object outside the caller's
            # scope; the permission-checked callers name it through _visible_conflict_label().
            raise ValueError(f"VM cannot be imported: {LIBRENMS_ID_OWNED_MESSAGE}")
        platform_plan = import_platform(
            PlatformFacts.from_librenms(libre_device.get("os"), libre_device.get("version")),
            tracking=platform_version_tracking_enabled(),
            actor=actor,
        )
        vm = VirtualMachine(
            name=vm_name,
            site=site,
            cluster=cluster,
            device=host_device,
            role=role,
            platform=platform_plan.platform,
            comments=f"Imported from LibreNMS (device_id={librenms_device_id}) by netbox-librenms-plugin on {import_time}",
        )
        # The mapping goes on before the one save: a second save would log an update without a before-state.
        verdict = new_object_verdict(vm, server_key, librenms_device_id, libre_device, declared)
        persist_mapping(vm, assign_own(vm, server_key, librenms_device_id, verdict=verdict), write=_validate_and_insert)
        warnings = import_platform_warnings(f"VM {librenms_device_id}", platform_plan, text_viewer)

    logger.info(f"Created VM {vm.name} (ID: {vm.pk}) from LibreNMS device {libre_device['device_id']}")
    return vm, warnings


def bulk_import_vms(
    vm_imports: dict[int, dict[str, int | str]],
    api: LibreNMSAPI,
    sync_options: dict = None,
    libre_devices_cache: dict = None,
    job=None,
    user=None,
) -> dict:
    """
    Import multiple LibreNMS devices as VMs in NetBox.

    Handles validation, placement and role assignment, name determination,
    and VM creation. Supports both synchronous and background job execution.

    This function consolidates VM import logic that was previously duplicated
    in BulkImportDevicesView and ImportDevicesJob, ensuring consistent behavior
    across synchronous and background import paths.

    Args:
        vm_imports: Dict that maps each LibreNMS device ID to its explicit placement
            and optional Device Role.
        api: LibreNMSAPI instance for device fetching.
        sync_options: Optional dict with use_sysname and strip_domain settings.
        libre_devices_cache: Optional dict of the rows that this import already read live.
        job: Optional JobRunner instance for background job logging and cancellation.
        user: User performing the import (for permission checks). If job is provided,
            user is extracted from job.job.user if not explicitly passed.

    Returns:
        Dict with keys:
            - success: List of {"device_id": int, "device": VM, "message": str}
            - failed: List of {"device_id": int, "error": str}
            - skipped: List of {"device_id": int, "reason": str}
            - warnings: List of str, for imported VMs that did not get their version platform

    Raises:
        PermissionDenied: If the user lacks required permissions.

    Example:
        >>> # Synchronous import from view
        >>> vm_imports = {
        ...     123: {"placement": "cluster", "cluster_id": 5, "device_role_id": 2}
        ... }
        >>> result = bulk_import_vms(vm_imports, api, sync_options, user=request.user)
        >>> print(f"Created {len(result['success'])} VMs")
        >>>
        >>> # Background job import
        >>> result = bulk_import_vms(vm_imports, api, sync_options, cache, job=self)

    """
    # Extract user from job if not explicitly provided
    if user is None and job is not None:
        user = getattr(job.job, "user", None)
    # A job's data and log are read later by each viewer of the job, so they keep only hidden text.
    text_viewer = None if job is not None else user

    # Check permissions at start of bulk operation
    require_permissions(user, ["virtualization.add_virtualmachine"], "import VMs")

    result = {"success": [], "failed": [], "skipped": [], "warnings": []}
    vm_ids = list(vm_imports.keys())

    # Use job logger if available, otherwise standard logger
    log = job.logger if job else logger

    # Resolve options once before the loop — they do not change per-VM
    use_sysname_opt = sync_options.get("use_sysname", True) if sync_options else True
    strip_domain_opt = sync_options.get("strip_domain", False) if sync_options else False
    serial_rules = SerialRules.load()

    for idx, vm_id in enumerate(vm_ids, start=1):
        # Check for job cancellation before first VM and every 5 thereafter
        if job and (idx == 1 or idx % 5 == 0) and _is_job_cancelled(job):
            log.warning(f"Job cancelled at VM {idx} of {len(vm_ids)}")
            break
        log.info(f"Processing VM {idx} of {len(vm_ids)}")

        try:
            libre_device = (libre_devices_cache or {}).get(vm_id)
            if not row_identity_matches(libre_device, vm_id):
                libre_device = get_librenms_device_by_id(api, vm_id, use_cache=False)

            if libre_device is None:
                result["failed"].append(
                    {
                        "device_id": vm_id,
                        "error": f"Device {vm_id} not found in LibreNMS",
                    }
                )
                log.error(f"Device {vm_id} not found in LibreNMS")
                continue

            declared = vm_imports[vm_id].get("declared")
            # Validate as VM
            validation = validate_device_for_import(
                libre_device,
                import_as_vm=True,
                api=api,
                use_sysname=use_sysname_opt,
                strip_domain=strip_domain_opt,
                server_key=api.server_key,
                declared=declared,
                serial_rules=serial_rules,
            )

            # Check if VM already exists
            if validation.get("existing_device"):
                result["skipped"].append(
                    {
                        "device_id": vm_id,
                        # No name: the match came from an unrestricted search and this string
                        # reaches job data and job logs, readable by any core.view_job holder.
                        "reason": f"VM {vm_id} already exists in NetBox",
                    }
                )
                log.info(f"VM {vm_id} already exists in NetBox")
                continue

            # Apply explicit placement and the optional role.
            vm_mappings = vm_imports[vm_id]
            role_id = vm_mappings.get("device_role_id")

            placement_error = _apply_vm_placement(validation, vm_mappings, user)
            if placement_error:
                result["failed"].append({"device_id": vm_id, "error": placement_error})
                continue

            role = None
            if role_id:
                role = DeviceRole.objects.restrict(user, "view").filter(id=role_id).first()
                if role:
                    apply_role_to_validation(validation, role, is_vm=True)
                else:
                    result["failed"].append({"device_id": vm_id, "error": "Selected role is unavailable"})
                    continue

            # Determine VM name
            vm_name = _determine_device_name(
                libre_device,
                use_sysname=use_sysname_opt,
                strip_domain=strip_domain_opt,
                device_id=vm_id,
            )

            # Update validation with computed name
            libre_device["_computed_name"] = vm_name

            # Create VM
            vm, platform_warnings = create_vm_from_librenms(
                libre_device,
                validation,
                use_sysname=use_sysname_opt,
                strip_domain=strip_domain_opt,
                server_key=api.server_key,
                actor=user,
                text_viewer=text_viewer,
                declared=declared,
            )
            for warn_msg in platform_warnings:
                result["warnings"].append(warn_msg)
                log.warning(warn_msg)

            result["success"].append(
                {
                    "device_id": vm_id,
                    "device": vm,
                    "message": f"VM {vm.name} created successfully",
                }
            )
            log.info(f"Successfully imported VM {vm.name} (ID: {vm_id})")

        except Exception as vm_error:
            # The import names a busy identity claim; every other lock conflict gets the try-again text.
            if isinstance(vm_error, IdentityBusy):
                detail = IDENTITY_BUSY_MESSAGE
            else:
                detail = exception_text_for(vm_error, VirtualMachine, text_viewer)
            log.error(f"Failed to import VM {vm_id}: {detail}", exc_info=True)
            result["failed"].append({"device_id": vm_id, "error": detail})

    return result
