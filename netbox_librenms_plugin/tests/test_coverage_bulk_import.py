"""Bulk-import behavior tests against real HTTP, cache, and NetBox rows."""

import re

import pytest
from django.core.cache import cache
from django.utils.html import escape

from netbox_librenms_plugin.tests.conftest import (
    delete_keeping_pk,
    make_device,
    make_superuser,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping, stored_mapping_for_test


class TestStackKey:
    """One key per physical stack, and never one key shared by unrelated stacks."""

    def test_member_serials_key_the_stack(self):
        from netbox_librenms_plugin.import_utils.bulk_import import stack_key
        from netbox_librenms_plugin.serial_identity import plain_context

        members = [{"serial": "FOC2"}, {"serial": "FOC1"}]
        context = plain_context()

        assert stack_key({"members": members}, 7, context) == stack_key({"members": members[::-1]}, 8, context)
        assert stack_key({"members": members}, 7, context) != stack_key({"members": members[:1]}, 7, context)
        other = [{"serial": "FOC3"}, {"serial": "FOC4"}]
        assert stack_key({"members": members}, 7, context) != stack_key({"members": other}, 7, context)

    def test_stacks_without_member_serials_get_distinct_keys(self):
        """A shared key would let the first such stack suppress chassis creation for every other one."""
        from netbox_librenms_plugin.import_utils.bulk_import import stack_key
        from netbox_librenms_plugin.serial_identity import plain_context

        first = stack_key({"members": [{"serial": "-"}]}, 7, plain_context())
        second = stack_key({"members": [{"serial": "-"}]}, 8, plain_context())

        assert first != second


pytestmark = pytest.mark.django_db


def _libre_device(
    device_id,
    hostname,
    *,
    hardware="TestDT",
    serial="",
    location="TestSite",
    disabled=0,
):
    return {
        "device_id": device_id,
        "hostname": hostname,
        "sysName": hostname,
        "hardware": hardware,
        "serial": serial,
        "os": "linux",
        "version": "1",
        "features": "-",
        "location": location,
        "type": "network",
        "status": 1,
        "disabled": disabled,
        "ip": f"198.18.{device_id % 200}.1",
    }


def _register_device(live_librenms, row):
    device_id = row["device_id"]
    live_librenms.server.register(
        f"/api/v0/devices/{device_id}",
        {"status": "ok", "devices": [row]},
    )
    live_librenms.server.inventory_response(device_id, [])


def _answer_and_record_its_time(live_librenms, path, body):
    """Serve *body* at *path*; return the times at which LibreNMS answered, to compare with the read time of a row."""
    from netbox_librenms_plugin.import_utils.cache import fetch_time

    answered = []

    def answer(**_request):
        answered.append(fetch_time())
        return 200, body

    live_librenms.server.register(path, answer)
    return answered


class TestBulkPrecheckDecision:
    def test_clean_batch_keeps_every_device_and_vm(self):
        from netbox_librenms_plugin.import_utils.bulk_import import classify_bulk_precheck

        outcome = classify_bulk_precheck([], {}, [1, 2], {3: {"cluster_id": 9}})

        assert outcome.blocked is False
        assert outcome.importable_device_ids == [1, 2]
        assert outcome.importable_vm_imports == {3: {"cluster_id": 9}}
        assert outcome.skip_message == ""
        assert outcome.block_message == ""

    def test_unresolved_rows_are_skipped_without_blocking_the_rest(self):
        from netbox_librenms_plugin.import_utils.bulk_import import (
            LIBRENMS_ROW_UNREADABLE,
            NETBOX_SERIAL_UNVERIFIED,
            classify_bulk_precheck,
        )

        unresolved = {2: LIBRENMS_ROW_UNREADABLE, 4: NETBOX_SERIAL_UNVERIFIED}
        outcome = classify_bulk_precheck([], unresolved, [1, 2, 3], {4: {}, 5: {}})

        assert outcome.blocked is False
        assert outcome.skipped_ids == [2, 4]
        assert outcome.importable_device_ids == [1, 3]
        assert outcome.importable_vm_imports == {5: {}}
        assert f"(id(s): 2): {LIBRENMS_ROW_UNREADABLE}," in outcome.skip_message
        assert f"(id(s): 4): {NETBOX_SERIAL_UNVERIFIED}," in outcome.skip_message
        assert "Retry rows with unreadable LibreNMS data individually." in outcome.skip_message

    def test_only_unverified_serial_rows_get_no_retry_hint(self):
        from netbox_librenms_plugin.import_utils.bulk_import import NETBOX_SERIAL_UNVERIFIED, classify_bulk_precheck

        outcome = classify_bulk_precheck([], {4: NETBOX_SERIAL_UNVERIFIED}, [1, 3], {})

        assert outcome.skipped_ids == [4]
        assert f"(id(s): 4): {NETBOX_SERIAL_UNVERIFIED}," in outcome.skip_message
        assert "Retry rows" not in outcome.skip_message

    def test_collision_blocks_the_whole_batch_and_names_visible_targets(self):
        from netbox_librenms_plugin.import_utils.bulk_import import LIBRENMS_ROW_UNREADABLE, classify_bulk_precheck

        collisions = [
            {
                "nb_device_pk": 17,
                "target_visible": True,
                "librenms_devices": [{"device_id": 1}, {"device_id": 2}],
            }
        ]

        outcome = classify_bulk_precheck(collisions, {3: LIBRENMS_ROW_UNREADABLE}, [1, 2, 3], {})

        assert outcome.blocked is True
        assert outcome.importable_device_ids == [1, 2]
        assert "Visible pk(s): 17" in outcome.block_message
        assert outcome.skip_message == ""

    def test_hidden_collision_does_not_disclose_the_target(self):
        from netbox_librenms_plugin.import_utils.bulk_import import classify_bulk_precheck

        outcome = classify_bulk_precheck(
            [{"nb_device_pk": None, "target_visible": False, "librenms_devices": []}],
            {},
            [1],
            {},
        )

        assert outcome.blocked is True
        assert "outside your view scope" in outcome.block_message
        assert "Visible pk" not in outcome.block_message


class TestCollisionDetection:
    def test_two_live_librenms_rows_resolving_to_one_device_are_blocked(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import detect_collisions_for_device_ids
        from netbox_librenms_plugin.import_utils.cache import DEVICE_ROW_FETCHED_AT

        target = make_device("collision-target")
        first = _libre_device(41, target.name)
        second = _libre_device(42, target.name)
        answered = {}
        for row in (first, second):
            path = f"/api/v0/devices/{row['device_id']}"
            answered[row["device_id"]] = _answer_and_record_its_time(
                live_librenms, path, {"status": "ok", "devices": [row]}
            )
            live_librenms.server.inventory_response(row["device_id"], [])
        shared_cache = {}

        collisions, unresolved = detect_collisions_for_device_ids(
            [41, 42],
            live_librenms.api,
            libre_devices_cache=shared_cache,
        )

        assert unresolved == {}
        assert len(collisions) == 1
        assert collisions[0]["nb_device_pk"] == target.pk
        assert {row["device_id"] for row in collisions[0]["librenms_rows"]} == {41, 42}
        # Each fetched row keeps the time before its request, so a read that overlaps an invalidation counts as older.
        read_before_the_answer = {
            key: row.pop(DEVICE_ROW_FETCHED_AT) < answered[key][0] for key, row in shared_cache.items()
        }
        assert read_before_the_answer == {41: True, 42: True}
        assert shared_cache == {41: first, 42: second}
        # The inventory read per device fails a row closed when its stack cannot be read, and the
        # import reuses its cache.
        assert [request["path"] for request in live_librenms.server.requests] == [
            "/api/v0/devices/41",
            "/api/v0/inventory/41",
            "/api/v0/devices/42",
            "/api/v0/inventory/42",
        ]

    def test_distinct_real_targets_do_not_collide(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import detect_collisions_for_device_ids

        first_target = make_device("collision-distinct-a")
        second_target = make_device("collision-distinct-b")
        first = _libre_device(51, first_target.name)
        second = _libre_device(52, second_target.name)
        _register_device(live_librenms, first)
        _register_device(live_librenms, second)

        collisions, unresolved = detect_collisions_for_device_ids([51, 52], live_librenms.api)

        assert collisions == []
        assert unresolved == {}

    def test_a_legacy_row_with_an_unreadable_holder_lookup_still_collides_by_its_legacy_id(self, live_librenms):
        """The legacy ID names the Device, so another maker's broken rule must not drop the row from the grouping."""
        from netbox_librenms_plugin.import_utils.bulk_import import detect_collisions_for_device_ids
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule

        target = make_device("collision-legacy-target", serial="LEGACY-COLLIDE", librenms_cf=53)
        _broken_serial_rule("collision-legacy")
        legacy = _libre_device(53, "collision-legacy-other-name", serial="LEGACY-COLLIDE")
        by_name = _libre_device(54, target.name)
        _register_device(live_librenms, legacy)
        _register_device(live_librenms, by_name)

        collisions, unresolved = detect_collisions_for_device_ids([53, 54], live_librenms.api)

        assert unresolved == {}
        assert [collision["nb_device_pk"] for collision in collisions] == [target.pk]
        assert {row["device_id"] for row in collisions[0]["librenms_rows"]} == {53, 54}

    def test_missing_live_device_is_unresolved(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import (
            LIBRENMS_ROW_UNREADABLE,
            detect_collisions_for_device_ids,
        )

        collisions, unresolved = detect_collisions_for_device_ids([404], live_librenms.api)

        assert collisions == []
        assert unresolved == {404: LIBRENMS_ROW_UNREADABLE}

    def test_mis_keyed_cached_row_fails_closed_without_http(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import (
            LIBRENMS_ROW_UNREADABLE,
            detect_collisions_for_device_ids,
        )

        collisions, unresolved = detect_collisions_for_device_ids(
            [61],
            live_librenms.api,
            libre_devices_cache={61: _libre_device(62, "wrong-row")},
        )

        assert collisions == []
        assert unresolved == {61: LIBRENMS_ROW_UNREADABLE}
        assert live_librenms.server.requests == []

    def test_fetched_identity_mismatch_is_not_written_to_shared_cache(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import (
            LIBRENMS_ROW_UNREADABLE,
            detect_collisions_for_device_ids,
        )

        live_librenms.server.register(
            "/api/v0/devices/71",
            {"status": "ok", "devices": [_libre_device(72, "wrong-live-row")]},
        )
        shared_cache = {}

        collisions, unresolved = detect_collisions_for_device_ids(
            [71],
            live_librenms.api,
            libre_devices_cache=shared_cache,
        )

        assert collisions == []
        assert unresolved == {71: LIBRENMS_ROW_UNREADABLE}
        assert shared_cache == {}


class TestBulkImportIntegration:
    def _prerequisites(self):
        seed = make_device("bulk-import-prerequisites")
        result = {
            "site_id": seed.site_id,
            "device_type_id": seed.device_type_id,
            "device_role_id": seed.role_id,
            "hardware": seed.device_type.model,
            "location": seed.site.name,
        }
        delete_keeping_pk(seed)
        return result

    def test_real_cached_device_is_imported_into_netbox(self, live_librenms):
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices

        prerequisites = self._prerequisites()
        row = _libre_device(
            81,
            "bulk-new-device",
            hardware=prerequisites["hardware"],
            location=prerequisites["location"],
            serial="TEST-SERIAL-81",
        )
        _register_device(live_librenms, row)

        result = bulk_import_devices(
            [81],
            server_key="default",
            manual_mappings_per_device={
                81: {
                    "site_id": prerequisites["site_id"],
                    "device_type_id": prerequisites["device_type_id"],
                    "device_role_id": prerequisites["device_role_id"],
                }
            },
            libre_devices_cache={81: row},
            user=make_superuser("bulk-import-user"),
        )

        assert result["failed"] == []
        assert result["cancelled"] is False
        assert len(result["success"]) == 1
        imported = Device.objects.get(name="bulk-new-device")
        assert imported.serial == "TEST-SERIAL-81"
        assert stored_mapping_for_test(imported)["default"] == 81

    @pytest.mark.parametrize(
        "serial", [True, ["SECOND-CARD"], "ABC\x00DEF", "ABC\ud800DEF"], ids=["boolean", "list", "nul", "surrogate"]
    )
    def test_the_create_stores_no_serial_that_is_not_text_or_a_number(self, live_librenms, serial):
        """The manual mappings let the create run on its own; it checks the LibreNMS value, not the text of it."""
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices
        from netbox_librenms_plugin.serial_identity import stored_form_refusal

        prerequisites = self._prerequisites()
        row = _libre_device(
            86,
            "bulk-malformed-serial",
            hardware=prerequisites["hardware"],
            location=prerequisites["location"],
            serial=serial,
        )
        _register_device(live_librenms, row)

        result = bulk_import_devices(
            [86],
            server_key="default",
            manual_mappings_per_device={
                86: {
                    "site_id": prerequisites["site_id"],
                    "device_type_id": prerequisites["device_type_id"],
                    "device_role_id": prerequisites["device_role_id"],
                }
            },
            libre_devices_cache={86: row},
            user=make_superuser("bulk-malformed-serial-user"),
        )

        assert result["success"] == []
        (failure,) = result["failed"]
        assert stored_form_refusal(serial, Device) in failure["error"]
        assert not Device.objects.filter(name="bulk-malformed-serial").exists()

    def test_a_later_import_row_sees_the_serial_created_earlier_in_its_batch(self, live_librenms):
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices
        from netbox_librenms_plugin.models import NormalizationRule

        prerequisites = self._prerequisites()
        NormalizationRule.objects.filter(scope="serial").delete()
        NormalizationRule.objects.create(scope="serial", match_pattern=r"^PREFIX(KEY-.+)$", replacement=r"\1")
        rows = {
            device_id: _libre_device(
                device_id,
                f"live-serial-batch-{device_id}",
                serial=serial,
                hardware=prerequisites["hardware"],
                location=prerequisites["location"],
            )
            for device_id, serial in [(781, "PREFIXKEY-LIVE"), (782, "KEY-LIVE")]
        }
        for row in rows.values():
            _register_device(live_librenms, row)

        result = bulk_import_devices(
            list(rows),
            server_key="default",
            manual_mappings_per_device={device_id: prerequisites for device_id in rows},
            libre_devices_cache=rows,
            user=make_superuser("live-serial-batch-user"),
        )

        assert result["failed"] == []
        assert [row["device_id"] for row in result["success"]] == [781]
        assert [row["device_id"] for row in result["skipped"]] == [782]
        assert list(Device.objects.filter(name__startswith="live-serial-batch-").values_list("serial", flat=True)) == [
            "PREFIXKEY-LIVE"
        ]

    def test_a_batch_reuses_its_serial_rules_and_the_next_batch_sees_a_change(self, live_librenms):
        from dcim.models import Device, DeviceRole, DeviceType, Site
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices
        from netbox_librenms_plugin.import_utils.virtual_chassis import get_virtual_chassis_data
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        prerequisites = self._prerequisites()
        NormalizationRule.objects.filter(scope="serial").delete()
        rule = NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^S/N\s+(.+)$",
            replacement=r"\1",
        )
        user = make_user_with_perms(
            "batch-serial-reader",
            [
                ("add", Device),
                ("change", Device),
                ("view", Device),
                ("view", DeviceType),
                ("view", DeviceRole),
                ("view", Site),
            ],
        )
        rows = {}
        for device_id in (181, 182, 183):
            serial = f"BATCH-{device_id}"
            rows[device_id] = _libre_device(
                device_id,
                f"batch-serial-{device_id}",
                serial=serial,
                hardware=prerequisites["hardware"],
                location=prerequisites["location"],
            )
            _seed_stack(live_librenms.server, device_id, serials=(f"S/N {serial}", f"PEER-{device_id}"))
            assert get_virtual_chassis_data(live_librenms.api, device_id, force_refresh=True)["is_stack"]
        table = f'"{NormalizationRule._meta.db_table}"'

        def run_batch():
            with CaptureQueriesContext(connection) as queries:
                result = bulk_import_devices(
                    list(rows),
                    server_key="default",
                    user=user,
                    manual_mappings_per_device={device_id: prerequisites for device_id in rows},
                    libre_devices_cache=dict(rows),
                )
            serial_reads = [q for q in queries if table in q["sql"] and "'serial'" in q["sql"]]
            return result, serial_reads

        with CaptureQueriesContext(connection) as key_queries:
            SerialRules.load().candidates()
        one_key_read_count = len([q for q in key_queries if table in q["sql"] and "'serial'" in q["sql"]])
        assert one_key_read_count > 0

        first, reads = run_batch()
        assert len(first["failed"]) == 3
        assert all("dcim.add_virtualchassis" in row["error"] for row in first["failed"])
        assert len(reads) == one_key_read_count
        rule.match_pattern = r"^SN:\s+(.+)$"
        rule.save()

        second, reads = run_batch()
        assert second["failed"] == []
        assert len(second["success"]) == 3
        assert second["virtual_chassis_created"] == 0
        assert len(reads) == one_key_read_count
        assert Device.objects.filter(name__startswith="batch-serial-", virtual_chassis__isnull=True).count() == 3

    def test_missing_live_device_is_reported_failed(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices

        result = bulk_import_devices([404], server_key="default", user=make_superuser("bulk-missing"))

        assert result["success"] == []
        assert result["failed"] == [{"device_id": 404, "error": "Failed to retrieve device 404 from LibreNMS"}]

    @pytest.mark.parametrize("cached_id", [92, None])
    def test_mis_keyed_cache_is_refetched_before_import(self, live_librenms, cached_id):
        """A pre-fetched row of another device, or a row without a device ID, is read live again."""
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices
        from netbox_librenms_plugin.import_utils.cache import DEVICE_ROW_FETCHED_AT

        prerequisites = self._prerequisites()
        live_row = _libre_device(
            91,
            "bulk-refetched-device",
            hardware=prerequisites["hardware"],
            location=prerequisites["location"],
        )
        answered = _answer_and_record_its_time(
            live_librenms, "/api/v0/devices/91", {"status": "ok", "devices": [live_row]}
        )
        live_librenms.server.inventory_response(91, [])
        cached_row = _libre_device(cached_id or 91, "wrong-cached-device")
        if cached_id is None:
            del cached_row["device_id"]
        shared_cache = {91: cached_row}

        result = bulk_import_devices(
            [91],
            server_key="default",
            manual_mappings_per_device={91: prerequisites},
            libre_devices_cache=shared_cache,
            user=make_superuser("bulk-refetch"),
        )

        assert result["failed"] == []
        assert Device.objects.filter(name="bulk-refetched-device").exists()
        assert shared_cache[91].pop(DEVICE_ROW_FETCHED_AT) < answered[0]
        assert shared_cache[91] == live_row
        assert live_librenms.server.requests[0]["path"] == "/api/v0/devices/91"


class TestValidationResetHelpers:
    def test_role_and_cluster_resets_preserve_available_choices(self):
        from netbox_librenms_plugin.import_validation_helpers import reset_cluster, reset_device_role

        validation = {
            "device_role": {"found": True, "role": object(), "available_roles": ["role"]},
            "cluster": {"found": True, "cluster": object(), "available_clusters": ["cluster"]},
        }

        reset_device_role(validation)
        reset_cluster(validation)

        assert validation["device_role"] == {
            "found": False,
            "role": None,
            "available_roles": ["role"],
        }
        assert validation["cluster"] == {
            "found": False,
            "cluster": None,
            "available_clusters": ["cluster"],
        }


class TestProcessDeviceFilters:
    @pytest.mark.parametrize("unmatched_count", [2, 8])
    @pytest.mark.parametrize("rewrite", [False, True], ids=["indexed", "rewritten"])
    def test_serial_filter_batch_loads_each_unrelated_candidate_at_most_once(
        self, live_librenms, monkeypatch, unmatched_count, rewrite
    ):
        from collections import Counter

        from dcim.models import Device
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.filter(scope="serial").delete()
        if rewrite:
            NormalizationRule.objects.create(scope="serial", match_pattern=r"^PREFIX(KEY-.+)$", replacement=r"\1")
        candidates = [
            make_device(f"filter-serial-candidate-{index}", serial=f"UNRELATED-{index}") for index in range(12)
        ]
        holder = make_device("filter-serial-rewrite-holder", serial="PREFIXKEY-MATCH" if rewrite else "KEY-MATCH")
        rows = [
            _libre_device(6900 + index, f"filter-serial-incoming-{index}", serial=f"MISSING-{index}")
            for index in range(unmatched_count)
        ]
        rows.append(_libre_device(6999, "filter-serial-incoming-match", serial="KEY-MATCH"))
        for row in rows:
            _register_device(live_librenms, row)
        live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": rows})
        candidate_pks = {device.pk for device in candidates}
        visits = Counter()
        from_db = Device.from_db

        def count_candidate_loads(cls, db, field_names, values, **kwargs):
            device = from_db(db, field_names, values, **kwargs)
            if device.pk in candidate_pks:
                visits[device.pk] += 1
            return device

        monkeypatch.setattr(Device, "from_db", classmethod(count_candidate_loads))

        def candidate_queries(captured):
            # A serial predicate in the WHERE clause is a candidate read: the batch LIKE ANY form and an exact lookup.
            return [
                query["sql"]
                for query in captured.captured_queries
                if query["sql"].startswith("SELECT")
                and '"dcim_device"."serial"' in query["sql"].partition(" FROM ")[2].partition(" WHERE ")[2]
            ]

        with CaptureQueriesContext(connection) as captured:
            validated, first_from_cache = process_device_filters(
                live_librenms.api,
                {},
                vc_detection_enabled=False,
                clear_cache=True,
                show_disabled=True,
                return_cache_status=True,
            )

        # The rewritten holder stores another form under another name, so its Update & Link offer runs the write lookup.
        assert len(candidate_queries(captured)) == (2 if rewrite else 1)
        assert all(row["_validation"]["existing_device"] is None for row in validated[:-1])
        assert validated[-1]["_validation"]["existing_device"].pk == holder.pk
        assert all(count <= 1 for count in visits.values()), dict(visits)
        if not rewrite:
            assert not visits
        visits.clear()

        with CaptureQueriesContext(connection) as captured:
            cached, from_cache = process_device_filters(
                live_librenms.api,
                {},
                vc_detection_enabled=False,
                clear_cache=False,
                show_disabled=True,
                return_cache_status=True,
            )

        # The second search reads the cached list, so the counts below measure the warm path.
        assert (first_from_cache, from_cache) == (False, True)
        assert len(cached) == len(validated)
        # The warm search shares one batch lookup too, so a row without a holder sends no query of its own.
        assert len(candidate_queries(captured)) == (2 if rewrite else 1)
        assert all(count <= 1 for count in visits.values()), dict(visits)
        if not rewrite:
            assert not visits

    @pytest.mark.parametrize("context", ["holder", "vc_master"])
    def test_serial_filter_uses_each_holders_manufacturer_context(self, live_librenms, context):
        from dcim.models import DeviceType, Manufacturer, VirtualChassis

        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.filter(scope="serial").delete()
        manufacturer = Manufacturer.objects.create(name="Serial Context Maker", slug="serial-context-maker")
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model="Serial Context", slug="serial-context"
        )
        NormalizationRule.objects.create(
            scope="serial", manufacturer=manufacturer, match_pattern=r"^PREFIX(KEY-.+)$", replacement=r"\1"
        )
        holder = make_device("filter-context-holder", serial="PREFIXKEY-CONTEXT")
        if context == "holder":
            holder.device_type = device_type
            holder.save(update_fields=["device_type"])
        else:
            master = make_device("filter-context-master", serial="MASTER-CONTEXT")
            master.device_type = device_type
            master.save(update_fields=["device_type"])
            chassis = VirtualChassis.objects.create(name="Filter serial context", master=master)
            for position, device in enumerate([master, holder], 1):
                device.virtual_chassis = chassis
                device.vc_position = position
                device.save()
        row = _libre_device(791, "filter-context-incoming", serial="KEY-CONTEXT")
        _register_device(live_librenms, row)
        live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})

        (validated,) = process_device_filters(
            live_librenms.api, {}, vc_detection_enabled=False, clear_cache=True, show_disabled=True
        )

        assert validated["_validation"]["existing_device"].pk == holder.pk
        assert validated["_validation"]["existing_match_type"] == "serial"

    def test_serial_filter_applies_its_duplicate_limit_after_excluding_the_named_holder(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.filter(scope="serial").delete()
        NormalizationRule.objects.create(scope="serial", match_pattern=r"^PREFIX(KEY-.+)$", replacement=r"\1")
        named = make_device("filter-serial-named", serial="PREFIXKEY-DUPLICATE")
        make_device("filter-serial-first-peer", serial="PREFIXKEY-DUPLICATE")
        make_device("filter-serial-second-peer", serial="KEY-DUPLICATE")
        row = _libre_device(792, named.name, serial="KEY-DUPLICATE")
        _register_device(live_librenms, row)
        live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})

        (validated,) = process_device_filters(
            live_librenms.api, {}, vc_detection_enabled=False, clear_cache=True, show_disabled=True
        )

        assert validated["_validation"]["existing_device"].pk == named.pk
        assert validated["_validation"]["merge_candidates"] is None
        assert "Multiple NetBox devices share serial" in validated["_validation"]["match_refusal"]
        assert validated["_validation"]["match_refusal"] in validated["_validation"]["issues"]

    def test_live_list_is_cached_and_validated_again(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
        from netbox_librenms_plugin.import_utils.cache import DEVICE_ROW_FETCHED_AT, get_import_device_cache_key

        live_librenms.api.cache_timeout = 300
        existing = make_device("filter-existing")
        seed_mapping(existing, "default", own=131)
        row = _libre_device(
            131,
            existing.name,
            hardware=existing.device_type.model,
            serial="KEY-CACHED",
            location=existing.site.name,
        )
        answered = _answer_and_record_its_time(live_librenms, "/api/v0/devices", {"status": "ok", "devices": [row]})
        filters = {"hostname": existing.name}

        first, first_from_cache = process_device_filters(
            live_librenms.api,
            filters,
            vc_detection_enabled=False,
            clear_cache=True,
            show_disabled=True,
            return_cache_status=True,
        )
        stored = cache.get(get_import_device_cache_key(row["device_id"], live_librenms.api.server_key))
        assert stored.pop(DEVICE_ROW_FETCHED_AT) < answered[0]
        assert stored == row
        request_count = len(live_librenms.server.requests)
        existing.name = "filter-existing-renamed"
        existing.save(update_fields=["name"])

        second, second_from_cache = process_device_filters(
            live_librenms.api,
            filters,
            vc_detection_enabled=False,
            clear_cache=False,
            show_disabled=True,
            return_cache_status=True,
        )

        assert first_from_cache is False
        assert second_from_cache is True
        assert first[0]["_validation"]["existing_device"] == existing
        assert first[0]["_validation"]["name_matches"] is True
        assert second[0]["_validation"]["existing_device"] == existing
        assert second[0]["_validation"]["name_matches"] is False
        assert second[0]["_validation"]["suggested_name"] == row["sysName"]
        assert len(live_librenms.server.requests) == request_count

    def test_a_list_read_slower_than_its_lifetime_stores_no_list(self, live_librenms):
        """The lifetime of a list starts when the read is sent, so a read that takes longer stores nothing."""
        import time

        from netbox_librenms_plugin.import_utils.cache import get_import_search_cache_key
        from netbox_librenms_plugin.import_utils.filters import read_librenms_devices_for_import

        live_librenms.api.cache_timeout = 1
        row = _libre_device(151, "slow-list-device")

        def slow_answer(**_request):
            time.sleep(1.2)
            return 200, {"status": "ok", "devices": [row]}

        live_librenms.server.register("/api/v0/devices", slow_answer)

        listing = read_librenms_devices_for_import(live_librenms.api, {}, force_refresh=True)

        assert [device["device_id"] for device in listing.devices] == [151]
        assert cache.get(get_import_search_cache_key(live_librenms.api.server_key, {}, {})) is None

    def test_disabled_rows_are_removed_before_validation(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters

        enabled = _libre_device(141, "enabled-device")
        disabled = _libre_device(142, "disabled-device", disabled=1)
        live_librenms.server.register(
            "/api/v0/devices",
            {"status": "ok", "devices": [enabled, disabled]},
        )

        rows = process_device_filters(
            live_librenms.api,
            {},
            vc_detection_enabled=False,
            clear_cache=True,
            show_disabled=False,
        )

        assert [row["device_id"] for row in rows] == [141]

    def test_exclude_existing_removes_a_real_matched_device(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters

        existing = make_device("filter-excluded")
        seed_mapping(existing, "default", own=151)
        row = _libre_device(
            151,
            existing.name,
            hardware=existing.device_type.model,
            location=existing.site.name,
        )
        live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})

        rows = process_device_filters(
            live_librenms.api,
            {"hostname": existing.name},
            vc_detection_enabled=False,
            clear_cache=True,
            show_disabled=True,
            exclude_existing=True,
        )

        assert rows == []

    def test_fresh_validation_writes_metadata_and_server_index(self, live_librenms):
        from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
        from netbox_librenms_plugin.import_utils.cache import get_cache_index_key, get_cache_metadata_key

        live_librenms.api.cache_timeout = 300
        row = _libre_device(161, "filter-metadata")
        live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
        filters = {"hostname": "filter-metadata"}
        metadata_key = get_cache_metadata_key(
            server_key="default",
            filters=filters,
            vc_enabled=False,
            use_sysname=True,
            strip_domain=False,
        )

        rows = process_device_filters(
            live_librenms.api,
            filters,
            vc_detection_enabled=False,
            clear_cache=True,
            show_disabled=True,
        )

        metadata = cache.get(metadata_key)
        assert len(rows) == 1
        assert metadata["device_count"] == 1
        assert metadata["server_key"] == "default"
        assert metadata_key in cache.get(get_cache_index_key("default"))


@pytest.mark.django_db
def test_import_validation_reads_location_parse_settings_once():
    """Site and rack validation must share the same parsed location."""
    from django.apps import apps
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from netbox_librenms_plugin.import_utils.device_operations import validate_device_for_import

    settings_model = apps.get_model("netbox_librenms_plugin", "LibreNMSSettings")
    settings_model.objects.update_or_create(
        pk=1, defaults={"location_parse_pattern": "", "location_parse_is_regex": False}
    )
    device = make_device("import-location-source")
    with CaptureQueriesContext(connection) as queries:
        result = validate_device_for_import(
            {
                "device_id": 8100,
                "hostname": "import-location-target",
                "sysName": "import-location-target",
                "location": device.site.name,
                "hardware": device.device_type.model,
            },
            include_vc_detection=False,
        )
    assert result["site"]["found"]
    assert result["site"]["site"] == device.site
    settings_reads = [
        query["sql"]
        for query in queries
        if f'FROM "{settings_model._meta.db_table}"' in query["sql"] and "location_parse_pattern" in query["sql"]
    ]
    assert len(settings_reads) == 1, settings_reads


@pytest.mark.django_db
def test_bulk_confirmation_reuses_serial_rules_and_refreshes_them_next_request(client, live_librenms):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse

    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.import_utils.virtual_chassis import get_virtual_chassis_data
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    NormalizationRule.objects.filter(scope="serial").delete()
    rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1")
    rows = {}
    for device_id in (281, 282, 283):
        serial = f"CONFIRM-{device_id}"
        rows[device_id] = _libre_device(
            device_id,
            f"confirm-rules-{device_id}",
            serial=serial,
            hardware=prerequisites["hardware"],
            location=prerequisites["location"],
        )
        _seed_stack(live_librenms.server, device_id, serials=(f"S/N {serial}", f"PEER-{device_id}"))
        cache.set(get_import_device_cache_key(device_id, "default"), rows[device_id], timeout=300)
        assert get_virtual_chassis_data(live_librenms.api, device_id, force_refresh=True)["is_stack"]
    client.force_login(make_superuser("confirm-rules-user"))
    table = f'"{NormalizationRule._meta.db_table}"'
    role = prerequisites["device_role_id"]

    def confirm(device_ids):
        with CaptureQueriesContext(connection) as queries:
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
                {
                    "server_key": "default",
                    "select": [str(device_id) for device_id in device_ids],
                    **{f"role_{device_id}": str(role) for device_id in device_ids},
                },
                HTTP_HX_REQUEST="true",
            )
        assert response.status_code == 200
        entries = response.context["devices"]
        assert len(entries) == len(device_ids)
        reads = [q for q in queries if table in q["sql"] and "'serial'" in q["sql"]]
        return entries, len(reads)

    _single, one_key_reads = confirm([281])
    entries, batch_reads = confirm(list(rows))
    assert all(entry["validation"]["virtual_chassis"]["master_identified"] for entry in entries)
    assert batch_reads == one_key_reads > 0
    rule.match_pattern = r"^SN:\s+(.+)$"
    rule.save()
    entries, batch_reads = confirm(list(rows))
    assert all(not entry["validation"]["virtual_chassis"]["master_identified"] for entry in entries)
    assert batch_reads == one_key_reads


def _confirm(client, device_ids, tag, *, role=True):
    """Post the bulk confirmation, with a role for each row; return the row ids that its form submits and its text."""
    import re
    from html import unescape

    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import _shared_infra

    client.force_login(make_superuser(f"confirm-{tag}-user"))
    roles = {f"role_{device_id}": str(_shared_infra()[3].pk) for device_id in device_ids} if role else {}
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
        {"server_key": "default", "select": [str(device_id) for device_id in device_ids], **roles},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    content = response.content.decode()
    submitted = [int(value) for value in re.findall(r'<input [^>]*name="select" value="(\d+)">', content)]
    # A form without a row has no enabled Import button.
    assert ("data-bulk-confirm-submit disabled" in content) is (not submitted)
    return submitted, unescape(content)


def _cached_row(device_id, tag, serial, prerequisites):
    """Return a LibreNMS row of the import cache."""
    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

    row = _libre_device(
        device_id, tag, serial=serial, hardware=prerequisites["hardware"], location=prerequisites["location"]
    )
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    return row


@pytest.mark.django_db
def test_the_bulk_confirmation_blocks_a_new_device_whose_serial_does_not_fit(client, live_librenms):
    """The import stores the LibreNMS serial, and the field holds 50 characters, so the form omits the long one."""
    prerequisites = TestBulkImportIntegration()._prerequisites()
    for device_id, length in ((291, 50), (292, 51)):
        _register_device(live_librenms, _cached_row(device_id, f"confirm-fit-{length}", "N" * length, prerequisites))

    submitted, content = _confirm(client, [291, 292], "fit")

    assert submitted == [291]
    assert "Device ID 292 cannot be imported: The LibreNMS serial has 51 characters; the field holds at most 50." in (
        content
    )


@pytest.mark.django_db
def test_the_bulk_confirmation_blocks_a_stack_whose_member_serial_does_not_fit(client, live_librenms):
    """The import creates each stack member with its LibreNMS serial, and the field holds 50 characters."""
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    for device_id, length in ((293, 50), (294, 51)):
        row = _cached_row(device_id, f"confirm-stack-fit-{length}", f"STACK-MASTER-{device_id}", prerequisites)
        _seed_stack(live_librenms.server, device_id, serials=(row["serial"], "N" * length))

    submitted, content = _confirm(client, [293, 294], "stack-fit")

    assert submitted == [293]
    reason = "Stack member 2: The LibreNMS serial has 51 characters; the field holds at most 50."
    assert f"Device ID 294 cannot be imported: {reason}" in content


def _validation_details(client, device_id):
    """Return the details dialog response of the row *device_id* and its validation."""
    from django.urls import reverse

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": device_id}),
        {"server_key": "default"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    return response, response.context["validation"]


@pytest.mark.django_db
@pytest.mark.parametrize(("unnamed_device", "held"), [(False, False), (True, False), (False, True)])
def test_the_details_dialog_names_a_member_of_a_stack_without_numbers_by_its_serial(
    client, live_librenms, unnamed_device, held
):
    """No DeviceType matches, so the members have no position; the refusal names the member by its serial."""

    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    # A member without a name can not collide with an unrelated Device that has no name.
    if unnamed_device:
        make_device(None, serial="UNRELATED-UNNAMED")
    device_id = 391
    member_serial = "N" * 51
    refusal = "The LibreNMS serial has 51 characters; the field holds at most 50."
    if held:
        # The member serial lookup refuses the stack before the serial length check.
        member_serial = "SN-UNNUMBERED-HELD"
        for index in range(2):
            make_device(f"confirm-stack-unnumbered-holder-{index}", serial=member_serial)
        refusal = (
            f"Cannot create VC member with serial '{member_serial}': several NetBox devices already hold this serial."
        )
    row = _libre_device(
        device_id,
        "confirm-stack-unnumbered",
        serial=f"STACK-MASTER-{device_id}",
        hardware="Unmatched stack hardware",
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], member_serial))
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    client.force_login(make_superuser("confirm-stack-unnumbered-user"))

    response, validation = _validation_details(client, device_id)

    # The import refusal names the missing DeviceType first, so the validation of the row holds the member issue.
    assert f"Stack member with serial '{member_serial}': {refusal}" in validation["issues"]
    assert not any(issue.startswith("Stack member None") for issue in validation["issues"])
    # The dialog shows the refusal, not only the generic "Cannot Import" state.
    shown = re.search(r"<ul[^>]*data-import-refusals>(.*?)</ul>", response.content.decode(), flags=re.S)
    assert shown is not None
    assert escape(f"Stack member with serial '{member_serial}': {refusal}") in shown.group(1)


@pytest.mark.django_db
def test_the_details_dialog_escapes_the_nul_serial_of_a_member_of_a_stack_without_numbers(client, live_librenms):
    """The issue names the member by its serial; a NUL byte shows as an escape, which the job's JSON data can hold."""
    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.serial_identity import SERIAL_UNSTORABLE_REFUSAL
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 394
    row = _libre_device(
        device_id,
        "confirm-stack-unnumbered-nul",
        serial=f"STACK-MASTER-{device_id}",
        hardware="Unmatched stack hardware",
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], "SN-NUL\x00-MEMBER"))
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    client.force_login(make_superuser("confirm-stack-unnumbered-nul-user"))

    _response, validation = _validation_details(client, device_id)

    assert f"Stack member with serial 'SN-NUL\\x00-MEMBER': {SERIAL_UNSTORABLE_REFUSAL}" in validation["issues"]
    assert not any("\x00" in issue for issue in validation["issues"])


@pytest.mark.django_db
def test_the_details_dialog_names_both_twin_members_of_a_stack_without_numbers_by_their_serials(client, live_librenms):
    """No DeviceType matches; "S/N 200017-TWIN" names the hardware of "200017-TWIN", and neither member has a number."""
    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import (
        _name_pattern,
        _seed_stack,
        _seeded_serial_rule,
    )

    _seeded_serial_rule()
    _name_pattern("-{serial}")
    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 395
    row = _libre_device(
        device_id,
        "confirm-stack-unnumbered-twins",
        serial=f"STACK-MASTER-{device_id}",
        hardware="Unmatched stack hardware",
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], "200017-TWIN", "S/N 200017-TWIN"))
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    client.force_login(make_superuser("confirm-stack-unnumbered-twins-user"))

    _response, validation = _validation_details(client, device_id)

    assert validation["virtual_chassis"]["numbering_available"] is False
    # The stack refusal joins its issues into one text.
    (refusal,) = [issue for issue in validation["issues"] if issue.startswith("Stack member")]
    assert (
        "Stack member with serial 'S/N 200017-TWIN': its serial 'S/N 200017-TWIN' names the same hardware as "
        "stack member with serial '200017-TWIN'."
    ) in refusal
    assert (
        "Stack member with serial 'S/N 200017-TWIN': the member name pattern '-{serial}' gives it the name of "
        "stack member with serial '200017-TWIN'."
    ) in refusal
    assert not any("None" in issue for issue in validation["issues"])


def _unnumbered_stack_validation(client, live_librenms, device_id, tag, serials, pattern):
    """Return the details dialog validation of a stack that no DeviceType numbers, under the name *pattern*."""
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _name_pattern, _seed_stack

    _name_pattern(pattern)
    prerequisites = TestBulkImportIntegration()._prerequisites()
    row = _libre_device(
        device_id,
        f"confirm-stack-unnumbered-{tag}",
        serial=f"STACK-MASTER-{device_id}",
        hardware="Unmatched stack hardware",
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], *serials))
    live_librenms.server.register(f"/api/v0/devices/{device_id}", {"status": "ok", "devices": [row]})
    client.force_login(make_superuser(f"confirm-stack-unnumbered-{tag}-user"))
    _response, validation = _validation_details(client, device_id)
    assert validation["virtual_chassis"]["numbering_available"] is False
    return validation


@pytest.mark.django_db
def test_a_position_format_of_the_name_pattern_does_not_stop_the_validation_of_a_stack_without_numbers(
    client, live_librenms
):
    """A member without a number has no ``{position:02d}`` name yet, so the validation names no member and goes on."""
    from netbox_librenms_plugin.import_utils.device_operations import VALIDATION_ERROR_ISSUE_PREFIX

    validation = _unnumbered_stack_validation(
        client, live_librenms, 396, "position-format", ("SN-POSITION-FORMAT",), "-M{position:02d}-{serial}"
    )

    assert not any(issue.startswith(VALIDATION_ERROR_ISSUE_PREFIX) for issue in validation["issues"])
    assert not any("None" in issue for issue in validation["issues"])


@pytest.mark.django_db
def test_the_details_dialog_names_a_member_of_a_stack_without_numbers_whose_name_is_taken_by_its_serial(
    client, live_librenms
):
    """A ``-{serial}`` name needs no number, so a Device that has it refuses the member, which the issue names by serial."""
    make_device("confirm-stack-unnumbered-taken-SN-TAKEN-1", serial="")

    validation = _unnumbered_stack_validation(client, live_librenms, 397, "taken", ("SN-TAKEN-1",), "-{serial}")

    assert (
        "Stack member with serial 'SN-TAKEN-1': a NetBox device already has the name that the import gives this member."
    ) in validation["issues"]
    assert not any("None" in issue for issue in validation["issues"])


@pytest.mark.django_db
def test_two_members_of_a_stack_without_numbers_that_one_device_holds_refuse_the_stack(client, live_librenms):
    """Only the holder's maker keys "AB-HELD-2/0" to "AB-HELD-2"; both members are that Device, and neither has a number."""
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.test_bulk_import_review_regressions import _device_of_new_maker

    holder_type = _device_of_new_maker("unnumbered-held-holder", "AB-HELD-2", "unnumbered-held")
    NormalizationRule.objects.create(
        scope="serial", manufacturer=holder_type.manufacturer, match_pattern=r"^(AB-HELD-2)/0$", replacement=r"\1"
    )

    validation = _unnumbered_stack_validation(
        client, live_librenms, 398, "held-twins", ("AB-HELD-2", "AB-HELD-2/0"), "-M{position}"
    )

    assert (
        "Stack member with serial 'AB-HELD-2/0': its serial 'AB-HELD-2/0' names the same hardware as "
        "stack member with serial 'AB-HELD-2'."
    ) in validation["issues"]


@pytest.mark.django_db
def test_the_details_dialog_lists_the_numbering_refusal_of_a_stack(client, live_librenms):
    """A member number above the vc_position range refuses the stack in the writer; the dialog names the reason."""
    from dcim.models import Device

    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_INVALID
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _chassis, _stack_root

    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 392
    row = _cached_row(device_id, "details-numbering", f"STACK-MASTER-{device_id}", prerequisites)
    live_librenms.server.device_info_response(
        device_id=device_id, hostname=row["hostname"], hardware=row["hardware"], serial=row["serial"]
    )
    top = Device._meta.get_field("vc_position").validators[-1].limit_value
    members = [_chassis(100, row["serial"], position=1), _chassis(101, "SN-NUMBERING-B", position=top + 1)]
    live_librenms.server.vc_inventory_callable(device_id, [_stack_root(index=1)], {1: members})
    client.force_login(make_superuser("details-numbering-user"))

    response, validation = _validation_details(client, device_id)

    assert (validation["virtual_chassis"]["numbering_error"], validation["write_refusals"]) == (
        VC_NUMBERING_INVALID,
        [],
    )
    shown = re.search(r"<ul[^>]*data-import-refusals>(.*?)</ul>", response.content.decode(), flags=re.S)
    assert shown is not None
    assert escape(VC_NUMBERING_INVALID) in shown.group(1)


@pytest.mark.django_db
@pytest.mark.parametrize(("member_serial", "refused"), [("12", True), ("SN-UNNUMBERED-B", False)])
def test_the_details_dialog_names_an_unnamed_member_of_a_stack_without_numbers_by_its_serial(
    client, live_librenms, member_serial, refused
):
    """A ``-{serial}`` pattern gives serial 12 no name; the issue names the member by its serial, not its position."""
    from django.urls import reverse

    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.models import LibreNMSSettings
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    settings_row = LibreNMSSettings.objects.order_by("pk").first() or LibreNMSSettings()
    settings_row.vc_member_name_pattern = "-{serial}"
    settings_row.save()
    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 392 if refused else 393
    row = _libre_device(
        device_id,
        f"confirm-stack-unnumbered-unnamed-{refused}",
        serial=f"STACK-MASTER-{device_id}",
        hardware="Unmatched stack hardware",
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], member_serial))
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    client.force_login(make_superuser(f"confirm-stack-unnumbered-unnamed-user-{refused}"))

    response, validation = _validation_details(client, device_id)

    issue = (
        f"Stack member with serial '{member_serial}': its serial '{member_serial}' has no identity, "
        "so the member name pattern '-{serial}' gives it no name."
    )
    assert validation["virtual_chassis"]["numbering_available"] is False
    assert not any(issue.startswith("Stack member None") for issue in validation["issues"])
    if refused:
        # The import refusal names the missing DeviceType first, so the validation of the row holds the member issue.
        assert issue in validation["issues"]
        return
    assert issue not in validation["issues"]
    # The member list of the stack dialog shows the serial that identifies the member without a number.
    stack = client.get(
        reverse("plugins:netbox_librenms_plugin:device_vc_details", kwargs={"device_id": device_id}),
        {"server_key": "default"},
        HTTP_HX_REQUEST="true",
    )
    assert f"<code>{member_serial}</code>" in stack.content.decode()


@pytest.mark.django_db
def test_a_bulk_stack_import_takes_no_identity_lock_of_a_malformed_member_serial(live_librenms):
    """A member that reports JSON `true` has no identity, so the import waits for no writer of the text "True"."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack, _text_lock_statements

    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 4188
    row = _libre_device(
        device_id,
        "bulk-stack-malformed-member",
        serial=f"STACK-MASTER-{device_id}",
        hardware=prerequisites["hardware"],
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], True))
    text_locks = _text_lock_statements("True")

    with CaptureQueriesContext(connection) as captured:
        result = bulk_import_devices(
            [device_id],
            server_key="default",
            manual_mappings_per_device={
                device_id: {"site_id": prerequisites["site_id"], "device_role_id": prerequisites["device_role_id"]}
            },
            libre_devices_cache={device_id: row},
            user=make_superuser("bulk-stack-malformed-member-user"),
        )

    assert [failure["device_id"] for failure in result["failed"]] == [device_id]
    assert text_locks.isdisjoint(query["sql"] for query in captured.captured_queries)


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["entPhysicalModelName", "entPhysicalName"], ids=["model", "name"])
@pytest.mark.parametrize(
    ("reported", "shown"),
    [("C9300\ud800-48P", "C9300\ufffd-48P"), ("Builtin", "Builtin")],
    ids=["unpaired-surrogate", "serial-placeholder-text"],
)
def test_the_vc_details_dialog_renders_the_member_model_and_name_text(client, live_librenms, field, reported, shown):
    """UTF-8 cannot encode an unpaired surrogate, and a model or name is no serial, so a placeholder text stays.

    No DeviceType matches, so the member has no suggested name and the dialog shows its LibreNMS name.
    """
    from django.urls import reverse

    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _chassis, _stack_root

    device_id = 4187
    live_librenms.server.device_info_response(device_id=device_id, hostname=f"sw-{device_id}", serial="SN-SURR-A")
    members = [
        _chassis(100, "SN-SURR-A", position=1),
        {**_chassis(101, "SN-SURR-B", position=2), field: reported},
    ]
    live_librenms.server.vc_inventory_callable(device_id, [_stack_root(index=1)], {1: members})
    client.force_login(make_superuser("vc-details-text-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_vc_details", kwargs={"device_id": device_id}),
        {"server_key": "default"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    assert shown in response.content.decode()


@pytest.mark.parametrize(
    ("name", "quoted"),
    [("Switch\ud800 2", "Switch\ufffd 2"), ("Switch\x00 2", "Switch\ufffd 2"), ("Builtin", "Builtin")],
    ids=["unpaired-surrogate", "nul", "serial-placeholder-text"],
)
@pytest.mark.django_db
def test_a_bulk_stack_import_quotes_the_member_name_in_a_storable_comment(live_librenms, name, quoted):
    """The member comment quotes the LibreNMS name; PostgreSQL text holds no NUL and no unpaired surrogate."""
    from dcim.models import Device

    from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _chassis, _stack_root

    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 4189
    row = _libre_device(
        device_id,
        "bulk-stack-surrogate-name",
        serial=f"STACK-MASTER-{device_id}",
        hardware=prerequisites["hardware"],
        location=prerequisites["location"],
    )
    live_librenms.server.device_info_response(
        device_id=device_id, hostname=row["hostname"], hardware=row["hardware"], serial=row["serial"]
    )
    members = [
        _chassis(100, row["serial"], position=1),
        {**_chassis(101, "SN-SURR-NAME-B", position=2), "entPhysicalName": name},
    ]
    live_librenms.server.vc_inventory_callable(device_id, [_stack_root(index=1)], {1: members})

    result = bulk_import_devices(
        [device_id],
        server_key="default",
        manual_mappings_per_device={
            device_id: {"site_id": prerequisites["site_id"], "device_role_id": prerequisites["device_role_id"]}
        },
        libre_devices_cache={device_id: row},
        user=make_superuser("bulk-stack-surrogate-name-user"),
    )

    assert result["failed"] == []
    assert f"VC member (LibreNMS: {quoted})" in Device.objects.get(serial="SN-SURR-NAME-B").comments


@pytest.mark.parametrize("case", ["numbered", "unnumbered", "masterless"])
def test_the_bulk_confirmation_renders_a_member_serial_with_an_unpaired_surrogate(client, live_librenms, case):
    """UTF-8 cannot encode an unpaired surrogate from a JSON escape, so the dialog shows a replacement character."""
    from dcim.models import Device
    from django.urls import reverse
    from django.utils.html import escape

    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.serial_identity import message_text, stored_form_refusal
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 396 + ["numbered", "unnumbered", "masterless"].index(case) * 2
    member_serial = "ABC\ud800DEF"
    row = _libre_device(
        device_id,
        f"confirm-stack-surrogate-{case}",
        serial=f"STACK-MASTER-{device_id}",
        hardware="Unmatched stack hardware" if case == "unnumbered" else prerequisites["hardware"],
        location=prerequisites["location"],
    )
    # No member has the device serial, so the import identifies no master and creates no member.
    first_serial = f"STACK-OTHER-{device_id}" if case == "masterless" else row["serial"]
    _seed_stack(live_librenms.server, device_id, serials=(first_serial, member_serial))
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    client.force_login(make_superuser(f"confirm-stack-surrogate-user-{case}"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
        {
            "server_key": "default",
            "select": [str(device_id)],
            f"role_{device_id}": str(prerequisites["device_role_id"]),
        },
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    content = response.content.decode()
    if case == "masterless":
        # The row stays in the form, and its member list shows the member serial.
        (entry,) = response.context["devices"]
        assert entry["validation"]["virtual_chassis"]["is_stack"] is True
        assert "SN ABC\ufffdDEF" in content
        return
    label = "Stack member 2" if case == "numbered" else f"Stack member with serial '{message_text(member_serial)}'"
    issue = f"{label}: {stored_form_refusal(member_serial, Device)}"
    assert escape(f"Device ID {device_id} cannot be imported: ") in content
    if case == "numbered":
        # The writer refuses the member serial, so the row leaves the form and the errors quote the refusal.
        assert escape(issue) in content
        return
    # The import refusal names the missing DeviceType first, so the validation of the row holds the member issue.
    _response, validation = _validation_details(client, device_id)
    assert issue in validation["issues"]


@pytest.mark.django_db
def test_the_bulk_confirmation_shows_a_numeric_zero_member_serial(client, live_librenms):
    """LibreNMS sends a one-digit member serial as the JSON number 0; the import stores "0", so the dialog shows it."""
    from django.urls import reverse

    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 394
    row = _libre_device(
        device_id,
        "confirm-stack-zero",
        serial=f"STACK-MASTER-{device_id}",
        hardware=prerequisites["hardware"],
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], 0))
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    client.force_login(make_superuser("confirm-stack-zero-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
        {
            "server_key": "default",
            "select": [str(device_id)],
            f"role_{device_id}": str(prerequisites["device_role_id"]),
        },
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    assert '<span class="text-muted">SN 0</span>' in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("held", [True, False])
def test_the_bulk_confirmation_checks_only_the_stack_members_that_the_import_creates(client, live_librenms, held):
    """A member serial that keys to an existing Device is skipped at import, so its length blocks nothing."""
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack, _seeded_serial_rule

    _seeded_serial_rule()
    prerequisites = TestBulkImportIntegration()._prerequisites()
    if held:
        make_device("confirm-stack-holder", serial="N" * 47)
    device_id = 295 if held else 296
    row = _cached_row(device_id, f"confirm-stack-held-{held}", f"STACK-MASTER-{device_id}", prerequisites)
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], f"S/N {'N' * 47}"))

    submitted, content = _confirm(client, [device_id], f"stack-held-{held}")

    assert submitted == ([device_id] if held else [])
    reason = "Stack member 2: The LibreNMS serial has 51 characters; the field holds at most 50."
    assert (reason in content) is (not held)


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["unavailable", "ambiguous", "uncertain", "unique-uncertain", "free"])
def test_the_bulk_confirmation_blocks_a_stack_member_that_the_writer_refuses(client, live_librenms, case):
    """The member writer refuses the whole stack for these member serials, so the form omits the stack."""
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
    from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    member_serial = f"REFUSED-MEMBER-{case}".upper() + ("-X-X" if case.endswith("uncertain") else "")
    issue = f"Stack member 2: Cannot create VC member with serial '{member_serial}': "
    if case == "unavailable":
        _stray_chassis_member("confirm-stray", member_serial)
        issue = f"Stack member 2: Cannot check VC member serial '{member_serial}': {UNAVAILABLE_MASTER_LINK}"
    elif case == "ambiguous":
        for index in range(2):
            make_device(f"confirm-stack-holder-{index}", serial=member_serial)
        issue += "several NetBox devices already hold this serial."
    elif case.endswith("uncertain"):
        # The rule changes its own output, so the holder's "...-X" is the import's key but no match.
        NormalizationRule.objects.create(scope="serial", match_pattern=r"^(.+)-X$", replacement=r"\1")
        make_device("confirm-stack-holder", serial=member_serial[: -len("-X")])
        if case == "unique-uncertain":
            # One holder matches, so the lookup is Unique; the other can still be the same member.
            make_device("confirm-stack-exact-holder", serial=member_serial)
        issue += "a NetBox device stores a serial that can be the same member. Check the serials manually."
    device_id = 297 + ["unavailable", "ambiguous", "uncertain", "unique-uncertain", "free"].index(case) * 2
    row = _cached_row(device_id, f"confirm-stack-refused-{case}", f"STACK-MASTER-{device_id}", prerequisites)
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], member_serial))

    submitted, content = _confirm(client, [device_id], f"stack-refused-{case}")

    # The text of the member writer's refusal.
    assert submitted == ([device_id] if case == "free" else [])
    assert (f"Device ID {device_id} cannot be imported: {issue}" in content) is (case != "free")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case", ["detection-failed", "existing", "ambiguous-id", "duplicate-serial", "unavailable-serial", "existing-vm"]
)
def test_the_bulk_confirmation_omits_a_row_that_the_writer_refuses_before_any_write(client, live_librenms, case):
    """The writer refuses these rows before it writes, so the form submits only the eligible row."""
    from netbox_librenms_plugin.import_utils.device_operations import STACK_DETECTION_FAILED_MESSAGE
    from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
    from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

    cases = ["detection-failed", "existing", "ambiguous-id", "duplicate-serial", "unavailable-serial", "existing-vm"]
    prerequisites = TestBulkImportIntegration()._prerequisites()
    eligible, refused = 311, 312 + cases.index(case)
    _register_device(live_librenms, _cached_row(eligible, "confirm-eligible", "ELIGIBLE-311", prerequisites))
    row = _cached_row(refused, f"confirm-refused-{case}", f"REFUSED-{refused}", prerequisites)
    _register_device(live_librenms, row)
    if case == "detection-failed":
        live_librenms.server.register(f"/api/v0/inventory/{refused}", {"status": "error"}, status=500)
        reason = STACK_DETECTION_FAILED_MESSAGE
    elif case == "existing":
        make_device("confirm-existing-holder", librenms_cf={"default": refused})
        reason = f"Device {refused} already exists in NetBox"
    elif case == "ambiguous-id":
        for index in range(2):
            make_device(f"confirm-ambiguous-holder-{index}", librenms_cf={"default": refused})
        reason = "Import blocked: ambiguous LibreNMS ID matches multiple NetBox records."
    elif case == "duplicate-serial":
        for index in range(2):
            make_device(f"confirm-serial-holder-{index}", serial=row["serial"])
        reason = f"Cannot import device {refused}: a NetBox device already has serial '{row['serial']}'. "
    elif case == "existing-vm":
        # Validation switches the row to VM mode, but the form submits the Device selection.
        seed_stored_mapping(make_vm("confirm-existing-vm"), {"default": refused}, save=True)
        reason = f"Device {refused} already exists in NetBox"
    else:
        _stray_chassis_member("confirm-unavailable-serial", row["serial"])
        reason = f"Cannot import device {refused}: its serial cannot be matched. {UNAVAILABLE_MASTER_LINK}"

    submitted, content = _confirm(client, [eligible, refused], f"refused-{case}")

    assert submitted == [eligible]
    assert f"Device ID {refused} cannot be imported: {reason}" in content


@pytest.mark.django_db
@pytest.mark.parametrize("holder", ["device", "stack-member"])
@pytest.mark.parametrize("bad", ["\x00", "\ud800"], ids=["nul-byte", "lone-surrogate"])
def test_a_serial_that_postgresql_cannot_store_refuses_its_row_and_the_batch_goes_on(
    client, live_librenms, holder, bad
):
    """PostgreSQL text holds no NUL byte and no lone surrogate, so the form omits the row and the writer refuses it."""
    from dcim.models import Device, VirtualChassis

    from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test

    from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices
    from netbox_librenms_plugin.serial_identity import SERIAL_UNSTORABLE_REFUSAL
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    eligible, refused = (
        ((331, 332) if holder == "device" else (333, 334))
        if bad == "\x00"
        else ((335, 336) if holder == "device" else (337, 338))
    )
    rows = {eligible: _cached_row(eligible, f"nul-eligible-{holder}", f"ELIGIBLE-{eligible}", prerequisites)}
    _register_device(live_librenms, rows[eligible])
    if holder == "device":
        rows[refused] = _cached_row(refused, f"nul-refused-{holder}", f"NUL{bad}SERIAL-{refused}", prerequisites)
        _register_device(live_librenms, rows[refused])
        reason = SERIAL_UNSTORABLE_REFUSAL
    else:
        rows[refused] = _cached_row(refused, f"nul-refused-{holder}", f"STACK-MASTER-{refused}", prerequisites)
        _seed_stack(live_librenms.server, refused, serials=(rows[refused]["serial"], f"MEMBER{bad}{refused}"))
        reason = f"Stack member 2: {SERIAL_UNSTORABLE_REFUSAL}"

    submitted, content = _confirm(client, [eligible, refused], f"nul-{holder}-{refused}")
    result = bulk_import_devices(
        [eligible, refused],
        server_key="default",
        manual_mappings_per_device={device_id: prerequisites for device_id in rows},
        libre_devices_cache=rows,
        user=make_superuser(f"nul-writer-{holder}-{refused}"),
    )

    assert submitted == [eligible]
    assert f"Device ID {refused} cannot be imported: {reason}" in content
    assert [row["device_id"] for row in result["success"]] == [eligible]
    assert [row["device_id"] for row in result["failed"]] == [refused]
    assert reason in result["failed"][0]["error"]
    # The refused row writes nothing: no device and no chassis; the eligible row is stored with its mapping.
    assert not Device.objects.filter(name__startswith=f"nul-refused-{holder}").exists()
    assert not Device.objects.filter(serial__contains=str(refused)).exists()
    assert not VirtualChassis.objects.filter(domain=f"librenms-default-{refused}").exists()
    imported = Device.objects.get(pk=result["success"][0]["device"].pk)
    assert (imported.serial, stored_mapping_for_test(imported)) == (f"ELIGIBLE-{eligible}", {"default": eligible})


@pytest.mark.django_db
def test_the_bulk_confirmation_names_a_refused_row_beside_a_row_that_it_cannot_read(client, live_librenms):
    """The two rows are refused for different reasons, so the form names both."""
    from netbox_librenms_plugin.identity_rule import ANOTHER_DEVICE_ROW

    prerequisites = TestBulkImportIntegration()._prerequisites()
    unread, refused = 321, 322
    live_librenms.server.register(f"/api/v0/devices/{unread}", {"status": "error"}, status=404)
    _register_device(live_librenms, _cached_row(refused, "confirm-expiry-refused", "EXPIRY-322", prerequisites))
    make_device("confirm-expiry-holder", librenms_cf={"default": refused})

    submitted, content = _confirm(client, [unread, refused], "expiry")

    assert submitted == []
    assert f"Device ID {unread}: {ANOTHER_DEVICE_ROW}" in content
    assert f"Device ID {refused} cannot be imported: Device {refused} already exists in NetBox" in content


@pytest.mark.django_db
def test_a_selected_role_keeps_a_stack_member_issue_whose_serial_names_a_role(client, live_librenms):
    """The role selection removes the role issue only, not every issue whose text contains "role"."""
    from django.urls import reverse

    from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
    from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    prerequisites = TestBulkImportIntegration()._prerequisites()
    _stray_chassis_member("confirm-role-stray", "ROLE-123")
    device_id = 353
    row = _libre_device(
        device_id,
        "confirm-stack-role",
        serial="STACK-MASTER-353",
        hardware=prerequisites["hardware"],
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], "ROLE-123"))
    live_librenms.server.register(f"/api/v0/devices/{device_id}", {"status": "ok", "devices": [row]})
    client.force_login(make_superuser("confirm-stack-role-user"))

    # The confirmation leaves a refused stack out, so the row's details view applies the role selection.
    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": device_id}),
        {"server_key": "default", f"role_{device_id}": str(prerequisites["device_role_id"])},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    validation = response.context["validation"]
    assert validation["device_role"]["role"] is not None
    issue = f"Stack member 2: Cannot check VC member serial 'ROLE-123': {UNAVAILABLE_MASTER_LINK}"
    assert validation["issues"] == [issue]
    assert validation["can_import"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("numbered", [True, False], ids=["numbered", "unnumbered"])
def test_the_bulk_confirmation_quotes_an_unnamed_member_serial_with_an_unpaired_surrogate(
    client, live_librenms, numbered
):
    """A member serial with an unpaired surrogate refuses the stack; the label quotes it with an escape."""
    from django.urls import reverse
    from django.utils.html import escape

    from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
    from netbox_librenms_plugin.models import LibreNMSSettings
    from netbox_librenms_plugin.serial_identity import lookup_refusal, message_text
    from netbox_librenms_plugin.tests.test_virtual_chassis_fallbacks import _seed_stack

    settings_row = LibreNMSSettings.objects.order_by("pk").first() or LibreNMSSettings()
    settings_row.vc_member_name_pattern = "-{serial}"
    settings_row.save()
    prerequisites = TestBulkImportIntegration()._prerequisites()
    device_id = 394 if numbered else 395
    row = _libre_device(
        device_id,
        f"confirm-stack-unnamed-{numbered}",
        serial=f"STACK-MASTER-{device_id}",
        hardware=prerequisites["hardware"] if numbered else "Unmatched stack hardware",
        location=prerequisites["location"],
    )
    _seed_stack(live_librenms.server, device_id, serials=(row["serial"], "A\ud800"))
    cache.set(get_import_device_cache_key(device_id, "default"), row, timeout=300)
    client.force_login(make_superuser(f"confirm-stack-unnamed-user-{numbered}"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
        {
            "server_key": "default",
            "select": [str(device_id)],
            f"role_{device_id}": str(prerequisites["device_role_id"]),
        },
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    # No lookup reads a serial that the database cannot hold, so the stack refusal names that reason.
    reason = lookup_refusal("A\ud800")
    quoted = message_text("A\ud800")
    label = "Stack member 2" if numbered else f"Stack member with serial '{quoted}'"
    content = response.content.decode()
    assert escape(f"Device ID {device_id} cannot be imported: ") in content
    if numbered:
        # The writer refuses the unnamed member, so the row leaves the form and the errors quote the refusal.
        assert escape(f"{label}: {reason}") in content
        return
    # The import refusal names the missing DeviceType first, so the validation of the row holds the member issue.
    _response, validation = _validation_details(client, device_id)
    # The stack refusal is one issue that holds the text of each refused member.
    assert any(f"{label}: {reason}" in issue for issue in validation["issues"])
