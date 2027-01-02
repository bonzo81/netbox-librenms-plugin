"""
The status lists report a lock conflict in a LibreNMS ID discovery as an unknown status, never as "Not Found".

The conflict is real: a second connection holds the device's row, which the discovery write locks,
under a short ``lock_timeout`` on the test's connection. An ID that another object already
claims is also an unknown status.
"""

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from netbox_librenms_plugin.librenms_api import LIBRENMS_ID_OWNED_MESSAGE, librenms_id_cache_key
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    make_cluster,
    make_device,
    make_superuser,
    make_virtual_chassis_members,
    make_vm,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import retire_into, seed_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, lock_timeout, second_connection
from netbox_librenms_plugin.tests.view_test_helpers import messages_on
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

UNKNOWN = '<i class="mdi mdi-help-circle"></i> Unknown'
NOT_FOUND = '<i class="mdi mdi-close-circle"></i> Not Found'


@transactional_db_with_all_apps()
@pytest.mark.parametrize("kind", ["device", "virtualmachine"])
def test_a_lock_conflict_in_the_discovery_write_leaves_the_status_unknown(client, settings, librenms_server, kind):
    from dcim.models import Device
    from virtualization.models import VirtualMachine

    bind_librenms_server(settings, librenms_server, server_key="default")
    if kind == "device":
        obj = make_device("status-busy.example.net")
        model, url, filters = Device, "device_status_list", {"site": obj.site_id}
    else:
        obj = make_vm("status-busy-vm.example.net", make_cluster("status-busy-cluster"))
        model, url, filters = VirtualMachine, "vm_status_list", {"cluster": obj.cluster_id}
    librenms_server.register_device_row(obj.name, 4401, hostname=obj.name)
    client.force_login(make_superuser(f"status-busy-{kind}-user"))

    with second_connection() as other:
        lock_row(other, model, obj.pk)
        with lock_timeout(200):
            response = client.get(reverse(f"plugins:netbox_librenms_plugin:{url}"), filters)

    content = response.content.decode()
    assert response.status_code == 200
    assert messages_on(response.wsgi_request) == [("error", TRY_AGAIN_MESSAGE)]
    assert UNKNOWN in content
    assert NOT_FOUND not in content
    obj.refresh_from_db()
    assert stored_mapping_for_test(obj) in (None, {})


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["device", "virtualmachine"])
def test_an_id_claimed_by_another_object_leaves_the_status_unknown(client, settings, librenms_server, kind):
    """The discovered ID belongs to another object, so the list cannot say the object is not in LibreNMS."""
    bind_librenms_server(settings, librenms_server, server_key="default")
    if kind == "device":
        obj = make_device("status-claimed.example.net")
        make_device("status-claimed-owner.example.net", librenms_cf={"default": 4402})
        url, filters = "device_status_list", {"site": obj.site_id}
    else:
        cluster = make_cluster("status-claimed-cluster")
        obj = make_vm("status-claimed-vm.example.net", cluster)
        owner = make_vm("status-claimed-owner-vm.example.net", cluster)
        seed_mapping(owner, "default", own=4402, save=False)
        owner.save()
        url, filters = "vm_status_list", {"cluster": obj.cluster_id}
    librenms_server.register(
        f"/api/v0/devices/{obj.name}", {"status": "ok", "devices": [{"device_id": 4402, "hostname": obj.name}]}
    )
    client.force_login(make_superuser(f"status-claimed-{kind}-user"))

    response = client.get(reverse(f"plugins:netbox_librenms_plugin:{url}"), filters)

    statuses = {row.pk: row.librenms_status for row in response.context["table"].data.data}
    assert response.status_code == 200
    assert messages_on(response.wsgi_request) == [("error", LIBRENMS_ID_OWNED_MESSAGE)]
    assert statuses[obj.pk] is None
    obj.refresh_from_db()
    assert stored_mapping_for_test(obj) in (None, {})


@pytest.mark.django_db
def test_the_list_finds_and_links_no_device_of_a_retired_chassis(client, settings, librenms_server):
    """A merge moved the link away, so a discovery would link the donor again; one query reads every chassis."""
    bind_librenms_server(settings, librenms_server, server_key="default")
    winner = seed_mapping(make_device("status-winner"), "default", own=4403)
    retired = []
    for number in range(3):
        _chassis, (donor, member) = make_virtual_chassis_members(f"status-retired-{number}")
        retired += [retire_into(donor, winner, "default"), member]
        librenms_server.register_device_row(member.name, 4410 + number, hostname=member.name)
    # A search before the merge can leave the ID of a donor in the cache.
    cache.set(librenms_id_cache_key(retired[0], "default"), 4420, timeout=300)
    stored = {device.pk: stored_mapping_for_test(device) for device in retired}
    client.force_login(make_superuser("status-retired-user"))

    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("plugins:netbox_librenms_plugin:device_status_list"), {"site": winner.site_id})

    statuses = {row.pk: row.librenms_status for row in response.context["table"].data.data}
    assert {pk: statuses[pk] for pk in (device.pk for device in retired)} == dict.fromkeys(
        (device.pk for device in retired), False
    )
    assert not [request for request in librenms_server.requests if "status-retired" in request["path"]]
    member_reads = [query for query in queries if '"virtual_chassis_id" IN (' in query["sql"]]
    assert len(member_reads) == 1
    for device in retired:
        device.refresh_from_db()
        assert stored_mapping_for_test(device) == stored[device.pk]
