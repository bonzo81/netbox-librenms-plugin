"""Integration coverage for import decisions and NetBox background jobs."""

import pickle
import re
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from django.http import QueryDict
from django.urls import reverse

from netbox_librenms_plugin.tests.conftest import make_cluster, make_device, make_superuser
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server
from netbox_librenms_plugin.tests.view_test_helpers import grant as grant_view_permission
from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms, queued_request

SERVER_KEY = "default"


def _configure_server(settings, server):
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    plugin_config["netbox_librenms_plugin"]["servers"] = {
        SERVER_KEY: {
            "display_name": "Background job test server",
            "librenms_url": server.url,
            "api_token": "test-token",
            "cache_timeout": 300,
            "verify_ssl": False,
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
        yield server


def _device_payload(device_id, hostname=None, **overrides):
    name = hostname or f"background-{device_id}.example.test"
    payload = {
        "device_id": device_id,
        "hostname": name,
        "sysName": name,
        "hardware": "TestDT",
        "serial": "-",
        "os": "linux",
        "ip": f"198.18.40.{device_id % 250 + 1}",
        "version": "1.0",
        "location": "TestSite",
        "type": "network",
        "status": 1,
        "disabled": 0,
    }
    payload.update(overrides)
    return payload


def _serve(server, rows):
    """Answer the ID of each row in *rows* with that row."""
    for device_id, row in rows.items():
        server.register(f"/api/v0/devices/{device_id}", {"status": "ok", "devices": [row]})


def _job(user, tag):
    from core.models import Job

    return Job.objects.create(
        name=f"Background integration {tag}",
        user=user,
        job_id=uuid4(),
        data={},
    )


def _import_user(tag, *, devices=True, vms=True):
    from dcim.models import Device
    from virtualization.models import Cluster, VirtualMachine

    permissions = []
    if devices:
        permissions.extend([("add", Device), ("change", Device)])
    if vms:
        permissions.extend([("add", VirtualMachine), ("view", Cluster)])
    return make_user_with_perms(f"background-import-{tag}", permissions)


@pytest.mark.django_db
class TestShouldUseBackgroundJob:
    @staticmethod
    def _view(user, data=None, *, cleaned_data=None):
        from django.test import RequestFactory

        from netbox_librenms_plugin.forms import LibreNMSImportFilterForm
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        request = RequestFactory().get("/", data or {})
        request.user = user
        view = LibreNMSImportView()
        view.setup(request)
        if cleaned_data is None:
            form = LibreNMSImportFilterForm(request.GET, librenms_api=None)
            assert form.is_valid(), form.errors
            cleaned_data = form.cleaned_data
        view._filter_form_data = cleaned_data
        return view

    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            ({"use_background_job": "on"}, True),
            ({"use_background_job": ""}, False),
            ({}, True),
        ],
    )
    def test_superuser_decision_comes_from_the_real_bound_form(self, data, expected):
        view = self._view(make_superuser(f"background-choice-{expected}-{len(data)}"), data)

        assert view.should_use_background_job() is expected

    def test_missing_cleaned_field_uses_the_superuser_default(self):
        view = self._view(
            make_superuser("background-missing-cleaned-field"),
            cleaned_data={"some_other_field": "value"},
        )

        assert view.should_use_background_job() is True

    def test_non_superuser_cannot_select_background_mode(self, django_user_model):
        user = django_user_model.objects.create_user(username="background-non-superuser")
        view = self._view(user, {"use_background_job": "on"})

        assert view.should_use_background_job() is False

    def test_querydict_unchecked_checkbox_remains_false(self):
        data = QueryDict("use_background_job=")
        view = self._view(make_superuser("background-querydict-unchecked"), data)

        assert view.should_use_background_job() is False


@pytest.mark.django_db
class TestFilterDevicesJob:
    def test_real_filter_run_persists_every_enabled_row_and_its_options(self, librenms_server):
        """The results page applies exclude_existing, so the job keeps the linked row too."""
        from netbox_librenms_plugin.import_utils.cache import filter_job_rows
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        existing = make_device("background-existing", librenms_cf={SERVER_KEY: 6301})
        visible = _device_payload(
            6303,
            hostname="visible-host.example.test",
            sysName="visible-system.example.test",
            hardware=existing.device_type.model,
            location=existing.site.name,
        )
        librenms_server.register(
            "/api/v0/devices",
            {
                "status": "ok",
                "devices": [
                    _device_payload(
                        6301,
                        hostname=existing.name,
                        hardware=existing.device_type.model,
                        location=existing.site.name,
                    ),
                    _device_payload(
                        6302,
                        hostname="background-disabled",
                        disabled=1,
                        hardware=existing.device_type.model,
                        location=existing.site.name,
                    ),
                    visible,
                ],
            },
        )
        job = _job(make_superuser("background-filter-owner"), "filter-options")

        FilterDevicesJob(job).run(
            filters={"hostname": ""},
            vc_detection_enabled=False,
            clear_cache=True,
            show_disabled=False,
            exclude_existing=True,
            server_key=SERVER_KEY,
            use_sysname=False,
            strip_domain=True,
        )

        job.refresh_from_db()
        assert [row["device_id"] for row in filter_job_rows(job.pk)["devices"]] == [6301, 6303]
        assert job.data == {
            "total_processed": 2,
            "filters": {"hostname": ""},
            "server_key": SERVER_KEY,
            "vc_detection_enabled": False,
            "exclude_existing": True,
            "use_sysname": False,
            "strip_domain": True,
        }

    def test_empty_live_result_persists_a_completed_empty_job(self, librenms_server):
        from netbox_librenms_plugin.import_utils.cache import filter_job_rows
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        librenms_server.register("/api/v0/devices", {"status": "ok", "devices": []})
        job = _job(make_superuser("background-empty-filter-owner"), "empty-filter")

        FilterDevicesJob(job).run(
            filters={},
            vc_detection_enabled=False,
            clear_cache=False,
            show_disabled=True,
            server_key=SERVER_KEY,
        )

        job.refresh_from_db()
        assert filter_job_rows(job.pk)["devices"] == []
        assert job.data["total_processed"] == 0

    def test_job_rejects_a_server_key_removed_after_enqueue(self, settings, librenms_server):
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        plugin_config = deepcopy(settings.PLUGINS_CONFIG)
        plugin_config["netbox_librenms_plugin"]["servers"] = {}
        settings.PLUGINS_CONFIG = plugin_config
        job = _job(make_superuser("background-stale-filter-owner"), "stale-filter")

        with pytest.raises(ValueError, match="configured LibreNMS server"):
            FilterDevicesJob(job).run(
                filters={},
                vc_detection_enabled=False,
                clear_cache=True,
                show_disabled=False,
                server_key=SERVER_KEY,
            )

    @pytest.mark.parametrize("page", ["bare", "redirect"])
    def test_job_results_page_claims_no_countdown_that_outlives_its_rows(self, client, librenms_server, page):
        """A job reuses a 60-second list read 30 seconds ago, and the timeout is now 300: no countdown of 270."""
        from core.models import Job
        from django.core.cache import cache
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_search_cache_key, store_device_rows
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        row = _device_payload(6311)
        read_at = fetch_time() - 30
        # The read of the list stored its raw rows.
        store_device_rows([row], read_at, SERVER_KEY, 60)
        cache.set(
            get_import_search_cache_key(SERVER_KEY, {}, {}),
            {"devices": [row], "fetched_at": read_at, "timeout": 60},
            timeout=30,
        )
        job = _job(make_superuser("background-countdown-owner"), "countdown")
        FilterDevicesJob(job).run(
            filters={}, vc_detection_enabled=False, clear_cache=False, show_disabled=True, server_key=SERVER_KEY
        )
        Job.objects.filter(pk=job.pk).update(status="completed")
        client.force_login(job.user)

        params = {"job_id": job.pk}
        if page == "redirect":
            # The job poller opens the page with the search form fields, so the page renders the countdown.
            params.update(apply_filters="1", server_key=SERVER_KEY)

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), params)

        assert response.status_code == 200
        body = response.content.decode()
        assert [found["device_id"] for found in response.context["table"].data] == [6311]
        # The countdown ends with the 60-second list read of the job, not with the current timeout.
        read_time = datetime.fromtimestamp(read_at, timezone.utc).isoformat()
        assert response.context["cache_timestamp"] == read_time
        assert response.context["cache_timeout"] == 60
        countdown = re.search(
            r'id="cache-info-display"\s+data-cache-timestamp="([^"]*)" data-cache-timeout="(\d+)"', body
        )
        assert (countdown.groups() if countdown else None) == ((read_time, "60") if page == "redirect" else None)

    @pytest.mark.parametrize("page", ["bare", "redirect"])
    @pytest.mark.parametrize("change", ["newer-read", "forgotten"])
    def test_job_results_page_shows_exactly_the_rows_of_the_job(self, client, librenms_server, change, page):
        """
        A later search replaces or deletes the shared raw row of a job device; the page shows the job's own rows.

        The browser opens the page with the filters of the search, Clear cache included; the page reads no list.
        """
        from core.choices import JobStatusChoices

        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
        from netbox_librenms_plugin.import_utils.cache import cached_device_rows, forget_device_row
        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        found = [_device_payload(6331, hostname="edge-6331.example.test"), _device_payload(6332, hostname="edge-6332")]
        # LibreNMS can match a row that no Python filter matches (its own scopes and collation): the job keeps it.
        found.append(_device_payload(6333, hostname="core-6333", sysName="core-6333"))
        librenms_server.register("/api/v0/devices", {"status": "ok", "devices": found})
        job = _job(make_superuser(f"background-own-rows-{change}"), f"own-rows-{change}")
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
        if change == "newer-read":
            # LibreNMS disables and renames 6331; a search of another filter reads it, and the job filter fails on it.
            renamed = {**found[0], "hostname": "core-6331", "disabled": 1}
            librenms_server.register("/api/v0/devices", {"status": "ok", "devices": [renamed]})
            process_device_filters(
                LibreNMSAPI(server_key=SERVER_KEY),
                {"hardware": "TestDT"},
                vc_detection_enabled=False,
                clear_cache=True,
                show_disabled=True,
            )
            assert cached_device_rows([6331], SERVER_KEY)[6331]["hostname"] == "core-6331"
        else:
            forget_device_row(6331, SERVER_KEY)
        client.force_login(job.user)
        params = {"job_id": job.pk}
        if page == "redirect":
            # The query that the job poller opens: the search form fields and the job pk.
            params.update(librenms_hostname="edge", clear_cache="on", server_key=SERVER_KEY)
        list_reads = len([seen for seen in librenms_server.requests if seen["path"] == "/api/v0/devices"])

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), params)

        assert response.status_code == 200
        shown = {row["device_id"]: row["hostname"] for row in response.context["table"].data}
        assert shown == {6331: "edge-6331.example.test", 6332: "edge-6332", 6333: "core-6333"}
        assert len([seen for seen in librenms_server.requests if seen["path"] == "/api/v0/devices"]) == list_reads

    def test_the_job_entry_holds_only_the_raw_rows_of_its_own_job(self, librenms_server):
        """The entry of each job holds its own rows as raw rows: an int ID, the read time, and no validation."""
        from netbox_librenms_plugin.import_utils.cache import DEVICE_ROW_FETCHED_AT, filter_job_rows
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        user = make_superuser("background-entry-owner")
        jobs = {}
        for hostname, device_id in (("edge", 6341), ("core", 6342)):
            librenms_server.register(
                "/api/v0/devices",
                {"status": "ok", "devices": [_device_payload(device_id, hostname=f"{hostname}-{device_id}")]},
            )
            jobs[device_id] = _job(user, f"entry-{hostname}")
            FilterDevicesJob(jobs[device_id]).run(
                filters={"hostname": hostname},
                vc_detection_enabled=False,
                clear_cache=True,
                show_disabled=True,
                server_key=SERVER_KEY,
            )

        for device_id, job in jobs.items():
            (row,) = filter_job_rows(job.pk)["devices"]
            assert row["device_id"] == device_id
            assert isinstance(row[DEVICE_ROW_FETCHED_AT], float)
            assert "_validation" not in row

    @pytest.mark.parametrize(("read_age", "stored"), [(290, True), (310, False)], ids=["live", "elapsed"])
    def test_the_job_entry_expires_with_the_list_read_of_the_job(self, librenms_server, monkeypatch, read_age, stored):
        """A job uses a list read with 300 seconds of lifetime: the entry lives for the rest, or is not stored."""
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils import filters
        from netbox_librenms_plugin.import_utils.cache import (
            DEVICE_ROW_FETCHED_AT,
            fetch_time,
            filter_job_rows,
            get_filter_job_rows_cache_key,
            get_import_search_cache_key,
        )
        from netbox_librenms_plugin.jobs import FILTER_JOB_ROWS_EXPIRED, FilterDevicesJob

        row = _device_payload(6351)
        read_at = fetch_time() - read_age
        cache.set(
            get_import_search_cache_key(SERVER_KEY, {}, {}),
            {"devices": [row], "fetched_at": read_at, "timeout": 300},
            timeout=60,
        )
        if not stored:
            # A cached list without lifetime is read again; only a read that outlasts its lifetime stores no entry.
            librenms_server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
            monkeypatch.setattr(f"{filters.__name__}.fetch_time", lambda: read_at)
        job = _job(make_superuser(f"background-entry-expiry-{read_age}"), f"entry-expiry-{read_age}")

        FilterDevicesJob(job).run(
            filters={}, vc_detection_enabled=False, clear_cache=False, show_disabled=True, server_key=SERVER_KEY
        )

        if stored:
            entry = filter_job_rows(job.pk)
            assert [found["device_id"] for found in entry["devices"]] == [6351]
            # Each row keeps the time of the list read that the job used, not the time of the store.
            assert entry["fetched_at"] == entry["devices"][0][DEVICE_ROW_FETCHED_AT] == read_at
            # The entry lives exactly as long as the rest of the list read; Redis counts whole seconds.
            remaining = 300 - (fetch_time() - read_at)
            assert remaining - 1 <= cache.ttl(get_filter_job_rows_cache_key(job.pk)) <= remaining + 1
        else:
            assert "/api/v0/devices" in [request["path"] for request in librenms_server.requests]
            assert filter_job_rows(job.pk) is None
        # The job log tells that the job stored no results, so the expired results page is no surprise.
        assert (FILTER_JOB_ROWS_EXPIRED in [entry["message"] for entry in job.log_entries]) is (not stored)

    def test_the_job_page_matches_the_chassis_model_that_the_job_read(self, client, librenms_server):
        """A row whose hardware matches no DeviceType matches by the job's chassis read; the page reads no inventory."""
        from core.models import Job
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.models import DeviceTypeMapping

        manufacturer = Manufacturer.objects.create(name="Background chassis", slug="background-chassis")
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model="CHASSIS-6361", slug="chassis-6361")
        DeviceTypeMapping.objects.create(librenms_hardware="CHASSIS-6361", netbox_device_type=device_type)
        librenms_server.register(
            "/api/v0/devices", {"status": "ok", "devices": [_device_payload(6361, hardware="UNMAPPED-HW-6361")]}
        )
        librenms_server.register(
            "/api/v0/inventory/6361",
            {"status": "ok", "inventory": [{"entPhysicalClass": "chassis", "entPhysicalName": "CHASSIS-6361"}]},
        )
        job = _job(make_superuser("background-chassis-owner"), "chassis")
        FilterDevicesJob(job).run(
            filters={}, vc_detection_enabled=False, clear_cache=True, show_disabled=True, server_key=SERVER_KEY
        )
        Job.objects.filter(pk=job.pk).update(status="completed")
        assert any(seen["path"] == "/api/v0/inventory/6361" for seen in librenms_server.requests)
        librenms_server.requests.clear()
        client.force_login(job.user)

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), {"job_id": job.pk})

        assert response.status_code == 200
        (shown,) = response.context["table"].data
        assert (
            shown["_validation"]["device_type"]["device_type"],
            shown["_validation"]["device_type"]["match_type"],
        ) == (
            device_type,
            "chassis",
        )
        assert [seen["path"] for seen in librenms_server.requests if seen["path"].startswith("/api/v0/inventory")] == []

    @pytest.mark.parametrize("cached", [True, False], ids=["cached", "left-the-cache"])
    def test_the_job_page_starts_no_stack_detection(self, client, librenms_server, cached):
        """The page shows the stack that the job read; after a serial rule edit, it asks for a new search."""
        from core.models import Job

        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.models import NormalizationRule

        librenms_server.register("/api/v0/devices", {"status": "ok", "devices": [_device_payload(6371)]})
        chassis = [
            {"entPhysicalIndex": index, "entPhysicalClass": "chassis", "entPhysicalParentRelPos": index}
            | {"entPhysicalSerialNum": f"STACK-637{index}", "entPhysicalContainedIn": 9}
            for index in (1, 2)
        ]
        librenms_server.vc_inventory_callable(
            6371, [{"entPhysicalIndex": 9, "entPhysicalClass": "stack"}], {9: chassis}
        )
        job = _job(make_superuser("background-stack-owner"), "stack")
        FilterDevicesJob(job).run(
            filters={}, vc_detection_enabled=True, clear_cache=True, show_disabled=True, server_key=SERVER_KEY
        )
        Job.objects.filter(pk=job.pk).update(status="completed")
        if not cached:
            NormalizationRule.objects.create(scope="serial", match_pattern="^NEW(.+)$", replacement=r"\1")
        librenms_server.requests.clear()
        client.force_login(job.user)

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), {"job_id": job.pk})

        assert response.status_code == 200
        (shown,) = response.context["table"].data
        stack = shown["_validation"]["virtual_chassis"]
        assert (stack["is_stack"], stack["member_count"], stack["detection_failed"]) == (
            (True, 2, False) if cached else (False, 0, True)
        )
        assert shown["_validation"]["can_import"] is False or cached
        assert [
            seen["query"]
            for seen in librenms_server.requests
            if seen["path"].startswith("/api/v0/inventory") and "entPhysicalContainedIn" in seen["query"]
        ] == []

    def test_the_job_page_reads_the_chassis_model_that_the_job_did_not_read(self, client, librenms_server):
        """The job matched the row by its hardware; the mapping is then deleted, so the page needs the chassis model."""
        from core.models import Job
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.models import DeviceTypeMapping

        manufacturer = Manufacturer.objects.create(name="Background unread chassis", slug="background-unread-chassis")
        hardware_type = DeviceType.objects.create(manufacturer=manufacturer, model="HW-6362", slug="hw-6362")
        chassis_type = DeviceType.objects.create(manufacturer=manufacturer, model="CHASSIS-6362", slug="chassis-6362")
        hardware_mapping = DeviceTypeMapping.objects.create(
            librenms_hardware="MAPPED-HW-6362", netbox_device_type=hardware_type
        )
        DeviceTypeMapping.objects.create(librenms_hardware="CHASSIS-6362", netbox_device_type=chassis_type)
        librenms_server.register(
            "/api/v0/devices", {"status": "ok", "devices": [_device_payload(6362, hardware="MAPPED-HW-6362")]}
        )
        librenms_server.register(
            "/api/v0/inventory/6362",
            {"status": "ok", "inventory": [{"entPhysicalClass": "chassis", "entPhysicalName": "CHASSIS-6362"}]},
        )
        job = _job(make_superuser("background-unread-chassis-owner"), "unread-chassis")
        FilterDevicesJob(job).run(
            filters={}, vc_detection_enabled=False, clear_cache=True, show_disabled=True, server_key=SERVER_KEY
        )
        Job.objects.filter(pk=job.pk).update(status="completed")
        assert not any(seen["path"].startswith("/api/v0/inventory") for seen in librenms_server.requests)
        hardware_mapping.delete()
        client.force_login(job.user)

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), {"job_id": job.pk})

        assert response.status_code == 200
        (shown,) = response.context["table"].data
        assert (
            shown["_validation"]["device_type"]["device_type"],
            shown["_validation"]["device_type"]["match_type"],
        ) == (
            chassis_type,
            "chassis",
        )

    def test_the_job_page_reads_a_chassis_model_again_after_a_failed_job_read(self, client, librenms_server):
        """LibreNMS fails the chassis read of the job; the page must read it again, not use it as an empty inventory."""
        from core.models import Job
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.models import DeviceTypeMapping

        manufacturer = Manufacturer.objects.create(name="Background failed chassis", slug="background-failed-chassis")
        chassis_type = DeviceType.objects.create(manufacturer=manufacturer, model="CHASSIS-6363", slug="chassis-6363")
        DeviceTypeMapping.objects.create(librenms_hardware="CHASSIS-6363", netbox_device_type=chassis_type)
        librenms_server.register(
            "/api/v0/devices", {"status": "ok", "devices": [_device_payload(6363, hardware="UNMAPPED-HW-6363")]}
        )
        for path in ("/api/v0/inventory/6363", "/api/v0/inventory/6363/all"):
            librenms_server.register(path, {"status": "error", "message": "down"}, status=500)
        job = _job(make_superuser("background-failed-chassis-owner"), "failed-chassis")
        FilterDevicesJob(job).run(
            filters={}, vc_detection_enabled=False, clear_cache=True, show_disabled=True, server_key=SERVER_KEY
        )
        Job.objects.filter(pk=job.pk).update(status="completed")
        assert any(seen["path"] == "/api/v0/inventory/6363" for seen in librenms_server.requests)
        librenms_server.register(
            "/api/v0/inventory/6363",
            {"status": "ok", "inventory": [{"entPhysicalClass": "chassis", "entPhysicalName": "CHASSIS-6363"}]},
        )
        client.force_login(job.user)

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), {"job_id": job.pk})

        assert response.status_code == 200
        (shown,) = response.context["table"].data
        assert (
            shown["_validation"]["device_type"]["device_type"],
            shown["_validation"]["device_type"]["match_type"],
        ) == (
            chassis_type,
            "chassis",
        )

    def test_the_job_page_keeps_an_inventory_that_librenms_reports_as_missing(self, client, librenms_server):
        """LibreNMS answers 404 for a listed device without inventory; the job keeps no chassis text, not a failure."""
        from core.models import Job

        from netbox_librenms_plugin.jobs import FilterDevicesJob

        librenms_server.register(
            "/api/v0/devices", {"status": "ok", "devices": [_device_payload(6364, hardware="UNMAPPED-HW-6364")]}
        )
        for path in ("/api/v0/inventory/6364", "/api/v0/inventory/6364/all"):
            librenms_server.register(path, {"status": "error", "message": "No inventory found"}, status=404)
        job = _job(make_superuser("background-missing-chassis-owner"), "missing-chassis")
        FilterDevicesJob(job).run(
            filters={}, vc_detection_enabled=False, clear_cache=True, show_disabled=True, server_key=SERVER_KEY
        )
        Job.objects.filter(pk=job.pk).update(status="completed")
        assert any(seen["path"] == "/api/v0/inventory/6364" for seen in librenms_server.requests)
        reads_of_the_job = len(librenms_server.requests)
        client.force_login(job.user)

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), {"job_id": job.pk})

        assert response.status_code == 200
        (shown,) = response.context["table"].data
        assert shown["device_id"] == 6364
        page_paths = [seen["path"] for seen in librenms_server.requests[reads_of_the_job:]]
        assert not any(path.startswith("/api/v0/inventory/6364") for path in page_paths), page_paths

    def test_meta_name_is_stable(self):
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        assert FilterDevicesJob.Meta.name == "LibreNMS Device Filter"


FLUSHED_EVENTS = []


def record_events(events):
    """An ``EVENTS_PIPELINE`` entry that keeps each flushed event."""
    FLUSHED_EVENTS.extend((event["object_type"].model, event["object_id"], event["event_type"]) for event in events)


@pytest.fixture
def event_recorder(settings):
    FLUSHED_EVENTS.clear()
    settings.EVENTS_PIPELINE = [*settings.EVENTS_PIPELINE, f"{__name__}.record_events"]
    yield FLUSHED_EVENTS
    FLUSHED_EVENTS.clear()


class _RecordingQueue:
    """Stands in for the Redis-backed RQ queue: it pickles each call and keeps it for the test to run."""

    def __init__(self):
        self.calls = []

    def enqueue(self, func, *, job_id, **kwargs):
        self.calls.append(pickle.loads(pickle.dumps((func, job_id, kwargs))))


def _post_import(client, librenms_server, tag, device_id, *, background):
    from dcim.models import DeviceRole

    make_device(f"{tag}-infra")  # seeds the shared site, device type and role
    role = DeviceRole.objects.get(slug="test-role")
    name = f"{tag}.example.test"
    librenms_server.register(
        f"/api/v0/devices/{device_id}",
        {"status": "ok", "devices": [_device_payload(device_id, hostname=name)]},
    )
    user = make_superuser(f"{tag}-importer")
    client.force_login(user)
    data = {"select": [str(device_id)], "server_key": SERVER_KEY, f"role_{device_id}": str(role.pk)}
    if background:
        data["use_background_job"] = "on"
    response = client.post(reverse("plugins:netbox_librenms_plugin:bulk_import_devices"), data)
    assert response.status_code == 302, response.content
    return name, user


def _logged_and_evented_change(name, user, events):
    from core.models import ObjectChange
    from dcim.models import Device
    from django.contrib.contenttypes.models import ContentType

    device = Device.objects.get(name=name)
    changes = ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(Device), changed_object_id=device.pk
    )
    assert [(change.action, change.user_id) for change in changes] == [("create", user.pk)]
    assert ("device", device.pk, "object_created") in events, events
    return changes.get()


@pytest.mark.django_db
class TestQueuedImportRunsAsTheQueuedRequest:
    """
    An import writes the NetBox change log and event queue on both paths.

    The background path enqueues ``ImportDevicesJob`` through NetBox's real ``Job.enqueue``. A fake RQ
    queue pickles the call as RQ does. The test then runs it outside any request, as an RQ worker does.
    """

    @staticmethod
    def _queue_import(client, librenms_server, monkeypatch, capture_on_commit, tag, device_id):
        import django_rq
        from dcim.models import Device
        from netbox.context import current_request

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        queue, real_get_queue = _RecordingQueue(), django_rq.get_queue
        monkeypatch.setattr("utilities.rqworker.get_workers_for_queue", lambda name: 1)
        monkeypatch.setattr(django_rq, "get_queue", lambda *args, **kwargs: queue)
        with capture_on_commit(execute=True):
            name, user = _post_import(client, librenms_server, tag, device_id, background=True)
        monkeypatch.setattr(django_rq, "get_queue", real_get_queue)  # the job's cancellation check reads the real queue

        # Precondition: the view queued the job and did not import inline.
        assert not Device.objects.filter(name=name).exists()
        assert current_request.get() is None
        [kwargs] = [call[2] for call in queue.calls if call[0] == ImportDevicesJob.handle]
        return name, user, kwargs

    def test_a_synchronous_import_writes_the_change_log(self, client, librenms_server, event_recorder):
        name, user = _post_import(client, librenms_server, "changelog-sync", 6601, background=False)

        change = _logged_and_evented_change(name, user, event_recorder)
        assert change.request_id is not None

    def test_a_background_import_writes_the_change_log_of_the_queued_request(
        self, client, librenms_server, event_recorder, monkeypatch, django_capture_on_commit_callbacks
    ):
        from core.choices import JobStatusChoices
        from core.models import Job
        from netbox.context import current_request

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        name, user, kwargs = self._queue_import(
            client, librenms_server, monkeypatch, django_capture_on_commit_callbacks, "changelog-job", 6602
        )

        ImportDevicesJob.handle(**kwargs)

        job = Job.objects.get(pk=kwargs["job"].pk)
        assert job.status == JobStatusChoices.STATUS_COMPLETED, (job.status, job.error, job.log_entries)
        assert job.data["success_count"] == 1, job.data
        change = _logged_and_evented_change(name, user, event_recorder)
        assert change.user_id == job.user_id
        assert change.request_id == kwargs["request"].id
        assert current_request.get() is None

    @pytest.mark.parametrize(
        ("revoked_field", "error"),
        [
            pytest.param("is_superuser", "dcim.add_device", id="demoted"),
            pytest.param("is_active", "no longer exists or is inactive", id="deactivated"),
        ],
    )
    def test_a_background_import_checks_the_user_as_stored_when_it_runs(
        self, client, librenms_server, monkeypatch, django_capture_on_commit_callbacks, revoked_field, error
    ):
        """The queued payload holds a copy of the user from the enqueue time; the job must not trust it."""
        from core.choices import JobStatusChoices
        from core.models import Job
        from dcim.models import Device
        from netbox.context import current_request

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        name, user, kwargs = self._queue_import(
            client, librenms_server, monkeypatch, django_capture_on_commit_callbacks, f"revoked-{revoked_field}", 6603
        )
        setattr(user, revoked_field, False)
        user.save(update_fields=[revoked_field])

        ImportDevicesJob.handle(**kwargs)

        job = Job.objects.get(pk=kwargs["job"].pk)
        assert job.status == JobStatusChoices.STATUS_ERRORED
        assert "PermissionDenied" in job.error and error in job.error, job.error
        assert not Device.objects.filter(name=name).exists()
        assert current_request.get() is None


@pytest.mark.django_db
class TestImportDevicesJob:
    def test_mixed_device_and_vm_batch_imports_real_objects_and_persists_ids(self, librenms_server):
        from dcim.models import Device, DeviceRole
        from virtualization.models import VirtualMachine

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        infrastructure = make_device("background-import-infrastructure")
        cluster = make_cluster("background-import-cluster")
        user = _import_user("mixed")
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": infrastructure.role_id})
        job = _job(user, "mixed-import")
        rows = {
            6401: _device_payload(
                6401,
                hostname="background-imported-device",
                hardware=infrastructure.device_type.model,
                location=infrastructure.site.name,
            ),
            6402: _device_payload(6402, hostname="background-imported-vm"),
        }
        _serve(librenms_server, rows)

        ImportDevicesJob(job).run(
            request=queued_request(job.user),
            import_plans=[
                {
                    "source_device_id": 6401,
                    "object_type": "device",
                    "role_id": infrastructure.role_id,
                    "rack_id": None,
                },
                {
                    "source_device_id": 6402,
                    "object_type": "virtualmachine",
                    "placement": {"method": "cluster", "cluster_id": cluster.pk},
                    "role_id": None,
                },
            ],
            server_key=SERVER_KEY,
            sync_options={"sync_interfaces": False, "sync_cables": False},
        )

        job.refresh_from_db()
        imported_device = Device.objects.get(name="background-imported-device")
        imported_vm = VirtualMachine.objects.get(name="background-imported-vm")
        assert job.data["imported_device_pks"] == [imported_device.pk]
        assert job.data["imported_vm_pks"] == [imported_vm.pk]
        assert job.data["imported_libre_device_ids"] == [6401]
        assert job.data["imported_libre_vm_ids"] == [6402]
        assert job.data["server_key"] == SERVER_KEY
        assert job.data["total"] == 2
        assert job.data["success_count"] == 2
        assert job.data["failed_count"] == 0
        assert job.data["skipped_count"] == 0
        assert job.data["errors"] == []
        assert job.data["completed"] is True

    def test_unresolved_row_is_skipped_while_a_checked_row_imports(self, librenms_server):
        from dcim.models import Device, DeviceRole

        from netbox_librenms_plugin.import_utils.bulk_import import LIBRENMS_ROW_UNREADABLE
        from netbox_librenms_plugin.jobs import ImportDevicesJob

        infrastructure = make_device("background-unresolved-infrastructure")
        user = _import_user("unresolved", vms=False)
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": infrastructure.role_id})
        job = _job(user, "unresolved-import")
        librenms_server.register("/api/v0/devices/6403", {"status": "error"}, status=404)
        rows = {
            6404: _device_payload(
                6404,
                hostname="background-checked-device",
                hardware=infrastructure.device_type.model,
                location=infrastructure.site.name,
            )
        }
        _serve(librenms_server, rows)
        ImportDevicesJob(job).run(
            request=queued_request(job.user),
            import_plans=[
                {
                    "source_device_id": device_id,
                    "object_type": "device",
                    "role_id": infrastructure.role_id,
                    "rack_id": None,
                }
                for device_id in (6403, 6404)
            ],
            server_key=SERVER_KEY,
        )

        job.refresh_from_db()
        assert Device.objects.filter(name="background-checked-device").exists()
        assert job.data["success_count"] == 1
        assert job.data["failed_count"] == 1
        assert job.data["errors"][0]["device_id"] == 6403
        assert job.data["errors"][0]["error"] == LIBRENMS_ROW_UNREADABLE

    def test_a_lone_row_whose_stack_read_failed_is_skipped_not_imported(self, librenms_server):
        """One row runs the same pre-check as many: an unreadable stack must not import VC-less."""
        from dcim.models import Device, DeviceRole

        from netbox_librenms_plugin.import_utils.virtual_chassis import get_virtual_chassis_data
        from netbox_librenms_plugin.import_utils.bulk_import import LIBRENMS_ROW_UNREADABLE
        from netbox_librenms_plugin.jobs import ImportDevicesJob
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        infrastructure = make_device("background-lone-stack-infrastructure")
        user = _import_user("lone-stack", vms=False)
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": infrastructure.role_id})
        job = _job(user, "lone-stack-import")
        rows = {
            6421: _device_payload(
                6421,
                hostname="background-unreadable-stack",
                hardware=infrastructure.device_type.model,
                location=infrastructure.site.name,
            )
        }
        _serve(librenms_server, rows)
        # A 500 is a failed read, unlike the 404 that means "this device holds no inventory".
        librenms_server.register("/api/v0/inventory/6421", {"status": "error"}, status=500)

        # Precondition: the row really is an unreadable stack candidate. Without this a fixture
        # that served the inventory would import the device and look like the gate simply failing.
        detection = get_virtual_chassis_data(LibreNMSAPI(server_key=SERVER_KEY), 6421)
        assert detection["detection_failed"] is True
        assert detection["is_stack"] is False

        ImportDevicesJob(job).run(
            request=queued_request(job.user),
            import_plans=[
                {
                    "source_device_id": 6421,
                    "object_type": "device",
                    "role_id": infrastructure.role_id,
                    "rack_id": None,
                }
            ],
            server_key=SERVER_KEY,
        )

        job.refresh_from_db()
        assert not Device.objects.filter(name="background-unreadable-stack").exists()
        assert job.data["success_count"] == 0
        assert job.data["errors"][0]["device_id"] == 6421
        assert job.data["errors"][0]["error"] == LIBRENMS_ROW_UNREADABLE

    @pytest.mark.parametrize("bad", ["\x00", "\ud800"], ids=["nul-byte", "lone-surrogate"])
    def test_a_member_serial_that_postgresql_cannot_store_refuses_the_stack_before_the_name_pattern(
        self, librenms_server, bad
    ):
        """No lookup reads the member serial, so the job stores the stack refusal before the name pattern quotes it."""
        from core.choices import JobStatusChoices
        from dcim.models import Device, DeviceRole, VirtualChassis

        from netbox_librenms_plugin.jobs import ImportDevicesJob
        from netbox_librenms_plugin.models import LibreNMSSettings
        from netbox_librenms_plugin.serial_identity import SERIAL_UNSTORABLE_REFUSAL
        from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

        settings_row = LibreNMSSettings.objects.order_by("pk").first() or LibreNMSSettings()
        settings_row.vc_member_name_pattern = "-{serial}"
        settings_row.save()
        infrastructure = make_device("background-nul-member-infrastructure")
        user = _import_user("nul-member", vms=False)
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": infrastructure.role_id})
        user = grant_view_permission(user, "add", VirtualChassis)
        job = _job(user, "nul-member-import")
        rows = {
            6431: _device_payload(
                6431,
                hostname="background-nul-member-stack",
                hardware=infrastructure.device_type.model,
                location=infrastructure.site.name,
                serial="NUL-MASTER-6431",
            )
        }
        _seed_stack(librenms_server, 6431, serials=("NUL-MASTER-6431", f"NUL{bad}MEMBER-6431"))
        _serve(librenms_server, rows)

        ImportDevicesJob.handle(
            job,
            request=queued_request(job.user),
            import_plans=[
                {"source_device_id": 6431, "object_type": "device", "role_id": infrastructure.role_id, "rack_id": None}
            ],
            server_key=SERVER_KEY,
        )

        job.refresh_from_db()
        assert job.status == JobStatusChoices.STATUS_COMPLETED, (job.error, job.log_entries)
        assert not Device.objects.filter(name__startswith="background-nul-member-stack").exists()
        refusal = f"Stack member 2: {SERIAL_UNSTORABLE_REFUSAL}"
        [error] = job.data["errors"]
        assert (error["device_id"], error["error"]) == (6431, refusal)
        assert any(refusal in entry["message"] for entry in job.log_entries)

    def test_cross_mode_collision_blocks_the_whole_batch(self, librenms_server):
        from dcim.models import Device
        from virtualization.models import VirtualMachine

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        target = make_device("background-collision-target")
        cluster = make_cluster("background-collision-cluster")
        job = _job(make_superuser("background-collision-owner"), "collision-import")
        rows = {
            6405: _device_payload(6405, hostname=target.name, sysName=target.name),
            6406: _device_payload(6406, hostname=target.name, sysName=target.name),
        }
        _serve(librenms_server, rows)
        device_count = Device.objects.count()
        vm_count = VirtualMachine.objects.count()

        ImportDevicesJob(job).run(
            request=queued_request(job.user),
            import_plans=[
                {
                    "source_device_id": 6405,
                    "object_type": "device",
                    "role_id": None,
                    "rack_id": None,
                },
                {
                    "source_device_id": 6406,
                    "object_type": "virtualmachine",
                    "placement": {"method": "cluster", "cluster_id": cluster.pk},
                    "role_id": None,
                },
            ],
            server_key=SERVER_KEY,
        )

        job.refresh_from_db()
        assert Device.objects.count() == device_count
        assert VirtualMachine.objects.count() == vm_count
        assert job.data["success_count"] == 0
        assert job.data["failed_count"] == 2
        assert {error["device_id"] for error in job.data["errors"]} == {6405, 6406}
        assert all("Bulk import blocked" in error["error"] for error in job.data["errors"])

    def test_revoked_permissions_block_before_librenms_or_job_data_changes(
        self,
        librenms_server,
        django_user_model,
    ):
        from django.core.exceptions import PermissionDenied

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        user = django_user_model.objects.create_user(username="background-revoked-user")
        job = _job(user, "revoked-import")

        with pytest.raises(PermissionDenied, match="dcim.add_device"):
            ImportDevicesJob(job).run(
                request=queued_request(job.user),
                import_plans=[
                    {
                        "source_device_id": 6407,
                        "object_type": "device",
                        "role_id": None,
                        "rack_id": None,
                    }
                ],
                server_key=SERVER_KEY,
            )

        job.refresh_from_db()
        assert job.data == {}

    def test_vm_only_permission_is_sufficient_for_a_vm_only_batch(self, librenms_server):
        from virtualization.models import VirtualMachine

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        cluster = make_cluster("background-vm-only-cluster")
        user = _import_user("vm-only", devices=False)
        job = _job(user, "vm-only-import")
        _serve(librenms_server, {6408: _device_payload(6408, hostname="background-vm-only")})

        ImportDevicesJob(job).run(
            request=queued_request(job.user),
            import_plans=[
                {
                    "source_device_id": 6408,
                    "object_type": "virtualmachine",
                    "placement": {"method": "cluster", "cluster_id": cluster.pk},
                    "role_id": None,
                }
            ],
            server_key=SERVER_KEY,
        )

        job.refresh_from_db()
        vm = VirtualMachine.objects.get(name="background-vm-only")
        assert job.data["imported_vm_pks"] == [vm.pk]
        assert job.data["success_count"] == 1

    def test_empty_batch_still_records_a_completed_result(self, librenms_server):
        from netbox_librenms_plugin.jobs import ImportDevicesJob

        job = _job(make_superuser("background-empty-import-owner"), "empty-import")

        ImportDevicesJob(job).run(
            request=queued_request(job.user),
            import_plans=[],
            server_key=SERVER_KEY,
        )

        job.refresh_from_db()
        assert job.data == {
            "imported_device_pks": [],
            "imported_vm_pks": [],
            "imported_libre_device_ids": [],
            "imported_libre_vm_ids": [],
            "server_key": SERVER_KEY,
            "total": 0,
            "success_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "virtual_chassis_created": 0,
            "errors": [],
            "completed": True,
        }

    def test_job_rejects_a_server_key_removed_after_enqueue(self, settings, librenms_server):
        from netbox_librenms_plugin.jobs import ImportDevicesJob

        plugin_config = deepcopy(settings.PLUGINS_CONFIG)
        plugin_config["netbox_librenms_plugin"]["servers"] = {}
        settings.PLUGINS_CONFIG = plugin_config
        job = _job(make_superuser("background-stale-import-owner"), "stale-import")

        with pytest.raises(ValueError, match="configured LibreNMS server"):
            ImportDevicesJob(job).run(
                request=queued_request(job.user),
                import_plans=[],
                server_key=SERVER_KEY,
            )

    def test_meta_name_is_stable(self):
        from netbox_librenms_plugin.jobs import ImportDevicesJob

        assert ImportDevicesJob.Meta.name == "LibreNMS Device Import"
