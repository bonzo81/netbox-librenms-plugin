"""A warm import search validates every row as a fresh search does; only LibreNMS data comes from the cache."""

from html import unescape

import pytest
from django.core.cache import cache

from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.tests.conftest import (
    _shared_infra,
    ip_on,
    make_device,
    make_interface,
    make_ip,
    make_superuser,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.test_bulk_import_job_control import _chassis, _libre_device
from netbox_librenms_plugin.tests.view_test_helpers import with_shown
from netbox_librenms_plugin.views.imports.offers import NOT_OFFERED
from netbox_librenms_plugin.views.imports.shown import SHOWN_CHANGED

pytestmark = pytest.mark.django_db


@pytest.fixture
def librenms(configure_librenms, monkeypatch):
    """A loopback LibreNMS whose answers the import search caches for 300 seconds."""
    from types import SimpleNamespace

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.tests.mock_librenms_server import MockLibreNMSServer

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server = MockLibreNMSServer().start()
    configure_librenms(
        {"default": {"librenms_url": server.url, "api_token": "test-token", "cache_timeout": 300, "verify_ssl": False}}
    )
    try:
        yield SimpleNamespace(server=server, api=LibreNMSAPI(server_key="default"))
    finally:
        server.stop()


def _row(device_id, name, **overrides):
    """One LibreNMS row on the shared Site and DeviceType, so a new row has every prerequisite but a role."""
    _shared_infra()
    return {**_libre_device(device_id, name), **overrides}


def _assert_refused_controller(response):
    """The dialog has no such action for a controller row, or the action answers with the text of the identity rule."""
    texts = (NOT_OFFERED, REFUSALS[Reason.OWN_CONTROLLER_ID], REFUSALS[Reason.CONTROLLER_TYPE])
    assert any(text in response.content.decode() for text in texts)


def _serve(librenms, *rows):
    """LibreNMS reports *rows*; none of them is a stack."""
    for row in rows:
        librenms.server.register(f"/api/v0/devices/{row['device_id']}", {"status": "ok", "devices": [row]})
        librenms.server.vc_inventory_callable(row["device_id"], [], {})
    librenms.server.register("/api/v0/devices", {"status": "ok", "devices": list(rows)})


def _librenms_now_reports(librenms, *rows):
    """LibreNMS changes its rows; the cached device list expires, and the per-device caches stay warm."""
    from netbox_librenms_plugin.import_utils.cache import get_import_search_cache_key

    _serve(librenms, *rows)
    assert cache.get(get_import_search_cache_key("default", {}, {})) is not None
    cache.delete(get_import_search_cache_key("default", {}, {}))


def _search(librenms, *, clear_cache=False, exclude_existing=False, strip_domain=False, use_sysname=True):
    """Run the import search; return ``{device_id: validation}`` of the rows it shows."""
    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters

    rows = process_device_filters(
        librenms.api,
        {},
        vc_detection_enabled=True,
        clear_cache=clear_cache,
        show_disabled=True,
        exclude_existing=exclude_existing,
        strip_domain=strip_domain,
        use_sysname=use_sysname,
    )
    return {row["device_id"]: row["_validation"] for row in rows}


def _search_hardware(librenms, hardware):
    """Run a hardware-only import search; LibreNMS returns every device, and the search keeps the matching rows."""
    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters

    process_device_filters(
        librenms.api, {"hardware": hardware}, vc_detection_enabled=True, clear_cache=False, show_disabled=True
    )


def _import(client, row):
    """Import *row* through the bulk import form with the shared role; return the Device that the import created."""
    from dcim.models import Device
    from django.urls import reverse

    role = _shared_infra()[3]
    client.force_login(make_superuser(f"warm-import-{row['device_id']}"))
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
        {"server_key": "default", "select": [str(row["device_id"])], f"role_{row['device_id']}": str(role.pk)},
    )
    assert response.status_code == 302
    return Device.objects.get(name=row["hostname"])


def _shared_serial(row):
    """Return the serial of the shared search row; None without a row. The import itself reads LibreNMS live."""
    from netbox_librenms_plugin.import_utils.cache import cached_device_rows

    return cached_device_rows([row["device_id"]], "default").get(row["device_id"], {}).get("serial")


class _DeadCache:
    """A cache whose every operation raises, as Redis does when it is down."""

    def __getattr__(self, name):
        from redis.exceptions import ConnectionError as RedisConnectionError

        def fail(*_args, **_kwargs):
            raise RedisConnectionError("redis is down")

        return fail


class _FailFirstRowWrite:
    """The Django cache, but the first write of *key* raises, as a cache outage does."""

    def __init__(self, key):
        self.key = key
        self.failed = False

    def __getattr__(self, name):
        return getattr(cache, name)

    def _fail_once(self, keys):
        from redis.exceptions import ConnectionError as RedisConnectionError

        if self.key in keys and not self.failed:
            self.failed = True
            raise RedisConnectionError("the cache write failed")

    def set(self, key, *args, **kwargs):
        self._fail_once({key})
        return cache.set(key, *args, **kwargs)

    def set_many(self, data, *args, **kwargs):
        self._fail_once(set(data))
        return cache.set_many(data, *args, **kwargs)


class _RefuseKey:
    """The Django cache, but each of *operations* on *key* raises, as a cache outage does."""

    def __init__(self, key, operations=("get", "set", "delete", "delete_many")):
        self.key = key
        self.operations = operations
        self.refused = []

    def __getattr__(self, name):
        return getattr(cache, name)

    def _refuse(self, operation, keys):
        from redis.exceptions import ConnectionError as RedisConnectionError

        if operation in self.operations and self.key in keys:
            self.refused.append(operation)
            raise RedisConnectionError("the cache is down")

    def get(self, key, *args, **kwargs):
        self._refuse("get", {key})
        return cache.get(key, *args, **kwargs)

    def set(self, key, *args, **kwargs):
        self._refuse("set", {key})
        return cache.set(key, *args, **kwargs)

    def delete(self, key, *args, **kwargs):
        self._refuse("delete", {key})
        return cache.delete(key, *args, **kwargs)

    def delete_many(self, keys, *args, **kwargs):
        self._refuse("delete_many", set(keys))
        return cache.delete_many(keys, *args, **kwargs)


class TestNetBoxChanges:
    """A NetBox change between two searches shows in the second, as in a fresh search."""

    def test_a_renamed_device_loses_its_name_match_to_the_device_that_takes_the_name(self, librenms):
        from dcim.models import Device

        first = make_device("warm-renamed-match")
        first.oob_ip = make_ip("198.18.34.8/32", assigned_object=make_interface(first, "mgmt"))
        first.save()
        row = _row(5508, first.name, serial="-", ip="198.18.34.8")
        _serve(librenms, row)
        cold = _search(librenms, clear_cache=True)[5508]
        assert (cold["existing_device"], cold["existing_match_type"]) == (first, "hostname")
        Device.objects.filter(pk=first.pk).update(name="warm-renamed-match-old")
        second = make_device("warm-renamed-match")

        warm = _search(librenms)[5508]

        assert (warm["existing_device"], warm["existing_match_type"]) == (second, "hostname")

    def test_an_address_that_moves_to_another_device_moves_the_ip_match(self, librenms):
        first = make_device("warm-moved-ip-a")
        address = ip_on(first, "198.18.34.9/24", "idrac0")
        second = make_device("warm-moved-ip-b")
        row = _row(5509, "warm-moved-ip-bmc", os="idrac", serial="-", ip="198.18.34.9")
        _serve(librenms, row)
        cold = _search(librenms, clear_cache=True)[5509]
        assert (cold["existing_device"], cold["existing_match_type"]) == (first, "primary_ip")
        address.assigned_object = make_interface(second, "idrac0")
        address.save()

        warm = _search(librenms)[5509]

        assert warm["existing_device"] == second
        assert warm["oob_candidate"]["device"] == second

    def test_a_device_renamed_alone_leaves_a_new_row_that_exclude_existing_shows(self, librenms):
        from dcim.models import Device

        host = make_device("warm-sole-renamed")
        row = _row(5518, host.name, serial="-", ip="")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5518]["existing_device"] == host
        Device.objects.filter(pk=host.pk).update(name="warm-sole-renamed-old")

        warm = _search(librenms, exclude_existing=True)

        assert (warm[5518]["existing_device"], warm[5518]["existing_match_type"]) == (None, None)

    def test_a_vm_that_takes_the_device_name_leaves_the_row_unbound(self, librenms):
        host = make_device("warm-name-shared-with-vm")
        row = _row(5517, host.name, serial="-", ip="")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5517]["existing_device"] == host
        make_vm(host.name)

        warm = _search(librenms)[5517]

        assert warm["existing_device"] is None
        assert any("Both a VM and Device exist with hostname" in warning for warning in warm["warnings"])

    @pytest.mark.parametrize("identity", ["serial", "primary_ip"])
    def test_a_stronger_match_drops_the_hostname_warning_of_a_vm_and_a_device(self, librenms, identity):
        """The serial or management IP binds the row to the Device, so no warning says the match is undetermined."""
        from dcim.models import Device

        host = make_device(f"b11-{identity}-shared-with-vm", serial="B11-HOST-SERIAL" if identity == "serial" else "")
        make_vm(host.name)
        if identity == "serial":
            row = _row(5543, host.name, serial="B11-HOST-SERIAL", ip="")
        else:
            Device.objects.filter(pk=host.pk).update(primary_ip4=ip_on(host, "198.18.43.1/24", "eth0"))
            row = _row(5543, host.name, serial="-", ip="198.18.43.1")
        _serve(librenms, row)

        validation = _search(librenms, clear_cache=True)[5543]

        assert (validation["existing_device"], validation["existing_match_type"]) == (host, identity)
        assert not any("Both a VM and Device exist with hostname" in warning for warning in validation["warnings"])

    def test_a_nameless_row_matches_the_device_named_by_its_id(self, librenms):
        row = _row(5523, "", sysName="", serial="-", ip="")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5523]["existing_device"] is None
        device = make_device("device-5523")

        assert _search(librenms)[5523]["existing_device"] == device

    def test_a_new_name_match_wins_over_a_still_valid_ip_match(self, librenms):
        first = make_device("warm-ip-first")
        ip_on(first, "198.18.36.4/24", "eth1")
        row = _row(5524, "warm-ip-first-row", serial="-", ip="198.18.36.4")
        _serve(librenms, row)
        cold = _search(librenms, clear_cache=True)[5524]
        assert (cold["existing_device"], cold["existing_match_type"]) == (first, "primary_ip")
        named = make_device("warm-ip-first-row")

        warm = _search(librenms)[5524]

        assert (warm["existing_device"], warm["existing_match_type"]) == (named, "hostname")

    def test_a_serial_match_gains_the_role_offer_when_its_host_gains_a_link(self, librenms):
        host = make_device("warm-gains-link-host", serial="A210-WARM")
        row = _row(5510, "warm-gains-link-row", serial="A210-WARM", ip="")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5510]["oob_candidate"] is None
        seed_mapping(host, "default", own=9210)

        warm = _search(librenms)[5510]

        assert warm["oob_candidate"]["device"] == host

    def test_an_imported_device_shows_as_the_match_and_a_deleted_one_leaves_a_new_row(self, librenms):
        row = _row(5525, "warm-imported-row", serial="-", ip="")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5525]["existing_device"] is None
        imported = make_device("warm-imported-other-name", librenms_cf={"default": {"id": 5525}})
        matched = _search(librenms)[5525]
        assert (matched["existing_device"], matched["existing_match_type"]) == (imported, "librenms_id")
        imported.delete()

        new = _search(librenms)[5525]

        assert new["existing_device"] is None
        assert "Device role must be manually selected before import" in new["issues"]

    def test_a_row_that_a_database_error_stopped_is_validated_in_full_on_the_next_search(self, librenms):
        from django.db import OperationalError, connection

        from netbox_librenms_plugin.import_utils.device_operations import VALIDATION_ERROR_ISSUE_PREFIX

        row = _row(5526, "warm-timeout-row", serial="WARM-TIMEOUT-SN", ip="")
        _serve(librenms, row)

        def time_out_site_reads(execute, sql, params, many, context):
            if '"dcim_site"' in sql:
                raise OperationalError("canceling statement due to statement timeout")
            return execute(sql, params, many, context)

        # Error injection: the database times out during the first search only.
        with connection.execute_wrapper(time_out_site_reads):
            partial = _search(librenms, clear_cache=True)[5526]
        assert any(str(issue).startswith(VALIDATION_ERROR_ISSUE_PREFIX) for issue in partial["issues"])

        warm = _search(librenms)[5526]

        assert not any(str(issue).startswith(VALIDATION_ERROR_ISSUE_PREFIX) for issue in warm["issues"])
        assert warm["site"]["found"] is True
        assert warm["device_type"]["found"] is True


class TestNameMatches:
    """A search matches an existing object by the resolved name, the raw hostname or the raw sysName."""

    @pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
    def test_the_raw_hostname_matches_when_the_sysname_names_the_row(self, librenms, warm):
        host = make_device("a2-raw-hostname")
        row = _row(5540, "a2-raw-hostname", sysName="a2-preferred-sysname", serial="-", ip="")
        _serve(librenms, row)
        cold = _search(librenms, clear_cache=True)[5540]

        validation = _search(librenms)[5540] if warm else cold

        assert cold["resolved_name"] == "a2-preferred-sysname"
        assert (validation["existing_device"], validation["existing_match_type"]) == (host, "hostname")
        assert validation["can_import"] is False

    @pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
    def test_the_full_sysname_matches_when_the_domain_is_stripped(self, librenms, warm):
        host = make_device("a2-stripped.example.net")
        row = _row(5541, "", sysName="a2-stripped.example.net", serial="-", ip="")
        _serve(librenms, row)
        cold = _search(librenms, clear_cache=True, strip_domain=True)[5541]

        validation = _search(librenms, strip_domain=True)[5541] if warm else cold

        assert cold["resolved_name"] == "a2-stripped"
        assert (validation["existing_device"], validation["existing_match_type"]) == (host, "hostname")

    def test_the_raw_hostname_matches_by_the_database_case_rule(self, librenms):
        """The database folds a Greek final sigma that str.lower() keeps, and its match is the one that binds."""
        from dcim.models import Device

        host = make_device("\u03bf\u03c3.b8.example")
        if not Device.objects.filter(name__iexact="\u03bf\u03c2.b8.example").exists():
            pytest.skip("The test database folds no Greek final sigma: its LC_CTYPE changes only ASCII letters.")
        row = _row(5542, "\u03bf\u03c2.b8.example", sysName="b8-preferred-sysname", serial="-", ip="")
        _serve(librenms, row)

        validation = _search(librenms, clear_cache=True)[5542]

        assert (validation["existing_device"], validation["existing_match_type"]) == (host, "hostname")
        assert validation["can_import"] is False

    def test_raw_names_of_two_devices_bind_neither(self, librenms, client):
        """When the raw sysName and the raw hostname name different Devices, no name match binds and Link refuses."""
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.device_operations import RAW_NAMES_DISAGREE_ISSUE
        from netbox_librenms_plugin.server_mappings import read_mapping

        make_device("b9-edge.site")
        other = make_device("b9-alternate-console")
        _serve(librenms, _row(5546, "b9-alternate-console", sysName="b9-edge.site", serial="-", ip=""))

        validation = _search(librenms, clear_cache=True, strip_domain=True)[5546]

        assert validation["resolved_name"] == "b9-edge"
        assert (validation["existing_device"], validation["existing_match_type"]) == (
            None,
            "ambiguous_hostname_or_serial",
        )
        assert RAW_NAMES_DISAGREE_ISSUE in validation["issues"]
        assert validation["can_import"] is False
        assert validation["match_refusal"] == RAW_NAMES_DISAGREE_ISSUE
        client.force_login(make_superuser("b9-raw-names-linker"))
        data = {
            "server_key": "default",
            "action": "link",
            "existing_device_id": str(other.pk),
            "use-sysname-toggle": "on",
            "strip-domain-toggle": "on",
        }
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[5546]),
            with_shown(client, 5546, data),
            HTTP_HX_REQUEST="true",
        )
        assert SHOWN_CHANGED not in unescape(response.content.decode())
        assert response.headers.get("HX-Reswap") == "none"
        other.refresh_from_db()
        assert (other.name, read_mapping(other).own_id("default")) == ("b9-alternate-console", None)

    @pytest.mark.parametrize("holder", ["other", "named", "none", "shared"])
    def test_the_serial_wins_over_a_raw_name_that_names_another_device(self, librenms, holder):
        """A raw name binds only when the serial names no Device; a serial holder takes the serial match."""
        named = make_device("192.0.2.15", serial="LEAF123" if holder == "named" else "", librenms_cf={"default": 9915})
        count = {"other": 1, "shared": 2}.get(holder, 0)
        holders = [make_device(f"a2-serial-holder-{index}", serial="LEAF123") for index in range(count)]
        _serve(librenms, _row(5543, "192.0.2.15", sysName="leaf-new", serial="LEAF123", ip=""))

        validation = _search(librenms, clear_cache=True)[5543]

        if holder == "other":
            expected = (holders[0], "serial", False)
        elif holder == "shared":
            expected = (None, None, True)
        elif holder == "named":
            expected = (named, "serial", False)
        else:
            expected = (named, "hostname", False)
        assert (validation["existing_device"], validation["existing_match_type"], validation["serial_duplicate"]) == (
            expected
        )
        assert validation["merge_candidates"] is None

    @pytest.mark.parametrize("ip_holder", ["other", "named", "none", "ambiguous"])
    def test_a_management_ip_of_a_device_wins_over_a_raw_name(self, librenms, ip_holder):
        """A raw name binds only when the management IP names no object; else the IP stage decides the role."""
        named = make_device("a3-old-console")
        host = make_device("a3-edge-host")
        owners = {"other": [host], "named": [named], "none": [], "ambiguous": [host, make_device("a3-edge-twin")]}
        for owner in owners[ip_holder]:
            owner.oob_ip = make_ip("198.18.45.10/32", assigned_object=make_interface(owner, "mgmt"))
            owner.save()
        _serve(librenms, _row(5545, "a3-old-console", sysName="a3-edge-new", serial="-", ip="198.18.45.10"))

        validation = _search(librenms, clear_cache=True)[5545]

        expected = {
            "other": (host, "primary_ip", "oob_candidate"),
            "named": (named, "primary_ip", "oob_candidate"),
            "ambiguous": (None, "ambiguous_hostname_or_serial", None),
        }.get(ip_holder, (named, "hostname", None))
        assert (validation["existing_device"], validation["existing_match_type"], validation["serial_action"]) == (
            expected
        )
        assert validation["can_import"] is False

    @pytest.mark.parametrize(
        ("use_sysname", "os"), [(False, "linux"), (True, "idrac")], ids=["raw-sysname", "resolved-sysname"]
    )
    def test_a_controller_with_the_host_name_and_serial_is_never_linked_as_the_host(
        self, librenms, client, use_sysname, os
    ):
        """A serial holder that a name finds goes through the host or OOB controller role decision."""
        from django.urls import reverse

        from netbox_librenms_plugin.server_mappings import read_mapping

        host = make_device("a1-server", serial="A1-CHASSIS")
        row = _row(5544, "a1-server-idrac", sysName="a1-server", os=os, serial="A1-CHASSIS", ip="")
        _serve(librenms, row)

        validation = _search(librenms, clear_cache=True, use_sysname=use_sysname)[5544]

        assert (validation["existing_device"], validation["existing_match_type"]) == (host, "serial")
        assert (validation["serial_action"], validation["oob_candidate"]["device"]) == ("oob_candidate", host)
        client.force_login(make_superuser("a1-controller-link"))
        client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[5544]),
            with_shown(
                client,
                5544,
                {
                    "server_key": "default",
                    "action": "link",
                    "existing_device_id": str(host.pk),
                    "use-sysname-toggle": "on" if use_sysname else "off",
                },
            ),
            HTTP_HX_REQUEST="true",
        )
        host.refresh_from_db()
        assert (host.name, read_mapping(host).own_id("default")) == ("a1-server", None)

    @pytest.mark.parametrize("serial", [True, ["B2-HELD"], {"serial": "B2-HELD"}], ids=["bool", "list", "object"])
    def test_a_serial_that_is_no_serial_value_leaves_the_raw_name_match(self, client, librenms, serial):
        """The text of a JSON bool, list or object is no serial: the Device that stores that text is no match."""
        from django.urls import reverse

        from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test

        named = make_device("192.0.2.16", librenms_cf={"default": 9916})
        text_holder = make_device("b2-text-holder", serial=str(serial))
        _serve(librenms, _row(5544, "192.0.2.16", sysName="leaf-b2", serial=serial, ip=""))

        validation = _search(librenms, clear_cache=True)[5544]

        assert (validation["existing_device"], validation["existing_match_type"]) == (named, "hostname")
        client.force_login(make_superuser("b2-text-holder-updater"))
        client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 5544}),
            with_shown(
                client, 5544, {"action": "update", "existing_device_id": text_holder.pk, "server_key": "default"}
            ),
            headers={"HX-Request": "true"},
        )
        text_holder.refresh_from_db()
        assert (text_holder.name, stored_mapping_for_test(text_holder)) == ("b2-text-holder", None)


class TestHostSlotWrites:
    """No conflict action writes the data of the OOB controller row to its host."""

    @staticmethod
    def _post(client, device_id, host, action, user):
        from django.urls import reverse

        client.force_login(make_superuser(user))
        return client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[device_id]),
            with_shown(
                client,
                device_id,
                {"server_key": "default", "action": action, "existing_device_id": str(host.pk), "force": "on"},
            ),
            HTTP_HX_REQUEST="true",
        )

    @staticmethod
    def _controller_row(librenms, controller):
        """Return the host of iDRAC row 5545; the hardware and the OS of the row match NetBox objects."""
        from dcim.models import DeviceType, Platform

        host = make_device("a3-server", serial="A3-CHASSIS")
        DeviceType.objects.create(model="a3-idrac-hw", slug="a3-idrac-hw", manufacturer=host.device_type.manufacturer)
        Platform.objects.create(name="idrac", slug="idrac")
        hardware = {"os": "idrac", "hardware": "a3-idrac-hw", "ip": ""}
        if controller == "oob-mapping":
            seed_mapping(host, oob=5545, oob_type="idrac")
            row = _row(5545, "a3-server-bmc", serial="A3-BMC", **hardware)
            expected = (host, "librenms_oob", None)
        elif controller == "oob-linked":
            # The host maps another controller, so only the role decision names this row as a controller.
            seed_mapping(host, oob=5549, oob_type="idrac")
            row = _row(5545, "a3-server-idrac", serial="A3-CHASSIS", **hardware)
            expected = (host, "serial", "oob_already_linked")
        else:
            row = _row(5545, "a3-server-idrac", serial="A3-CHASSIS", **hardware)
            expected = (host, "serial", "oob_candidate")
        _serve(librenms, row)
        validation = _search(librenms, clear_cache=True)[5545]
        assert (validation["existing_device"], validation["existing_match_type"], validation["serial_action"]) == (
            expected
        )
        host.refresh_from_db()
        return host

    @staticmethod
    def _host_state(host):
        from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test

        host.refresh_from_db()
        return (stored_mapping_for_test(host), host.name, host.serial, host.device_type_id, host.platform_id)

    @pytest.mark.parametrize(
        "action",
        [
            "link",
            "update",
            "update_serial",
            "sync_serial",
            "sync_name",
            "update_type",
            "sync_platform",
            "migrate_librenms_id",
        ],
    )
    @pytest.mark.parametrize("controller", ["serial-role", "oob-mapping", "oob-linked"])
    def test_an_action_never_writes_the_controller_id_as_the_host(self, librenms, client, controller, action):

        host = self._controller_row(librenms, controller)
        before = self._host_state(host)

        response = self._post(client, 5545, host, action, f"a3-{controller}-{action}")

        assert self._host_state(host) == before
        _assert_refused_controller(response)

    @pytest.mark.parametrize("controller", ["serial-role", "oob-mapping", "oob-linked"])
    def test_create_platform_never_assigns_the_controller_os_to_the_host(self, librenms, client, controller):
        from django.urls import reverse

        from dcim.models import Platform

        host = self._controller_row(librenms, controller)
        Platform.objects.filter(name="idrac").delete()
        before = self._host_state(host)
        client.force_login(make_superuser(f"a3-{controller}-create-platform"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:create_platform_from_import", args=[5545]),
            with_shown(
                client,
                5545,
                {
                    "server_key": "default",
                    "device_pk": str(host.pk),
                    "platform_name": "a3-idrac-os",
                    "librenms_os": "idrac",
                },
            ),
            HTTP_HX_REQUEST="true",
        )

        assert self._host_state(host) == before
        assert not Platform.objects.filter(name="a3-idrac-os").exists()
        _assert_refused_controller(response)

    @pytest.mark.parametrize("controller", ["serial-role", "oob-mapping", "oob-linked"])
    def test_the_platform_window_does_not_open_for_a_controller(self, librenms, client, controller):
        from django.urls import reverse

        self._controller_row(librenms, controller)
        client.force_login(make_superuser(f"a3-{controller}-platform-window"))

        response = client.get(
            reverse("plugins:netbox_librenms_plugin:create_platform_from_import", args=[5545]),
            with_shown(client, 5545, {"server_key": "default"}),
            HTTP_HX_REQUEST="true",
        )

        _assert_refused_controller(response)

    def test_create_platform_never_assigns_the_controller_os_to_the_vm(self, librenms, client):
        """The VM matches as its OOB link, so the row is refused; the VM pk differs from the LibreNMS ID."""
        from dcim.models import Platform
        from django.urls import reverse

        vm = seed_mapping(make_vm("a3-vm-create-platform"), oob=5545, oob_type="idrac")
        assert vm.pk != 5545
        _serve(librenms, _row(5545, "a3-vm-bmc", os="idrac", ip=""))
        validation = _search(librenms, clear_cache=True)[5545]
        assert (validation["existing_device"], validation["existing_match_type"], validation.get("serial_action")) == (
            vm,
            "librenms_oob",
            None,
        )
        client.force_login(make_superuser("a3-vm-create-platform"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:create_platform_from_import", args=[5545]),
            with_shown(
                client,
                5545,
                {
                    "server_key": "default",
                    "device_pk": str(vm.pk),
                    "platform_name": "a3-vm-idrac-os",
                    "librenms_os": "idrac",
                },
            ),
            HTTP_HX_REQUEST="true",
        )

        vm.refresh_from_db()
        assert vm.platform_id is None
        assert not Platform.objects.filter(name="a3-vm-idrac-os").exists()
        _assert_refused_controller(response)

    @pytest.mark.parametrize("action", ["link", "update", "sync_name", "sync_platform", "migrate_librenms_id"])
    def test_an_action_never_writes_the_controller_id_as_the_vm(self, librenms, client, action):
        """A VM found through its OOB mapping matches as its OOB link; the stored OOB ID refuses the row."""
        from dcim.models import Platform
        from django.urls import reverse

        from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test

        vm = seed_mapping(make_vm(f"a3-vm-{action}"), oob=5545, oob_type="idrac")
        Platform.objects.create(name="idrac", slug="idrac")
        _serve(librenms, _row(5545, "a3-vm-bmc", os="idrac", ip=""))
        validation = _search(librenms, clear_cache=True)[5545]
        assert (validation["existing_device"], validation["existing_match_type"], validation.get("serial_action")) == (
            vm,
            "librenms_oob",
            None,
        )

        def vm_state():
            vm.refresh_from_db()
            return (stored_mapping_for_test(vm), vm.name, vm.platform_id)

        before = vm_state()
        client.force_login(make_superuser(f"a3-vm-{action}"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[5545]),
            with_shown(
                client,
                5545,
                {
                    "server_key": "default",
                    "action": action,
                    "existing_device_id": str(vm.pk),
                    "existing_device_type": "virtualmachine",
                },
            ),
            HTTP_HX_REQUEST="true",
        )

        assert vm_state() == before
        _assert_refused_controller(response)

    def test_a_same_name_merge_peer_keeps_the_controller_role(self, librenms, client):
        """A Device of the same name at another site is no merge peer of the controller row."""
        from dcim.models import Device, Site

        from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test

        host = make_device("a5-server", serial="A5-CHASSIS")
        peer = make_device("a5-server-peer", librenms_cf={"default": 9950})
        other_site = Site.objects.create(name="a5-other-site", slug="a5-other-site")
        Device.objects.filter(pk=peer.pk).update(name="a5-server", site=other_site)
        _serve(librenms, _row(5548, "a5-server", os="idrac", serial="A5-CHASSIS", ip=""))

        validation = _search(librenms, clear_cache=True)[5548]

        assert (validation["existing_device"], validation["existing_match_type"], validation["serial_action"]) == (
            host,
            "serial",
            "oob_candidate",
        )
        assert validation["merge_candidates"] is None
        before = (stored_mapping_for_test(host), host.name, host.serial)
        response = self._post(client, 5548, host, "link", "a5-controller-link")
        host.refresh_from_db()
        assert (stored_mapping_for_test(host), host.name, host.serial) == before
        _assert_refused_controller(response)

    @pytest.mark.parametrize(
        ("action", "reported_name", "reported_serial"),
        [
            ("link", "a3-host", "A3-HOST-SN"),
            ("update", "a3-host-renamed", "A3-HOST-SN"),
            ("update_serial", "a3-host", "A3-HOST-SN2"),
        ],
    )
    def test_the_host_row_still_links_next_to_its_controller(
        self, librenms, client, action, reported_name, reported_serial
    ):
        from netbox_librenms_plugin.server_mappings import read_mapping

        host = make_device("a3-host", serial="A3-HOST-SN")
        seed_mapping(host, oob=5547, oob_type="idrac")
        _serve(librenms, _row(5546, reported_name, serial=reported_serial))
        assert _search(librenms, clear_cache=True)[5546]["existing_device"] == host

        self._post(client, 5546, host, action, f"a3-host-{action}")

        host.refresh_from_db()
        mapping = read_mapping(host)
        assert (mapping.own_id("default"), mapping.oob_id("default"), host.serial) == (5546, 5547, reported_serial)


class TestLibreNMSChanges:
    """A LibreNMS change that the next device list reports shows like a fresh search."""

    def test_an_unmatched_row_renamed_in_librenms_does_not_bind_its_old_name(self, librenms):
        row = _row(5519, "warm-old-row-name")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5519]["existing_device"] is None
        make_device("warm-old-row-name")
        _librenms_now_reports(librenms, {**row, "hostname": "warm-new-row-name", "sysName": "warm-new-row-name"})

        warm = _search(librenms, exclude_existing=True)

        assert warm[5519]["existing_device"] is None

    def test_a_changed_sysname_follows_the_device_that_the_matcher_prefers(self, librenms):
        first = make_device("warm-preferred-a")
        second = make_device("warm-preferred-b")
        row = _row(5521, first.name, serial="-")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5521]["existing_device"] == first
        _librenms_now_reports(librenms, {**row, "sysName": second.name})

        assert _search(librenms)[5521]["existing_device"] == second

    def test_a_cleared_address_drops_the_ip_match(self, librenms):
        from dcim.models import Device

        host = make_device("warm-cleared-ip-host")
        Device.objects.filter(pk=host.pk).update(primary_ip4=ip_on(host, "198.18.35.1/24", "eth0"))
        ip_on(host, "198.18.35.22/24", "idrac0")
        row = _row(5522, "warm-cleared-ip-bmc", os="idrac", serial="-", ip="198.18.35.22")
        _serve(librenms, row)
        cold = _search(librenms, clear_cache=True)[5522]
        assert (cold["existing_device"], cold["existing_match_type"]) == (host, "primary_ip")
        _librenms_now_reports(librenms, {**row, "ip": ""})

        warm = _search(librenms, exclude_existing=True)

        assert warm[5522]["existing_device"] is None

    def test_a_matched_row_that_loses_both_names_matches_by_its_id_name(self, librenms):
        host = make_device("warm-lost-names-host")
        row = _row(5527, host.name, serial="-")
        _serve(librenms, row)
        assert _search(librenms, clear_cache=True)[5527]["existing_device"] == host
        by_id = make_device("device-5527")
        _librenms_now_reports(librenms, {**row, "hostname": "", "sysName": ""})

        assert _search(librenms)[5527]["existing_device"] == by_id

    @pytest.mark.parametrize(("before", "after"), [("WARM-GOOD-SN", "S" * 51), ("S" * 51, "WARM-FIXED-SN")])
    def test_the_serial_refusal_follows_the_serial_that_librenms_reports(self, librenms, before, after):
        from dcim.models import Device

        from netbox_librenms_plugin.serial_identity import stored_form_refusal

        refusal = stored_form_refusal("S" * 51, Device)
        row = _row(5528, "warm-serial-refusal", serial=before)
        _serve(librenms, row)
        assert (refusal in _search(librenms, clear_cache=True)[5528]["issues"]) is (before == "S" * 51)
        _librenms_now_reports(librenms, {**row, "serial": after})

        warm = _search(librenms)[5528]

        assert (refusal in warm["issues"]) is (after == "S" * 51)

    @pytest.mark.parametrize(
        ("standalone", "master"), [("SN-WARM-ROOT", "SN-WARM-MASTER"), (True, "True")], ids=["serial", "boolean"]
    )
    def test_a_stack_row_reads_the_member_serials_when_its_serial_starts_naming_the_master(
        self, librenms, standalone, master
    ):
        """JSON true is no serial, but the text "True" names the master, as a changed serial does."""
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.cache import get_import_search_cache_key
        from netbox_librenms_plugin.serial_identity import stored_form_refusal
        from netbox_librenms_plugin.tests.test_bulk_import_job_control import _register_stack

        members = [_chassis(100, master, position=1), _chassis(200, "M" * 51, position=2)]
        row = _row(5529, "warm-stack-serial", serial=standalone)
        _register_stack(librenms, 5529, row, members)
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
        refusal = stored_form_refusal("M" * 51, Device)
        # No member carries the device serial, so the row imports standalone and stores no member serial.
        assert not any(refusal in issue for issue in _search(librenms, clear_cache=True)[5529]["issues"])
        # LibreNMS now reports the master's serial, so the import creates the chassis and refuses the long member serial.
        served = {**row, "serial": master}
        librenms.server.register("/api/v0/devices/5529", {"status": "ok", "devices": [served]})
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [served]})
        cache.delete(get_import_search_cache_key("default", {}, {}))

        assert any(refusal in issue for issue in _search(librenms)[5529]["issues"])

    def test_a_warm_search_stores_the_current_raw_row_for_the_dialog(self, librenms):
        """The device list is fetched again while the per-device entries stay warm; the row was renamed."""
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        make_device("warm-raw-row-a")
        renamed_target = make_device("warm-raw-row-b")
        row = _row(361, "warm-raw-row-a")
        _serve(librenms, row)
        _search(librenms, clear_cache=True)
        _librenms_now_reports(librenms, {**row, "hostname": "warm-raw-row-b", "sysName": "warm-raw-row-b"})

        warm = _search(librenms)

        assert warm[361]["existing_device"] == renamed_target
        assert cache.get(get_import_device_cache_key(361, "default"))["hostname"] == "warm-raw-row-b"

    def test_reopening_an_older_cached_search_keeps_the_newer_row_for_the_import(self, client, librenms):
        """Search A caches the old serial, search B fetches the new one; reopening A gives the import no old row."""
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        row = _row(362, "warm-reopen-row", serial="SN-OLD-362")
        _serve(librenms, row)
        _search(librenms)
        _serve(librenms, {**row, "serial": "SN-NEW-362"})
        _search_hardware(librenms, row["hardware"])
        librenms.server.requests.clear()

        _search(librenms)

        assert librenms.server.requests == []
        assert fetch_device_with_cache(362, librenms.api)["serial"] == "SN-NEW-362"
        # A deleted shared row stays deleted when a cached search opens again, so the import reads the row live.
        cache.delete(get_import_device_cache_key(362, "default"))
        _search(librenms)
        _search_hardware(librenms, row["hardware"])
        assert librenms.server.requests == []
        assert cache.get(get_import_device_cache_key(362, "default")) is None
        assert _import(client, row).serial == "SN-NEW-362"

    def test_a_cached_search_does_not_restore_a_row_that_a_failed_write_deleted(self, client, librenms, monkeypatch):
        """Search B reads the new serial but cannot store it, so it deletes the row; reopening A must not restore it."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        row = _row(364, "warm-failed-write-reopen", serial="SN-OLD-364")
        _serve(librenms, row)
        _search(librenms)
        _serve(librenms, {**row, "serial": "SN-NEW-364"})
        failing = _FailFirstRowWrite(get_import_device_cache_key(364, "default"))
        with monkeypatch.context() as patch:
            patch.setattr(f"{cache_module.__name__}.cache", failing)
            _search_hardware(librenms, row["hardware"])
        assert failing.failed

        _search(librenms)

        assert not isinstance(cache.get(get_import_device_cache_key(364, "default")), dict)
        assert _import(client, row).serial == "SN-NEW-364"

    def test_a_failed_store_keeps_an_older_search_from_storing_its_row(self, client, librenms, monkeypatch):
        """Search A reads the old serial and pauses; search B reads the new one and its store fails; A then stores."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_device_cache_key, store_device_rows
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        row = _row(383, "warm-failed-store-older-search", serial="SN-OLD-383")
        older_read_at = fetch_time()
        _serve(librenms, {**row, "serial": "SN-NEW-383"})
        failing = _FailFirstRowWrite(get_import_device_cache_key(383, "default"))
        with monkeypatch.context() as patch:
            patch.setattr(f"{cache_module.__name__}.cache", failing)
            _search(librenms, clear_cache=True)
        assert failing.failed

        # A fresh search creates a missing entry, so only the invalidation of B keeps the row of A out.
        store_device_rows([row], older_read_at, "default", 300)

        assert fetch_device_with_cache(383, librenms.api)["serial"] == "SN-NEW-383"
        assert _import(client, row).serial == "SN-NEW-383"

    def test_a_store_that_cannot_get_the_lock_keeps_the_older_store_from_its_row(self, monkeypatch):
        """Store A holds the lock after its read; store B gives up its wait; A writes; B's failure must win."""
        import threading

        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_device_cache_key, store_device_rows

        older_read, release_older, newer_waits_or_ends = threading.Event(), threading.Event(), threading.Event()
        threads = {}

        class _Contention:
            def __getattr__(self, name):
                return getattr(cache, name)

            def get_many(self, keys):
                stored = cache.get_many(keys)
                if threading.current_thread() is threads.get("older"):
                    older_read.set()
                    assert release_older.wait(timeout=20)
                return stored

            def lock(self, *args, **kwargs):
                if threading.current_thread() is threads.get("newer") and kwargs["blocking_timeout"] > 1:
                    newer_waits_or_ends.set()
                return cache.lock(*args, **kwargs)

        def store_newer():
            try:
                store_device_rows([{"device_id": 384, "serial": "SN-NEW-384"}], read_at + 1, "default", 300)
            finally:
                newer_waits_or_ends.set()

        read_at = fetch_time()
        monkeypatch.setattr(f"{cache_module.__name__}.cache", _Contention())
        monkeypatch.setattr(f"{cache_module.__name__}.DEVICE_ROW_LOCK_WAIT", 0.2)
        threads["older"] = threading.Thread(
            target=store_device_rows, args=([{"device_id": 384, "serial": "SN-OLD-384"}], read_at, "default", 300)
        )
        threads["older"].start()
        assert older_read.wait(timeout=10)
        threads["newer"] = threading.Thread(target=store_newer)
        threads["newer"].start()
        # The newer store has given up its first wait: it ended, or it waits for the lock to invalidate its row.
        assert newer_waits_or_ends.wait(timeout=10)
        release_older.set()
        for thread in threads.values():
            thread.join(timeout=40)
            assert not thread.is_alive()

        assert not isinstance(cache.get(get_import_device_cache_key(384, "default")), dict)

    def test_a_live_read_sent_before_an_invalidation_stores_no_row(self, librenms):
        """A row store fails while the dialog reads the device live; the live read must not store its row."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        row = _row(385, "warm-live-read-invalidated")
        key = get_import_device_cache_key(385, "default")

        def answer_after_an_invalidation(**_request):
            cache_module._invalidate_device_rows([key], "default", 300)
            return 200, {"status": "ok", "devices": [row]}

        librenms.server.register("/api/v0/devices/385", answer_after_an_invalidation)

        assert fetch_device_with_cache(385, librenms.api)["device_id"] == 385
        assert not isinstance(cache.get(key), dict)

    def test_an_invalidation_that_cannot_get_the_lock_keeps_an_older_store_from_its_row(self, monkeypatch):
        """A store fails and its invalidation cannot get the lock either; a store of an older read then must not win."""
        from redis.exceptions import LockError

        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_device_cache_key, store_device_rows

        class _NoLock:
            def __getattr__(self, name):
                return getattr(cache, name)

            def lock(self, *args, **kwargs):
                raise LockError("another store holds the lock")

        older_read_at = fetch_time()
        with monkeypatch.context() as patch:
            patch.setattr(f"{cache_module.__name__}.cache", _NoLock())
            store_device_rows([{"device_id": 392, "serial": "SN-NEW-392"}], older_read_at + 1, "default", 300)

        store_device_rows([{"device_id": 392, "serial": "SN-OLD-392"}], older_read_at, "default", 300)

        assert not isinstance(cache.get(get_import_device_cache_key(392, "default")), dict)

    def test_an_elapsed_read_keeps_the_invalidation_that_blocks_an_older_store(self):
        """A store fails, then a later read stores after its lifetime; an older read in flight must not store its row."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_device_cache_key, store_device_rows

        key = get_import_device_cache_key(394, "default")
        older_read_at = fetch_time()
        cache_module._invalidate_device_rows([key], "default", 300)
        store_device_rows([{"device_id": 394, "serial": "SN-ELAPSED-394"}], fetch_time(), "default", 0)

        store_device_rows([{"device_id": 394, "serial": "SN-OLD-394"}], older_read_at, "default", 300)

        assert not isinstance(cache.get(key), dict)

    def test_an_older_store_that_resumes_after_a_newer_store_keeps_the_newer_row(self, monkeypatch):
        """Store A reads the entry, store B writes a later read, then A writes: A must not replace the row of B."""
        import threading

        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_device_cache_key, store_device_rows

        older_read, release_older = threading.Event(), threading.Event()
        newer_asks_for_the_lock, newer_read = threading.Event(), threading.Event()
        threads = {}

        class _OlderStorePausesAfterItsRead:
            def __getattr__(self, name):
                return getattr(cache, name)

            def lock(self, *args, **kwargs):
                if threading.current_thread() is threads.get("newer"):
                    newer_asks_for_the_lock.set()
                return cache.lock(*args, **kwargs)

            def get_many(self, keys):
                stored = cache.get_many(keys)
                if threading.current_thread() is threads.get("older"):
                    older_read.set()
                    assert release_older.wait(timeout=20)
                else:
                    newer_read.set()
                return stored

        def store(serial, fetched_at):
            store_device_rows([{"device_id": 382, "serial": serial}], fetched_at, "default", 300)

        read_at = fetch_time()
        monkeypatch.setattr(f"{cache_module.__name__}.cache", _OlderStorePausesAfterItsRead())
        threads["older"] = threading.Thread(target=store, args=("SN-OLD-382", read_at))
        threads["newer"] = threading.Thread(target=store, args=("SN-NEW-382", read_at + 1))
        threads["older"].start()
        assert older_read.wait(timeout=10)
        threads["newer"].start()
        assert newer_asks_for_the_lock.wait(timeout=10)
        # The older store holds the lock, so the newer store must not read the entry before the older store ends.
        assert not newer_read.wait(timeout=0.5)
        release_older.set()
        for thread in threads.values():
            thread.join(timeout=20)
            assert not thread.is_alive()

        assert newer_read.is_set()
        assert cache.get(get_import_device_cache_key(382, "default"))["serial"] == "SN-NEW-382"

    def test_reopening_a_cached_search_keeps_the_expiry_time_of_its_read(self, librenms, monkeypatch):
        """A search read at T stays cached until T + 300; a reopen at T + 299 must not give its row a new 300 seconds."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key, get_import_search_cache_key

        row_key = get_import_device_cache_key(374, "default")
        _serve(librenms, _row(374, "warm-reopen-expiry"))
        _search(librenms)
        read_at = cache.get(get_import_search_cache_key("default", {}, {}))["fetched_at"]
        assert cache.ttl(row_key) > 290

        timeouts = []

        class _RecordsRowTimeouts:
            def __getattr__(self, name):
                return getattr(cache, name)

            def set_many(self, data, timeout=None, **kwargs):
                timeouts.extend(timeout for written in data if written == row_key)
                return cache.set_many(data, timeout=timeout, **kwargs)

        monkeypatch.setattr(f"{cache_module.__name__}.fetch_time", lambda: read_at + 299)
        with monkeypatch.context() as patch:
            patch.setattr(f"{cache_module.__name__}.cache", _RecordsRowTimeouts())
            _search(librenms)
        # The one-second entry can expire before a later read, so the test checks the timeout where the store writes.
        assert timeouts == [1]

        list_reads = len([request for request in librenms.server.requests if request["path"] == "/api/v0/devices"])
        monkeypatch.setattr(f"{cache_module.__name__}.fetch_time", lambda: read_at + 300)
        _search(librenms)
        # At T + 300 the cached list has no lifetime left, so the reopen reads LibreNMS again.
        assert [request["path"] for request in librenms.server.requests].count("/api/v0/devices") == list_reads + 1

    @pytest.mark.parametrize("store_delay", [0.000001, 1.0], ids=["inside-the-lifetime", "after-the-lifetime"])
    def test_a_one_second_timeout_leaves_no_older_row_for_the_import(self, client, librenms, monkeypatch, store_delay):
        """A read with a one-second timeout replaces the older row, or deletes it when its own lifetime has elapsed."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils import filters
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        key = get_import_device_cache_key(375, "default")
        writes, deletes = [], []

        class _RecordsRowChanges:
            def __getattr__(self, name):
                return getattr(cache, name)

            def set_many(self, data, timeout=None, **kwargs):
                writes.extend((written, value["serial"], timeout) for written, value in data.items())
                return cache.set_many(data, timeout=timeout, **kwargs)

            def delete_many(self, keys, **kwargs):
                deletes.extend(keys)
                return cache.delete_many(keys, **kwargs)

        row = _row(375, "warm-short-timeout", serial="SN-OLD-375")
        _serve(librenms, row)
        _search(librenms)
        _librenms_now_reports(librenms, {**row, "serial": "SN-NEW-375"})
        read_at = cache_module.fetch_time()
        clock = iter([read_at])
        with monkeypatch.context() as patch:
            patch.setattr(librenms.api, "cache_timeout", 1)
            patch.setattr(f"{cache_module.__name__}.cache", _RecordsRowChanges())
            # The list read gets the first time; each later clock read comes *store_delay* after it.
            for module in (filters, cache_module):
                patch.setattr(f"{module.__name__}.fetch_time", lambda: next(clock, read_at + store_delay))
            _search(librenms)

        # The one-second entry can expire before a later read, so the test checks the store where it writes.
        row_writes = [(serial, timeout) for written, serial, timeout in writes if written == key]
        expected = ([("SN-NEW-375", pytest.approx(1 - store_delay))], False) if store_delay < 1 else ([], True)
        assert (row_writes, key in deletes) == expected
        assert _import(client, row).serial == "SN-NEW-375"

    def test_a_fetch_that_cannot_store_its_raw_rows_drops_the_older_row(self, client, librenms, monkeypatch):
        """The page shows the new serial; the import must not read the old raw row, so it reads the row live."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils import filters
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        row = _row(363, "warm-partial-write", serial="SN-OLD-363")
        _serve(librenms, row)
        _search(librenms)
        _librenms_now_reports(librenms, {**row, "serial": "SN-NEW-363"})
        failing = _FailFirstRowWrite(get_import_device_cache_key(363, "default"))
        with monkeypatch.context() as patch:
            for module in (filters, cache_module):
                patch.setattr(module, "cache", failing)
            shown = _search(librenms)

        assert failing.failed
        assert list(shown) == [363]
        assert _shared_serial(row) is None
        assert _import(client, row).serial == "SN-NEW-363"

    def test_a_full_cache_outage_still_returns_the_fetched_rows(self, librenms, monkeypatch):
        """Redis is down for the device list and for the raw row store; the search still shows what LibreNMS holds."""
        from netbox_librenms_plugin.import_utils import cache as cache_module
        from netbox_librenms_plugin.import_utils import filters
        from netbox_librenms_plugin.import_utils.filters import get_librenms_devices_for_import

        _serve(librenms, _row(373, "warm-cache-down"))
        for module in (filters, cache_module):
            monkeypatch.setattr(module, "cache", _DeadCache())

        assert [row["device_id"] for row in get_librenms_devices_for_import(librenms.api, filters={})] == [373]
        rows = get_librenms_devices_for_import(librenms.api, filters={}, force_refresh=True)
        assert [row["device_id"] for row in rows] == [373]

    def test_a_row_without_a_librenms_id_leaves_the_search_and_its_valid_rows(self, librenms):
        """LibreNMS rows without a valid ID get no shared row; the valid row is returned and stored for the import."""
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.filters import get_librenms_devices_for_import

        row = _row(371, "warm-valid-row", hardware="Valid hardware")
        missing = {key: value for key, value in row.items() if key != "device_id"}
        invalid = {**row, "device_id": "abc"}
        # A text ID that names a device reaches every later reader, and the table URLs, as an int.
        spaced = {**_row(377, "warm-spaced-id", hardware="Valid hardware"), "device_id": " 377 "}
        signed = {**_row(378, "warm-signed-id", hardware="Valid hardware"), "device_id": "+378"}
        _serve(librenms, row)
        librenms.server.register(
            "/api/v0/devices", {"status": "ok", "devices": [missing, row, invalid, spaced, signed]}
        )

        rows = get_librenms_devices_for_import(librenms.api, filters={"hardware": "Valid hardware"}, force_refresh=True)

        assert [found.get("device_id") for found in rows] == [371, 377, 378]
        assert all(type(found["device_id"]) is int for found in rows)
        assert cache.get(get_import_device_cache_key(371, "default"))["hostname"] == row["hostname"]

    def test_a_cached_row_of_another_device_is_read_live(self, librenms):
        """The cache holds the row of 368 under the key of 367; the fetch of 367 reads 367 from LibreNMS."""
        from netbox_librenms_plugin.import_utils.cache import device_row, fetch_time, get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        right = _row(367, "warm-right-row", serial="SN-RIGHT-367")
        wrong = device_row(_row(368, "warm-wrong-row", serial="SN-WRONG-368"), fetch_time())
        _serve(librenms, right)
        cache.set(get_import_device_cache_key(367, "default"), wrong, timeout=300)

        fetched = fetch_device_with_cache(367, librenms.api)

        assert (fetched["device_id"], fetched["serial"]) == (367, "SN-RIGHT-367")
        assert cache.get(get_import_device_cache_key(367, "default"))["device_id"] == 367

    def test_a_selection_that_is_no_librenms_id_is_refused_without_a_server_error(self, client, librenms):
        """The confirmation refuses "0" and "-1" visibly and keeps the valid selection; the import writes nothing."""
        from dcim.models import Device
        from django.urls import reverse

        row = _row(370, "warm-bad-selection")
        _serve(librenms, row)
        _search(librenms)
        role = _shared_infra()[3]
        client.force_login(make_superuser("warm-bad-selection-user"))
        data = {"server_key": "default", "select": ["0", "-1", "370"], "role_370": str(role.pk)}

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"), data, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert 'name="select" value="370"' in content
        assert 'name="select" value="0"' not in content
        assert response.context["device_count"] == 1
        assert [device_id for device_id, _error in response.context["refused"]] == [0, -1]
        assert all(error in content for _device_id, error in response.context["refused"])
        imported = client.post(reverse("plugins:netbox_librenms_plugin:bulk_import_devices"), data)
        assert imported.status_code == 302
        assert not Device.objects.filter(name=row["hostname"]).exists()

    def test_a_row_that_a_client_filter_drops_gives_the_import_its_new_serial(self, client, librenms):
        """A hardware search reads every device from LibreNMS; the row it does not show still stores its new serial."""
        row = _row(364, "warm-filtered-row", serial="SN-OLD-364")
        other = _row(365, "warm-filtered-other", hardware="Other hardware")
        _serve(librenms, row, other)
        _search(librenms)
        _serve(librenms, {**row, "serial": "SN-NEW-364"}, other)

        _search_hardware(librenms, "Other hardware")

        assert _shared_serial(row) == "SN-NEW-364"
        assert _import(client, row).serial == "SN-NEW-364"

    def test_a_mapping_action_keeps_the_read_time_of_the_row_that_it_reads(self, client, librenms):
        """The DeviceType mapping action reads the row live after the shared row expired; an older search stays older."""
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        row = _row(369, "warm-mapping-row", serial="SN-OLD-369")
        _serve(librenms, row)
        _search(librenms)
        _serve(librenms, {**row, "serial": "SN-NEW-369"})
        cache.delete(get_import_device_cache_key(369, "default"))
        client.force_login(make_superuser("warm-mapping-user"))
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:add_device_type_mapping", kwargs={"device_id": 369}),
            with_shown(client, 369, {"device_type_id": str(_shared_infra()[2].pk), "server_key": "default"}),
            headers={"HX-Request": "true"},
        )
        assert response.status_code == 200

        _search(librenms)

        assert _shared_serial(row) is None
        assert _import(client, row).serial == "SN-NEW-369"

    @pytest.mark.parametrize("mapping", ["device_type", "platform"])
    def test_a_mapping_action_renders_the_modal_and_the_row_from_one_row(self, client, librenms, mapping):
        """Another search stores newer hardware during the mapping action; the modal and the row show one row."""
        from dcim.models import Platform
        from django.db import connection
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.cache import cached_device_rows, fetch_time, store_device_rows

        device_id = 372 if mapping == "device_type" else 373
        row = _row(device_id, f"warm-mapping-swap-{device_id}", hardware=f"Warm mapped hw {device_id}")
        _serve(librenms, row)
        _search(librenms)
        newer = {**row, "hardware": f"Warm newer hw {device_id}"}
        stored = []

        def store_newer_row(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            # Another search stores a newer LibreNMS row just after this request writes the mapping.
            if sql.startswith('INSERT INTO "netbox_librenms_plugin_devicetypemapping"'):
                store_device_rows([newer], fetch_time(), "default", 300)
                stored.append(sql)
            return result

        def live_read_then_newer_row(**_request):
            # Another search stores a newer row just after the live read that follows the platform mapping write.
            store_device_rows([newer], fetch_time() + 60, "default", 300)
            stored.append("live read")
            return 200, {"status": "ok", "devices": [row]}

        if mapping == "device_type":
            url, data = "add_device_type_mapping", {"device_type_id": str(_shared_infra()[2].pk)}
        else:
            url, data = (
                "add_platform_mapping",
                {"platform_id": str(Platform.objects.create(name="wm-373", slug="wm-373").pk)},
            )
            librenms.server.register(f"/api/v0/devices/{device_id}", live_read_then_newer_row)
        client.force_login(make_superuser(f"warm-mapping-swap-user-{device_id}"))
        with connection.execute_wrapper(store_newer_row):
            response = client.post(
                reverse(f"plugins:netbox_librenms_plugin:{url}", kwargs={"device_id": device_id}),
                with_shown(client, device_id, {**data, "server_key": "default"}),
                headers={"HX-Request": "true"},
            )

        # The newer row was really stored during the request, so the response could have read it.
        assert stored
        assert cached_device_rows([device_id], "default")[device_id]["hardware"] == newer["hardware"]
        modal, table_row = response.content.decode().split("<table><tbody>", 1)
        for part in (modal, table_row):
            assert (row["hardware"] in part, newer["hardware"] in part) == (True, False)

    @pytest.mark.parametrize("action", ["add_platform_mapping", "create_platform_from_import"])
    def test_a_platform_write_renders_the_modal_and_the_row_from_its_one_read(self, client, librenms, action):
        """LibreNMS misses each read after the first; the write, the modal and the row use that first read."""
        from dcim.models import Platform
        from django.urls import reverse

        from netbox_librenms_plugin.models import PlatformMapping

        device_id = 389 if action == "add_platform_mapping" else 390
        row = _row(device_id, f"warm-one-read-{device_id}", os=f"one-read-os-{device_id}")
        _serve(librenms, row)
        _search(librenms)
        if action == "add_platform_mapping":
            platform = Platform.objects.create(name=f"one-read-{device_id}", slug=f"one-read-{device_id}")
            data = {"platform_id": str(platform.pk)}
        else:
            data = {"platform_name": f"one-read-{device_id}", "librenms_os": row["os"]}
        client.force_login(make_superuser(f"warm-one-read-user-{device_id}"))
        data = with_shown(client, device_id, {**data, "server_key": "default"})
        reads = []

        def miss_after_the_first_read(**_request):
            reads.append(1)
            if len(reads) > 1:
                return 404, {"status": "error", "message": "Device does not exist"}
            return 200, {"status": "ok", "devices": [row]}

        librenms.server.register(f"/api/v0/devices/{device_id}", miss_after_the_first_read)

        response = client.post(
            reverse(f"plugins:netbox_librenms_plugin:{action}", args=[device_id]), data, headers={"HX-Request": "true"}
        )

        assert response.status_code == 200
        assert f'id="device-row-{device_id}"' in response.content.decode()
        assert len(reads) == 1
        if action == "add_platform_mapping":
            assert PlatformMapping.objects.filter(librenms_os=row["os"], netbox_platform=platform).exists()
        else:
            assert Platform.objects.filter(name=f"one-read-{device_id}").exists()

    def test_two_forms_of_one_device_id_share_one_row(self, librenms):
        """LibreNMS can report the ID 366 as the text "0366"; both forms are one device, so the newer row wins."""
        from netbox_librenms_plugin.import_utils.cache import fetch_time, store_device_rows
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        row = _row(366, "warm-padded-id", serial="SN-OLD-366")
        _serve(librenms, row)
        _search(librenms)

        store_device_rows([{**row, "device_id": "0366", "serial": "SN-NEW-366"}], fetch_time(), "default", 300)

        assert fetch_device_with_cache(366, librenms.api)["serial"] == "SN-NEW-366"

    def test_a_padded_id_of_a_live_read_reaches_the_dialog_and_the_cache_as_an_int(self, librenms):
        """LibreNMS answers the read of device 386 with the ID " 386 "; the row must name role_386, as the import."""
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        row = _row(386, "warm-padded-detail-id")
        librenms.server.register("/api/v0/devices/386", {"status": "ok", "devices": [{**row, "device_id": " 386 "}]})

        assert fetch_device_with_cache(386, librenms.api)["device_id"] == 386
        assert cache.get(get_import_device_cache_key(386, "default"))["device_id"] == 386

    def test_a_padded_id_reaches_the_import_seed_and_the_store_as_an_int(self, librenms):
        """The import pre-check reads "0387" for device 387, and a store gets "+388"; both rows carry the int ID."""
        from netbox_librenms_plugin.import_utils.bulk_import import detect_collisions_for_device_ids
        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_device_cache_key, store_device_rows

        row = _row(387, "warm-padded-precheck-id")
        librenms.server.register("/api/v0/devices/387", {"status": "ok", "devices": [{**row, "device_id": "0387"}]})
        seeded = {}

        detect_collisions_for_device_ids([387], librenms.api, libre_devices_cache=seeded)
        store_device_rows([{**row, "device_id": "+388"}], fetch_time(), "default", 300)

        assert seeded[387]["device_id"] == 387
        assert cache.get(get_import_device_cache_key(388, "default"))["device_id"] == 388

    def test_a_detail_read_that_names_another_device_stores_no_row(self, client, librenms):
        """LibreNMS answers the read of device 367 with the row of device 368; the row of 368 stays as it was."""
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        row = _row(368, "warm-other-detail", serial="SN-RIGHT-368")
        _serve(librenms, row)
        _search(librenms)
        librenms.server.register("/api/v0/devices/367", {"status": "ok", "devices": [{**row, "serial": "SN-WRONG"}]})

        assert fetch_device_with_cache(367, librenms.api) is None
        assert _shared_serial(row) == "SN-RIGHT-368"
        assert _import(client, row).serial == "SN-RIGHT-368"

    def test_the_import_response_does_not_restore_a_deleted_row(self, client, librenms, monkeypatch):
        """The import reads the cached row; another request then deletes it; the rendered rows must not store it."""
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.cache import cached_device_rows, forget_device_row
        from netbox_librenms_plugin.views.imports import actions

        row = _row(391, "warm-import-response-deleted")
        _serve(librenms, row)
        _search(librenms)
        assert 391 in cached_device_rows([391], "default")
        imported = actions.bulk_import_devices

        def import_while_another_request_deletes_the_row(*args, **kwargs):
            result = imported(*args, **kwargs)
            forget_device_row(391, "default")
            return result

        monkeypatch.setattr(actions, "bulk_import_devices", import_while_another_request_deletes_the_row)
        client.force_login(make_superuser("warm-import-response-deleted"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
            {"server_key": "default", "select": ["391"], "role_391": str(_shared_infra()[3].pk)},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert 'id="device-row-391"' in response.content.decode()
        assert cached_device_rows([391], "default") == {}


class TestCachedLibreNMSInputs:
    """A warm search reads the device list, the stack detection and the chassis inventory from the cache."""

    def _rows(self, librenms):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.tests.test_bulk_import_job_control import _register_stack

        _site, manufacturer, _type, _role = _shared_infra()
        chassis_type = DeviceType.objects.create(manufacturer=manufacturer, model="WARM-CHASSIS", slug="warm-chassis")
        stack = _row(5530, "warm-cached-stack", serial="SN-CACHED-1")
        _register_stack(librenms, 5530, stack, [_chassis(100, "SN-CACHED-1"), _chassis(200, "SN-CACHED-2", position=2)])
        unmatched = _row(5531, "warm-cached-chassis", hardware="NO-SUCH-HARDWARE")
        librenms.server.register("/api/v0/devices/5531", {"status": "ok", "devices": [unmatched]})
        librenms.server.vc_inventory_callable(
            5531, [{"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "WARM-CHASSIS"}], {}
        )
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [stack, unmatched]})
        return chassis_type

    def test_a_warm_search_sends_no_librenms_request(self, librenms):
        chassis_type = self._rows(librenms)
        cold = _search(librenms, clear_cache=True)
        assert cold[5530]["virtual_chassis"]["is_stack"] is True
        assert cold[5531]["device_type"]["device_type"] == chassis_type
        librenms.server.requests.clear()

        warm = _search(librenms)

        assert librenms.server.requests == []
        assert warm[5530]["virtual_chassis"]["is_stack"] is True
        assert (warm[5531]["device_type"]["device_type"], warm[5531]["device_type"]["match_type"]) == (
            chassis_type,
            "chassis",
        )

    def test_a_device_without_inventory_rows_is_read_once(self, librenms):
        """LibreNMS answers 404 for a device that holds no inventory rows; the warm search reads that from the cache."""
        unmatched = _row(5532, "warm-empty-inventory", hardware="NO-SUCH-HARDWARE-EMPTY", ip="")
        librenms.server.register("/api/v0/devices/5532", {"status": "ok", "devices": [unmatched]})
        librenms.server.register("/api/v0/inventory/5532", {"status": "error", "message": "No inventory"}, status=404)
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [unmatched]})
        cold = _search(librenms, clear_cache=True)
        assert cold[5532]["device_type"]["device_type"] is None
        librenms.server.requests.clear()

        _search(librenms)

        assert librenms.server.requests == []

    @staticmethod
    def _search_job(*, clear_cache=True):
        """Run a search job; return the job and the chassis model texts that it read for each device."""
        from uuid import uuid4

        from core.choices import JobStatusChoices
        from core.models import Job

        from netbox_librenms_plugin.import_utils.cache import filter_job_rows
        from netbox_librenms_plugin.jobs import FilterDevicesJob

        job = Job.objects.create(name="Search", user=make_superuser(f"warm-job-{uuid4().hex}"), job_id=uuid4(), data={})
        FilterDevicesJob.handle(
            job=job,
            filters={},
            vc_detection_enabled=True,
            clear_cache=clear_cache,
            show_disabled=True,
            server_key="default",
        )
        job.refresh_from_db()
        assert job.status == JobStatusChoices.STATUS_COMPLETED, job.error
        return job, filter_job_rows(job.pk)["chassis_models"]

    @pytest.mark.parametrize("runner", ["search", "job"])
    def test_clear_cache_reads_the_chassis_inventory_again(self, librenms, runner):
        self._rows(librenms)
        _search(librenms, clear_cache=True)
        librenms.server.requests.clear()

        if runner == "search":
            _search(librenms, clear_cache=True)
        else:
            self._search_job()

        chassis_reads = [
            request
            for request in librenms.server.requests
            if request["path"] == "/api/v0/inventory/5531" and request["query"].get("entPhysicalClass") == ["chassis"]
        ]
        assert len(chassis_reads) == 1

    def test_the_import_matches_the_device_type_on_a_live_chassis_read(self, client, librenms):
        """LibreNMS corrects the chassis model after a search; the import must not use the cached model."""
        from dcim.models import DeviceType

        self._rows(librenms)
        _search(librenms)
        corrected = DeviceType.objects.create(
            manufacturer=_shared_infra()[1], model="WARM-CORRECTED", slug="warm-corrected"
        )
        librenms.server.vc_inventory_callable(
            5531, [{"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "WARM-CORRECTED"}], {}
        )

        assert _import(client, {"device_id": 5531, "hostname": "warm-cached-chassis"}).device_type == corrected

    def test_a_warm_search_job_reads_the_chassis_inventory_from_the_cache(self, librenms):
        chassis_type = self._rows(librenms)
        _search(librenms, clear_cache=True)
        librenms.server.requests.clear()

        _job, models = self._search_job(clear_cache=False)

        assert librenms.server.requests == []
        assert models[5531] == [chassis_type.model]

    def test_the_job_page_shows_the_chassis_model_that_the_job_read(self, client, librenms):
        """A later Clear Cache search caches the corrected model; the job page keeps the model of its job."""
        from dcim.models import DeviceType
        from django.urls import reverse

        chassis_type = self._rows(librenms)
        job, _models = self._search_job()
        DeviceType.objects.create(manufacturer=_shared_infra()[1], model="WARM-CORRECTED", slug="warm-corrected")
        librenms.server.vc_inventory_callable(
            5531, [{"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "WARM-CORRECTED"}], {}
        )
        assert _search(librenms, clear_cache=True)[5531]["device_type"]["device_type"].model == "WARM-CORRECTED"
        client.force_login(job.user)

        response = client.get(reverse("plugins:netbox_librenms_plugin:librenms_import"), {"job_id": job.pk})

        rows = {row["device_id"]: row["_validation"] for row in response.context["table"].data}
        assert rows[5531]["device_type"]["device_type"] == chassis_type

    @pytest.mark.parametrize("runner", ["search", "job"])
    def test_clear_cache_reads_the_corrected_model_when_the_delete_fails(self, librenms, monkeypatch, runner):
        """Redis refuses only the Clear Cache delete; the refresh must not read the older cached model."""
        from dcim.models import DeviceType

        from netbox_librenms_plugin.import_utils import bulk_import
        from netbox_librenms_plugin.import_utils.cache import get_chassis_inventory_cache_key

        self._rows(librenms)
        _search(librenms)
        DeviceType.objects.create(manufacturer=_shared_infra()[1], model="WARM-CORRECTED", slug="warm-corrected")
        librenms.server.vc_inventory_callable(
            5531, [{"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "WARM-CORRECTED"}], {}
        )
        failing = _RefuseKey(get_chassis_inventory_cache_key(5531, "default"), operations=("delete_many",))
        monkeypatch.setattr(bulk_import, "cache", failing)

        if runner == "search":
            models = _search(librenms, clear_cache=True)[5531]["device_type"]["device_type"].model
        else:
            (models,) = self._search_job()[1][5531]

        assert failing.refused == ["delete_many"]
        assert models == "WARM-CORRECTED"

    def test_a_failed_clear_cache_chassis_read_leaves_no_older_model(self, librenms):
        """Clear Cache cannot read the chassis inventory; the next warm search must not show the model cached before."""
        from dcim.models import DeviceType

        self._rows(librenms)
        _search(librenms)
        for path in ("/api/v0/inventory/5531", "/api/v0/inventory/5531/all"):
            librenms.server.register(path, {"status": "error", "message": "LibreNMS is down"}, status=500, method="GET")
        assert _search(librenms, clear_cache=True)[5531]["device_type"]["device_type"] is None
        corrected = DeviceType.objects.create(
            manufacturer=_shared_infra()[1], model="WARM-CORRECTED", slug="warm-corrected"
        )
        librenms.server.vc_inventory_callable(
            5531, [{"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "WARM-CORRECTED"}], {}
        )

        warm = _search(librenms)

        assert warm[5531]["device_type"]["device_type"] == corrected

    def test_a_failed_chassis_read_after_a_failed_clear_cache_delete_leaves_no_older_model(self, librenms, monkeypatch):
        """Redis refuses the Clear Cache delete and LibreNMS fails the chassis read; no older model stays cached."""
        from dcim.models import DeviceType

        from netbox_librenms_plugin.import_utils import bulk_import
        from netbox_librenms_plugin.import_utils.cache import get_chassis_inventory_cache_key

        self._rows(librenms)
        _search(librenms)
        key = get_chassis_inventory_cache_key(5531, "default")
        assert cache.get(key) is not None
        for path in ("/api/v0/inventory/5531", "/api/v0/inventory/5531/all"):
            librenms.server.register(path, {"status": "error", "message": "LibreNMS is down"}, status=500, method="GET")
        failing = _RefuseKey(key, operations=("delete_many",))
        with monkeypatch.context() as patch:
            patch.setattr(bulk_import, "cache", failing)
            assert _search(librenms, clear_cache=True)[5531]["device_type"]["device_type"] is None

        assert failing.refused == ["delete_many"]
        assert cache.get(key) is None
        corrected = DeviceType.objects.create(
            manufacturer=_shared_infra()[1], model="WARM-CORRECTED", slug="warm-corrected"
        )
        librenms.server.vc_inventory_callable(
            5531, [{"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "WARM-CORRECTED"}], {}
        )
        assert _search(librenms)[5531]["device_type"]["device_type"] == corrected

    def test_an_import_whose_chassis_write_fails_leaves_no_older_model(self, client, librenms, monkeypatch):
        """The import reads the corrected model and Redis refuses its write; no older model stays for a search."""
        from dcim.models import DeviceType

        from netbox_librenms_plugin.import_utils import device_operations
        from netbox_librenms_plugin.import_utils.cache import get_chassis_inventory_cache_key

        self._rows(librenms)
        _search(librenms)
        key = get_chassis_inventory_cache_key(5531, "default")
        assert cache.get(key) is not None
        corrected = DeviceType.objects.create(
            manufacturer=_shared_infra()[1], model="WARM-CORRECTED", slug="warm-corrected"
        )
        librenms.server.vc_inventory_callable(
            5531, [{"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "WARM-CORRECTED"}], {}
        )
        failing = _RefuseKey(key, operations=("set",))
        with monkeypatch.context() as patch:
            patch.setattr(device_operations, "cache", failing)
            imported = _import(client, {"device_id": 5531, "hostname": "warm-cached-chassis"})

        assert "set" in failing.refused
        assert imported.device_type == corrected
        assert cache.get(key) is None

    @pytest.mark.parametrize("clear_cache", [False, True])
    def test_a_chassis_cache_outage_keeps_the_chassis_match(self, librenms, monkeypatch, clear_cache):
        """Redis refuses every operation on the chassis inventory entry; the search reads LibreNMS and matches."""
        from netbox_librenms_plugin.import_utils import bulk_import, device_operations
        from netbox_librenms_plugin.import_utils.cache import get_chassis_inventory_cache_key

        chassis_type = self._rows(librenms)
        failing = _RefuseKey(get_chassis_inventory_cache_key(5531, "default"))
        for module in (bulk_import, device_operations):
            monkeypatch.setattr(module, "cache", failing)

        shown = _search(librenms, clear_cache=clear_cache)

        assert failing.refused
        assert (shown[5531]["device_type"]["device_type"], shown[5531]["device_type"]["match_type"]) == (
            chassis_type,
            "chassis",
        )

    def test_a_failed_clear_cache_inventory_read_leaves_no_older_detection_to_import(self, client, librenms):
        """The Clear Cache read of a cached stack fails; the search and the import must not use the older members."""
        from dcim.models import Device, VirtualChassis
        from django.urls import reverse

        from netbox_librenms_plugin.tests.test_bulk_import_job_control import _register_stack

        row = _row(394, "warm-failed-refresh-stack", serial="SN-FAILED-REFRESH-1")
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
        members = [_chassis(100, "SN-FAILED-REFRESH-1"), _chassis(200, "SN-FAILED-REFRESH-2", position=2)]
        _register_stack(librenms, 394, row, members)
        assert _search(librenms, clear_cache=True)[394]["virtual_chassis"]["member_count"] == 2
        for path in ("/api/v0/inventory/394", "/api/v0/inventory/394/all"):
            librenms.server.register(path, {"status": "error", "message": "down"}, status=500, method="GET")

        refreshed = _search(librenms, clear_cache=True)[394]["virtual_chassis"]
        client.force_login(make_superuser("warm-failed-refresh-stack"))
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
            {"server_key": "default", "select": ["394"], "role_394": str(_shared_infra()[3].pk)},
        )

        assert refreshed["detection_failed"] is True
        assert response.status_code == 302
        assert not Device.objects.filter(serial__startswith="SN-FAILED-REFRESH").exists()
        assert not VirtualChassis.objects.exists()

    def test_a_failed_clear_cache_read_leaves_no_detection_of_earlier_rules_to_import(self, client, librenms):
        """A rule edit, a failed Clear Cache read, and a rule revert: the import must not use the earlier detection."""
        from dcim.models import Device, VirtualChassis
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.test_bulk_import_job_control import _register_stack

        rule = NormalizationRule.objects.create(
            scope=NormalizationRule.SCOPE_SERIAL, match_pattern=r"^REVERT:(.+)$", replacement=r"\1", priority=100
        )
        row = _row(395, "warm-failed-revert-stack", serial="SN-FAILED-REVERT-1")
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
        members = [_chassis(100, "SN-FAILED-REVERT-1"), _chassis(200, "SN-FAILED-REVERT-2", position=2)]
        _register_stack(librenms, 395, row, members)
        assert _search(librenms, clear_cache=True)[395]["virtual_chassis"]["member_count"] == 2
        NormalizationRule.objects.filter(pk=rule.pk).update(priority=200)
        for path in ("/api/v0/inventory/395", "/api/v0/inventory/395/all"):
            librenms.server.register(path, {"status": "error", "message": "down"}, status=500, method="GET")

        refreshed = _search(librenms, clear_cache=True)[395]["virtual_chassis"]
        NormalizationRule.objects.filter(pk=rule.pk).update(priority=100)
        client.force_login(make_superuser("warm-failed-revert-stack"))
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
            {"server_key": "default", "select": ["395"], "role_395": str(_shared_infra()[3].pk)},
        )

        assert refreshed["detection_failed"] is True
        assert response.status_code == 302
        assert not Device.objects.filter(serial__startswith="SN-FAILED-REVERT").exists()
        assert not VirtualChassis.objects.exists()

    @pytest.mark.parametrize("now_a_stack", [True, False], ids=["replaced-member", "no-stack"])
    def test_a_failed_clear_cache_detection_write_leaves_no_older_detection_to_import(
        self, client, librenms, monkeypatch, now_a_stack
    ):
        """LibreNMS reports a new detection but its cache write fails; the search and the import must not use the older members."""
        from dcim.models import Device
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils import virtual_chassis as vc_module
        from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test
        from netbox_librenms_plugin.tests.test_bulk_import_job_control import _register_stack

        row = _row(396, "warm-failed-write-stack", serial="SN-FAILED-WRITE-1")
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
        members = [_chassis(100, "SN-FAILED-WRITE-1"), _chassis(200, "SN-FAILED-WRITE-2", position=2)]
        _register_stack(librenms, 396, row, members)
        assert _search(librenms, clear_cache=True)[396]["virtual_chassis"]["member_count"] == 2
        if now_a_stack:
            _register_stack(librenms, 396, row, [members[0], _chassis(300, "SN-FAILED-WRITE-3", position=2)])
        else:
            librenms.server.vc_inventory_callable(396, [], {})
        failing = _FailFirstRowWrite(vc_module._vc_cache_key(librenms.api, 396))
        monkeypatch.setattr(vc_module, "cache", failing)

        refreshed = _search(librenms, clear_cache=True)[396]["virtual_chassis"]
        client.force_login(make_superuser("warm-failed-write-stack"))
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
            {"server_key": "default", "select": ["396"], "role_396": str(_shared_infra()[3].pk)},
        )

        assert failing.failed
        # The search validation reads LibreNMS again, as the older detection is gone.
        assert [member["serial"] for member in refreshed["members"]] == (
            ["SN-FAILED-WRITE-1", "SN-FAILED-WRITE-3"] if now_a_stack else []
        )
        assert response.status_code == 302
        assert not Device.objects.filter(serial="SN-FAILED-WRITE-2").exists()
        assert Device.objects.filter(serial="SN-FAILED-WRITE-3").exists() is now_a_stack
        # A refusal redirects too, so the import itself must show: the device and its mapping, in a chassis or not.
        imported = Device.objects.get(serial="SN-FAILED-WRITE-1")
        assert stored_mapping_for_test(imported) == {"default": 396}
        assert (imported.virtual_chassis_id is not None) is now_a_stack

    def test_a_detection_that_can_be_neither_written_nor_deleted_fails_the_device(self, librenms, monkeypatch):
        """Redis refuses the write and the delete of a new detection; the device reports a failed read, not a stack."""
        from redis.exceptions import ConnectionError as RedisConnectionError

        from netbox_librenms_plugin.import_utils import virtual_chassis as vc_module
        from netbox_librenms_plugin.tests.test_bulk_import_job_control import _register_stack

        row = _row(397, "warm-failed-delete-stack", serial="SN-FAILED-DELETE-1")
        librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
        members = [_chassis(100, "SN-FAILED-DELETE-1"), _chassis(200, "SN-FAILED-DELETE-2", position=2)]
        _register_stack(librenms, 397, row, members)
        key = vc_module._vc_cache_key(librenms.api, 397)

        class _WriteRefusingCache(_FailFirstRowWrite):
            def delete_pattern(self, *_args, **_kwargs):
                raise RedisConnectionError("the cache delete failed")

        monkeypatch.setattr(vc_module, "cache", _WriteRefusingCache(key))

        detection = vc_module.get_virtual_chassis_data(librenms.api, 397, force_refresh=True)

        assert detection["detection_failed"] is True
        assert detection["members"] == []

    @pytest.mark.parametrize("other_server", ["lab_42", "lab\\west"], ids=["underscore", "backslash"])
    def test_forgetting_the_detections_of_one_device_keeps_other_servers_and_removes_its_own(self, other_server):
        """The removal matches exactly one device on one server, whatever characters the server key holds."""
        from types import SimpleNamespace

        from netbox_librenms_plugin.import_utils import virtual_chassis as vc_module
        from netbox_librenms_plugin.serial_identity import SerialRules

        rules = SerialRules(())
        target, other = (
            SimpleNamespace(server_key=other_server.replace("_42", "")),
            SimpleNamespace(server_key=other_server),
        )
        if other_server == "lab_42":
            # Device 42 on server "lab" and device 7 on server "lab_42" must not share a key prefix.
            keys = {
                "target": vc_module._vc_cache_key(target, 42, rules),
                "other": vc_module._vc_cache_key(other, 7, rules),
            }
            forget = (target, 42)
        else:
            keys = {"target": vc_module._vc_cache_key(other, 42, rules)}
            forget = (other, 42)
        for key in keys.values():
            cache.set(key, {"is_stack": True}, timeout=300)

        vc_module._forget_detections(*forget)

        assert cache.get(keys["target"]) is None
        if "other" in keys:
            assert cache.get(keys["other"]) == {"is_stack": True}

    def test_a_failed_rule_read_leaves_no_older_detection(self, librenms, monkeypatch):
        """A database error while the detection reads its serial rules removes the cached detections of the device."""
        from django.db import DatabaseError

        from netbox_librenms_plugin.import_utils import virtual_chassis as vc_module
        from netbox_librenms_plugin.serial_identity import SerialRules

        rules = SerialRules(())
        key = vc_module._vc_cache_key(librenms.api, 398, rules)
        cache.set(key, {"is_stack": True, "members": []}, timeout=300)

        def refuse(*_args, **_kwargs):
            raise DatabaseError("the serial rules could not be read")

        # The database is the boundary that fails here.
        monkeypatch.setattr(vc_module, "_vc_cache_key", refuse)
        detection = vc_module.get_virtual_chassis_data(librenms.api, 398, force_refresh=True, serial_rules=rules)

        assert detection["detection_failed"] is True
        assert cache.get(key) is None

    def test_a_rule_edit_after_the_clear_cache_prefetch_gives_validation_the_fresh_detection(
        self, librenms, monkeypatch
    ):
        """The prefetch reads the new stack; a rule edit restores rules of an old detection; validation keeps the read."""
        from netbox_librenms_plugin.import_utils import bulk_import
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.test_bulk_import_job_control import _register_stack

        rule = NormalizationRule.objects.create(
            scope=NormalizationRule.SCOPE_SERIAL, match_pattern=r"^RULE-EDIT:(.+)$", replacement=r"\1", priority=100
        )
        row = _row(393, "warm-rule-edit-prefetch", serial="SN-RULE-EDIT-1")
        _serve(librenms, row)
        # Under these rules the cache holds the detection of a device that is no stack yet.
        assert _search(librenms, clear_cache=True)[393]["virtual_chassis"]["is_stack"] is False
        NormalizationRule.objects.filter(pk=rule.pk).update(priority=200)
        _register_stack(
            librenms, 393, row, [_chassis(100, "SN-RULE-EDIT-1"), _chassis(200, "SN-RULE-EDIT-2", position=2)]
        )
        prefetch = bulk_import.prefetch_vc_data_for_devices

        def prefetch_then_restore_the_rule(*args, **kwargs):
            prefetch(*args, **kwargs)
            # Another request commits a rule edit that gives back the rules of the old detection.
            NormalizationRule.objects.filter(pk=rule.pk).update(priority=100)

        monkeypatch.setattr(f"{bulk_import.__name__}.prefetch_vc_data_for_devices", prefetch_then_restore_the_rule)

        assert _search(librenms, clear_cache=True)[393]["virtual_chassis"]["is_stack"] is True


class TestSearchMetadata:
    """The search metadata records the serial rule version that the cached stack detection keys on."""

    def test_a_search_keeps_its_rows_when_the_serial_rule_version_cannot_be_read(self, librenms):
        """A VM row reads no serial rule, so only the metadata stamp reads them; its failure skips only the metadata."""
        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key
        from netbox_librenms_plugin.tests.lock_conflict_helpers import aborting_statement

        vm = make_vm("search-stamp-unreadable-vm")
        _serve(librenms, _row(5550, vm.name, serial="-"))

        with aborting_statement(
            lambda sql, params: '"netbox_librenms_plugin_normalizationrule"' in sql and "serial" in (params or ())
        ) as failed:
            rows = process_device_filters(
                librenms.api, {}, vc_detection_enabled=False, clear_cache=True, show_disabled=True
            )

        assert failed
        assert [(row["device_id"], row["_validation"]["existing_device"]) for row in rows] == [(5550, vm)]
        assert cache.get(get_cache_metadata_key("default", {}, False)) is None

    def test_a_rule_edit_keeps_the_countdown_of_the_cached_list(self, librenms):
        """A list read 240 seconds ago and a rule edit: the rebuilt metadata counts down from that read, not now."""
        from datetime import datetime

        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key, get_import_search_cache_key
        from netbox_librenms_plugin.models import NormalizationRule

        _serve(librenms, _row(5551, "search-countdown-rule-edit"))
        _search(librenms)
        list_key = get_import_search_cache_key("default", {}, {})
        cached_list = cache.get(list_key)
        read_at = cached_list["fetched_at"] - 240
        cache.set(list_key, {**cached_list, "fetched_at": read_at}, timeout=60)
        metadata_key = get_cache_metadata_key("default", {}, True)
        version = cache.get(metadata_key)["serial_rules"]
        NormalizationRule.objects.create(scope="serial", match_pattern=r"^COUNTDOWN-(.+)$", replacement=r"\1")

        _search(librenms)

        metadata = cache.get(metadata_key)
        assert metadata["serial_rules"] != version
        assert datetime.fromisoformat(metadata["cached_at"]).timestamp() == pytest.approx(read_at, abs=1)

    def test_a_fresh_list_after_a_rule_edit_counts_down_from_the_fresh_read(self, librenms):
        """The rebuilt metadata of an old list expires with that list; the next fresh list gets its own countdown."""
        from datetime import datetime

        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key, get_import_search_cache_key
        from netbox_librenms_plugin.import_utils.filters import get_librenms_devices_for_import
        from netbox_librenms_plugin.models import NormalizationRule

        _serve(librenms, _row(5552, "search-countdown-fresh-list"))
        _search(librenms)
        list_key = get_import_search_cache_key("default", {}, {})
        cached_list = cache.get(list_key)
        cache.set(list_key, {**cached_list, "fetched_at": cached_list["fetched_at"] - 240}, timeout=60)
        NormalizationRule.objects.create(scope="serial", match_pattern=r"^FRESH-(.+)$", replacement=r"\1")
        _search(librenms)
        metadata_key = get_cache_metadata_key("default", {}, True)
        rebuilt_ttl = cache.ttl(metadata_key)

        # The list expires; a count read fetches it again, and the search reads that list from the cache.
        cache.delete(list_key)
        get_librenms_devices_for_import(librenms.api, filters={})
        _search(librenms)

        cached_at = datetime.fromisoformat(cache.get(metadata_key)["cached_at"]).timestamp()
        assert cached_at == pytest.approx(cache.get(list_key)["fetched_at"], abs=1)
        assert 0 < rebuilt_ttl <= 60

    def test_a_metadata_write_failure_keeps_the_rows_of_a_warm_search(self, librenms, monkeypatch):
        """Redis refuses the metadata write; the warm search still returns its rows."""
        from netbox_librenms_plugin.import_utils import bulk_import
        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key

        _serve(librenms, _row(5553, "search-metadata-write-fails"))
        _search(librenms)
        failing = _FailFirstRowWrite(get_cache_metadata_key("default", {}, True))
        with monkeypatch.context() as patch:
            patch.setattr(f"{bulk_import.__name__}.cache", failing)
            shown = _search(librenms)

        assert failing.failed
        assert list(shown) == [5553]

    def test_a_longer_cache_timeout_does_not_extend_a_list_of_the_shorter_timeout(self, librenms, monkeypatch):
        """A list read 30 seconds ago under a 60-second timeout has 30 seconds left after the timeout becomes 300."""
        from datetime import datetime, timezone

        from netbox_librenms_plugin.import_utils.cache import (
            DEVICE_ROW_FETCHED_AT,
            get_cache_metadata_key,
            get_import_device_cache_key,
            get_import_search_cache_key,
        )

        row = _row(5554, "search-timeout-raised")
        _serve(librenms, row)
        monkeypatch.setattr(librenms.api, "cache_timeout", 60)
        _search(librenms)
        list_key, row_key = get_import_search_cache_key("default", {}, {}), get_import_device_cache_key(5554, "default")
        cached_list = cache.get(list_key)
        read_at = cached_list["fetched_at"] - 30
        cache.set(list_key, {**cached_list, "fetched_at": read_at}, timeout=30)
        cache.set(row_key, {**cache.get(row_key), DEVICE_ROW_FETCHED_AT: read_at}, timeout=30)
        metadata_key = get_cache_metadata_key("default", {}, True)
        cached_at = datetime.fromtimestamp(read_at, timezone.utc).isoformat()
        cache.set(metadata_key, {**cache.get(metadata_key), "cached_at": cached_at}, timeout=30)
        monkeypatch.setattr(librenms.api, "cache_timeout", 300)

        _search(librenms)

        assert 0 < cache.ttl(row_key) <= 30
        assert 0 < cache.ttl(metadata_key) <= 30
        assert cache.get(metadata_key)["cache_timeout"] == 60

    def test_a_search_with_an_older_list_keeps_the_metadata_of_a_newer_list(self, librenms, monkeypatch):
        """A refresh publishes a newer list while a warm search validates an older one; the countdown stays new."""
        from datetime import datetime

        from netbox_librenms_plugin.import_utils import bulk_import
        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key, get_import_search_cache_key

        _serve(librenms, _row(5555, "search-metadata-newer-list"))
        _search(librenms)
        list_key = get_import_search_cache_key("default", {}, {})
        cached_list = cache.get(list_key)
        cache.set(list_key, {**cached_list, "fetched_at": cached_list["fetched_at"] - 30}, timeout=270)
        validate = bulk_import.validate_search_row
        refreshed = []

        def validate_after_a_refresh(*args, **kwargs):
            if not refreshed:
                refreshed.append(True)
                # A refresh of the same filters reads a newer list while this search validates its older list.
                _search(librenms, clear_cache=True)
            return validate(*args, **kwargs)

        monkeypatch.setattr(f"{bulk_import.__name__}.validate_search_row", validate_after_a_refresh)
        _search(librenms)

        newer_read = cache.get(list_key)["fetched_at"]
        cached_at = datetime.fromisoformat(cache.get(get_cache_metadata_key("default", {}, True))["cached_at"])
        assert refreshed
        assert cached_at.timestamp() == pytest.approx(newer_read, abs=1)

    def test_a_list_read_that_ends_after_a_later_read_keeps_the_later_list(self, librenms, monkeypatch):
        """Search A reads LibreNMS, search B reads later and ends first; the cached list and metadata stay those of B."""
        from netbox_librenms_plugin.import_utils import filters
        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key, get_import_search_cache_key

        older, newer = _row(5557, "search-list-older-read"), _row(5558, "search-list-later-read")
        _serve(librenms, older)
        store = filters.store_device_rows
        later_search = []

        def store_after_a_later_search(*args, **kwargs):
            if not later_search:
                later_search.append(True)
                # LibreNMS gains a device, and search B reads and publishes its list before search A publishes.
                _serve(librenms, older, newer)
                _search(librenms, clear_cache=True)
            return store(*args, **kwargs)

        monkeypatch.setattr(f"{filters.__name__}.store_device_rows", store_after_a_later_search)
        shown = _search(librenms, clear_cache=True)

        assert later_search
        assert list(shown) == [5557]
        assert [row["device_id"] for row in cache.get(get_import_search_cache_key("default", {}, {}))["devices"]] == [
            5557,
            5558,
        ]
        assert cache.get(get_cache_metadata_key("default", {}, True))["device_count"] == 2
