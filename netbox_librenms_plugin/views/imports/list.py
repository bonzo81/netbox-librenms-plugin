import logging
from datetime import datetime, timezone

from dcim.models import Device
from django.contrib import messages
from django.core.exceptions import NON_FIELD_ERRORS
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import render
from netbox.views import generic
from redis.exceptions import RedisError
from utilities.rqworker import get_workers_for_queue

from netbox_librenms_plugin.forms import LibreNMSImportFilterForm
from netbox_librenms_plugin.import_utils import (
    get_active_cached_searches_for_servers,
    process_device_filters,
)
from netbox_librenms_plugin.librenms_api import LibreNMSAPI, LibreNMSUnreachable
from netbox_librenms_plugin.models import LibreNMSSettings
from netbox_librenms_plugin.server_selection import (
    build_configured_server_options,
    parse_configured_server_key,
)
from netbox_librenms_plugin.tables.device_status import DeviceImportTable
from netbox_librenms_plugin.utils import get_user_pref, resolve_import_context_columns
from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin, LibreNMSGenericPermissionMixin

logger = logging.getLogger(__name__)


def _cached_search_option(data, key, fallback):
    """Return one explicit cached-search boolean without changing user preferences."""
    values = data.getlist(key)
    if values == ["1"]:
        return True
    if values == ["0"]:
        return False
    return fallback


JOB_RESULTS_EXPIRED = "Job results have expired. Please re-apply your filters."

# The LibreNMS search filter of each import filter form field.
_SEARCH_FILTER_FIELDS = {
    "librenms_location": "location",
    "librenms_type": "type",
    "librenms_os": "os",
    "librenms_hostname": "hostname",
    "librenms_sysname": "sysname",
    "librenms_hardware": "hardware",
}


def _search_filters(form_data) -> dict:
    """Return the LibreNMS search filters of the cleaned import filter form data; an empty value is no filter."""
    return {name: value for field, name in _SEARCH_FILTER_FIELDS.items() if (value := form_data.get(field))}


class LibreNMSImportView(LibreNMSGenericPermissionMixin, LibreNMSAPIMixin, generic.ObjectListView):
    """Import devices from LibreNMS into NetBox with validation metadata."""

    queryset = Device.objects.none()
    table = DeviceImportTable
    filterset = None
    filterset_form = LibreNMSImportFilterForm
    template_name = "netbox_librenms_plugin/librenms_import.html"
    actions = {}
    title = "Import Devices from LibreNMS"

    def get_required_permission(self):
        """Return the permission required to view the import list."""
        from utilities.permissions import get_permission_for_model

        return get_permission_for_model(Device, "view")

    def should_use_background_job(self):
        """
        Determine if filter operation should run as background job.

        Background jobs provide active cancellation and keep the browser responsive
        during long-running operations.

        The main benefits of background jobs are:
        - Active cancellation capability
        - Browser responsiveness (no "page loading" hang)
        - Job tracking in NetBox Jobs interface
        - Results cached for later retrieval

        Note: Non-superusers automatically fall back to synchronous mode because
        the /api/core/background-tasks/ endpoint requires superuser access.

        Returns:
            bool: True if background job should be used, False for synchronous

        """
        # Non-superusers cannot poll background-tasks API (requires IsSuperuser)
        if not self.request.user.is_superuser:
            return False
        return self._filter_form_data.get("use_background_job", True)

    def _resolve_import_server(self, request):
        """Bind the requested import server, or return a fail-closed error."""
        parsed_server = parse_configured_server_key(request.GET)
        if parsed_server.is_present:
            requested_key = parsed_server.server_key
            if requested_key is None:
                return (
                    None,
                    "The requested LibreNMS server is malformed or unavailable. Select a configured LibreNMS server.",
                )
            resolved_key = self.rebind_api_for_server(requested_key)
            if resolved_key is None:
                return (
                    None,
                    f"LibreNMS server '{requested_key}' is not configured or usable. "
                    "Select a configured LibreNMS server.",
                )
            return resolved_key, None

        try:
            api = self.librenms_api
        except (KeyError, ValueError):
            return None, "No usable installation default server is configured. Select a configured LibreNMS server."
        self._librenms_api = api
        return api.server_key, None

    def _load_job_results(self, job_id, user, *, url_search=False):
        """
        Load the rows that a completed background job stored, and validate them again against NetBox.

        Args:
            job_id: ID of the completed FilterDevicesJob
            user: User who requested the result page
            url_search: Whether the URL holds search filters, which search when the job's entry expired

        Returns:
            List[dict]: The job's rows that the page shows, or [] if the job's entry expired

        """
        from core.models import Job

        # True once the job's entry is read, also when it holds no row; otherwise the job results expired.
        self._job_results_read = False
        try:
            job = Job.objects.get(pk=job_id, user=user)
        except Job.DoesNotExist:
            logger.warning(f"Job {job_id} not found")
            return []

        if job.status != "completed":
            logger.warning(f"Job {job_id} status is {job.status}, not completed")
            return []

        from netbox_librenms_plugin.import_utils.bulk_import import search_serial_discoveries, validate_search_row
        from netbox_librenms_plugin.import_utils.cache import filter_job_rows
        from netbox_librenms_plugin.import_utils.device_operations import read_chassis_models
        from netbox_librenms_plugin.import_utils.virtual_chassis import load_numbering_rules
        from netbox_librenms_plugin.serial_identity import SerialRules

        job_data = job.data or {}
        try:
            entry = filter_job_rows(job.pk)
        except RedisError:
            # The URL filters then search, as for an expired job.
            logger.warning("Job %s results could not be read from the cache", job_id, exc_info=True)
            entry = None
        # An expired job does not decide the server of the URL search, so a removed job server is no error then.
        if entry is not None or not url_search:
            parsed_server = parse_configured_server_key(job_data)
            resolved_server_key = (
                self.rebind_api_for_server(parsed_server.server_key) if parsed_server.server_key is not None else None
            )
            if resolved_server_key is None:
                self._librenms_api = None
                self._active_server_key = None
                self._server_selection_error = (
                    f"The LibreNMS server for job {job_id} is no longer configured or usable. "
                    "Select a configured LibreNMS server and run the search again."
                )
                logger.warning("Job %s references unavailable LibreNMS server %r", job_id, job_data.get("server_key"))
                return []
            self._active_server_key = resolved_server_key
        if entry is None:
            logger.error(f"Job {job_id} results expired from the cache.")
            # Without the job rows the job does not decide the server: the URL search uses its own.
            self._librenms_api = self._active_server_key = None
            return []
        self._job_results_read = True
        devices = entry["devices"]
        # The countdown ends when the job's rows expire.
        self._cache_timestamp = datetime.fromtimestamp(entry["fetched_at"], timezone.utc).isoformat()
        self._cache_timeout = entry["timeout"]

        # The page keeps the job's options for the follow-up actions (confirm and import).
        vc_enabled = self._vc_detection_enabled = job_data["vc_detection_enabled"]
        use_sysname = self._use_sysname = job_data["use_sysname"]
        strip_domain = self._strip_domain = job_data["strip_domain"]
        exclude_existing = job_data["exclude_existing"]

        # The job's own rows are validated again as a search validates them; NetBox can change after the job.
        def job_chassis_models(device_id):
            # The job keeps only successful reads; a row without one can need a read after a NetBox change.
            read = entry["chassis_models"]
            return (
                read[device_id]
                if device_id in read
                else read_chassis_models(self._librenms_api, device_id, use_cache=True)
            )

        validated_devices = []
        serial_rules = SerialRules.load()
        serial_discoveries = search_serial_discoveries(devices, serial_rules)
        numbering_rules = load_numbering_rules()
        for device in devices:
            validation = validate_search_row(
                self._librenms_api,
                device,
                vc_detection_enabled=vc_enabled,
                use_sysname=use_sysname,
                strip_domain=strip_domain,
                serial_rules=serial_rules,
                serial_discoveries=serial_discoveries,
                chassis_models=job_chassis_models,
                numbering_rules=numbering_rules,
                # The job read each stack; the page starts no detection for a stack that left the cache.
                cached_vc_only=True,
            )
            if exclude_existing and validation["existing_device"]:
                continue
            device["_validation"] = validation
            validated_devices.append(device)

        return validated_devices

    def get(self, request, *args, **kwargs):  # noqa: C901
        """Render the import table backed by LibreNMS data."""
        filters_present = any(request.GET.get(field) for field in _SEARCH_FILTER_FIELDS)
        filters_requested = bool(request.GET.get("apply_filters") or filters_present)
        job_id = request.GET.get("job_id")
        # The page that a finished job opens: the job decides the server and the rows that it can read.
        job_page = bool(job_id) and request.user.is_superuser
        if job_page or (job_id and not filters_requested):
            self._active_server_key = None
            self._server_selection_error = None
            self._librenms_api = None
        else:
            self._active_server_key, self._server_selection_error = self._resolve_import_server(request)
        self._filter_warning = None
        self._filter_form_data = {}
        self._libre_filters = {}
        self._cache_cleared = False
        self._request = request  # Store request for connection checks
        self._job_results_loaded = False
        # True once LibreNMS answered the search; an empty filter form or an outage leaves it False.
        self._search_read = False
        self._from_cache = False
        self._cache_timestamp = None
        self._cache_timeout = 300

        # Resolve naming preferences early so all paths (sync, background job,
        # queryset loading) use the same use_sysname/strip_domain values.
        # Cascade: user preference → plugin settings → defaults.
        try:
            settings_obj = LibreNMSSettings.objects.first()
        except Exception:
            logger.exception(
                "Failed to read LibreNMSSettings during LibreNMS import for user %s",
                getattr(request, "user", None),
            )
            settings_obj = None

        _use_sysname = get_user_pref(request, "plugins.netbox_librenms_plugin.use_sysname")
        _strip_domain = get_user_pref(request, "plugins.netbox_librenms_plugin.strip_domain")
        if _use_sysname is None:
            _use_sysname = getattr(settings_obj, "use_sysname_default", True) if settings_obj else True
        if _strip_domain is None:
            _strip_domain = getattr(settings_obj, "strip_domain_default", False) if settings_obj else False

        _use_sysname = _cached_search_option(request.GET, "use_sysname", _use_sysname)
        _strip_domain = _cached_search_option(request.GET, "strip_domain", _strip_domain)

        self._use_sysname = _use_sysname
        self._strip_domain = _strip_domain
        self._settings = settings_obj

        # Determine if new filters are being submitted
        filters_submitted = filters_requested and not self._server_selection_error

        if job_page:
            try:
                job_id = int(job_id)
                logger.info(f"Loading results from job {job_id}")
                validated_devices = self._load_job_results(job_id, request.user, url_search=filters_requested)
                if self._job_results_read:
                    self._import_data = validated_devices
                    self._job_results_loaded = True
                    # Job results are cached data, so mark as from_cache
                    self._from_cache = True
                    # Extract filter info from first device's cache or job data
                    # This allows the filter form to show what was searched
                elif not filters_requested and not self._server_selection_error:
                    # With the search filters in the URL, the page runs that search instead, as without a job.
                    messages.warning(request, JOB_RESULTS_EXPIRED)
            except (ValueError, TypeError):
                logger.warning("Invalid job_id parameter: %r", request.GET.get("job_id"))
            if self._active_server_key is None and not self._server_selection_error:
                self._active_server_key, self._server_selection_error = self._resolve_import_server(request)
        elif job_id and not filters_submitted:
            logger.warning("Non-superuser %s requested background job results", request.user)
            if self._active_server_key is None and not self._server_selection_error:
                self._active_server_key, self._server_selection_error = self._resolve_import_server(request)

        raw_enable_flag = request.GET.get("enable_vc_detection")
        truthy_values = {"1", "true", "on", "True"}

        if self._job_results_loaded:
            # The job validated its rows with its own setting; the form keeps it.
            pass
        elif raw_enable_flag is not None:
            self._vc_detection_enabled = raw_enable_flag in truthy_values
        else:
            self._vc_detection_enabled = getattr(self, "_vc_detection_enabled", False)

        filter_form = (
            self.filterset_form(request.GET, librenms_api=getattr(self, "_librenms_api", None))
            if self.filterset_form
            else None
        )
        form_valid = False  # Track form validity

        if filter_form:
            form_valid = filter_form.is_valid()

            if form_valid:
                self._filter_form_data = filter_form.cleaned_data
                self._cache_cleared = self._filter_form_data.get("clear_cache")
            elif filters_submitted:
                # The page shows why it runs no search: a field error first, it names the value to change.
                field_errors = [
                    f"{filter_form[name].label}: {error}"
                    for name, errors in filter_form.errors.items()
                    if name != NON_FIELD_ERRORS
                    for error in errors
                ]
                self._filter_warning = (field_errors or filter_form.non_field_errors())[0]

        # A job page that shows the rows of its job runs no search; without them, the URL filters search.
        # An invalid filter form searches nothing: its cleaned data holds no filter.
        self._filters_submitted = (
            filters_submitted and form_valid and not self._job_results_loaded and not self._server_selection_error
        )

        from netbox_librenms_plugin.serial_identity import SerialRules

        # The cache check, the synchronous search and the cached-search links read one serial rule version.
        serial_rules = self._serial_rules = SerialRules.load()

        # Check if this should be processed as a background job
        # Skip if we're loading results from a completed job (job_id in URL)
        # IMPORTANT: Only process if form is valid (filter requirement enforced)
        device_count = 0
        if filters_submitted and form_valid and not self._job_results_loaded and not request.GET.get("job_id"):
            # The job searches the cleaned form values, as the search in the request does.
            libre_filters = _search_filters(self._filter_form_data)

            from netbox_librenms_plugin.import_utils import (
                get_cache_metadata_key,
                get_device_count_for_filters,
            )
            from netbox_librenms_plugin.import_utils.cache import search_metadata_is_current

            # Check if a cached search exists for this naming-mode
            # namespace.  The metadata key encodes server, filters, vc_enabled,
            # use_sysname and strip_domain, so a naming-preference change
            # correctly shows the cache as cold and triggers the background path.
            # The metadata keeps the serial rule version of its stack detection, so a rule edit shows it as cold too.
            validated_cached = False
            if not self._cache_cleared:
                try:
                    metadata_key = get_cache_metadata_key(
                        server_key=self.librenms_api.server_key,
                        filters=libre_filters,
                        vc_enabled=self._vc_detection_enabled,
                        use_sysname=self._use_sysname,
                        strip_domain=self._strip_domain,
                    )
                    validated_cached = search_metadata_is_current(cache.get(metadata_key), serial_rules)
                except Exception as e:
                    logger.debug("Cache check failed; proceeding without cached result: %s", e, exc_info=True)

            # Get device count for background job decision
            preflight_failed = False
            try:
                device_count = get_device_count_for_filters(
                    api=self.librenms_api,
                    filters=libre_filters,
                    clear_cache=self._cache_cleared,
                    show_disabled=bool(self._filter_form_data.get("show_disabled", False)),
                )
            except Exception as e:
                logger.error("Error getting device count: %s", e)
                device_count = 0
                preflight_failed = True

            # Decide whether to use background job. A failed preflight means LibreNMS did not
            # answer, so the job would only repeat the same call and hide the error behind a
            # polling response; fall through to the synchronous handler that reports it.
            if not preflight_failed and not validated_cached and self.should_use_background_job():
                # Check if RQ workers are available
                if get_workers_for_queue("default") > 0:
                    from netbox_librenms_plugin.jobs import FilterDevicesJob

                    # Enqueue background job
                    job = FilterDevicesJob.enqueue(
                        user=request.user,
                        filters=libre_filters,
                        vc_detection_enabled=self._vc_detection_enabled,
                        clear_cache=self._cache_cleared,
                        show_disabled=bool(self._filter_form_data.get("show_disabled")),
                        exclude_existing=bool(self._filter_form_data.get("exclude_existing")),
                        server_key=self.librenms_api.server_key,
                        use_sysname=self._use_sysname,
                        strip_domain=self._strip_domain,
                    )

                    logger.info(
                        f"Enqueued FilterDevicesJob {job.pk} (UUID: {job.job_id}) for user {request.user} - {device_count} devices"
                    )

                    # Return JSON for AJAX polling
                    # Use background-tasks endpoint to poll Redis queue (where job actually runs)
                    # IMPORTANT: Use job.job_id (UUID) for background-tasks API, but job.pk for result loading
                    return JsonResponse(
                        {
                            "job_id": str(job.job_id),  # UUID for API polling
                            "job_pk": job.pk,  # Integer PK for result loading
                            "use_polling": True,
                            "poll_url": f"/api/core/background-tasks/{job.job_id}/",
                            "device_count": device_count,
                        }
                    )
                else:
                    # Fallback to synchronous processing
                    logger.warning("RQ workers not running, falling back to synchronous processing")
                    messages.warning(
                        request,
                        "Background job system unavailable. Processing may take longer than usual.",
                    )

        queryset = self.get_queryset(request)
        table = self.get_table(queryset, request, bulk_actions=True)

        filter_warning = self._filter_warning

        cached_searches = get_active_cached_searches_for_servers(LibreNMSAPI.get_available_servers(), serial_rules)

        server_key = self._active_server_key
        import_columns = resolve_import_context_columns(request)
        # Only a result that LibreNMS answered or that a job stored gives the device count.
        result_read = self._search_read or self._job_results_loaded
        # A link that removes one filter starts a new search of the page server, as a link of a search page.
        applied_filter_params = request.GET.copy()
        if job_page and not self._server_selection_error:
            # A link cannot start the job poller, and must not open the job later, so it searches in the request.
            for job_param in ("job_id", "use_background_job"):
                applied_filter_params.pop(job_param, None)
            if server_key is not None:
                applied_filter_params["server_key"] = server_key
        context = {
            "model": Device,
            "table": table,
            "filter_form": filter_form,
            "applied_filter_params": applied_filter_params,
            "title": self.title,
            "filter_warning": filter_warning,
            "filters_submitted": filters_submitted,
            "result_read": result_read,
            "no_results": result_read and not table.rows,
            "show_filter_warning": bool(filter_warning),
            "settings": self._settings,
            "use_sysname": self._use_sysname,
            "strip_domain": self._strip_domain,
            "vc_detection_enabled": getattr(self, "_vc_detection_enabled", False),
            "cache_cleared": getattr(self, "_cache_cleared", False),
            "from_cache": getattr(self, "_from_cache", False),
            "cache_timestamp": getattr(self, "_cache_timestamp", None),
            "cache_timeout": getattr(self, "_cache_timeout", 300),
            "cached_searches": cached_searches,
            "librenms_server_info": self.get_server_info() if server_key is not None else None,
            "server_key": server_key,
            "server_selection_active_name": LibreNMSAPI.get_available_servers().get(server_key, server_key or ""),
            "all_server_mappings": build_configured_server_options(server_key),
            "server_selection_error": self._server_selection_error,
            "can_use_background_jobs": request.user.is_superuser,
            "device_count": device_count,
            "import_columns": import_columns,
            "import_columns_count": len(import_columns),
            "import_options_count": int(not self._use_sysname) + int(self._strip_domain),
        }
        return render(request, self.template_name, context)

    def get_queryset(self, request):
        """Load import data into _import_data and return an empty Device queryset."""
        import_data = self._get_import_queryset()
        self._import_data = import_data
        return Device.objects.none()

    def get_table(self, data, request, bulk_actions=True):
        """Return a DeviceImportTable populated with validated import data."""
        if not hasattr(self, "_import_data"):
            self._import_data = self._get_import_queryset()

        data = self._import_data
        table = DeviceImportTable(
            data,
            order_by=request.GET.get("import_sort"),
            server_key=getattr(self, "_active_server_key", self.active_server_key),
            user=request.user,
        )
        return table

    def _get_import_queryset(self):
        # Return job results if already loaded
        if getattr(self, "_job_results_loaded", False):
            return getattr(self, "_import_data", [])

        if not getattr(self, "_filters_submitted", False):
            self._libre_filters = {}
            return []

        if self._filter_warning:
            self._libre_filters = {}
            return []

        data_source = getattr(self, "_filter_form_data", None) or {}
        vc_detection_enabled = (
            data_source.get("enable_vc_detection")
            if "enable_vc_detection" in data_source
            else getattr(self, "_vc_detection_enabled", False)
        )
        clear_cache = (
            data_source.get("clear_cache") if "clear_cache" in data_source else getattr(self, "_cache_cleared", False)
        )
        self._vc_detection_enabled = vc_detection_enabled
        self._cache_cleared = clear_cache

        self._libre_filters = libre_filters = _search_filters(data_source)

        # Form validation already ensures at least one filter is present
        # No need for redundant check here

        # Use shared processing function (same logic as background job)
        show_disabled = bool(data_source.get("show_disabled"))
        exclude_existing = bool(data_source.get("exclude_existing"))

        list_reads = []
        try:
            validated_devices, from_cache = process_device_filters(
                api=self.librenms_api,
                filters=libre_filters,
                vc_detection_enabled=vc_detection_enabled,
                clear_cache=clear_cache,
                show_disabled=show_disabled,
                exclude_existing=exclude_existing,
                return_cache_status=True,
                use_sysname=self._use_sysname,
                strip_domain=self._strip_domain,
                serial_rules=self._serial_rules,
                on_list_read=list_reads.append,
            )
        except LibreNMSUnreachable as exc:
            # Show the reason instead of an empty table, which reads as "nothing matched".
            messages.error(self._request, f"Could not reach LibreNMS: {exc}")
            return []

        self._search_read = True
        self._from_cache = from_cache

        # The countdown ends when the list that this request shows expires, not a list of another request.
        if validated_devices:
            (listing,) = list_reads
            self._cache_timestamp = datetime.fromtimestamp(listing.fetched_at, timezone.utc).isoformat()
            self._cache_timeout = listing.timeout

        # Mark each device's validation with VC detection flag for downstream views
        for device in validated_devices:
            if "_validation" in device:
                device["_validation"]["_vc_detection_enabled"] = vc_detection_enabled

        return validated_devices
