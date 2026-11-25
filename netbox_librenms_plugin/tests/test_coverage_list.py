"""Behavior tests for the LibreNMS device import list."""

import re
from copy import deepcopy
from html import unescape
from urllib.parse import parse_qs
from uuid import uuid4

import pytest
from django.http import QueryDict
from django.test import RequestFactory
from django.urls import reverse
from django.utils.html import escape

from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server


SERVER_KEY = "test-server"


def _configure_server(settings, server):
    """Point the configured server at the local HTTP test server."""
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    plugin_config["netbox_librenms_plugin"]["servers"] = {
        SERVER_KEY: {
            "display_name": "Test LibreNMS",
            "librenms_url": server.url,
            "api_token": "test-token",
            "verify_ssl": False,
            "cache_timeout": 300,
        }
    }
    settings.PLUGINS_CONFIG = plugin_config


@pytest.fixture
def librenms_server(settings, monkeypatch):
    """Run a local HTTP server for real LibreNMS client requests."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with librenms_mock_server() as server:
        _configure_server(settings, server)
        server.register(
            "/api/v0/resources/locations",
            {
                "status": "ok",
                "locations": [{"id": 7, "location": "Test Lab"}],
            },
        )
        yield server


def _device(device_id=4101, *, disabled=0):
    """Return one complete LibreNMS device payload."""
    return {
        "device_id": device_id,
        "hostname": f"edge-{device_id}.example.test",
        "sysName": f"edge-{device_id}",
        "location": "Test Lab",
        "hardware": "Test Router",
        "os": "linux",
        "type": "network",
        "serial": f"SERIAL-{device_id}",
        "ip": f"198.18.0.{device_id % 250 + 1}",
        "disabled": disabled,
        "status": 1,
    }


def _register_devices(server, devices, requests=None):
    """Serve device searches and inventory through the real HTTP client."""
    if requests is None:
        requests = []

    def device_search(**request):
        requests.append(request)
        return 200, {"status": "ok", "devices": devices}

    server.register("/api/v0/devices", device_search, method="GET")
    for device in devices:
        server.inventory_response(device["device_id"], [])
        server.register(
            f"/api/v0/inventory/{device['device_id']}",
            {"status": "ok", "inventory": []},
            method="GET",
        )
    return requests


def _create_user(django_user_model, username, *, superuser=True):
    """Create one active real user for an import request."""
    return django_user_model.objects.create_user(
        username=username,
        is_active=True,
        is_superuser=superuser,
    )


def _import_url():
    return reverse("plugins:netbox_librenms_plugin:librenms_import")


def _header_count(page):
    """Return the device count of the results header, such as "2 devices", or None when the header shows none."""
    match = re.search(r">\s*(\d+ devices?) from LibreNMS\s*<", page.content.decode())
    return match.group(1) if match else None


def _search_params(**overrides):
    params = {
        "server_key": SERVER_KEY,
        "apply_filters": "1",
        "librenms_hostname": "edge",
        "use_background_job": "",
    }
    params.update(overrides)
    return params


def _completed_filter_job(user, *, exclude_existing=False):
    """Run the real filter job for the "edge" search of *user* and return the completed job."""
    from core.choices import JobStatusChoices
    from core.models import Job

    from netbox_librenms_plugin.jobs import FilterDevicesJob

    job = Job.objects.create(name="Completed import search", user=user, job_id=uuid4(), data={})
    FilterDevicesJob.handle(
        job=job,
        filters={"hostname": "edge"},
        vc_detection_enabled=False,
        clear_cache=True,
        show_disabled=False,
        exclude_existing=exclude_existing,
        server_key=SERVER_KEY,
    )
    job.refresh_from_db()
    assert job.status == JobStatusChoices.STATUS_COMPLETED, job.error
    return job


class TestCachedSearchOption:
    """Explicit cached-search toggles override preferences without ambiguity."""

    @pytest.mark.parametrize(
        ("values", "fallback", "expected"),
        [
            (["1"], False, True),
            (["0"], True, False),
            ([], True, True),
            (["1", "0"], True, True),
        ],
    )
    def test_only_one_explicit_boolean_overrides_the_fallback(self, values, fallback, expected):
        from netbox_librenms_plugin.views.imports.list import _cached_search_option

        data = QueryDict("", mutable=True)
        data.setlist("use_sysname", values)

        assert _cached_search_option(data, "use_sysname", fallback) is expected


class TestImportListContract:
    """Small view contracts use real users, requests, querysets, and tables."""

    def test_required_permission_is_the_real_device_view_permission(self):
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        assert LibreNMSImportView().get_required_permission() == "dcim.view_device"

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("superuser", "form_value", "expected"),
        [
            (False, True, False),
            (True, True, True),
            (True, False, False),
            (True, None, True),
        ],
    )
    def test_background_processing_follows_the_actor_and_submitted_option(
        self,
        django_user_model,
        superuser,
        form_value,
        expected,
    ):
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        request = RequestFactory().get("/")
        request.user = _create_user(
            django_user_model,
            f"background-{superuser}-{form_value}",
            superuser=superuser,
        )
        view = LibreNMSImportView()
        view.request = request
        view._filter_form_data = {} if form_value is None else {"use_background_job": form_value}

        assert view.should_use_background_job() is expected

    @pytest.mark.django_db
    def test_queryset_and_table_use_real_netbox_types(self):
        from dcim.models import Device

        from netbox_librenms_plugin.tables.device_status import DeviceImportTable
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        import_data = [_device()]
        view = LibreNMSImportView()
        view._job_results_loaded = True
        view._import_data = import_data
        view._active_server_key = SERVER_KEY
        request = RequestFactory().get(_import_url(), {"import_sort": "-hostname"})
        request.user = make_superuser()

        queryset = view.get_queryset(request)
        table = view.get_table(queryset, request)

        assert queryset.model is Device
        assert not queryset.exists()
        assert isinstance(table, DeviceImportTable)
        assert list(table.data) == import_data
        assert table.server_key == SERVER_KEY
        assert tuple(table.order_by) == ("-hostname",)

    def test_import_queryset_stays_empty_until_a_valid_search_exists(self):
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        view = LibreNMSImportView()
        view._job_results_loaded = False
        view._filters_submitted = False

        assert view._get_import_queryset() == []
        assert view._libre_filters == {}

        view._filters_submitted = True
        view._filter_warning = "Select at least one filter"
        assert view._get_import_queryset() == []
        assert view._libre_filters == {}


def _job_data(**overrides):
    """Return the job data that a filter job of the "edge" search writes."""
    return {
        "total_processed": 1,
        "filters": {"hostname": "edge"},
        "server_key": SERVER_KEY,
        "vc_detection_enabled": False,
        "exclude_existing": False,
        "use_sysname": True,
        "strip_domain": False,
        **overrides,
    }


def _stored_job(user, device_id, *, status="completed", **data):
    """Create a job of *user* whose entry holds the raw row of *device_id*."""
    from core.models import Job

    from netbox_librenms_plugin.import_utils.cache import fetch_time, store_filter_job_rows

    job = Job.objects.create(name="Import search", user=user, job_id=uuid4(), status=status, data=_job_data(**data))
    store_filter_job_rows(job.pk, [_device(device_id)], {}, fetch_time(), 300)
    return job


class TestCompletedJobResults:
    """Completed jobs are resolved through the real Job model and cache."""

    @pytest.mark.django_db
    def test_an_empty_completed_job_shows_its_own_naming_options(self, client, django_user_model, librenms_server):
        """The search found no row; the results page still names the search by the options that the job used."""
        from core.models import Job

        from netbox_librenms_plugin.import_utils.cache import fetch_time, store_filter_job_rows

        user = _create_user(django_user_model, "completed-job-empty")
        client.force_login(user)
        job = Job.objects.create(
            name="Completed import search",
            user=user,
            job_id=uuid4(),
            status="completed",
            data=_job_data(total_processed=0, use_sysname=False, strip_domain=True),
        )
        store_filter_job_rows(job.pk, [], {}, fetch_time(), 300)

        response = client.get(_import_url(), {"job_id": job.pk})

        assert response.status_code == 200
        assert list(response.context["table"].data) == []
        assert (response.context["use_sysname"], response.context["strip_domain"]) == (False, True)

    @pytest.mark.django_db
    def test_completed_job_validates_its_stored_rows_again_and_restores_its_options(
        self,
        django_user_model,
        librenms_server,
    ):
        from core.models import Job

        from netbox_librenms_plugin.import_utils.cache import fetch_time, store_filter_job_rows
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        user = _create_user(django_user_model, "completed-job")
        _register_devices(librenms_server, [_device(4201)])
        job = Job.objects.create(
            name="Completed import search",
            user=user,
            job_id=uuid4(),
            status="completed",
            data=_job_data(vc_detection_enabled=True, use_sysname=False, strip_domain=True),
        )
        store_filter_job_rows(job.pk, [_device(4201)], {}, fetch_time(), 600)
        # Mapped after the job stored the row: the loader validates the row again.
        mapped = make_device("completed-job-mapped", librenms_cf={SERVER_KEY: {"id": 4201}})

        view = LibreNMSImportView()
        result = view._load_job_results(job.pk, user)

        assert [row["device_id"] for row in result] == [4201]
        assert result[0]["_validation"]["existing_device"] == mapped
        assert result[0]["_validation"]["existing_match_type"] == "librenms_id"
        assert view._active_server_key == SERVER_KEY
        assert view._vc_detection_enabled is True
        assert view._use_sysname is False
        assert view._strip_domain is True

    @pytest.mark.django_db
    def test_job_rows_whose_read_lifetime_has_passed_are_expired(self, django_user_model, librenms_server):
        """Redis keeps the entry for whole seconds; the page must not use it after the lifetime of its read."""
        from core.models import Job
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_filter_job_rows_cache_key
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        user = _create_user(django_user_model, "lifetime-job")
        job = Job.objects.create(name="Import search", user=user, job_id=uuid4(), status="completed", data=_job_data())
        entry = {"devices": [_device(4251)], "chassis_models": {}, "fetched_at": fetch_time() - 2, "timeout": 1}
        cache.set(get_filter_job_rows_cache_key(job.pk), entry, timeout=300)

        view = LibreNMSImportView()

        assert view._load_job_results(job.pk, user) == []
        assert view._job_results_read is False

    @pytest.mark.django_db
    @pytest.mark.parametrize("status", ["pending", "running", "failed", "errored"])
    def test_unfinished_job_has_no_import_rows(self, django_user_model, librenms_server, status):

        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        user = _create_user(django_user_model, f"unfinished-job-{status}")
        job = _stored_job(user, 4301, status=status)

        assert LibreNMSImportView()._load_job_results(job.pk, user) == []

    @pytest.mark.django_db
    def test_job_owned_by_another_user_is_not_visible(self, django_user_model, librenms_server):

        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        owner = _create_user(django_user_model, "job-owner")
        viewer = _create_user(django_user_model, "job-viewer")
        job = _stored_job(owner, 4401)

        assert LibreNMSImportView()._load_job_results(job.pk, viewer) == []
        assert [row["device_id"] for row in LibreNMSImportView()._load_job_results(job.pk, owner)] == [4401]

    @pytest.mark.django_db
    def test_job_for_removed_server_fails_closed(self, django_user_model, settings, librenms_server):

        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        user = _create_user(django_user_model, "removed-job-server")
        job = _stored_job(user, 4501, server_key="retired")

        view = LibreNMSImportView()
        assert view._load_job_results(job.pk, user) == []
        assert view._active_server_key is None
        assert view._librenms_api is None
        assert "no longer configured or usable" in view._server_selection_error


class TestImportListRequest:
    """The routed import page exercises real HTTP, forms, cache, ORM, and tables."""

    @pytest.mark.django_db
    def test_initial_page_uses_the_requested_server_and_real_location_choices(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        user = _create_user(django_user_model, "initial-import-page")
        client.force_login(user)

        response = client.get(_import_url(), {"server_key": SERVER_KEY})

        assert response.status_code == 200
        assert response.context["server_key"] == SERVER_KEY
        assert response.context["server_selection_active_name"] == "Test LibreNMS"
        assert response.context["can_use_background_jobs"] is True
        assert list(response.context["filter_form"].fields["librenms_location"].choices) == [
            ("", "All Locations"),
            ("7", "Test Lab"),
        ]
        assert list(response.context["table"].data) == []

    @pytest.mark.django_db
    def test_an_unreachable_search_reports_the_outage_instead_of_queueing_a_job(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """
        The device-count preflight failing means LibreNMS did not answer.

        should_use_background_job() never looks at that count, so a superuser still queued a job
        that only repeats the failing call, and the outage disappeared behind a polling response.
        """
        from unittest.mock import patch

        from core.models import Job

        def unreachable(**request):
            return 500, {"status": "error", "message": "LibreNMS is down"}

        librenms_server.register("/api/v0/devices", unreachable, method="GET")
        user = _create_user(django_user_model, "unreachable-preflight")
        client.force_login(user)

        # Workers are available and background mode is on, so the preflight is the only thing
        # that can keep the job from being enqueued.
        with patch("netbox_librenms_plugin.views.imports.list.get_workers_for_queue", return_value=1):
            response = client.get(_import_url(), _search_params(use_background_job="1"))

        assert response.status_code == 200
        # A rendered page, not the JSON polling payload the background branch returns.
        assert response.context is not None and "table" in response.context
        assert not Job.objects.exists()

    @pytest.mark.django_db
    def test_a_serial_rule_edit_makes_a_warm_search_cold_for_the_background_decision(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """The stack detection keys on the serial rules, so after a rule edit the search queues a job instead."""
        from unittest.mock import patch

        from core.models import Job

        from netbox_librenms_plugin.models import NormalizationRule

        rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1")
        _register_devices(librenms_server, [_device()])
        client.force_login(_create_user(django_user_model, "serial-rule-readiness"))
        # A synchronous search caches the LibreNMS rows and the search metadata.
        assert client.get(_import_url(), _search_params()).status_code == 200

        with patch("netbox_librenms_plugin.views.imports.list.get_workers_for_queue", return_value=1):
            warm = client.get(_import_url(), _search_params(use_background_job="1"))
            assert warm.context is not None and "table" in warm.context
            assert not Job.objects.exists()

            # An edit keeps the rule PK and the rule count; only the pattern changes.
            NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern=r"^SN:\s*(.+)$")
            cold = client.get(_import_url(), _search_params(use_background_job="1"))

        assert cold.json()["use_polling"] is True
        assert Job.objects.count() == 1

    @pytest.mark.django_db
    def test_synchronous_search_renders_the_real_validated_device(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        from dcim.models import DeviceType, Manufacturer, Site

        manufacturer = Manufacturer.objects.create(name="Test Vendor", slug="test-vendor")
        DeviceType.objects.create(
            manufacturer=manufacturer,
            model="Test Router",
            slug="test-router",
        )
        Site.objects.create(name="Test Lab", slug="test-lab")
        device = _device()
        requests = _register_devices(librenms_server, [device])
        user = _create_user(django_user_model, "synchronous-search")
        client.force_login(user)

        response = client.get(_import_url(), _search_params())

        assert response.status_code == 200
        rows = list(response.context["table"].data)
        assert [row["device_id"] for row in rows] == [device["device_id"]]
        assert rows[0]["_validation"]["site"]["site"].name == "Test Lab"
        assert rows[0]["_validation"]["device_type"]["device_type"].model == "Test Router"
        assert response.context["filters_submitted"] is True
        assert response.context["cache_timestamp"]
        assert len(requests) == 1

    @pytest.mark.django_db
    def test_a_search_binds_no_device_that_stores_the_text_of_a_json_boolean_serial(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """A Device stores "True" and LibreNMS sends `serial: true`; the batch serial lookup reads the value."""
        make_device("search-boolean-text-holder", serial="True")
        _register_devices(librenms_server, [{**_device(4116), "serial": True}])
        client.force_login(_create_user(django_user_model, "search-boolean-serial"))

        response = client.get(_import_url(), _search_params())

        (row,) = response.context["table"].data
        assert row["_validation"]["existing_device"] is None
        assert row["_validation"]["existing_match_type"] is None

    @pytest.mark.django_db
    def test_a_warm_search_validates_a_row_again_that_stopped_at_an_unavailable_serial(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """Validation stops before the site and type checks, so the cached row must not be reused once the lookup reads."""
        from dcim.models import Device, DeviceType, Manufacturer, Site

        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        manufacturer = Manufacturer.objects.create(name="Test Vendor", slug="test-vendor")
        DeviceType.objects.create(manufacturer=manufacturer, model="Test Router", slug="test-router")
        Site.objects.create(name="Test Lab", slug="test-lab")
        device = _device(4111)
        stray = _stray_chassis_member("warm-unavailable", device["serial"])
        _register_devices(librenms_server, [device])
        client.force_login(_create_user(django_user_model, "warm-unavailable-serial"))

        def validation():
            response = client.get(_import_url(), _search_params())
            (row,) = response.context["table"].data
            return response, row["_validation"]

        _first, blocked = validation()
        assert blocked["serial_unavailable"] == UNAVAILABLE_MASTER_LINK
        assert blocked["site"]["found"] is False

        # The stray member gets another serial, so the lookup reads and finds no holder.
        Device.objects.filter(pk=stray.pk).update(serial="WARM-UNAVAILABLE-OTHER")
        second, revalidated = validation()

        assert second.context["from_cache"] is True
        assert revalidated["serial_unavailable"] == ""
        assert revalidated["site"]["site"].name == "Test Lab"
        assert revalidated["device_type"]["device_type"].model == "Test Router"

    @pytest.mark.django_db
    def test_a_warm_search_checks_the_holders_of_a_legacy_linked_serial_again(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """The cached row confirms the migration on the serial, so a Device that takes the serial later must show."""
        payload = _device(4121)
        make_device(payload["sysName"], serial=payload["serial"], librenms_cf=payload["device_id"])
        _register_devices(librenms_server, [payload])
        client.force_login(_create_user(django_user_model, "warm-legacy-serial"))

        def validation():
            response = client.get(_import_url(), _search_params())
            (row,) = response.context["table"].data
            return response, row["_validation"]

        _first, cached = validation()
        assert cached["existing_match_type"] == "librenms_id"
        assert cached["librenms_id_needs_migration"] is True
        assert cached["legacy_id_serial_confirmed"] is True

        make_device("warm-legacy-serial-rival", serial=payload["serial"])
        second, warm = validation()

        assert second.context["from_cache"] is True
        assert warm["legacy_id_serial_confirmed"] is False
        assert warm["legacy_id_serial_unavailable"] is False
        assert warm["legacy_id_serial_shared"] is True
        librenms_server.register("/api/v0/devices/4121", {"status": "ok", "devices": [payload]})
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[4121]), {"server_key": SERVER_KEY}
        ).content.decode()
        assert 'data-serial-state="shared"' in details
        assert 'class="btn btn-sm btn-warning migrate-btn" disabled>' in details

    @pytest.mark.django_db
    def test_a_warm_search_drops_the_serial_confirmation_of_a_changed_stored_serial(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """A stored serial that changed after caching confirms nothing, so the row reads neither confirmed nor shared."""
        from dcim.models import Device

        payload = _device(4122)
        device = make_device(payload["sysName"], serial=payload["serial"], librenms_cf=payload["device_id"])
        _register_devices(librenms_server, [payload])
        client.force_login(_create_user(django_user_model, "warm-legacy-changed-serial"))

        def validation():
            response = client.get(_import_url(), _search_params())
            (row,) = response.context["table"].data
            return response, row["_validation"]

        _first, cached = validation()
        assert cached["serial_confirmed"] is True
        assert cached["legacy_id_serial_confirmed"] is True

        Device.objects.filter(pk=device.pk).update(serial="REPLACED-CHASSIS")
        second, warm = validation()

        assert second.context["from_cache"] is True
        assert warm["serial_confirmed"] is False
        assert warm["legacy_id_serial_confirmed"] is False
        assert warm["legacy_id_serial_shared"] is False

    @pytest.mark.django_db
    def test_the_countdown_follows_the_list_read_that_the_page_shows(
        self,
        client,
        django_user_model,
        librenms_server,
        monkeypatch,
    ):
        """A later search of the same filters publishes a newer list and metadata; the countdown stays with this read."""
        from datetime import datetime, timezone

        from netbox_librenms_plugin.import_utils import process_device_filters

        _register_devices(librenms_server, [_device(4131)])
        client.force_login(_create_user(django_user_model, "countdown-own-read"))
        shown_reads = []

        def search_then_a_later_search(**kwargs):
            on_list_read = kwargs.get("on_list_read")

            def keep(listing):
                shown_reads.append(listing)
                if on_list_read:
                    on_list_read(listing)

            result = process_device_filters(**{**kwargs, "on_list_read": keep})
            # Another request reads the same filters again before this response renders.
            process_device_filters(**{**kwargs, "clear_cache": True, "on_list_read": None})
            return result

        monkeypatch.setattr(
            "netbox_librenms_plugin.views.imports.list.process_device_filters", search_then_a_later_search
        )
        response = client.get(_import_url(), _search_params())

        (shown,) = shown_reads
        assert [row["device_id"] for row in response.context["table"].data] == [4131]
        assert response.context["cache_timestamp"] == datetime.fromtimestamp(shown.fetched_at, timezone.utc).isoformat()
        assert response.context["cache_timeout"] == shown.timeout

    @pytest.mark.django_db
    def test_every_filter_reaches_the_real_search_and_client_side_matching(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        device = _device(4601)
        requests = _register_devices(librenms_server, [device])
        user = _create_user(django_user_model, "all-import-filters")
        client.force_login(user)

        response = client.get(
            _import_url(),
            _search_params(
                librenms_location="7",
                librenms_type="network",
                librenms_os="linux",
                librenms_hostname="edge-4601",
                librenms_sysname="edge-4601",
                librenms_hardware="Test Router",
            ),
        )

        assert response.status_code == 200
        assert [row["device_id"] for row in response.context["table"].data] == [4601]
        assert requests[0]["query"] == {"type": ["location_id"], "query": ["7"]}

    @pytest.mark.django_db
    def test_repeated_search_uses_the_real_cache_without_another_http_fetch(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        requests = _register_devices(librenms_server, [_device(4701)])
        user = _create_user(django_user_model, "cached-search")
        client.force_login(user)

        first = client.get(_import_url(), _search_params())
        second = client.get(_import_url(), _search_params())

        assert first.status_code == second.status_code == 200
        assert len(requests) == 1
        assert [row["device_id"] for row in second.context["table"].data] == [4701]
        assert second.context["from_cache"] is True

    @pytest.mark.django_db
    def test_the_background_results_page_reapplies_exclude_existing(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """The page that a finished search opens shows the job's rows, and exclude_existing of the job applies again."""
        requests = _register_devices(librenms_server, [_device(4801), _device(4802)])
        user = _create_user(django_user_model, "results-exclude-existing")
        client.force_login(user)
        job = _completed_filter_job(user, exclude_existing=True)
        make_device("results-exclude-existing-mapped", librenms_cf={SERVER_KEY: {"id": 4801}})

        # The background search opens this URL: the form parameters and the job ID.
        params = _search_params(exclude_existing="on", clear_cache="on", use_background_job="on")
        results = client.get(_import_url(), {**params, "job_id": job.pk})

        assert results.status_code == 200
        # Only the mapped row goes: the unmapped row stays in the job's rows.
        assert [row["device_id"] for row in results.context["table"].data] == [4802]
        assert results.context["from_cache"] is True
        # The job read the list once; the page reads no list, also with Clear cache in the URL.
        assert len(requests) == 1

    @pytest.mark.django_db
    def test_the_background_results_page_validates_a_row_again_that_stopped_at_an_unavailable_serial(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """The results page validates the job's rows again, so a repaired serial lookup reads the site and type."""
        from dcim.models import Device, DeviceType, Manufacturer, Site

        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        manufacturer = Manufacturer.objects.create(name="Test Vendor", slug="test-vendor")
        DeviceType.objects.create(manufacturer=manufacturer, model="Test Router", slug="test-router")
        Site.objects.create(name="Test Lab", slug="test-lab")
        device = _device(4112)
        stray = _stray_chassis_member("results-unavailable", device["serial"])
        _register_devices(librenms_server, [device])
        user = _create_user(django_user_model, "results-unavailable-serial")
        client.force_login(user)
        (blocked,) = client.get(_import_url(), _search_params()).context["table"].data
        assert blocked["_validation"]["serial_unavailable"] == UNAVAILABLE_MASTER_LINK
        job = _completed_filter_job(user)
        Device.objects.filter(pk=stray.pk).update(serial="RESULTS-UNAVAILABLE-OTHER")

        # Without filter parameters the page reads the job's cached rows.
        results = client.get(_import_url(), {"job_id": job.pk})

        (row,) = results.context["table"].data
        assert row["_validation"]["serial_unavailable"] == ""
        assert row["_validation"]["site"]["site"].name == "Test Lab"
        assert row["_validation"]["device_type"]["device_type"].model == "Test Router"

    @pytest.mark.django_db
    def test_a_warm_search_validates_a_row_again_that_stopped_at_an_ambiguous_librenms_id(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """An ambiguous ID stops validation before the site and type checks; resolving it leaves a new device."""
        from dcim.models import Device, DeviceType, Manufacturer, Site

        manufacturer = Manufacturer.objects.create(name="Test Vendor", slug="test-vendor")
        DeviceType.objects.create(manufacturer=manufacturer, model="Test Router", slug="test-router")
        Site.objects.create(name="Test Lab", slug="test-lab")
        _register_devices(librenms_server, [_device(4113)])
        twins = [make_device(f"warm-ambiguous-{n}", librenms_cf={SERVER_KEY: {"id": 4113}}) for n in (1, 2)]
        client.force_login(_create_user(django_user_model, "warm-ambiguous-id"))

        def validation():
            response = client.get(_import_url(), _search_params())
            (row,) = response.context["table"].data
            return response, row["_validation"]

        _first, blocked = validation()
        assert blocked["ambiguous_librenms_id"] is True
        assert blocked["site"]["found"] is False

        Device.objects.filter(pk__in=[twin.pk for twin in twins]).delete()
        second, revalidated = validation()

        assert second.context["from_cache"] is True
        assert revalidated["ambiguous_librenms_id"] is False
        assert revalidated["site"]["site"].name == "Test Lab"
        assert revalidated["device_type"]["device_type"].model == "Test Router"

    @pytest.mark.django_db
    def test_the_background_results_page_validates_a_row_again_after_its_ambiguous_librenms_id_is_resolved(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """The results page validates the job's rows again, so the row gets the site and type checks it missed."""
        from dcim.models import Device, DeviceType, Manufacturer, Site

        manufacturer = Manufacturer.objects.create(name="Test Vendor", slug="test-vendor")
        DeviceType.objects.create(manufacturer=manufacturer, model="Test Router", slug="test-router")
        Site.objects.create(name="Test Lab", slug="test-lab")
        _register_devices(librenms_server, [_device(4114)])
        twins = [make_device(f"results-ambiguous-{n}", librenms_cf={SERVER_KEY: {"id": 4114}}) for n in (1, 2)]
        user = _create_user(django_user_model, "results-ambiguous-id")
        client.force_login(user)
        (blocked,) = client.get(_import_url(), _search_params()).context["table"].data
        assert blocked["_validation"]["ambiguous_librenms_id"] is True
        job = _completed_filter_job(user)
        Device.objects.filter(pk__in=[twin.pk for twin in twins]).delete()

        results = client.get(_import_url(), {"job_id": job.pk})

        (row,) = results.context["table"].data
        assert row["_validation"]["ambiguous_librenms_id"] is False
        assert row["_validation"]["site"]["site"].name == "Test Lab"
        assert row["_validation"]["device_type"]["device_type"].model == "Test Router"

    @pytest.mark.django_db
    def test_a_warm_search_drops_the_duplicate_serial_blocker_after_both_holders_are_gone(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """Validation runs in full beside a duplicate serial, so only the second search can drop the blocker."""
        from dcim.models import Device

        device = _device(4115)
        holders = [make_device(f"warm-duplicate-{n}", serial=device["serial"]) for n in (1, 2)]
        _register_devices(librenms_server, [device])
        client.force_login(_create_user(django_user_model, "warm-duplicate-serial"))
        duplicate = f"Multiple NetBox devices share serial '{device['serial']}'"

        def validation():
            response = client.get(_import_url(), _search_params())
            (row,) = response.context["table"].data
            return response, row["_validation"]

        _first, blocked = validation()
        assert any(duplicate in issue for issue in blocked["issues"])
        assert blocked["serial_duplicate"] is True

        Device.objects.filter(pk__in=[holder.pk for holder in holders]).delete()
        second, revalidated = validation()

        assert second.context["from_cache"] is True
        assert not any(duplicate in issue for issue in revalidated["issues"])
        assert revalidated["serial_duplicate"] is False

    @pytest.mark.django_db
    def test_the_background_results_page_applies_the_exclude_existing_option_of_the_job(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """A row that matches NetBox now leaves the page; a page whose rows all left is not expired."""
        user = _create_user(django_user_model, "results-job-exclude-existing")
        client.force_login(user)
        _register_devices(librenms_server, [_device(4116), _device(4117)])
        both = _completed_filter_job(user, exclude_existing=True)
        _register_devices(librenms_server, [_device(4116)])
        one = _completed_filter_job(user, exclude_existing=True)
        make_device("results-job-exclude-mapped", librenms_cf={SERVER_KEY: {"id": 4116}})

        results = client.get(_import_url(), {"job_id": both.pk})
        all_matched = client.get(_import_url(), {"job_id": one.pk})

        assert [row["device_id"] for row in results.context["table"].data] == [4117]
        assert list(all_matched.context["table"].data) == []
        assert b"Job results have expired" not in all_matched.content

    @pytest.mark.django_db
    def test_the_background_results_page_shows_the_row_that_the_job_read(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """LibreNMS renames the row after the job and the next search reads it; the page matches the job's row."""
        user = _create_user(django_user_model, "results-renamed-row")
        client.force_login(user)
        first = make_device("edge-4118")
        renamed = make_device("results-renamed-row-new")
        _register_devices(librenms_server, [_device(4118)])
        job = _completed_filter_job(user)
        _register_devices(librenms_server, [{**_device(4118), "sysName": renamed.name}])
        (shown,) = client.get(_import_url(), _search_params(clear_cache="on")).context["table"].data
        assert shown["_validation"]["existing_device"] == renamed

        results = client.get(_import_url(), {"job_id": job.pk})

        (row,) = results.context["table"].data
        assert row["_validation"]["existing_device"] == first

    @pytest.mark.django_db
    @pytest.mark.parametrize("linked", [True, False])
    def test_the_background_results_page_validates_a_row_whose_location_quotes_the_unavailable_text(
        self,
        client,
        django_user_model,
        librenms_server,
        linked,
    ):
        """The site issue quotes the LibreNMS location, so a location with the blocker's words is no blocker."""
        from netbox_librenms_plugin.import_validation_helpers import SITE_ISSUE_PREFIX

        device_id = 4114 if linked else 4115
        location = "Site cannot be matched: annex"
        device = {**_device(device_id), "location": location}
        _register_devices(librenms_server, [device])
        user = _create_user(django_user_model, f"results-quoted-location-{linked}")
        client.force_login(user)
        (searched,) = client.get(_import_url(), _search_params()).context["table"].data
        site_issue = f"{SITE_ISSUE_PREFIX} '{location}'"
        assert site_issue in searched["_validation"]["issues"]
        job = _completed_filter_job(user)
        if linked:
            holder = make_device("results-quoted-location-linked", librenms_cf={SERVER_KEY: {"id": device_id}})

        results = client.get(_import_url(), {"job_id": job.pk})

        (row,) = results.context["table"].data
        validation = row["_validation"]
        if linked:
            # The page validates the row again and finds the Device that was linked after the search.
            assert validation["existing_device"] == holder
            assert site_issue not in validation["issues"]
        else:
            assert validation["existing_device"] is None
            assert site_issue in validation["issues"]
            # The site issue is no serial blocker, so the import refusal names the site, not the serial.
            assert validation["serial_unavailable"] == ""
        assert validation["can_import"] is False

    @pytest.mark.django_db
    def test_clear_cache_forces_a_fresh_http_search(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        requests = _register_devices(librenms_server, [_device(4801)])
        user = _create_user(django_user_model, "clear-search-cache")
        client.force_login(user)

        first = client.get(_import_url(), _search_params())
        refreshed = client.get(_import_url(), _search_params(clear_cache="on"))

        assert first.status_code == refreshed.status_code == 200
        assert len(requests) >= 2
        assert refreshed.context["cache_cleared"] is True

    @pytest.mark.django_db
    @pytest.mark.parametrize(("show_disabled", "expected_ids"), [("", []), ("on", [4901])])
    def test_disabled_device_visibility_follows_the_submitted_option(
        self,
        client,
        django_user_model,
        librenms_server,
        show_disabled,
        expected_ids,
    ):
        _register_devices(librenms_server, [_device(4901, disabled=1)])
        user = _create_user(django_user_model, f"disabled-search-{bool(show_disabled)}")
        client.force_login(user)

        response = client.get(_import_url(), _search_params(show_disabled=show_disabled))

        assert response.status_code == 200
        assert [row["device_id"] for row in response.context["table"].data] == expected_ids

    @pytest.mark.django_db
    def test_invalid_search_reports_the_real_form_error_without_querying_devices(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        requests = _register_devices(librenms_server, [_device(5001)])
        user = _create_user(django_user_model, "invalid-search")
        client.force_login(user)

        response = client.get(
            _import_url(),
            {
                "server_key": SERVER_KEY,
                "apply_filters": "1",
                "use_background_job": "",
            },
        )

        assert response.status_code == 200
        assert response.context["show_filter_warning"] is True
        assert "Please select at least one LibreNMS filter" in response.context["filter_warning"]
        assert requests == []

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            ({"enable_vc_detection": "1"}, True),
            ({"enable_vc_detection": "0"}, False),
        ],
    )
    def test_the_vc_option_of_the_url_renders_its_intent(
        self,
        client,
        django_user_model,
        librenms_server,
        params,
        expected,
    ):
        user = _create_user(django_user_model, f"vc-option-{expected}-{len(params)}")
        client.force_login(user)

        response = client.get(_import_url(), {"server_key": SERVER_KEY, **params})

        assert response.status_code == 200
        assert response.context["vc_detection_enabled"] is expected

    @pytest.mark.django_db
    def test_settings_defaults_and_cached_search_overrides_are_rendered(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        from netbox_librenms_plugin.models import LibreNMSSettings

        LibreNMSSettings.objects.update_or_create(
            pk=1,
            defaults={
                "selected_server": SERVER_KEY,
                "use_sysname_default": False,
                "strip_domain_default": True,
            },
        )
        user = _create_user(django_user_model, "import-settings-defaults")
        client.force_login(user)

        defaults = client.get(_import_url(), {"server_key": SERVER_KEY})
        overrides = client.get(
            _import_url(),
            {
                "server_key": SERVER_KEY,
                "use_sysname": "1",
                "strip_domain": "0",
            },
        )

        assert defaults.context["use_sysname"] is False
        assert defaults.context["strip_domain"] is True
        assert overrides.context["use_sysname"] is True
        assert overrides.context["strip_domain"] is False

    @pytest.mark.django_db
    def test_a_serial_rule_edit_removes_the_cached_search_link_it_made_stale(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        """A link to a search of other serial rules would detect its stacks again, so the page omits it."""
        from netbox_librenms_plugin.models import NormalizationRule

        rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1")
        _register_devices(librenms_server, [{**_device(5301), "hostname": "stale-link-edge.example.test"}])
        client.force_login(_create_user(django_user_model, "stale-cached-search-link"))
        filters = {"hostname": "stale-link-edge"}
        assert client.get(_import_url(), _search_params(librenms_hostname="stale-link-edge")).status_code == 200

        def linked_filters():
            response = client.get(_import_url(), {"server_key": SERVER_KEY})
            assert response.status_code == 200
            return [search["filters"] for search in response.context["cached_searches"]]

        assert filters in linked_filters()
        NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern=r"^SN:\s*(.+)$")
        assert filters not in linked_filters()

    @pytest.mark.django_db
    def test_a_synchronous_search_reads_the_serial_rules_of_its_cached_search_link(
        self, client, django_user_model, librenms_server, monkeypatch
    ):
        """A rule edit after the request read its rules must not split the rows from the link to them."""
        from netbox_librenms_plugin.import_utils.cache import serial_rules_version
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import SerialRules

        rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1")
        _register_devices(librenms_server, [{**_device(5302), "hostname": "one-version-edge.example.test"}])
        client.force_login(_create_user(django_user_model, "one-serial-rule-version"))
        load = SerialRules.load
        loads = []

        def edit_after_the_first_load():
            rules = load()
            if not loads:
                # The request's snapshot reads its rows before the edit commits.
                assert rules.digest
                NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern=r"^SN:\s*(.+)$")
            loads.append(rules)
            return rules

        monkeypatch.setattr(SerialRules, "load", edit_after_the_first_load)

        response = client.get(_import_url(), _search_params(librenms_hostname="one-version-edge"))

        assert response.status_code == 200
        (snapshot,) = loads
        (search,) = [
            search
            for search in response.context["cached_searches"]
            if search["filters"] == {"hostname": "one-version-edge"}
        ]
        assert search["serial_rules"] == serial_rules_version(snapshot)

    @pytest.mark.django_db
    def test_a_cached_search_shows_its_rows_when_netbox_cannot_read_the_serial_rule_version(
        self, client, django_user_model, librenms_server
    ):
        """A VM row reads no serial rule; only the countdown and the search links read the rule version."""
        from django.db import connection

        from netbox_librenms_plugin.tests.conftest import make_vm

        vm = make_vm("page-stamp-unreadable-vm")
        row = {**_device(5303), "hostname": vm.name, "sysName": vm.name, "serial": "-", "ip": ""}
        _register_devices(librenms_server, [row])
        client.force_login(_create_user(django_user_model, "page-stamp-unreadable"))
        params = _search_params(librenms_hostname=vm.name, enable_vc_detection="0")
        healthy = client.get(_import_url(), params)
        assert healthy.status_code == 200
        # The control: a readable rule version offers the link of the cached search.
        assert [search["filters"] for search in healthy.context["cached_searches"]] == [{"hostname": vm.name}]
        injected = []

        def fail_serial_rule_reads(execute, sql, sql_params, many, context):
            if '"netbox_librenms_plugin_normalizationrule"' in sql and "serial" in (sql_params or ()):
                injected.append(sql)
                return execute("SELECT 1/0", None, many, context)
            return execute(sql, sql_params, many, context)

        with connection.execute_wrapper(fail_serial_rule_reads):
            response = client.get(_import_url(), params)

        assert injected
        assert response.status_code == 200
        # The page keeps the cached list: it reads LibreNMS no second time, and only the link goes away.
        assert response.context["from_cache"] is True
        assert [device["device_id"] for device in response.context["table"].data] == [5303]
        assert response.context["cached_searches"] == []

    @pytest.mark.django_db
    def test_a_job_with_exclude_existing_keeps_every_row_for_its_results_page(
        self, client, django_user_model, librenms_server
    ):
        """The page applies exclude_existing, so a row whose match is deleted later shows, and no job looks expired."""
        from core.choices import JobStatusChoices
        from core.models import Job

        from netbox_librenms_plugin.import_utils.cache import filter_job_rows
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        user = _create_user(django_user_model, "job-exclude-existing-manifest")
        client.force_login(user)
        _register_devices(librenms_server, [_device(4131), _device(4132)])
        matches = [
            make_device(f"job-manifest-match-{device_id}", librenms_cf={SERVER_KEY: {"id": device_id}})
            for device_id in (4131, 4132)
        ]
        job = Job.objects.create(name="Exclude existing search", user=user, job_id=uuid4(), data={})
        FilterDevicesJob.handle(
            job=job,
            filters={"hostname": "edge"},
            vc_detection_enabled=False,
            clear_cache=True,
            show_disabled=False,
            exclude_existing=True,
            server_key=SERVER_KEY,
        )
        job.refresh_from_db()
        assert job.status == JobStatusChoices.STATUS_COMPLETED, job.error

        every_row_matched = client.get(_import_url(), {"job_id": job.pk})
        matches[0].delete()
        one_match_deleted = client.get(_import_url(), {"job_id": job.pk})

        assert sorted(row["device_id"] for row in filter_job_rows(job.pk)["devices"]) == [4131, 4132]
        assert list(every_row_matched.context["table"].data) == []
        assert b"Job results have expired" not in every_row_matched.content
        assert [row["device_id"] for row in one_match_deleted.context["table"].data] == [4131]

    @pytest.mark.django_db
    def test_a_job_that_matched_no_device_shows_an_empty_result(self, client, django_user_model, librenms_server):
        """The job stored an empty row list, so its results page is empty and not expired."""
        from core.choices import JobStatusChoices
        from core.models import Job

        from netbox_librenms_plugin.import_utils.cache import filter_job_rows
        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        user = _create_user(django_user_model, "job-matched-no-device")
        client.force_login(user)
        _register_devices(librenms_server, [])
        job = Job.objects.create(name="Empty search", user=user, job_id=uuid4(), data={})
        FilterDevicesJob.handle(
            job=job,
            filters={"hostname": "edge"},
            vc_detection_enabled=False,
            clear_cache=True,
            show_disabled=False,
            server_key=SERVER_KEY,
        )
        job.refresh_from_db()
        assert job.status == JobStatusChoices.STATUS_COMPLETED, job.error

        page = client.get(_import_url(), {"job_id": job.pk})

        assert filter_job_rows(job.pk)["devices"] == []
        assert list(page.context["table"].data) == []
        assert message_texts(page.wsgi_request) == []
        assert b"No Results Found" in page.content

    @pytest.mark.django_db
    @pytest.mark.parametrize("case", ["empty-search", "no-search", "empty-filter-form", "unreachable"])
    def test_only_a_search_that_read_no_rows_shows_the_empty_result(
        self, client, django_user_model, librenms_server, case
    ):
        """Only a search that LibreNMS answered with no rows shows the empty result alert; the others show no results."""
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        client.force_login(_create_user(django_user_model, f"empty-result-{case}"))
        _register_devices(librenms_server, [])
        if case == "unreachable":
            librenms_server.register(
                "/api/v0/devices", lambda **request: (500, {"status": "error", "message": "down"}), method="GET"
            )
        params = {
            "empty-search": _search_params(),
            "no-search": {"server_key": SERVER_KEY},
            "empty-filter-form": _search_params(librenms_hostname=""),
            "unreachable": _search_params(),
        }[case]

        page = client.get(_import_url(), params)

        answered = case == "empty-search"
        assert (b"No Results Found" in page.content) is answered
        # Without rows the page shows no result form and no import toolbar; the job cancel still finds the token.
        assert b'id="import-selection-form"' not in page.content
        assert b'id="select-all-ready"' not in page.content
        assert b'name="csrfmiddlewaretoken"' in page.content
        # Without an answer from LibreNMS the count is unknown, so the results header shows none.
        assert _header_count(page) is None
        if case == "empty-filter-form":
            assert page.context["filter_warning"]
        if case == "unreachable":
            assert any(text.startswith("Could not reach LibreNMS") for text in message_texts(page.wsgi_request))

    @pytest.mark.django_db
    @pytest.mark.parametrize("count", [1, 2])
    def test_the_results_header_counts_the_rows_of_the_search(self, client, django_user_model, librenms_server, count):
        client.force_login(_create_user(django_user_model, f"result-count-{count}"))
        _register_devices(librenms_server, [_device(4170 + index) for index in range(count)])

        page = client.get(_import_url(), _search_params())

        assert len(page.context["table"].rows) == count
        assert _header_count(page) == f"{count} {'device' if count == 1 else 'devices'}"
        assert b'id="select-all-ready"' in page.content

    @pytest.mark.django_db
    def test_job_only_results_validate_the_jobs_rows_under_current_serial_rules(
        self, client, django_user_model, librenms_server
    ):
        from core.choices import JobStatusChoices
        from core.models import Job

        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        user = _create_user(django_user_model, "versioned-job-results")
        client.force_login(user)
        rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1")
        holder = make_device("job-serial-holder", serial="JOB-SERIAL-41")

        def run_search(*ids):
            _register_devices(
                librenms_server, [{**_device(device_id), "serial": f"SN: JOB-SERIAL-{device_id}"} for device_id in ids]
            )
            job = Job.objects.create(name="Serial rule search", user=user, job_id=uuid4(), data={})
            FilterDevicesJob.handle(
                job=job,
                filters={"hostname": "edge"},
                vc_detection_enabled=False,
                clear_cache=True,
                show_disabled=False,
                server_key=SERVER_KEY,
            )
            job.refresh_from_db()
            assert job.status == JobStatusChoices.STATUS_COMPLETED, job.error
            return job

        def open_results(job):
            response = client.get(_import_url(), {"job_id": job.pk})
            assert response.status_code == 200
            return response

        first = run_search(41, 42)
        before = {row["device_id"]: row["_validation"] for row in open_results(first).context["table"].data}
        assert sorted(before) == [41, 42]
        assert before[41]["existing_device"] is None

        NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern=r"^SN:\s*(.+)$")
        second = run_search(42, 43)
        assert sorted(row["device_id"] for row in open_results(second).context["table"].data) == [42, 43]

        response = open_results(first)

        after = {row["device_id"]: row["_validation"] for row in response.context["table"].data}
        assert sorted(after) == [41, 42]
        assert after[41]["existing_device"] == holder
        assert after[41]["existing_match_type"] == "serial"
        assert message_texts(response.wsgi_request, "warning") == []

    @pytest.mark.django_db
    @pytest.mark.parametrize("entry", ["absent", "unreadable"])
    @pytest.mark.parametrize("status", ["completed", "running", "errored"])
    @pytest.mark.parametrize("page", ["bare", "redirect"])
    def test_a_job_page_without_job_rows_shows_the_search_of_its_url(
        self,
        client,
        django_user_model,
        librenms_server,
        monkeypatch,
        page,
        status,
        entry,
    ):
        """
        A job whose rows the page cannot read (expired, still running, or failed) shows no job rows.

        The bare job URL says that the results expired. The URL that the job poller opens holds the search
        filters, so the page runs that search, as without a job.
        """
        from core.models import Job
        from django.core.cache import caches
        from redis.exceptions import RedisError

        from netbox_librenms_plugin.import_utils import cache as import_cache
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts
        from netbox_librenms_plugin.views.imports.list import JOB_RESULTS_EXPIRED

        requests = _register_devices(librenms_server, [_device(4901)])
        user = _create_user(django_user_model, f"unread-job-results-{page}-{status}-{entry}")
        client.force_login(user)
        job = Job.objects.create(
            name="Unread import search",
            user=user,
            job_id=uuid4(),
            status=status,
            data=_job_data(),
        )
        if entry == "unreadable":
            import_cache.store_filter_job_rows(job.pk, [_device(4999)], {}, import_cache.fetch_time(), 300)
            backend = caches["default"]
            read = backend.get

            def job_entry_read_fails(key, *args, **kwargs):
                if key == import_cache.get_filter_job_rows_cache_key(job.pk):
                    raise RedisError("cache read timed out")
                return read(key, *args, **kwargs)

            # Redis is the external boundary: only the read of the job entry fails, and that read is a miss.
            monkeypatch.setattr(backend, "get", job_entry_read_fails)

        params = {"job_id": job.pk}
        if page == "redirect":
            # The URL search differs from the job search, so the page shows the search of its URL.
            params.update(_search_params(librenms_hostname="url-edge", clear_cache="on", use_background_job="on"))

        response = client.get(_import_url(), params)

        assert response.status_code == 200
        if page == "bare":
            assert message_texts(response.wsgi_request, "warning") == [JOB_RESULTS_EXPIRED]
            assert list(response.context["table"].data) == []
            assert requests == []
        else:
            assert message_texts(response.wsgi_request, "warning") == []
            assert [row["device_id"] for row in response.context["table"].data] == [4901]
            assert requests
            assert all(seen["query"].get("query") == ["url-edge"] for seen in requests)
            # A filter link of this page searches in the request: it cannot open the job when the job finishes.
            links = re.findall(
                r'<a href="(\?[^"]*)" class="badge rounded-pill text-bg-primary', response.content.decode()
            )
            assert links
            for link in links:
                query = parse_qs(unescape(link)[1:])
                assert "job_id" not in query and "use_background_job" not in query
                assert query["server_key"] == [SERVER_KEY]

    @pytest.mark.django_db
    def test_a_background_search_queues_the_cleaned_filter_values(
        self, client, django_user_model, librenms_server, django_capture_on_commit_callbacks
    ):
        """The form trims a filter value, so the job searches the same value as a search in the request."""
        from unittest.mock import patch

        from core.models import Job
        from django_rq import get_queue

        requests = _register_devices(librenms_server, [_device(4906)])
        client.force_login(_create_user(django_user_model, "background-cleaned-filters"))

        with (
            patch("netbox_librenms_plugin.views.imports.list.get_workers_for_queue", return_value=1),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.get(
                _import_url(), _search_params(librenms_hostname="  edge  ", use_background_job="1", clear_cache="on")
            )

        assert response.json()["use_polling"] is True
        job = Job.objects.get()
        queued = get_queue("default").fetch_job(str(job.job_id))
        assert queued.kwargs["filters"] == {"hostname": "edge"}
        assert requests and all(seen["query"].get("query") == ["edge"] for seen in requests)
        queued.delete()

    @pytest.mark.django_db
    @pytest.mark.parametrize("job", [False, True], ids=["search", "expired-job"])
    @pytest.mark.parametrize("only_location", [False, True], ids=["with-hostname", "location-only"])
    def test_an_invalid_filter_form_searches_nothing(
        self, client, django_user_model, librenms_server, job, only_location
    ):
        """A location that LibreNMS no longer lists makes the form invalid; the page must not search without it."""
        from core.models import Job

        requests = _register_devices(librenms_server, [_device(4907)])
        user = _create_user(django_user_model, f"invalid-filter-form-{job}-{only_location}")
        client.force_login(user)
        params = _search_params(librenms_location="gone-location")
        if only_location:
            # The form also misses its one required filter, so it has a form-wide error too.
            del params["librenms_hostname"]
        if job:
            expired = Job.objects.create(
                name="Expired import search", user=user, job_id=uuid4(), status="completed", data=_job_data()
            )
            params["job_id"] = expired.pk

        response = client.get(_import_url(), params)

        assert response.status_code == 200
        (location_error,) = response.context["filter_form"].errors["librenms_location"]
        # The page shows the field error in the open filter panel, so the user sees why it ran no search.
        assert response.context["show_filter_warning"] is True
        assert location_error in response.context["filter_warning"]
        assert escape(location_error) in response.content.decode()
        assert re.search(r'class="collapse show" id="filter-collapse"', response.content.decode())
        assert re.search(r'aria-expanded="true" aria-controls="filter-collapse"', response.content.decode())
        assert list(response.context["table"].data) == []
        assert requests == []

    @pytest.mark.django_db
    def test_a_job_page_of_an_unusable_server_runs_no_search(self, client, django_user_model, librenms_server):
        """The job server is gone: the page names the problem and its filter links keep the job, not the default."""
        requests = _register_devices(librenms_server, [_device(4905)])
        user = _create_user(django_user_model, "job-page-unusable-server")
        client.force_login(user)
        job = _stored_job(user, 4905, server_key="retired")
        params = _search_params(show_disabled="on")
        del params["server_key"]

        response = client.get(_import_url(), {**params, "job_id": job.pk})

        assert response.status_code == 200
        assert response.context["server_selection_error"]
        assert list(response.context["table"].data) == []
        assert requests == []
        links = re.findall(r'<a href="(\?[^"]*)" class="badge rounded-pill text-bg-primary', response.content.decode())
        assert links
        assert all(parse_qs(unescape(link)[1:]).get("job_id") == [str(job.pk)] for link in links)

    @pytest.mark.django_db
    def test_an_expired_job_of_an_unusable_server_runs_the_search_of_its_url(
        self, client, django_user_model, librenms_server
    ):
        """The job server is gone and the job rows expired: the job decides nothing, so the URL server searches."""
        from core.models import Job

        requests = _register_devices(librenms_server, [_device(4908)])
        user = _create_user(django_user_model, "expired-job-unusable-server")
        client.force_login(user)
        job = Job.objects.create(
            name="Expired import search",
            user=user,
            job_id=uuid4(),
            status="completed",
            data=_job_data(server_key="gone"),
        )

        response = client.get(_import_url(), {**_search_params(), "job_id": job.pk})

        assert response.status_code == 200
        assert response.context["server_selection_error"] is None
        assert response.context["server_key"] == SERVER_KEY
        assert [row["device_id"] for row in response.context["table"].data] == [4908]
        assert requests

    @pytest.mark.django_db
    def test_a_filter_removal_link_of_a_job_page_starts_a_new_search(self, client, django_user_model, librenms_server):
        """The applied-filter links of a job page start a search of the job server in the request, not the job."""
        requests = _register_devices(librenms_server, [_device(4903)])
        user = _create_user(django_user_model, "job-page-filter-links")
        client.force_login(user)
        job = _completed_filter_job(user)
        assert len(requests) == 1
        # LibreNMS now lists one more device; only a new search shows it.
        _register_devices(librenms_server, [_device(4903), _device(4904)], requests)

        # A job URL without server_key: the job decides the server.
        params = _search_params(show_disabled="on", clear_cache="on", use_background_job="on")
        del params["server_key"]
        page = client.get(_import_url(), {**params, "job_id": job.pk})

        links = [
            unescape(link)
            for link in re.findall(
                r'<a href="(\?[^"]*)" class="badge rounded-pill text-bg-primary', page.content.decode()
            )
        ]
        (removal,) = [link for link in links if "show_disabled" not in parse_qs(link[1:])]
        for link in links:
            query = parse_qs(link[1:])
            # A link searches the server of the job in the request: no job pk, no job poller.
            assert "job_id" not in query and "use_background_job" not in query
            assert query["server_key"] == [SERVER_KEY]
        assert len(requests) == 1

        searched = client.get(_import_url() + removal)

        assert searched.status_code == 200
        assert sorted(row["device_id"] for row in searched.context["table"].data) == [4903, 4904]
        # The new search reads LibreNMS again (its count and its list), as Clear cache asks.
        assert len(requests) > 1

    @pytest.mark.django_db
    def test_a_job_page_keeps_the_vc_detection_setting_of_its_job(self, client, django_user_model, librenms_server):
        """The URL of a job page cannot change the VC detection setting that validated the job's rows."""
        _register_devices(librenms_server, [_device(4902)])
        user = _create_user(django_user_model, "job-page-vc-setting")
        client.force_login(user)
        job = _stored_job(user, 4902, vc_detection_enabled=True)

        response = client.get(_import_url(), {**_search_params(enable_vc_detection="0"), "job_id": job.pk})

        assert response.status_code == 200
        assert [row["device_id"] for row in response.context["table"].data] == [4902]
        assert response.context["vc_detection_enabled"] is True

    @pytest.mark.django_db
    def test_invalid_job_identifier_does_not_break_the_import_page(
        self,
        client,
        django_user_model,
        librenms_server,
    ):
        user = _create_user(django_user_model, "invalid-job-id")
        client.force_login(user)

        response = client.get(_import_url(), {"job_id": "not-an-integer"})

        assert response.status_code == 200
        assert response.context["filters_submitted"] is False
        assert list(response.context["table"].data) == []
