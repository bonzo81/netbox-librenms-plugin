"""Two real database sessions that write rule-equivalent serials."""

import time
from functools import partial
from threading import Barrier

import pytest
from django.db import close_old_connections, connection

from netbox_librenms_plugin.serial_identity import _LOCK_PREFIX
from netbox_librenms_plugin.tests.conftest import (
    bounded_executor,
    configure_librenms_servers,
    ip_on,
    make_device,
    make_superuser,
    run_in_threads,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.view_test_helpers import messages_on, shown_values

SERVER_KEY = "default"


@pytest.fixture
def librenms_server(settings, monkeypatch):
    from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with librenms_mock_server() as server:
        configure_librenms_servers(
            settings, {SERVER_KEY: {"librenms_url": server.url, "api_token": "race-token", "cache_timeout": 0}}
        )
        yield server


def _seeded_rule():
    from netbox_librenms_plugin.models import NormalizationRule

    NormalizationRule.objects.filter(scope=NormalizationRule.SCOPE_SERIAL).delete()
    NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1")


def _post_serial_update(device_pk, user_pk, barrier):
    """
    POST Update Serial for one device in this thread's own database session; wait at the first identity lock.

    Return the status, the messages and the advisory lock keys that the session took.
    """
    from django.contrib.auth import get_user_model
    from django.test import Client
    from django.urls import reverse

    waited = False
    locks = []

    def meet_at_the_lock(execute, sql, params, many, context):
        nonlocal waited
        if "pg_advisory_xact_lock" in sql:
            locks.extend(params)
            if not waited:
                waited = True
                barrier.wait(timeout=10)
        return execute(sql, params, many, context)

    close_old_connections()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '10s'")
        client = Client()
        client.force_login(get_user_model().objects.get(pk=user_pk))
        with connection.execute_wrapper(meet_at_the_lock):
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": device_pk}),
                {"server_key": SERVER_KEY},
            )
        return response.status_code, messages_on(response.wsgi_request), locks
    finally:
        connection.close()


@transactional_db_with_all_apps()
def test_two_sessions_that_assign_rule_equivalent_serials_store_one_of_them(librenms_server):
    """
    Both sessions reach the identity lock together. Their serials share a key, so they share the lock.

    The second session resolves after the first commits, sees the equivalent serial, and refuses.
    """
    from dcim.models import Device

    from netbox_librenms_plugin.utils import advisory_lock_key

    _seeded_rule()
    first = seed_mapping(make_device("race-serial-first"), SERVER_KEY, own=9801)
    second = seed_mapping(make_device("race-serial-second"), SERVER_KEY, own=9802)
    librenms_server.device_info_response(device_id=9801, hostname=first.name, serial="S/N RACE-SERIAL")
    librenms_server.device_info_response(device_id=9802, hostname=second.name, serial="RACE-SERIAL")
    user = make_superuser("race-serial-user")
    barrier = Barrier(2, timeout=10)

    results = run_in_threads(
        partial(_post_serial_update, first.pk, user.pk, barrier),
        partial(_post_serial_update, second.pk, user.pk, barrier),
        barriers=(barrier,),
        timeout=60,
    )

    assert [status for status, _messages, _locks in results] == [302, 302]
    # Both sessions wait on one identity claim, so the second reads the first's committed serial.
    claim = advisory_lock_key(f"{_LOCK_PREFIX}:dcim.device:RACE-SERIAL")
    assert [claim in locks for _status, _messages, locks in results] == [True, True]
    stored = sorted(Device.objects.filter(pk__in=[first.pk, second.pk]).values_list("serial", flat=True))
    assert stored in (["", "S/N RACE-SERIAL"], ["", "RACE-SERIAL"]), stored
    devices = [Device.objects.get(pk=first.pk), Device.objects.get(pk=second.pk)]
    (loser,) = [index for index, device in enumerate(devices) if device.serial == ""]
    winner = devices[1 - loser]
    # The losing writer found the serial that the winner committed.
    reported = ("S/N RACE-SERIAL", "RACE-SERIAL")[loser]
    conflict = f"Serial conflict: '{reported}' is already assigned to device '{winner.name}' (ID: {winner.pk})"
    assert results[loser][1] == [("error", conflict)], results


@transactional_db_with_all_apps()
@pytest.mark.parametrize("concurrent", ["XABC", "XNOHOLDER", None])
def test_an_import_type_change_reads_the_device_serial_again_under_its_locks(librenms_server, concurrent):
    """
    Another session stores a serial after the type change read "DEF456".

    Under the new rule "XABC" is the holder's "ABC". No Device holds "NOHOLDER", so only the stale scope refuses it.
    """
    from dcim.models import Device, DeviceType, Manufacturer

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import RETYPE_HELD
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
    from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms
    from netbox_librenms_plugin.tests.view_test_helpers import post as post_view
    from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

    target = make_device("retype-race-target", serial="DEF456", librenms_cf={SERVER_KEY: 9811})
    make_device("retype-race-holder", serial="ABC")
    new_maker = Manufacturer.objects.create(name="Retype race maker", slug="retype-race-maker")
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=new_maker
    )
    new_type = DeviceType.objects.create(
        manufacturer=new_maker, model="Retype race model", slug="retype-race-model", part_number="RETYPE-RACE-HW"
    )
    librenms_server.device_info_response(
        device_id=9811, hostname=target.name, serial="DEF456", hardware=new_type.part_number
    )
    librenms_server.vc_inventory_callable(9811, [], {})
    view = DeviceConflictActionView()
    view._librenms_api = LibreNMSAPI(server_key=SERVER_KEY)
    user = make_user_with_perms("retype-race-user", [("change", Device)])
    data = {"server_key": SERVER_KEY, "action": "update_type", "existing_device_id": str(target.pk), "force": "on"}
    request = make_request(
        "post",
        data | shown_values(user, 9811, data),
        user=user,
        HTTP_HX_REQUEST="true",
    )
    changed = []

    def change_before_the_first_lock(execute, sql, params, many, context):
        if "pg_advisory_xact_lock" in sql and not changed:
            changed.append(True)
            if concurrent:
                with second_connection() as other:
                    commit_row_change(other, Device, target.pk, {"serial": concurrent})
        return execute(sql, params, many, context)

    original_type_id = target.device_type_id
    with connection.execute_wrapper(change_before_the_first_lock):
        response = post_view(view, request, device_id=9811)

    assert changed
    stored = Device.objects.get(pk=target.pk)
    # Without the concurrent edit the same request commits, so the refusal comes from the edit.
    assert (RETYPE_HELD in response.content.decode()) is bool(concurrent)
    if concurrent:
        assert (stored.device_type_id, stored.serial) == (original_type_id, concurrent)
    else:
        assert (stored.device_type_id, stored.serial) == (new_type.pk, "DEF456")


@transactional_db_with_all_apps()
@pytest.mark.parametrize("concurrent", [True, False])
@pytest.mark.parametrize("surface", ["import", "sync"])
def test_a_type_change_reads_the_new_type_again_under_its_lock(librenms_server, surface, concurrent):
    """Another session moves the new type to a maker whose rule keys "XABC" to the holder's "ABC" after the match."""
    from dcim.models import Device, DeviceType, Manufacturer
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import RETYPE_HELD
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
    from netbox_librenms_plugin.tests.view_test_helpers import make_request
    from netbox_librenms_plugin.tests.view_test_helpers import post as post_view
    from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

    target = make_device(f"type-lock-{surface}-target", serial="XABC", librenms_cf={SERVER_KEY: 9815})
    make_device(f"type-lock-{surface}-holder", serial="ABC")
    plain_maker = Manufacturer.objects.create(name=f"Type lock plain {surface}", slug=f"type-lock-plain-{surface}")
    strip_maker = Manufacturer.objects.create(name=f"Type lock strip {surface}", slug=f"type-lock-strip-{surface}")
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=strip_maker
    )
    new_type = DeviceType.objects.create(
        manufacturer=plain_maker, model=f"Type lock {surface}", slug=f"type-lock-{surface}", part_number="TYPE-LOCK-HW"
    )
    librenms_server.device_info_response(
        device_id=9815, hostname=target.name, serial="XABC", hardware=new_type.part_number
    )
    librenms_server.vc_inventory_callable(9815, [], {})
    user = make_superuser(f"type-lock-{surface}-user")
    data = {"server_key": SERVER_KEY, "action": "update_type", "existing_device_id": str(target.pk), "force": "on"}
    posted = data | shown_values(user, 9815, data)
    changed = []

    def change_before_the_first_lock(execute, sql, params, many, context):
        if "pg_advisory_xact_lock" in sql and not changed:
            changed.append(True)
            if concurrent:
                with second_connection() as other:
                    commit_row_change(other, DeviceType, new_type.pk, {"manufacturer_id": strip_maker.pk})
        return execute(sql, params, many, context)

    with connection.execute_wrapper(change_before_the_first_lock):
        if surface == "import":
            view = DeviceConflictActionView()
            view._librenms_api = LibreNMSAPI(server_key=SERVER_KEY)
            response = post_view(view, make_request("post", posted, user=user, HTTP_HX_REQUEST="true"), device_id=9815)
            refused = RETYPE_HELD in response.content.decode()
        else:
            client = Client()
            client.force_login(user)
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:update_device_type", kwargs={"pk": target.pk}),
                {"server_key": SERVER_KEY},
            )
            refused = ("error", RETYPE_HELD) in messages_on(response.wsgi_request)

    assert changed
    # Without the concurrent edit the same request commits, so the refusal comes from the edit.
    assert refused is concurrent
    assert (Device.objects.get(pk=target.pk).device_type_id == new_type.pk) is (not concurrent)


@transactional_db_with_all_apps()
@pytest.mark.parametrize("surface", ["import", "sync"])
def test_a_type_change_holds_the_new_type_row_until_the_device_saves(librenms_server, surface):
    """A maker change after the deciding read must wait, or the device saves a type that the check did not read."""
    from dcim.models import Device, DeviceType, Manufacturer
    from django.db import OperationalError
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection
    from netbox_librenms_plugin.tests.view_test_helpers import make_request
    from netbox_librenms_plugin.tests.view_test_helpers import post as post_view
    from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

    target = make_device(f"type-hold-{surface}-target", serial="XABC", librenms_cf={SERVER_KEY: 9817})
    plain_maker = Manufacturer.objects.create(name=f"Type hold plain {surface}", slug=f"type-hold-plain-{surface}")
    strip_maker = Manufacturer.objects.create(name=f"Type hold strip {surface}", slug=f"type-hold-strip-{surface}")
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=strip_maker
    )
    new_type = DeviceType.objects.create(
        manufacturer=plain_maker, model=f"Type hold {surface}", slug=f"type-hold-{surface}", part_number="TYPE-HOLD-HW"
    )
    librenms_server.device_info_response(
        device_id=9817, hostname=target.name, serial="XABC", hardware=new_type.part_number
    )
    librenms_server.vc_inventory_callable(9817, [], {})
    user = make_superuser(f"type-hold-{surface}-user")
    data = {"server_key": SERVER_KEY, "action": "update_type", "existing_device_id": str(target.pk), "force": "on"}
    posted = data | shown_values(user, 9817, data)
    attempts = []

    def change_before_the_device_save(execute, sql, params, many, context):
        if not attempts and sql.startswith('UPDATE "dcim_device" SET') and connection.in_atomic_block:
            with second_connection() as other, other.cursor() as cursor:
                cursor.execute("SET lock_timeout = '200ms'")
                try:
                    cursor.execute(
                        'UPDATE "dcim_devicetype" SET "manufacturer_id" = %s WHERE id = %s',
                        [strip_maker.pk, new_type.pk],
                    )
                except OperationalError as exc:
                    if getattr(exc.__cause__, "sqlstate", None) != "55P03":
                        raise
                    attempts.append("waited")
                else:
                    other.commit()
                    attempts.append("committed")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(change_before_the_device_save):
        if surface == "import":
            view = DeviceConflictActionView()
            view._librenms_api = LibreNMSAPI(server_key=SERVER_KEY)
            post_view(view, make_request("post", posted, user=user, HTTP_HX_REQUEST="true"), device_id=9817)
        else:
            client = Client()
            client.force_login(user)
            client.post(
                reverse("plugins:netbox_librenms_plugin:update_device_type", kwargs={"pk": target.pk}),
                {"server_key": SERVER_KEY},
            )

    assert attempts == ["waited"]
    assert Device.objects.get(pk=target.pk).device_type_id == new_type.pk
    assert DeviceType.objects.get(pk=new_type.pk).manufacturer_id == plain_maker.pk


@transactional_db_with_all_apps()
@pytest.mark.parametrize("concurrent", [True, False])
def test_a_type_and_serial_update_checks_the_serial_under_the_locked_new_type(librenms_server, concurrent):
    """
    A new type that moves to the stripping maker after the match makes the master's serial name the member.

    The old master rule strips "PREFIX-", so the member "PREFIX-ABC123" keys to "ABC123". The new type
    moves to a maker with the same rule after the match: the master's new "ABC123" then names the
    member's hardware, although the stale plain type kept the two apart.
    """
    from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis
    from django.utils.html import escape

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
    from netbox_librenms_plugin.tests.view_test_helpers import make_request
    from netbox_librenms_plugin.tests.view_test_helpers import post as post_view
    from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

    master = make_device("stale-type-master", serial="BEFORE123")
    member = make_device("stale-type-member", serial="PREFIX-ABC123")
    chassis = make_virtual_chassis("stale-type-chassis", master, member)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
    old_type_id = master.device_type_id
    strip_maker = Manufacturer.objects.create(name="Stale type strip", slug="stale-type-strip")
    for maker in (master.device_type.manufacturer, strip_maker):
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^PREFIX-(.+)$", replacement=r"\1", manufacturer=maker
        )
    new_type = DeviceType.objects.create(
        manufacturer=Manufacturer.objects.create(name="Stale type plain", slug="stale-type-plain"),
        model="Stale type model",
        slug="stale-type-model",
        part_number="STALE-TYPE-HW",
    )
    librenms_server.device_info_response(
        device_id=9816, hostname=master.name, serial="ABC123", hardware=new_type.part_number
    )
    librenms_server.vc_inventory_callable(9816, [], {})
    view = DeviceConflictActionView()
    view._librenms_api = LibreNMSAPI(server_key=SERVER_KEY)
    user = make_superuser("stale-type-user")
    data = {"server_key": SERVER_KEY, "action": "update_serial", "existing_device_id": str(master.pk), "force": "on"}
    request = make_request(
        "post",
        data | shown_values(user, 9816, data),
        user=user,
        HTTP_HX_REQUEST="true",
    )
    changed = []

    def change_before_the_first_lock(execute, sql, params, many, context):
        if "pg_advisory_xact_lock" in sql and not changed:
            changed.append(True)
            if concurrent:
                with second_connection() as other:
                    commit_row_change(other, DeviceType, new_type.pk, {"manufacturer_id": strip_maker.pk})
        return execute(sql, params, many, context)

    with connection.execute_wrapper(change_before_the_first_lock):
        response = post_view(view, request, device_id=9816)

    assert changed
    stored = Device.objects.values_list("device_type_id", "serial").get(pk=master.pk)
    if concurrent:
        conflict = f"Serial conflict: 'ABC123' is already assigned to device '{member.name}' (ID: {member.pk})"
        assert escape(conflict) in response.content.decode()
        assert stored == (old_type_id, "BEFORE123")
    else:
        # Without the concurrent edit the same request commits the type and the serial.
        assert stored == (new_type.pk, "ABC123")


@transactional_db_with_all_apps()
@pytest.mark.parametrize("concurrent", [True, False])
@pytest.mark.parametrize("action", ["update", "update_serial"])
def test_a_type_and_serial_update_admits_the_serial_under_the_locked_new_type(librenms_server, action, concurrent):
    """The offered type's maker admits "SN-ABC123"; the maker that the type moves to gives it no identity."""
    from dcim.models import Device, DeviceType, Manufacturer
    from django.utils.html import escape

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
    from netbox_librenms_plugin.tests.view_test_helpers import make_request
    from netbox_librenms_plugin.tests.view_test_helpers import post as post_view
    from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView
    from netbox_librenms_plugin.views.imports.serials import FORCED_TYPE_SERIAL_NO_IDENTITY

    tag = f"stale-admission-{action}-{concurrent}".replace("_", "-").lower()
    target = make_device(tag, serial="OLD12345")
    if action == "update":
        # The address matches the Device, and its name differs.
        target.primary_ip4 = ip_on(target, "198.51.100.17/32", "mgmt0")
        target.save()
    empty_maker = Manufacturer.objects.create(name=f"{tag} empty", slug=f"{tag}-empty")
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^SN-ABC123()$", replacement=r"\1", manufacturer=empty_maker
    )
    plain_maker = Manufacturer.objects.create(name=f"{tag} plain", slug=f"{tag}-plain")
    new_type = DeviceType.objects.create(
        manufacturer=plain_maker, model=f"{tag} model", slug=f"{tag}-model", part_number=f"{tag}-hw".upper()
    )
    librenms_server.device_info_response(
        device_id=9817,
        hostname=f"{tag}-renamed" if action == "update" else target.name,
        serial="SN-ABC123",
        hardware=new_type.part_number,
        ip="198.51.100.17",
    )
    librenms_server.vc_inventory_callable(9817, [], {})
    view = DeviceConflictActionView()
    view._librenms_api = LibreNMSAPI(server_key=SERVER_KEY)
    user = make_superuser(f"{tag}-user")
    data = {"server_key": SERVER_KEY, "action": action, "existing_device_id": str(target.pk), "force": "on"}
    request = make_request(
        "post",
        data | shown_values(user, 9817, data),
        user=user,
        HTTP_HX_REQUEST="true",
    )
    changed = []

    def change_before_the_first_lock(execute, sql, params, many, context):
        if "pg_advisory_xact_lock" in sql and not changed:
            changed.append(True)
            if concurrent:
                with second_connection() as other:
                    commit_row_change(other, DeviceType, new_type.pk, {"manufacturer_id": empty_maker.pk})
        return execute(sql, params, many, context)

    original_type_id = target.device_type_id
    with connection.execute_wrapper(change_before_the_first_lock):
        response = post_view(view, request, device_id=9817)

    assert changed
    stored = Device.objects.values_list("device_type_id", "serial").get(pk=target.pk)
    if concurrent:
        # The rules of the offered type admit the serial, so only the rules of the locked type refuse it.
        assert stored == (original_type_id, "OLD12345"), response.content.decode()
        assert response.headers.get("HX-Reswap") == "none"
        assert escape(FORCED_TYPE_SERIAL_NO_IDENTITY) in response.content.decode()
    else:
        assert stored == (new_type.pk, "SN-ABC123")


@transactional_db_with_all_apps()
def test_a_member_serial_write_waits_for_a_chassis_master_type_change(librenms_server, monkeypatch):
    """
    The master's new type keys the member's new "XABC" to "ABC", which a third device stores.

    The member write runs after the type change passed its check and before it commits; it must
    wait for the commit and then read the new type.
    """
    from threading import Event

    from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import Resolution, ResolutionKind
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis
    from netbox_librenms_plugin.tests.lock_conflict_helpers import wait_for_lock_wait
    from netbox_librenms_plugin.views.sync import device_fields

    master = seed_mapping(make_device("ctx-race-master", serial="MASTER1"), SERVER_KEY, own=9831)
    member = make_device("ctx-race-member", serial="OLD123")
    chassis = make_virtual_chassis("ctx-race-chassis", master, member)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
    holder = make_device("ctx-race-holder", serial="ABC")
    new_maker = Manufacturer.objects.create(name="Context race maker", slug="ctx-race-maker")
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=new_maker
    )
    new_type = DeviceType.objects.create(
        manufacturer=new_maker, model="Context race model", slug="ctx-race-model", part_number="CTX-RACE-HW"
    )
    librenms_server.device_info_response(device_id=9831, hostname=master.name, hardware=new_type.part_number)
    user = make_superuser("ctx-race-user")
    checked, release, arrived = Event(), Event(), Event()
    writer_pids = []
    original = device_fields.retype_conflict

    def check_then_wait(*args, **kwargs):
        refused = original(*args, **kwargs)
        checked.set()
        assert release.wait(timeout=20), "the controller never released the type change"
        return refused

    monkeypatch.setattr(device_fields, "retype_conflict", check_then_wait)

    def post(name, data):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '20s'")
            client = Client()
            client.force_login(user)

            def observe_lock(execute, sql, params, many, context):
                if name != "update_device_type" and (
                    "pg_advisory_xact_lock" in sql or ('"dcim_device"' in sql and "FOR NO KEY UPDATE" in sql)
                ):
                    writer_pids.append(connection.connection.info.backend_pid)
                    arrived.set()
                return execute(sql, params, many, context)

            with connection.execute_wrapper(observe_lock):
                response = client.post(
                    reverse(f"plugins:netbox_librenms_plugin:{name}", kwargs={"pk": master.pk}), data
                )
                return response.status_code, messages_on(response.wsgi_request)
        finally:
            connection.close()

    with bounded_executor(max_workers=2) as executor:
        retype = executor.submit(post, "update_device_type", {"server_key": SERVER_KEY})
        assert checked.wait(timeout=20)
        assign = executor.submit(
            post,
            "assign_vc_serial",
            {"server_key": SERVER_KEY, "member_id_1": str(member.pk), "librenms_serial_1": "XABC"},
        )
        try:
            assert arrived.wait(timeout=20)
            wait_for_lock_wait(connection, writer_pids[0])
            assert not assign.done()
        finally:
            release.set()
        assert retype.result(timeout=30)[0] == 302
        assign_status, assign_messages = assign.result(timeout=30)
        assert assign_status == 302

    retyped = Device.objects.get(pk=master.pk).device_type_id == new_type.pk
    member_serial = Device.objects.get(pk=member.pk).serial
    assert retyped, "the type change itself must commit"
    assert member_serial == "OLD123", member_serial
    conflict = Resolution(ResolutionKind.UNIQUE, (holder,))
    assert [text for level, text in assign_messages if level == "error"] == [
        f"{member.name}: {serial_conflict_text(conflict, 'XABC', user)}"
    ]


@transactional_db_with_all_apps()
def test_a_member_serial_write_waits_for_a_chassis_master_change(librenms_server):
    """
    The new master's manufacturer keys the member's new "XABC" to "ABC", which a third device stores.

    Another session changes the chassis master and has not committed; the member write must wait
    for the commit and then read the context of the new master.
    """
    from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import Resolution, ResolutionKind
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis
    from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection, wait_for_lock_wait

    old_master = seed_mapping(make_device("master-race-old", serial="MASTER1"), SERVER_KEY, own=9841)
    librenms_server.device_info_response(device_id=9841, hostname=old_master.name)
    member = make_device("master-race-member", serial="OLD123")
    new_master = make_device("master-race-new", serial="MASTER2")
    new_maker = Manufacturer.objects.create(name="Master race maker", slug="master-race-maker")
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=new_maker
    )
    new_master.device_type = DeviceType.objects.create(
        manufacturer=new_maker, model="Master race model", slug="master-race-model"
    )
    new_master.save()
    chassis = make_virtual_chassis("master-race-chassis", old_master, member, new_master)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=old_master)
    holder = make_device("master-race-holder", serial="ABC")
    user = make_superuser("master-race-user")
    writer_pids = []

    def assign():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '20s'")
            client = Client()
            client.force_login(user)

            def observe_lock(execute, sql, params, many, context):
                if "pg_advisory_xact_lock" in sql and not writer_pids:
                    writer_pids.append(connection.connection.info.backend_pid)
                return execute(sql, params, many, context)

            with connection.execute_wrapper(observe_lock):
                response = client.post(
                    reverse("plugins:netbox_librenms_plugin:assign_vc_serial", kwargs={"pk": member.pk}),
                    {"server_key": SERVER_KEY, "member_id_1": str(member.pk), "librenms_serial_1": "XABC"},
                )
                return response.status_code, messages_on(response.wsgi_request)
        finally:
            connection.close()

    with second_connection() as other, bounded_executor(max_workers=1) as executor:
        with other.cursor() as cursor:
            cursor.execute(
                f'UPDATE "{VirtualChassis._meta.db_table}" SET master_id = %s WHERE id = %s',
                [new_master.pk, chassis.pk],
            )
        writer = executor.submit(assign)
        try:
            deadline = time.monotonic() + 20
            while not writer_pids and time.monotonic() < deadline:
                time.sleep(0.02)
            assert writer_pids, "the member write never reached its identity lock"
            wait_for_lock_wait(connection, writer_pids[0])
            assert not writer.done()
        finally:
            other.commit()
        status, assign_messages = writer.result(timeout=30)
        assert status == 302

    assert VirtualChassis.objects.get(pk=chassis.pk).master_id == new_master.pk
    assert Device.objects.get(pk=member.pk).serial == "OLD123"
    conflict = Resolution(ResolutionKind.UNIQUE, (holder,))
    assert [text for level, text in assign_messages if level == "error"] == [
        f"{member.name}: {serial_conflict_text(conflict, 'XABC', user)}"
    ]


@transactional_db_with_all_apps()
@pytest.mark.parametrize("demote", [True, False], ids=["demote", "same-master"])
def test_a_type_change_of_a_chassis_master_waits_for_a_master_change_and_reads_the_new_scope(librenms_server, demote):
    """
    Another session moves the master to a second member and has not committed.

    The retype of the old master must wait for the commit, then read its scope again: the old
    master no longer decides the member serials, so the scope it read first is stale and it refuses.
    The control holds the same chassis lock and keeps the master, so the scope stays and the retype commits.
    """
    from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.serial_identity import RETYPE_HELD
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis
    from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection, wait_for_lock_wait

    old_master = seed_mapping(make_device(f"rescope-{demote}-old-master", serial="MASTER1"), SERVER_KEY, own=9851)
    new_master = make_device(f"rescope-{demote}-new-master", serial="MASTER2")
    member = make_device(f"rescope-{demote}-member", serial="MEMBER3")
    chassis = make_virtual_chassis(f"rescope-{demote}-chassis", old_master, new_master, member)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=old_master)
    new_maker = Manufacturer.objects.create(name=f"Rescope {demote} maker", slug=f"rescope-{demote}-maker")
    new_type = DeviceType.objects.create(
        manufacturer=new_maker,
        model=f"Rescope {demote} model",
        slug=f"rescope-{demote}-model",
        part_number="RESCOPE-HW",
    )
    librenms_server.device_info_response(device_id=9851, hostname=old_master.name, hardware=new_type.part_number)
    user = make_superuser(f"rescope-{demote}-user")
    master = new_master if demote else old_master
    writer_pids = []

    def retype():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '20s'")
            client = Client()
            client.force_login(user)

            def observe(execute, sql, params, many, context):
                if not writer_pids:
                    writer_pids.append(connection.connection.info.backend_pid)
                return execute(sql, params, many, context)

            with connection.execute_wrapper(observe):
                response = client.post(
                    reverse("plugins:netbox_librenms_plugin:update_device_type", kwargs={"pk": old_master.pk}),
                    {"server_key": SERVER_KEY},
                )
                return response.status_code, messages_on(response.wsgi_request)
        finally:
            connection.close()

    with second_connection() as other, bounded_executor(max_workers=1) as executor:
        with other.cursor() as cursor:
            cursor.execute(
                f'UPDATE "{VirtualChassis._meta.db_table}" SET master_id = %s WHERE id = %s',
                [master.pk, chassis.pk],
            )
        writer = executor.submit(retype)
        try:
            deadline = time.monotonic() + 20
            while not writer_pids and time.monotonic() < deadline:
                time.sleep(0.02)
            assert writer_pids, "the type change never reached the database"
            wait_for_lock_wait(connection, writer_pids[0], timeout=10)
            assert not writer.done()
        finally:
            other.commit()
        status, posted = writer.result(timeout=30)
        assert status == 302

    assert VirtualChassis.objects.get(pk=chassis.pk).master_id == master.pk
    assert (Device.objects.get(pk=old_master.pk).device_type_id == new_type.pk) is (not demote)
    assert (("error", RETYPE_HELD) in posted) is demote, posted


def _write_during_a_chassis_change(user, url, data, before, after=()):
    """
    POST *data* to *url* in its own session while another session holds a chassis change.

    The holder runs the *before* statements, the POST starts and must wait for a lock, then the
    holder runs the *after* statements and commits. Return the status, the SQLSTATEs and the messages of the POST.
    """
    from django.test import Client

    from netbox_librenms_plugin.tests.lock_conflict_helpers import (
        raised_sqlstates,
        second_connection,
        wait_for_lock_wait,
    )

    writer_pids, writer_sqlstates = [], []

    def write():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '20s'")
            writer_pids.append(connection.connection.info.backend_pid)
            client = Client()
            client.force_login(user)
            with raised_sqlstates() as raised:
                response = client.post(url, data)
            writer_sqlstates.extend(raised)
            return response.status_code, messages_on(response.wsgi_request)
        finally:
            connection.close()

    with second_connection() as other, bounded_executor(max_workers=1) as executor:
        with other.cursor() as cursor:
            for sql, params in before:
                cursor.execute(sql, params)
        writer = executor.submit(write)
        deadline = time.monotonic() + 20
        while not writer_pids and time.monotonic() < deadline:
            time.sleep(0.02)
        assert writer_pids, "the write never opened its session"
        wait_for_lock_wait(connection, writer_pids[0], timeout=10)
        with other.cursor() as cursor:
            for sql, params in after:
                cursor.execute(sql, params)
        other.commit()
        status, writer_messages = writer.result(timeout=30)
    return status, writer_sqlstates, writer_messages


def _promoted_member(tag, own):
    """Return a chassis whose master is a plain device, its mapped member D, a third device that stores "ABC", and a type."""
    from dcim.models import DeviceType, Manufacturer, VirtualChassis

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

    old_master = make_device(f"{tag}-old-master", serial="MASTER1")
    promoted = seed_mapping(make_device(f"{tag}-promoted", serial="OLD-D1"), SERVER_KEY, own=own)
    chassis = make_virtual_chassis(f"{tag}-chassis", old_master, promoted)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=old_master)
    holder = make_device(f"{tag}-holder", serial="ABC")
    maker = Manufacturer.objects.create(name=f"{tag} maker", slug=f"{tag}-maker")
    NormalizationRule.objects.create(scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=maker)
    rule_type = DeviceType.objects.create(
        manufacturer=maker, model=f"{tag} model", slug=f"{tag}-model", part_number=f"{tag}-HW"
    )
    return chassis, old_master, promoted, holder, rule_type


def _set_master(chassis, device):
    from dcim.models import VirtualChassis

    return (f'UPDATE "{VirtualChassis._meta.db_table}" SET master_id = %s WHERE id = %s', [device.pk, chassis.pk])


@transactional_db_with_all_apps()
def test_a_serial_write_on_a_member_that_becomes_master_waits_and_uses_its_new_role(librenms_server):
    """As master, D's own rule keys "XABC" to the held "ABC", so the write refuses; as a member it would not."""
    from dcim.models import Device, VirtualChassis
    from django.urls import reverse

    from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
    from netbox_librenms_plugin.serial_identity import Resolution, ResolutionKind

    chassis, _old_master, promoted, holder, rule_type = _promoted_member("promote-serial", 9861)
    promoted.device_type = rule_type
    promoted.save()
    librenms_server.device_info_response(device_id=9861, hostname=promoted.name, serial="XABC")
    url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": promoted.pk})
    user = make_superuser("promote-serial-user")

    status, sqlstates, posted = _write_during_a_chassis_change(
        user, url, {"server_key": SERVER_KEY}, [_set_master(chassis, promoted)]
    )

    assert {"40P01", "55P03"}.isdisjoint(sqlstates), sqlstates
    assert status == 302
    assert VirtualChassis.objects.get(pk=chassis.pk).master_id == promoted.pk
    assert Device.objects.get(pk=promoted.pk).serial == "OLD-D1"
    conflict = Resolution(ResolutionKind.UNIQUE, (holder,))
    assert [text for level, text in posted if level == "error"] == [serial_conflict_text(conflict, "XABC", user)]


@transactional_db_with_all_apps()
@pytest.mark.parametrize("promote", [True, False], ids=["promote", "same-master"])
def test_a_type_change_of_a_member_that_becomes_master_waits_and_reads_its_new_scope(librenms_server, promote):
    """
    As master, D decides the member serials too, so the scope that the type change read first is stale.

    The control holds the same chassis lock and keeps the master, so the scope stays and the retype commits.
    """
    from dcim.models import Device, VirtualChassis
    from django.urls import reverse

    from netbox_librenms_plugin.serial_identity import RETYPE_HELD

    chassis, old_master, promoted, _holder, rule_type = _promoted_member(f"promote-type-{promote}", 9862)
    librenms_server.device_info_response(device_id=9862, hostname=promoted.name, hardware=rule_type.part_number)
    url = reverse("plugins:netbox_librenms_plugin:update_device_type", kwargs={"pk": promoted.pk})
    master = promoted if promote else old_master

    status, sqlstates, posted = _write_during_a_chassis_change(
        make_superuser(f"promote-type-user-{promote}"), url, {"server_key": SERVER_KEY}, [_set_master(chassis, master)]
    )

    assert {"40P01", "55P03"}.isdisjoint(sqlstates), sqlstates
    assert status == 302
    assert VirtualChassis.objects.get(pk=chassis.pk).master_id == master.pk
    assert (Device.objects.get(pk=promoted.pk).device_type_id == rule_type.pk) is (not promote)
    assert (("error", RETYPE_HELD) in posted) is promote, posted


@transactional_db_with_all_apps()
def test_a_vc_serial_assignment_and_a_chassis_edit_in_netbox_order_both_commit(librenms_server):
    """NetBox's chassis edit updates the chassis row, then the member rows, in one transaction."""
    from dcim.models import Device, VirtualChassis
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

    master = seed_mapping(make_device("core-order-master", serial="MASTER1"), SERVER_KEY, own=9842)
    librenms_server.device_info_response(device_id=9842, hostname=master.name)
    member = make_device("core-order-member", serial="OLD-M1")
    chassis = make_virtual_chassis("core-order-chassis", master, member)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
    url = reverse("plugins:netbox_librenms_plugin:assign_vc_serial", kwargs={"pk": member.pk})
    data = {"server_key": SERVER_KEY, "member_id_1": str(member.pk), "librenms_serial_1": "NEWSER1"}

    status, sqlstates, _posted = _write_during_a_chassis_change(
        make_superuser("core-order-user"),
        url,
        data,
        [(f'UPDATE "{VirtualChassis._meta.db_table}" SET name = %s WHERE id = %s', ["core-order-renamed", chassis.pk])],
        after=[(f'UPDATE "{Device._meta.db_table}" SET vc_priority = %s WHERE id = %s', [7, member.pk])],
    )

    assert "40P01" not in sqlstates
    assert status == 302
    assert VirtualChassis.objects.get(pk=chassis.pk).name == "core-order-renamed"
    assert Device.objects.filter(pk=member.pk).values_list("serial", "vc_priority").get() == ("NEWSER1", 7)


@transactional_db_with_all_apps()
@pytest.mark.parametrize("write", ["serial", "type"])
def test_a_writer_under_its_device_row_lock_never_waits_for_a_chassis_it_did_not_lock_first(write):
    """A device that joined a chassis after the writer's chassis pre-lock: the write fails at once, it does not wait."""
    from dcim.models import Device, VirtualChassis
    from django.db import OperationalError, transaction

    from netbox_librenms_plugin.serial_identity import SerialRules, device_assignment, retype_conflict, retype_scope
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis
    from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_timeout, second_connection

    master = make_device(f"late-chassis-{write}-master", serial="MASTER1")
    device = make_device(f"late-chassis-{write}-member", serial="OLD-L1")
    chassis = make_virtual_chassis(f"late-chassis-{write}", master, device)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
    rules = SerialRules.load()

    with second_connection() as other:
        with other.cursor() as cursor:
            cursor.execute(
                f'UPDATE "{VirtualChassis._meta.db_table}" SET name = %s WHERE id = %s', ["late-renamed", chassis.pk]
            )
        failed = []

        def record_failure(execute, sql, params, many, context):
            try:
                return execute(sql, params, many, context)
            except OperationalError:
                failed.append(sql)
                raise

        # The timeout bounds a regression that waits; its lock_timeout error also has SQLSTATE 55P03.
        with pytest.raises(OperationalError) as raised, lock_timeout(10000), transaction.atomic():
            with connection.execute_wrapper(record_failure):
                # The row lock without lock_chassis_of() first: the state of a device that joined the chassis late.
                locked = Device.objects.select_for_update().get(pk=device.pk)
                if write == "serial":
                    device_assignment(locked, "NEW-L1", rules=rules)
                else:
                    retype_conflict(locked, locked.device_type, rules=rules, scope=retype_scope(locked))

    assert raised.value.__cause__.sqlstate == "55P03"
    (statement,) = failed
    assert f'FROM "{VirtualChassis._meta.db_table}"' in statement
    assert statement.endswith("FOR SHARE NOWAIT"), statement
