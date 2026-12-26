"""
Background jobs for LibreNMS plugin.

This module provides background job implementations for long-running operations
such as device filtering with Virtual Chassis detection.
"""

import contextvars
import logging

from netbox.jobs import JobRunner

logger = logging.getLogger(__name__)

# The job log entry of a filter job whose LibreNMS list read expired before the job ended.
FILTER_JOB_ROWS_EXPIRED = (
    "The LibreNMS list read of the job expired before the job ended, so the job stored no results. "
    "Run the search again."
)


def _build_job_api(server_key):
    """Build a client for one exact configured server key."""
    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.server_selection import parse_configured_server_key

    parsed_server = parse_configured_server_key({"server_key": server_key})
    if parsed_server.server_key is None:
        raise ValueError("The job does not reference one configured LibreNMS server.")
    return LibreNMSAPI(server_key=parsed_server.server_key)


def _load_job_user(job):
    """Load the user who queued *job* from the database, so a change after the enqueue applies."""
    from django.contrib.auth import get_user_model
    from django.core.exceptions import PermissionDenied

    # The queued job carries a copy of the user from the enqueue time.
    user = get_user_model().objects.filter(pk=job.user_id, is_active=True).first()
    if user is None:
        raise PermissionDenied("The user who queued the import no longer exists or is inactive.")
    return user


class FilterDevicesJob(JobRunner):
    """
    Background job for processing LibreNMS device filters with VC detection.

    Background jobs provide several benefits over synchronous processing:
    - Active cancellation via NetBox Jobs interface
    - Browser remains responsive (no "page loading" state)
    - Job progress tracked in NetBox Jobs table
    - Results persist in cache for later retrieval

    Users control background job execution via the "Run as background job" checkbox
    in the filter form. When enabled, the job runs asynchronously; when disabled,
    filtering runs synchronously.

    Note: Both synchronous and background processing complete once started,
    even if the user navigates away. The key difference is cancellation ability
    and browser responsiveness.

    The job stores its raw rows in the cache, not in the job data: a LibreNMS row holds SNMP credentials.
    """

    class Meta:
        """Meta options for FilterDevicesJob."""

        name = "LibreNMS Device Filter"

    def run(
        self,
        filters,
        vc_detection_enabled,
        clear_cache,
        show_disabled,
        server_key,
        exclude_existing=False,
        use_sysname=True,
        strip_domain=False,
        **kwargs,
    ):
        """
        Execute filter processing in background.

        Logs job start, completion, and any early termination events.

        Args:
            filters: Dict with location, type, os, hostname, sysname keys
            vc_detection_enabled: Whether to detect virtual chassis
            clear_cache: Whether to force cache refresh
            show_disabled: Whether to include disabled devices
            exclude_existing: Whether to exclude devices that already exist in NetBox
            server_key: Exact configured LibreNMS server key
            use_sysname: If True, prefer sysName over hostname for device name resolution
            strip_domain: If True, strip domain suffix from device names
            **kwargs: Additional job parameters

        """
        from netbox_librenms_plugin.import_utils import process_device_filters
        from netbox_librenms_plugin.import_utils.cache import store_filter_job_rows
        from netbox_librenms_plugin.import_utils.device_operations import read_chassis_models

        self.logger.info("Starting LibreNMS device filter job")
        self.logger.info(f"Filters: {filters}")
        self.logger.info(f"VC detection: {vc_detection_enabled}")
        self.logger.info(f"Clear cache: {clear_cache}")
        self.logger.info(f"Show disabled: {show_disabled}")
        if exclude_existing:
            self.logger.info("Excluding existing devices")
        self.logger.info(f"Using LibreNMS server: {server_key}")

        # Initialize API client
        api = _build_job_api(server_key)
        self.logger.info(f"LibreNMS API initialized (cache timeout: {api.cache_timeout}s)")

        # The results page matches each row by the chassis texts that the job read, and does not read them again.
        chassis_models = {}

        def read_and_keep_chassis_models(device_id):
            models = read_chassis_models(api, device_id, use_cache=not clear_cache)
            # A failed read is not kept, so the results page reads it again.
            if models is not None:
                chassis_models[device_id] = models
            return models

        # Process filters using shared function
        list_reads = []
        validated_devices = process_device_filters(
            api=api,
            filters=filters,
            vc_detection_enabled=vc_detection_enabled,
            clear_cache=clear_cache,
            show_disabled=show_disabled,
            # The results page applies exclude_existing when it validates the rows again, so the job keeps every row.
            exclude_existing=False,
            job=self,
            use_sysname=use_sysname,
            strip_domain=strip_domain,
            on_list_read=list_reads.append,
            chassis_models=read_and_keep_chassis_models,
        )

        # The results page reads the rows of this job only, so a newer read of another search cannot change them.
        rows_stored = False
        if list_reads:
            (list_read,) = list_reads
            rows_stored = store_filter_job_rows(
                self.job.pk, validated_devices, chassis_models, list_read.fetched_at, list_read.timeout
            )
            if not rows_stored:
                self.logger.warning(FILTER_JOB_ROWS_EXPIRED)

        # The job data holds the options of the results page, not the rows.
        self.job.data = {
            "total_processed": len(validated_devices),
            "filters": filters,
            "server_key": api.server_key,
            "vc_detection_enabled": vc_detection_enabled,
            "exclude_existing": exclude_existing,
            "use_sysname": use_sysname,
            "strip_domain": strip_domain,
        }

        self.job.save(update_fields=["data"])

        self.logger.info(f"Job completed. Processed {len(validated_devices)} devices.")
        if rows_stored:
            self.logger.info("Results stay in the cache until the LibreNMS list read of the job expires.")


class ImportDevicesJob(JobRunner):
    """
    Background job for importing LibreNMS devices to NetBox.

    Handles bulk device/VM imports in the background to keep browser responsive.
    Benefits:
    - Active cancellation via NetBox Jobs interface
    - Browser remains responsive during large imports
    - Job progress tracked with device count logging
    - Errors collected per device without stopping entire import

    Users control background job execution via the "Run as background job" checkbox
    in the import confirmation modal. When enabled, the job runs asynchronously;
    when disabled, imports run synchronously.

    Results stored in job.data with structure:
    {
        "imported_device_pks": [1, 2, 3],  # NetBox Device PKs
        "imported_vm_pks": [10, 11],       # NetBox VirtualMachine PKs
        "total": 5,
        "success_count": 4,
        "failed_count": 1,
        "skipped_count": 0,
        "errors": [{"device_id": 123, "error": "..."}]
    }
    """

    class Meta:
        """Meta options for ImportDevicesJob."""

        name = "LibreNMS Device Import"

    def run(self, request, **payload):
        """
        Run the import inside the NetBox request processors, as the request that queued it.

        The request processors write the change log and queue the event rules, as for a
        synchronous import. The change log records the queued request ID and the user.

        Args:
            request: The ``copy_safe_request()`` copy of the request that queued the job.
            **payload: The import arguments that ``_import`` takes.

        Raises:
            PermissionDenied: The user who queued the job no longer exists or is inactive.

        """
        request.user = _load_job_user(self.job)
        # NetBox before 4.7 keeps the request bound when the body raises; a copied context drops it.
        contextvars.copy_context().run(self._import_as_request, request, payload)

    def _import_as_request(self, request, payload):
        """Run ``_import`` inside the request processors that NetBox applies to a request."""
        from utilities.request import apply_request_processors

        with apply_request_processors(request):
            self._import(request.user, **payload)

    def _import(self, user, import_plans, server_key, sync_options=None):
        """
        Import the planned devices and VMs and store the result in the job data.

        Args:
            user: The user who queued the job, as stored now.
            import_plans: Serialized explicit Device and virtual-machine row plans.
            server_key: Exact configured LibreNMS server key.
            sync_options: Dict with sync_interfaces, sync_cables,
                use_sysname, strip_domain, and vc_detection_enabled.

        """
        from netbox_librenms_plugin.import_plan import deserialize_import_plans, partition_import_plans
        from netbox_librenms_plugin.import_utils import (
            bulk_import_devices_shared,
            classify_bulk_precheck,
            detect_collisions_for_device_ids,
            require_permissions,
            required_import_permissions,
        )
        from netbox_librenms_plugin.import_utils.bulk_import import _is_job_cancelled

        device_ids, manual_mappings_per_device, vm_imports = partition_import_plans(
            deserialize_import_plans(import_plans)
        )

        total_count = len(device_ids) + len(vm_imports)
        self.logger.info(f"Starting LibreNMS import job for {total_count} devices/VMs")
        self.logger.info(f"Device imports: {len(device_ids)}, VM imports: {len(vm_imports)}")
        self.logger.info(f"Using LibreNMS server: {server_key}")

        # Authorize BEFORE the collision pre-check: the scan below queries LibreNMS and
        # surfaces collision details (NetBox pks) in the job output, while the
        # require_permissions calls inside bulk_import_devices_shared / bulk_import_vms
        # only run after it. The job executes outside any view's permission gate, so a
        # submitter whose import rights were revoked after enqueueing must be rejected
        # here, with the same standalone helper and perm sets the import paths enforce.
        required_permissions = required_import_permissions(device_ids, vm_imports)
        if required_permissions:
            require_permissions(user, required_permissions, "import devices and VMs")

        # Initialize API client
        api = _build_job_api(server_key)

        # Import devices using shared function with job context
        device_result = {
            "success": [],
            "failed": [],
            "skipped": [],
            "virtual_chassis_created": 0,
        }
        # Set to the block reason when the device collision/unresolved gate fires, so the VM
        # section below skips too — the synchronous view returns before importing ANY of the
        # submitted batch, and the async path must not partially import the same batch's VMs.
        batch_blocked_msg = None
        # Collision-check the WHOLE submitted batch — device imports AND VM imports — exactly like
        # the synchronous view, which passes its full parsed id set (devices + VMs) to the same
        # gate. device_ids here excludes VM rows (split out upstream), so checking it alone would
        # let a VM-only batch, or a collision involving a VM row, slip through to bulk_import_vms().
        collision_check_ids = list(dict.fromkeys([*device_ids, *vm_imports]))
        # The pre-check reads each row live and adds it here; the import then uses that row.
        libre_devices_cache = {}
        # The shared block/skip decision (classify_bulk_precheck); None until the pre-check runs and
        # consulted by the VM section below so devices and VMs apply the SAME skip set.
        precheck_outcome = None
        skipped_id_set = set()
        if collision_check_ids:
            # Block NetBox object collisions on the async path.
            # Every non-empty batch runs it. One row cannot collide, but the scan also fails a row
            # closed when its virtual-chassis inventory can't be read, and that check is per row.
            collisions, unresolved = detect_collisions_for_device_ids(
                collision_check_ids,
                api,
                libre_devices_cache=libre_devices_cache,
                sync_options=sync_options,
                # Job context so a cancellation stops the scan itself — without it, a large
                # cache-miss batch keeps issuing LibreNMS calls until the whole pre-check
                # finishes and only the import loops below would honor the cancel.
                job=self,
                # Each row validates in its actual import mode: a VM row checked in Device
                # mode would run the serial/IP matching bulk_import_vms skips and could
                # fabricate a collision that blocks a valid batch.
                vm_device_ids=vm_imports,
                user=user,
            )
            if unresolved and _is_job_cancelled(self):
                # A cancelled pre-check returns its unscanned remainder as unresolved. Cancellation
                # is a hard stop (the user asked to stop), so fail the whole batch closed rather than
                # skip-and-import the scanned portion — and report it as the cancellation it is.
                ids = ", ".join(str(d) for d in unresolved)
                msg = (
                    f"Import cancelled during the collision pre-check; {len(unresolved)} "
                    f"row(s) (id(s): {ids}) were not checked and nothing was imported."
                )
                self.logger.error(msg)
                device_result["failed"] = [{"device_id": device_id, "error": msg} for device_id in device_ids]
                batch_blocked_msg = msg
            else:
                # Apply the same whole-batch blockers and unresolved-row skips as the sync view.
                precheck_outcome = classify_bulk_precheck(collisions, unresolved, device_ids, vm_imports)
                skipped_id_set = set(precheck_outcome.skipped_ids)
                if precheck_outcome.blocked:
                    self.logger.error(precheck_outcome.block_message)
                    device_result["failed"] = [
                        {"device_id": device_id, "error": precheck_outcome.block_message} for device_id in device_ids
                    ]
                    batch_blocked_msg = precheck_outcome.block_message
                else:
                    if precheck_outcome.importable_device_ids:
                        # Clean device rows — import them. (A VM-only batch has none; its VMs are
                        # handled in the vm_imports block below.)
                        self.logger.info(f"Importing {len(precheck_outcome.importable_device_ids)} devices...")
                        device_result = bulk_import_devices_shared(
                            device_ids=precheck_outcome.importable_device_ids,
                            server_key=api.server_key,
                            sync_options=sync_options,
                            manual_mappings_per_device=manual_mappings_per_device,
                            libre_devices_cache=libre_devices_cache,
                            job=self,  # Pass job context for logging and cancellation
                            user=user,  # Pass user for permission checks
                        )
                    skipped_device_ids = [d for d in device_ids if d in skipped_id_set]
                    if skipped_device_ids:
                        self.logger.warning(precheck_outcome.skip_message)
                        device_result.setdefault("failed", []).extend(
                            {"device_id": device_id, "error": unresolved[device_id]} for device_id in skipped_device_ids
                        )

        # Import VMs
        vm_result = {"success": [], "failed": [], "skipped": []}
        if vm_imports:
            if batch_blocked_msg:
                # A genuine collision (or a cancellation) blocked this submission — fail the same
                # batch's VMs closed with the block reason rather than partially importing them.
                self.logger.error(f"Skipping {len(vm_imports)} VM import(s); batch blocked: {batch_blocked_msg}")
                vm_result["failed"] = [{"device_id": device_id, "error": batch_blocked_msg} for device_id in vm_imports]
            else:
                # Apply the same skip set to VMs: import the collision-checked VM rows, skip the
                # unresolved ones (surfaced as failures with their reasons).
                importable_vm_imports = precheck_outcome.importable_vm_imports if precheck_outcome else vm_imports
                skipped_vm_ids = [d for d in vm_imports if d in skipped_id_set] if precheck_outcome else []
                if importable_vm_imports:
                    self.logger.info(f"Importing {len(importable_vm_imports)} VMs...")
                    from netbox_librenms_plugin.import_utils import bulk_import_vms

                    vm_result = bulk_import_vms(
                        importable_vm_imports, api, sync_options, libre_devices_cache, job=self, user=user
                    )
                if skipped_vm_ids:
                    self.logger.warning(precheck_outcome.skip_message)
                    vm_result.setdefault("failed", []).extend(
                        {"device_id": device_id, "error": unresolved[device_id]} for device_id in skipped_vm_ids
                    )

        # Combine results — partition device_result successes by model type since
        # bulk_import_devices_shared() may return VirtualMachine objects when import_as_vm=True.
        device_successes = []
        vm_successes = list(vm_result.get("success", []))
        for item in device_result.get("success", []):
            obj = item.get("device")
            if not obj:
                continue
            if obj._meta.model_name == "virtualmachine":
                vm_successes.append(item)
            else:
                device_successes.append(item)

        imported_device_pks = [item["device"].pk for item in device_successes]
        imported_vm_pks = [item["device"].pk for item in vm_successes]

        # Also store LibreNMS device IDs for re-rendering table rows
        imported_libre_device_ids = [item["device_id"] for item in device_successes]
        imported_libre_vm_ids = [item["device_id"] for item in vm_successes]

        success_count = len(device_result.get("success", [])) + len(vm_result.get("success", []))
        failed_count = len(device_result.get("failed", [])) + len(vm_result.get("failed", []))
        skipped_count = len(device_result.get("skipped", [])) + len(vm_result.get("skipped", []))

        all_errors = device_result.get("failed", []) + vm_result.get("failed", [])

        # Store results in job.data
        self.job.data = {
            "imported_device_pks": imported_device_pks,
            "imported_vm_pks": imported_vm_pks,
            "imported_libre_device_ids": imported_libre_device_ids,
            "imported_libre_vm_ids": imported_libre_vm_ids,
            "server_key": api.server_key,
            "total": total_count,
            "success_count": success_count,
            "failed_count": failed_count,
            "skipped_count": skipped_count,
            "virtual_chassis_created": device_result.get("virtual_chassis_created", 0),
            "errors": all_errors,
            "completed": True,
        }
        self.job.save(update_fields=["data"])

        self.logger.info(
            f"Import job completed. Success: {success_count}, Failed: {failed_count}, Skipped: {skipped_count}"
        )
