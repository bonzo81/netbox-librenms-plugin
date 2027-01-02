"""Real owner locks and stale topology checks for participating module writers."""

import re

import pytest
from netbox_librenms_plugin.tests.conftest import (
    install_module,
    make_device_with_module_bays,
    make_module_type,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields


@transactional_db_with_all_apps()
@pytest.mark.parametrize("change", ["child-created", "child-removed", "bay", "parent", "device", "serial"])
def test_owner_refuses_changed_membership_or_topology(change):
    from dcim.models import Module, ModuleBay
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection

    source = make_device_with_module_bays("owner-topology-source", ["Slot 1", "Slot 2"])
    other = make_device_with_module_bays("owner-topology-other", ["Slot 1"])
    root = install_module(source, "Slot 1", "OWNER-ROOT", serial="ROOT123", child_bays=("Sub 1", "Sub 2"))
    child = install_module(source, "Sub 1", "OWNER-CHILD", parent_module=root)
    second_bay = ModuleBay.objects.get(module=root, name="Sub 2")
    observed = observe_module_write(subtree_roots=[root.pk])

    # Native saves/deletes include the real counter and membership side effects.
    if change == "child-created":
        install_module(source, "Sub 2", "OWNER-NEW-CHILD", parent_module=root)
    elif change == "child-removed":
        child.delete()
    else:
        model, row, fields = {
            "bay": (Module, child, {"module_bay_id": second_bay.pk}),
            "parent": (ModuleBay, child.module_bay, {"module_id": None}),
            "device": (Module, child, {"device_id": other.pk}),
            "serial": (Module, child, {"serial": "CHANGED123"}),
        }[change]
        with second_connection() as peer:
            commit_row_change(peer, model, row.pk, fields)

    with transaction.atomic(), pytest.raises(ValidationError, match="changed"):
        lock_module_write(observed, incoming=["NEW123"])
    assert Module.objects.filter(pk=root.pk).exists()


@transactional_db_with_all_apps()
def test_a_child_committed_before_the_topology_read_refuses_the_observation(monkeypatch):
    """A child that the subtree read missed but the topology holds would move without its serial claim."""
    from dcim.models import Module
    from django.core.exceptions import ValidationError

    from netbox_librenms_plugin import module_writes

    source = make_device_with_module_bays("owner-late-child", ["Slot 1"])
    root = install_module(source, "Slot 1", "LATE-ROOT", serial="ROOT123", child_bays=("Sub 1",))
    original = module_writes._topology

    def commit_child_first(device_ids):
        # The interleaving point: another writer commits a child after the subtree read.
        if not Module.objects.filter(module_bay__module=root).exists():
            install_module(source, "Sub 1", "LATE-CHILD", serial="LATE123", parent_module=root)
        return original(device_ids)

    monkeypatch.setattr(module_writes, "_topology", commit_child_first)

    with pytest.raises(ValidationError, match="changed"):
        module_writes.observe_module_write(subtree_roots=[root.pk])


@transactional_db_with_all_apps()
def test_owner_locks_complete_destinations_in_pk_order_before_downstream_rows():
    from django.core.exceptions import ValidationError
    from django.db import connection, transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write

    first = make_device_with_module_bays("owner-order-first", ["Slot 1"])
    second = make_device_with_module_bays("owner-order-second", ["Slot 1"])
    module = install_module(first, "Slot 1", "OWNER-ORDER", serial="")
    observed = observe_module_write(device_ids=[second.pk, first.pk], module_ids=[module.pk])
    operations = []
    # Every row lock strength and every write counts as a downstream operation.
    downstream = re.compile(r"\bFOR (?:UPDATE|NO KEY UPDATE|SHARE|KEY SHARE)\b|^\s*(?:INSERT|UPDATE|DELETE)\b")

    def record(execute, sql, params, many, context):
        if downstream.search(sql):
            operations.append(sql)
        return execute(sql, params, many, context)

    with transaction.atomic(), connection.execute_wrapper(record):
        scope = lock_module_write(observed)
        assert sorted(scope.devices) == sorted([first.pk, second.pk])
        assert re.search(r'FROM "dcim_device" .*ORDER BY 1 ASC FOR NO KEY UPDATE', operations[0])
        assert sum('FROM "dcim_device"' in sql for sql in operations) == 1
        with pytest.raises(ValidationError):
            scope.require_devices([max(scope.devices) + 1000])


@transactional_db_with_all_apps()
def test_owner_locks_allow_a_writer_on_an_unrelated_device_to_finish():
    from dcim.models import Device
    from django.db import transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
    from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, lock_timeout, second_connection

    busy = make_device_with_module_bays("owner-unrelated-busy", ["Slot 1"])
    available = make_device_with_module_bays("owner-unrelated-free", ["Slot 1"])
    observed = observe_module_write(device_ids=[available.pk])
    with second_connection() as peer:
        lock_row(peer, Device, busy.pk)
        with transaction.atomic(), lock_timeout(100):
            scope = lock_module_write(observed, incoming=["UNRELATED123"])
            installed = install_module(scope.devices[available.pk], "Slot 1", "OWNER-FREE")
    assert installed.device_id == available.pk


@transactional_db_with_all_apps()
def test_even_a_serialless_owner_requires_a_transaction():
    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write

    observed = observe_module_write()
    with pytest.raises(RuntimeError, match="transaction"):
        lock_module_write(observed)


@transactional_db_with_all_apps()
@pytest.mark.parametrize("writer", ["carrier", "interface", "interface-types", "device-bays", "module-bays"])
def test_component_and_serialless_writers_wait_for_the_owner_before_downstream_locks(writer, settings):
    """A real request waits on Device before it locks or writes a component or bay."""
    from threading import Event

    from dcim.models import Device, Interface, InterfaceTemplate, Module, ModuleBay
    from django.core.cache import cache
    from django.db import close_old_connections, connection
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import (
        bounded_executor,
        configure_default_librenms_server,
        make_superuser,
    )
    from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, second_connection, wait_for_lock_wait
    from netbox_librenms_plugin.tests.view_test_helpers import (
        rendered_module_form,
        render_module_tab,
        trusted_module_inventory_payload,
    )
    from netbox_librenms_plugin.views.mixins import CacheMixin

    configure_default_librenms_server(settings)
    device = make_device_with_module_bays("component-owner-wait", ["Slot 1", "Slot 2"])
    module = install_module(device, "Slot 1", "COMPONENT-OWNER-CARD", serial="OWNER-SN-0001", child_bays=("Sub 1",))
    InterfaceTemplate.objects.create(module_type=module.module_type, name="Ethernet1", type="10gbase-x-sfpp")
    interface = Interface.objects.create(device=device, module=module, name="Ethernet1", type="1000base-t")
    user = make_superuser("component-owner-user")
    data = {"server_key": "default", "selected_device_id": device.pk}
    if writer == "carrier":
        action = "install_module"
        data.update(
            module_type_id=make_module_type("OWNER-CARRIER").pk,
            module_bay_id=ModuleBay.objects.get(module=module, name="Sub 1").pk,
        )
    elif writer == "interface-types":
        action = "apply_module_interface_types"
        data.update(module_id=module.pk, interface_id=[interface.pk])
        data.update({f"current_type_{interface.pk}": "1000base-t", f"template_type_{interface.pk}": "10gbase-x-sfpp"})
    elif writer in {"device-bays", "module-bays"}:
        action = "add_bay_template"
        data.update(
            target_kind="device_type" if writer == "device-bays" else "module_type",
            target_pk=device.device_type_id if writer == "device-bays" else module.module_type_id,
            name="Additional Bay",
        )
    else:
        row = {
            "entPhysicalIndex": 7,
            "entPhysicalClass": "module",
            "entPhysicalName": "Slot 1",
            "entPhysicalModelName": module.module_type.model,
            "entPhysicalSerialNum": module.serial,
            "entPhysicalContainedIn": 0,
            "_librenms_port_id": 4321,
            "_librenms_ifname": "Ethernet1",
        }
        cache.set(
            CacheMixin().get_cache_key(device, "inventory", "default"),
            trusted_module_inventory_payload(device, [row]),
        )
        url, data = rendered_module_form(render_module_tab(device, user=user), "update-module-interface", 7)
        action = None
    if action:
        url = reverse(f"plugins:netbox_librenms_plugin:{action}", kwargs={"pk": device.pk})
    reached = Event()
    downstream, writer_pids = [], []
    # Every write and every row lock at any strength is downstream of the owner lock.
    downstream_sql = re.compile(r"^\s*(?:INSERT|UPDATE|DELETE)\b|\bFOR (?:UPDATE|NO KEY UPDATE|SHARE|KEY SHARE)\b")

    def post():
        close_old_connections()
        try:
            client = Client()
            client.force_login(user)

            def record(execute, sql, params, many, context):
                if downstream_sql.search(sql):
                    downstream.append((sql, tuple(params or ())))
                    writer_pids.append(connection.connection.info.backend_pid)
                    reached.set()
                return execute(sql, params, many, context)

            with connection.execute_wrapper(record):
                return client.post(url, data).status_code
        finally:
            connection.close()

    with bounded_executor(max_workers=1) as executor:
        with second_connection() as peer:
            lock_row(peer, Device, device.pk)
            pending = executor.submit(post)
            assert reached.wait(timeout=10)
            wait_for_lock_wait(connection, writer_pids[0])
            assert not pending.done()
            first_sql, first_params = downstream[0]
            assert re.search(r'FROM "dcim_device" .*\bFOR NO KEY UPDATE\b', first_sql), downstream
            assert first_params == (device.pk,), downstream
        assert pending.result(timeout=20) == 302
    if writer == "carrier":
        assert Module.objects.filter(device=device, module_bay__module=module, module_bay__name="Sub 1").exists()
    elif writer == "interface":
        interface.refresh_from_db()
        assert read_mapping(interface).own_id("default") == 4321
    elif writer == "interface-types":
        interface.refresh_from_db()
        assert interface.type == "10gbase-x-sfpp"
    elif writer == "module-bays":
        assert ModuleBay.objects.filter(device=device, module_id=module.pk, name="Additional Bay").exists()
    else:
        assert ModuleBay.objects.filter(device=device, module__isnull=True, name="Additional Bay").exists()


@transactional_db_with_all_apps()
def test_opposite_bulk_destinations_commit_one_complete_batch_without_a_lock_cycle():
    from functools import partial
    from threading import Barrier

    from dcim.models import Module
    from django.core.exceptions import ValidationError
    from django.db import close_old_connections, connection, transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
    from netbox_librenms_plugin.tests.conftest import run_in_threads

    devices = [
        make_device_with_module_bays("bulk-owner-first", ["Slot 1"]),
        make_device_with_module_bays("bulk-owner-second", ["Slot 1"]),
    ]
    modules = [install_module(device, "Slot 1", f"BULK-OWNER-{index}") for index, device in enumerate(devices)]
    start = Barrier(2, timeout=10)

    def batch(index):
        close_old_connections()
        try:
            order = modules if index == 0 else list(reversed(modules))
            observed = observe_module_write(
                device_ids=[module.device_id for module in order], module_ids=[module.pk for module in order]
            )
            incoming = [f"BULK-{index}-{module.pk}" for module in order]
            start.wait()
            try:
                with transaction.atomic():
                    lock_module_write(observed, incoming=incoming)
                    for module, serial in zip(order, incoming, strict=True):
                        locked = Module.objects.select_for_update().get(pk=module.pk)
                        locked.serial = serial
                        locked.save(update_fields=["serial"])
                return "committed"
            except ValidationError:
                return "stale"
        finally:
            connection.close()

    results = run_in_threads(partial(batch, 0), partial(batch, 1), barriers=(start,), timeout=30)
    assert sorted(results) == ["committed", "stale"]
    winner = results.index("committed")
    stored = dict(Module.objects.filter(pk__in=[module.pk for module in modules]).values_list("pk", "serial"))
    # The committed batch writes each of its serials, and the stale batch writes none.
    assert stored == {module.pk: f"BULK-{winner}-{module.pk}" for module in modules}


@transactional_db_with_all_apps()
@pytest.mark.parametrize("selection", ["module_ids", "subtree_roots"])
def test_observation_refuses_a_requested_module_deleted_before_the_observation(selection):
    """A view can retain an instance that a concurrent native delete has removed."""
    from django.core.exceptions import ValidationError

    from netbox_librenms_plugin.module_writes import observe_module_write

    device = make_device_with_module_bays("owner-already-removed", ["Slot 1"])
    module = install_module(device, "Slot 1", "OWNER-REMOVED")
    module_pk = module.pk
    module.delete()
    with pytest.raises(ValidationError, match="changed"):
        observe_module_write(device_ids=[device.pk], **{selection: [module_pk]})


@transactional_db_with_all_apps()
@pytest.mark.parametrize("writer", ["serial", "replace", "interface"])
@pytest.mark.parametrize("change", ["policy", "source"])
def test_existing_module_actions_recheck_their_grant_after_the_owner_wait(writer, change, settings):
    """A grant checked for planning must not authorize a stale policy or source after a wait."""
    from threading import Event

    from dcim.models import Device, Interface
    from django.contrib.messages import get_messages
    from django.core.cache import cache
    from django.db import close_old_connections, connection
    from django.test import Client
    from psycopg.types.json import Jsonb

    from netbox_librenms_plugin.models import InventoryIgnoreRule
    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import (
        bounded_executor,
        configure_default_librenms_server,
        make_superuser,
    )
    from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, second_connection, wait_for_lock_wait
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.view_test_helpers import (
        rendered_module_form,
        rendered_preview_url,
        render_module_tab,
        trusted_module_inventory_payload,
    )
    from netbox_librenms_plugin.views.mixins import CacheMixin

    configure_default_librenms_server(settings)
    device = make_device_with_module_bays("module-grant-owner-wait", ["Slot 1"])
    module = install_module(device, "Slot 1", "GRANT-OWNER-CARD", serial="OLD123")
    interface = Interface.objects.create(device=device, module=module, name="Ethernet1", type="1000base-t")
    row = {
        "entPhysicalIndex": 7,
        "entPhysicalClass": "module",
        "entPhysicalName": "Slot 1",
        "entPhysicalModelName": module.module_type.model,
        "entPhysicalSerialNum": "OLD123" if writer == "interface" else "NEW123",
        "entPhysicalContainedIn": 0,
        "_librenms_port_id": 4322,
        "_librenms_ifname": "Ethernet1",
    }
    cache.set(
        CacheMixin().get_cache_key(device, "inventory", "default"), trusted_module_inventory_payload(device, [row])
    )
    user = make_superuser("module-grant-owner-user")
    client = Client()
    client.force_login(user)
    content = render_module_tab(device, user=user)
    if writer == "replace":
        preview = client.get(rendered_preview_url(content, 7))
        action, data = rendered_module_form(preview.content.decode(), "replace-module", 7)
    else:
        action, data = rendered_module_form(
            content, "update-module-interface" if writer == "interface" else "update-module-serial", 7
        )
    waiting, pids = Event(), []

    def post():
        close_old_connections()
        try:
            request_client = Client()
            request_client.force_login(user)

            def observe(execute, sql, params, many, context):
                if '"dcim_device"' in sql and "FOR NO KEY UPDATE" in sql:
                    pids.append(connection.connection.info.backend_pid)
                    waiting.set()
                return execute(sql, params, many, context)

            with connection.execute_wrapper(observe):
                response = request_client.post(action, data)
            return response.status_code, [str(message) for message in get_messages(response.wsgi_request)]
        finally:
            connection.close()

    with bounded_executor(max_workers=1) as executor:
        with second_connection() as holder:
            lock_row(holder, Device, device.pk)
            pending = executor.submit(post)
            assert waiting.wait(timeout=10)
            wait_for_lock_wait(connection, pids[0])
            if change == "policy":
                InventoryIgnoreRule.objects.create(
                    name="Changed during owner wait", match_type="contains", pattern="absent-entity", action="skip"
                )
            else:
                seed_mapping(device, own=9432, save=False)
                with holder.cursor() as cursor:
                    cursor.execute(
                        'UPDATE "dcim_device" SET custom_field_data = %s WHERE id = %s',
                        [Jsonb(device.custom_field_data), device.pk],
                    )
            holder.commit()
        status, messages = pending.result(timeout=20)
    assert status == 302
    expected = GrantRefusal.POLICY if change == "policy" else GrantRefusal.CACHE_MISSING
    assert messages == [expected.message]
    module.refresh_from_db()
    interface.refresh_from_db()
    assert module.serial == "OLD123"
    assert read_mapping(interface).own_id("default") is None


@transactional_db_with_all_apps()
@pytest.mark.parametrize(
    "target_kind", ["module_type", "device_type"], ids=["module-type-membership", "device-type-shared-device"]
)
@pytest.mark.parametrize("first_writer", ["template", "creation"])
def test_bay_templates_and_module_creation_serialize_type_membership(target_kind, first_writer, monkeypatch, settings):
    """
    Neither contention order may leave a committed type instance without its new bay.

    A module creation adds a Module to the ModuleType, so the module_type case changes membership.
    It adds no Device to the DeviceType: the device_type case covers the lock on the shared Device.
    """
    import time
    from threading import Event

    from dcim.models import Device, Module, ModuleBay, ModuleBayTemplate
    from django.contrib.messages import get_messages
    from django.db import DatabaseError, close_old_connections, connection
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.module_writes import _CHANGED
    from netbox_librenms_plugin.tests.conftest import (
        bounded_executor,
        configure_default_librenms_server,
        make_superuser,
    )
    from netbox_librenms_plugin.views.sync import modules as module_views

    configure_default_librenms_server(settings)
    first = make_device_with_module_bays("type-membership-existing", ["Slot 1"])
    second = Device.objects.create(
        name="type-membership-new", device_type=first.device_type, role=first.role, site=first.site, status="active"
    )
    installed = install_module(first, "Slot 1", "TYPE-MEMBERSHIP-CARD")
    user = make_superuser("type-membership-user")
    bay_name = "Additional Type Bay"
    target_pk = installed.module_type_id if target_kind == "module_type" else first.device_type_id
    requests = {
        "template": (
            reverse("plugins:netbox_librenms_plugin:add_bay_template", kwargs={"pk": first.pk}),
            {
                "server_key": "default",
                "target_kind": target_kind,
                "target_pk": target_pk,
                "name": bay_name,
            },
        ),
        "creation": (
            reverse("plugins:netbox_librenms_plugin:install_module", kwargs={"pk": second.pk}),
            {
                "server_key": "default",
                "module_bay_id": second.modulebays.get(name="Slot 1").pk,
                "module_type_id": installed.module_type_id,
            },
        ),
    }
    paused, release = Event(), Event()
    pids, errors = {}, []
    clean_template = ModuleBayTemplate.full_clean
    save_module = module_views._save_module_with_scoped_component_adoption

    def pause_template(template, *args, **kwargs):
        result = clean_template(template, *args, **kwargs)
        if first_writer == "template" and template.name == bay_name:
            paused.set()
            assert release.wait(timeout=20)
        return result

    def pause_creation(module, *args, **kwargs):
        result = save_module(module, *args, **kwargs)
        if first_writer == "creation" and module.device_id == second.pk:
            paused.set()
            assert release.wait(timeout=20)
        return result

    monkeypatch.setattr(ModuleBayTemplate, "full_clean", pause_template)
    monkeypatch.setattr(module_views, "_save_module_with_scoped_component_adoption", pause_creation)

    def post(actor):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '20s'")
                cursor.execute("SET statement_timeout = '30s'")
            client = Client()
            client.force_login(user)
            pids[actor] = connection.connection.info.backend_pid

            def observe(execute, sql, params, many, context):
                try:
                    return execute(sql, params, many, context)
                except DatabaseError as exc:
                    errors.append(getattr(exc.__cause__, "sqlstate", None))
                    raise

            action, data = requests[actor]
            with connection.execute_wrapper(observe):
                response = client.post(action, data)
            return response.status_code, [str(message) for message in get_messages(response.wsgi_request)]
        finally:
            connection.close()

    other_writer = "creation" if first_writer == "template" else "template"
    waited = False
    with bounded_executor(max_workers=2) as executor:
        first_result = executor.submit(post, first_writer)
        assert paused.wait(timeout=10), "the first writer did not reach its native save boundary"
        other_result = executor.submit(post, other_writer)
        try:
            deadline = time.monotonic() + 10
            while not other_result.done():
                assert time.monotonic() < deadline, "the second writer neither completed nor reached a database wait"
                if other_writer in pids:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_blocking_pids(%s)", [pids[other_writer]])
                        if pids[first_writer] in cursor.fetchone()[0]:
                            waited = True
                            break
                time.sleep(0.02)
        finally:
            release.set()
        results = {first_writer: first_result.result(timeout=30), other_writer: other_result.result(timeout=30)}
    assert [results[actor][0] for actor in ("template", "creation")] == [302, 302]
    assert "40P01" not in errors
    assert waited, "the second writer did not wait for the first writer's lock"
    created = Module.objects.filter(device=second, module_type_id=installed.module_type_id).exists()
    # A template committed first adds a bay to the install's device, so the install refuses its stale scope.
    refused = (first_writer, target_kind) == ("template", "device_type")
    refusal = [f"Failed to install module: {_CHANGED}"] if refused else results["creation"][1]
    assert (created, results["creation"][1]) == (not refused, refusal)
    template_exists = ModuleBayTemplate.objects.filter(name=bay_name).exists()
    if target_kind == "module_type":
        expected = set(Module.objects.filter(module_type_id=installed.module_type_id).values_list("pk", flat=True))
        populated = set(
            ModuleBay.objects.filter(module__module_type_id=installed.module_type_id, name=bay_name).values_list(
                "module_id", flat=True
            )
        )
    else:
        expected = set(Device.objects.filter(device_type_id=first.device_type_id).values_list("pk", flat=True))
        populated = set(
            ModuleBay.objects.filter(
                device__device_type_id=first.device_type_id, module__isnull=True, name=bay_name
            ).values_list("device_id", flat=True)
        )
    assert not template_exists or populated == expected, "a committed template omitted a concurrent type instance"
    if not template_exists:
        assert not populated, "a refused template write must leave no partial bays"
    if first_writer == "template":
        assert template_exists
    else:
        # The template revalidates after its lock: a new Module changes the instances, a new bay the topology.
        instances_changed = "The bay template instances changed. Refresh Modules and try again."
        stale = _CHANGED if target_kind == "device_type" else instances_changed
        assert (template_exists, results["template"][1]) == (False, [f"Failed to add bay template: {stale}"])
    for device in (first, second):
        device.refresh_from_db()
        assert device.module_bay_count == ModuleBay.objects.filter(device=device).count()


@transactional_db_with_all_apps()
@pytest.mark.parametrize("target_kind", ["module_type", "device_type"])
def test_template_rechecks_instances_after_its_save_before_materialization(
    target_kind, monkeypatch, settings, flushed_events
):
    """An external instance committed before template save must cause a safe rollback."""
    from threading import Event

    from dcim.models import Device, Module, ModuleBay, ModuleBayTemplate
    from django.contrib.messages import get_messages
    from django.db import close_old_connections, connection
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.module_writes import _CHANGED
    from netbox_librenms_plugin.tests.conftest import (
        bounded_executor,
        configure_default_librenms_server,
        make_superuser,
    )

    configure_default_librenms_server(settings)
    device = make_device_with_module_bays("template-postsave-existing", ["Slot 1"])
    installed = install_module(device, "Slot 1", "TEMPLATE-POSTSAVE-CARD")
    user = make_superuser("template-postsave-user")
    target_pk = installed.module_type_id if target_kind == "module_type" else device.device_type_id
    before_save, release = Event(), Event()
    save_template = ModuleBayTemplate.save
    bay_name = "Postsave Membership Bay"
    saved = []

    def pause_before_save(template, *args, **kwargs):
        # Inside save(), before the INSERT: a membership check that runs before save() misses the newcomer.
        if template.name == bay_name:
            before_save.set()
            assert release.wait(timeout=15)
        result = save_template(template, *args, **kwargs)
        if template.name == bay_name:
            saved.append(template.pk)
        return result

    monkeypatch.setattr(ModuleBayTemplate, "save", pause_before_save)

    def post():
        close_old_connections()
        try:
            client = Client()
            client.force_login(user)
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:add_bay_template", kwargs={"pk": device.pk}),
                {
                    "server_key": "default",
                    "target_kind": target_kind,
                    "target_pk": target_pk,
                    "name": bay_name,
                },
            )
            return response.status_code, [str(message) for message in get_messages(response.wsgi_request)]
        finally:
            connection.close()

    with bounded_executor(max_workers=1) as executor:
        pending = executor.submit(post)
        try:
            assert before_save.wait(timeout=10)
            newcomer = Device.objects.create(
                name="template-postsave-external",
                device_type=device.device_type,
                role=device.role,
                site=device.site,
                status="active",
            )
            if target_kind == "module_type":
                Module.objects.create(
                    device=newcomer,
                    module_bay=newcomer.modulebays.get(name="Slot 1"),
                    module_type=installed.module_type,
                )
        finally:
            release.set()
        status, messages = pending.result(timeout=20)
    # The INSERT returned, so the refusal comes from the recheck after save, not from the save itself.
    assert (status, len(saved), messages) == (302, 1, [f"Failed to add bay template: {_CHANGED}"])
    assert not ModuleBayTemplate.objects.filter(name=bay_name).exists(), (
        "membership expansion must roll back the template"
    )
    assert not ModuleBay.objects.filter(name=bay_name).exists(), "a refusal must leave no partial instance bays"
    assert not any(model == "modulebaytemplate" for model, _pk in flushed_events), (
        "a rolled-back template must emit no native event"
    )


@transactional_db_with_all_apps()
def test_a_creation_scope_refuses_unplanned_or_incremental_type_claims():
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write

    device = make_device_with_module_bays("type-scope-complete", ["Slot 1"])
    planned = make_module_type("TYPE-SCOPE-PLANNED")
    unplanned = make_module_type("TYPE-SCOPE-UNPLANNED")
    with transaction.atomic():
        scope = lock_module_write(observe_module_write(device_ids=[device.pk])).lock_module_types([planned.pk])
        scope.require_module_types([planned.pk])
        with pytest.raises(ValidationError, match="changed"):
            scope.require_module_types([unplanned.pk])
        with pytest.raises(RuntimeError, match="complete type set once"):
            scope.lock_module_types([unplanned.pk])
        with pytest.raises(RuntimeError, match="complete type set once"):
            scope.lock_template_type("module_type", planned.pk)


@pytest.mark.django_db
@pytest.mark.parametrize("writer", ["interface-types", "module-bays"])
def test_a_broken_serial_rule_refuses_the_interface_types_but_not_a_bay_template(writer, settings):
    """A serial rule that does not work stops every module writer, but not a bay template, which writes no module."""
    from dcim.models import Interface, InterfaceTemplate, ModuleBay
    from django.contrib.messages import get_messages
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.module_grants import GrantRefusal

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server, make_superuser

    configure_default_librenms_server(settings)
    device = make_device_with_module_bays("keeps-serial-owner", ["Slot 1"])
    module = install_module(device, "Slot 1", "KEEPS-SERIAL-CARD", serial="CARD12345")
    InterfaceTemplate.objects.create(module_type=module.module_type, name="Ethernet1", type="10gbase-x-sfpp")
    interface = Interface.objects.create(device=device, module=module, name="Ethernet1", type="1000base-t")
    rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N (.+)$", replacement=r"\1")
    NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
    data = {"server_key": "default", "selected_device_id": device.pk}
    if writer == "interface-types":
        action = "apply_module_interface_types"
        data.update(module_id=module.pk, interface_id=[interface.pk])
        data.update({f"current_type_{interface.pk}": "1000base-t", f"template_type_{interface.pk}": "10gbase-x-sfpp"})
    else:
        action = "add_bay_template"
        data.update(target_kind="module_type", target_pk=module.module_type_id, name="Additional Bay")
    client = Client()
    client.force_login(make_superuser("keeps-serial-user"))

    response = client.post(reverse(f"plugins:netbox_librenms_plugin:{action}", kwargs={"pk": device.pk}), data)

    assert response.status_code == 302
    if writer == "interface-types":
        interface.refresh_from_db()
        assert interface.type == "1000base-t"
        assert GrantRefusal.RULE_ERROR.message in [
            str(message.message) for message in get_messages(response.wsgi_request)
        ]
    else:
        assert ModuleBay.objects.filter(module=module, name="Additional Bay").exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "cached",
    [
        "oob-controller",
        "row-without-index",
        "oob-row",
        "number-serial",
        "text-index",
        "out-of-range-index",
        "empty-cache-oob-controller",
    ],
)
def test_the_move_offer_helper_extends_a_cached_snapshot_that_the_move_accepts(client, cached):
    """The helper reuses an eligible cached row or adds one; the Move accepts the grant and moves the module."""
    from dcim.models import Module
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.constants import OOB_INVENTORY_SOURCE
    from netbox_librenms_plugin.tests.conftest import make_module_bay, make_superuser
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.sync_cache import cached_module_inventory
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.mixins import CacheMixin

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device = make_device_with_module_bays(f"move-helper-{cached}", ["Slot 1"])
    serial = "123456.0" if cached == "number-serial" else "MOVEHELPER123"
    module = install_module(device, "Slot 1", f"MOVE-HELPER-{cached}".upper(), serial=serial)
    target_bay = make_module_bay(device, "Target Bay")
    oob = 77 if cached in ("oob-controller", "oob-row", "empty-cache-oob-controller") else None
    if oob is not None:
        seed_mapping(device, "default", own=1, oob=oob)
    inventory = {
        # A row without an index cannot be the offered row, so the helper adds an indexed one.
        "row-without-index": [{"entPhysicalSerialNum": module.serial}],
        # An OOB row is read-only, so the helper adds a main-inventory row.
        "oob-row": [{"entPhysicalIndex": 5, "entPhysicalSerialNum": module.serial, "_source": OOB_INVENTORY_SOURCE}],
        # The Move writer looks up the int index, so a text index cannot be the offered row.
        "text-index": [{"entPhysicalIndex": "5", "entPhysicalClass": "module", "entPhysicalSerialNum": module.serial}],
        # The number 123456 equals 123456.0, but its text is not the serial that the token signs.
        # A grant signs no index above the largest bigint, so the helper reuses the next eligible row.
        "out-of-range-index": [
            {"entPhysicalIndex": 2**63, "entPhysicalClass": "module", "entPhysicalSerialNum": module.serial},
            {"entPhysicalIndex": 6, "entPhysicalClass": "module", "entPhysicalSerialNum": module.serial},
        ],
        "number-serial": [
            {"entPhysicalIndex": 5, "entPhysicalClass": "module", "entPhysicalSerialNum": 123456},
            {"entPhysicalIndex": 6, "entPhysicalClass": "module", "entPhysicalSerialNum": "123456.0"},
        ],
    }.get(cached, [])
    key = CacheMixin().get_cache_key(device, "inventory", server_key="default")
    if cached != "empty-cache-oob-controller":
        cache.set(key, trusted_module_inventory_payload(device, inventory, oob_librenms_id=oob), timeout=300)
    before = cached_module_inventory(cache.get(key)) or []
    incoming = 123456.0 if cached == "number-serial" else None
    client.force_login(make_superuser(f"move-helper-{cached}-user"))

    fields = move_offer_fields(None, module, target_bay.pk, incoming=incoming)
    after = cached_module_inventory(cache.get(key))
    if cached in ("number-serial", "out-of-range-index"):
        assert fields["ent_index"] == "6"
        assert after == before
    else:
        # A new row takes the next index after every index that the snapshot reports.
        index = 6 if cached in ("oob-row", "text-index") else 1
        assert fields["ent_index"] == str(index)
        assert after[:-1] == before
        assert (after[-1]["entPhysicalIndex"], after[-1]["entPhysicalSerialNum"]) == (index, module.serial)
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:move_module", kwargs={"pk": device.pk}),
        {"conflict_module_id": str(module.pk), "target_bay_id": str(target_bay.pk), **fields},
    )

    assert response.status_code == 302
    assert Module.objects.get(pk=module.pk).module_bay_id == target_bay.pk


@transactional_db_with_all_apps()
def test_a_module_move_whose_commit_meets_a_lock_conflict_sends_no_event(client, flushed_events, caplog):
    """The moved row's savepoint releases, then the commit meets a 55P03: the move rolls back with its events."""
    from dcim.models import Module
    from django.contrib.auth import get_user_model
    from django.contrib.messages import get_messages
    from django.db import connection
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_module_bay, make_superuser
    from netbox_librenms_plugin.tests.lock_conflict_helpers import (
        lock_row,
        lock_timeout,
        raised_sqlstates,
        second_connection,
    )
    from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE, database_error_sqlstate
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device = make_device_with_module_bays("move-events-device", ["Slot 1"])
    module = install_module(device, "Slot 1", "MOVE-EVENTS-CARD", serial="MOVE12345")
    target_bay = make_module_bay(device, "Target Bay")
    user = make_superuser("move-events-user")
    client.force_login(user)
    flushed_events.clear()
    statements = []

    def record(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        statements.append((sql, tuple(connection.savepoint_ids)))
        return result

    # The commit checks the change record's user foreign key; the held user row gives a real 55P03.
    with second_connection() as other:
        lock_row(other, get_user_model(), user.pk)
        with lock_timeout(200), raised_sqlstates() as sqlstates, connection.execute_wrapper(record):
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:move_module", kwargs={"pk": device.pk}),
                {
                    "conflict_module_id": str(module.pk),
                    "target_bay_id": str(target_bay.pk),
                    "selected_device_id": str(device.pk),
                    **move_offer_fields(None, module, target_bay.pk),
                },
            )

    assert "55P03" not in sqlstates
    (saved_at, savepoints) = next(
        (index, savepoints)
        for index, (sql, savepoints) in enumerate(statements)
        if sql.startswith(f'UPDATE "{Module._meta.db_table}" ')
    )
    assert any(sql == f'RELEASE SAVEPOINT "{savepoints[-1]}"' for sql, _ in statements[saved_at + 1 :])
    assert [
        database_error_sqlstate(record.exc_info[1])
        for record in caplog.records
        if record.name == "netbox_librenms_plugin.middleware" and record.exc_info
    ] == ["55P03"]
    assert TRY_AGAIN_MESSAGE in [str(message) for message in get_messages(response.wsgi_request)]
    assert Module.objects.get(pk=module.pk).module_bay_id != target_bay.pk
    assert flushed_events == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("destination", "claimed"),
    [
        ("same-device", set()),
        ("cross-device", {"ABC123"}),
        ("occupied", {"DEF456"}),
        ("occupied-without-serial", set()),
    ],
)
def test_move_claims_serials_only_when_ownership_changes_or_a_serial_is_removed(client, destination, claimed):
    """A Move claims a serial that changes device or that the removed occupant stores, and no other serial."""
    from dcim.models import Module, ModuleBay
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse

    from netbox_librenms_plugin.serial_identity import _LOCK_PREFIX
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
    from netbox_librenms_plugin.utils import advisory_lock_key, netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    source = make_device_with_module_bays("move-policy-source", ["Source Bay", "Target Bay"])
    target = (
        make_device_with_module_bays("move-policy-target", ["Target Bay"]) if destination == "cross-device" else source
    )
    # A moved serial on its own device is no claim, so only the occupant's serial can claim in this case.
    serial = "GHI789" if destination == "occupied" else "ABC123"
    moving = install_module(source, "Source Bay", "MOVE-POLICY-CARD", serial=serial)
    target_bay = ModuleBay.objects.get(device=target, name="Target Bay")
    occupant = None
    if destination in {"occupied", "occupied-without-serial"}:
        occupant_serial = "DEF456" if destination == "occupied" else ""
        occupant = install_module(target, target_bay.name, "MOVE-POLICY-OCCUPANT", serial=occupant_serial)
    client.force_login(make_superuser("move-policy-user"))
    data = {
        "conflict_module_id": moving.pk,
        "target_bay_id": target_bay.pk,
        **move_offer_fields(None, moving, target_bay.pk),
    }
    if occupant:
        data.update(module_id=occupant.pk, **move_offer_fields(occupant, moving))
    locks = {
        text: f"pg_advisory_xact_lock({advisory_lock_key(f'{_LOCK_PREFIX}:{Module._meta.label_lower}:{text}')})"
        for text in ("ABC123", "DEF456", "GHI789")
    }

    with CaptureQueriesContext(connection) as queries:
        response = client.post(reverse("plugins:netbox_librenms_plugin:move_module", args=[target.pk]), data)

    assert response.status_code == 302
    executed = " ".join(query["sql"] for query in queries.captured_queries)
    assert {text for text, lock in locks.items() if lock in executed} == claimed
    moving.refresh_from_db()
    assert (moving.serial, moving.module_bay_id) == (serial, target_bay.pk)
    if occupant:
        assert not Module.objects.filter(pk=occupant.pk).exists()


@transactional_db_with_all_apps()
def test_a_batch_claims_each_json_number_serial_by_its_text():
    """JSON 123 and 123.0 are one Python key but two stored serials, so a writer of either one waits for the batch."""
    from dcim.models import Module
    from django.db import transaction

    from netbox_librenms_plugin.serial_identity import _LOCK_PREFIX, SerialRules, assignment_lock
    from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection
    from netbox_librenms_plugin.utils import advisory_lock_key

    free = []
    with transaction.atomic():
        assignment_lock([123, 123.0], model=Module, rules=SerialRules.load())
        with second_connection() as other, other.cursor() as cursor:
            for text in ("123", "123.0"):
                identity = f"{_LOCK_PREFIX}:{Module._meta.label_lower}:{text}"
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [advisory_lock_key(identity)])
                free.append(cursor.fetchone()[0])

    assert free == [False, False]


@pytest.mark.django_db
@pytest.mark.parametrize("writer", ["interface", "interface-types"])
def test_an_interface_writer_reads_its_module_under_the_row_lock(writer, settings, monkeypatch):
    """A serial change or a delete of the module after the owner lock refuses the write; the writer binds nothing."""
    from dcim.models import Interface, InterfaceTemplate, Module
    from django.contrib.messages import get_messages
    from django.core.cache import cache
    from django.db import connection
    from django.test import Client
    from django.urls import reverse

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server, make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import (
        render_module_tab,
        rendered_module_form,
        trusted_module_inventory_payload,
    )
    from netbox_librenms_plugin.views.base.modules_view import INTERFACE_MODULE_OTHER
    from netbox_librenms_plugin.views.mixins import CacheMixin
    from netbox_librenms_plugin.views.sync import modules as module_views

    configure_default_librenms_server(settings)
    device = make_device_with_module_bays(f"locked-module-read-{writer}", ["Slot 1"])
    module = install_module(device, "Slot 1", f"LOCKED-READ-{writer.upper()}", serial="LOCKED-SN-0001")
    InterfaceTemplate.objects.create(module_type=module.module_type, name="Ethernet1", type="10gbase-x-sfpp")
    interface = Interface.objects.create(device=device, module=module, name="Ethernet1", type="1000base-t")
    user = make_superuser(f"locked-module-read-{writer}")
    changed, locked = [], []
    if writer == "interface":
        row = {
            "entPhysicalIndex": 7,
            "entPhysicalClass": "module",
            "entPhysicalName": "Slot 1",
            "entPhysicalModelName": module.module_type.model,
            "entPhysicalSerialNum": module.serial,
            "entPhysicalContainedIn": 0,
            "_librenms_port_id": 4321,
            "_librenms_ifname": "Ethernet1",
        }
        cache.set(
            CacheMixin().get_cache_key(device, "inventory", "default"), trusted_module_inventory_payload(device, [row])
        )
        url, data = rendered_module_form(render_module_tab(device, user=user), "update-module-interface", 7)

        def change_module(execute, sql, params, many, context):
            # Another writer changes the serial before the module row lock, after the owner lock.
            if not changed and 'FOR UPDATE OF "dcim_module"' in sql:
                changed.append(sql)
                Module.objects.filter(pk=module.pk).update(serial="OTHER-SN-9999")
            return execute(sql, params, many, context)

    else:
        url = reverse("plugins:netbox_librenms_plugin:apply_module_interface_types", kwargs={"pk": device.pk})
        data = {"server_key": "default", "selected_device_id": device.pk, "module_id": module.pk}
        data.update(interface_id=[interface.pk])
        data.update({f"current_type_{interface.pk}": "1000base-t", f"template_type_{interface.pk}": "10gbase-x-sfpp"})
        working_policy = module_views._working_policy

        def delete_after_the_owner_lock(page_device, action):
            # The Device owner lock does not block a native module delete, so one can land after it.
            changed.append(action)
            Module.objects.filter(pk=module.pk).delete()
            return working_policy(page_device, action)

        monkeypatch.setattr(module_views, "_working_policy", delete_after_the_owner_lock)

        def change_module(execute, sql, params, many, context):
            # The writer reads the module with a row lock, which a later delete must wait for.
            if 'FOR UPDATE OF "dcim_module"' in sql:
                locked.append(sql)
            return execute(sql, params, many, context)

    client = Client()
    client.force_login(user)
    with connection.execute_wrapper(change_module):
        response = client.post(url, data)

    assert changed
    assert response.status_code == 302
    shown = [str(message.message) for message in get_messages(response.wsgi_request)]
    if writer == "interface":
        interface.refresh_from_db()
        assert read_mapping(interface).own_id("default") is None
        assert INTERFACE_MODULE_OTHER in shown
    else:
        assert module_views.MODULE_GONE in shown
        assert locked


def _nul_serial_page(settings, tag):
    """Return a page with two empty bays whose rows match one type; row 7 reports a serial with a NUL byte."""
    from dcim.models import ModuleBay
    from django.core.cache import cache

    from netbox_librenms_plugin.tests.conftest import (
        configure_default_librenms_server,
        make_module_type_with_bays,
        make_superuser,
    )
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.mixins import CacheMixin

    configure_default_librenms_server(settings)
    device = make_device_with_module_bays(f"nul-serial-{tag}", ["Slot 1", "Slot 2"])
    module_type = make_module_type_with_bays(f"NUL-SERIAL-CARD-{tag}".upper())
    rows = [
        {
            "entPhysicalIndex": index,
            "entPhysicalClass": "module",
            "entPhysicalName": f"Slot {index - 6}",
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": serial,
            "entPhysicalContainedIn": 0,
        }
        for index, serial in ((7, "NUL\x00SN-0007"), (8, "GOOD-SN-0008"))
    ]
    cache.set(
        CacheMixin().get_cache_key(device, "inventory", "default"), trusted_module_inventory_payload(device, rows)
    )
    bays = {index: ModuleBay.objects.get(device=device, name=f"Slot {index - 6}") for index in (7, 8)}
    return device, module_type, bays, make_superuser(f"nul-serial-{tag}")


def _signed_page_grant(device, action, **fields):
    """Sign a grant of *action* for the page's current snapshot and policy, as the table signs one."""
    from django.core.cache import cache

    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.module_grants import (
        RENDER_ATTRIBUTED,
        module_inventory_snapshot_digest,
        sign_module_grant,
    )
    from netbox_librenms_plugin.sync_cache import cached_module_inventory
    from netbox_librenms_plugin.views.mixins import CacheMixin

    inventory = cached_module_inventory(cache.get(CacheMixin().get_cache_key(device, "inventory", "default")))
    return sign_module_grant(
        page_device_id=device.pk,
        device_id=device.pk,
        server_key="default",
        action=action,
        inventory_digest=module_inventory_snapshot_digest(inventory),
        policy_fingerprint=load_inventory_policy(device.pk).fingerprint,
        render_mode=RENDER_ATTRIBUTED,
        **fields,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["table", "install-module", "install-selected"])
def test_a_serial_with_a_nul_byte_installs_no_module_and_keeps_the_other_rows(settings, client, action):
    """NetBox cannot store a NUL byte, so the table offers no install of that row and the writers refuse it."""
    from dcim.models import Module
    from django.contrib import messages
    from django.contrib.messages import get_messages
    from django.urls import reverse

    from netbox_librenms_plugin.module_grants import (
        ACTION_INSTALL_MODULE,
        ACTION_INSTALL_SELECTED,
        Placement,
    )
    from netbox_librenms_plugin.serial_identity import SERIAL_UNSTORABLE_REFUSAL
    from netbox_librenms_plugin.tests.view_test_helpers import (
        module_tab_forms,
        render_module_tab,
        rendered_module_form,
    )

    device, module_type, bays, user = _nul_serial_page(settings, action)
    html = render_module_tab(device, user=user)
    if action == "table":
        installs = {f["fields"]["ent_index"] for f in module_tab_forms(html).forms if "install-module" in f["action"]}
        assert installs == {"8"}
        return
    client.force_login(user)
    if action == "install-module":
        placement = Placement(bays[7].pk)
        url = reverse("plugins:netbox_librenms_plugin:install_module", kwargs={"pk": device.pk})
        data = {
            "server_key": "default",
            "selected_device_id": device.pk,
            "ent_index": 7,
            "module_bay_id": bays[7].pk,
            "holder_index": "",
            "module_type_id": module_type.pk,
            "inventory_binding": _signed_page_grant(
                device,
                ACTION_INSTALL_MODULE,
                ent_index=7,
                action_target={**placement.action_target, "module_type_id": module_type.pk},
            ),
        }
    else:
        url, data = rendered_module_form(html, "install-selected")
        # A manifest that still names row 7 selectable reaches the writer's own check.
        rows = [[index, device.pk, True, *Placement(bays[index].pk).columns] for index in (7, 8)]
        data["inventory_binding"] = _signed_page_grant(device, ACTION_INSTALL_SELECTED, rows=rows)
        data["select"] = ["7", "8"]

    response = client.post(url, data)

    assert response.status_code == 302
    installed = set(Module.objects.filter(device=device).values_list("module_bay_id", flat=True))
    assert installed == (set() if action == "install-module" else {bays[8].pk})
    shown = [(message.level, str(message.message)) for message in get_messages(response.wsgi_request)]
    if action == "install-module":
        assert shown == [(messages.ERROR, SERIAL_UNSTORABLE_REFUSAL)]
    else:
        # The serial-fit check skips the row; a stored_form() ValidationError would record it as failed.
        assert any(level == messages.INFO and SERIAL_UNSTORABLE_REFUSAL in text for level, text in shown)
        assert not [text for level, text in shown if level == messages.WARNING]
