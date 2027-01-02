"""
The tab filter endpoint: a filter form swaps only its tab, and the response updates the rest of the page.

Every test sends a real request to the endpoint, renders the real tab from a seeded snapshot, and reads
the response as htmx does: the tab content and Refresh toolbar, the out-of-band tab links, and the
``HX-Push-Url`` header.
"""

import re
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from netbox_librenms_plugin.tests.conftest import make_device
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping
from netbox_librenms_plugin.tests.test_interface_sync_filters import (
    SERVER_KEY,
    _mixed_device,
    _rows,
    _superuser_client,
    _virtual_machine,
)
from netbox_librenms_plugin.views.sync.interfaces import SyncInterfacesView
from netbox_librenms_plugin.views.sync.vlans import SyncVLANsView

pytestmark = pytest.mark.django_db

QUERY = {"tab": "interfaces", "server_key": SERVER_KEY, "interfaces_q": "eth1", "cables_q": "keep"}


def _filter(client, owner, object_type="device", tab="interfaces", query=QUERY):
    url = reverse(
        "plugins:netbox_librenms_plugin:sync_tab_filter",
        kwargs={"object_type": object_type, "pk": owner.pk, "tab": tab},
    )
    return client.get(f"{url}?{urlencode(query)}", HTTP_HX_REQUEST="true")


def _out_of_band(html, element_id):
    match = re.search(rf'<(\w+) id="{element_id}" hx-swap-oob="innerHTML">(.*?)</\1>', html, re.S)
    assert match, element_id
    return match.group(2)


def _query(url):
    return parse_qs(urlsplit(unescape(url)).query)


def test_a_filter_answers_with_its_tab_the_tab_links_and_the_refresh_button(client, settings):
    client = _superuser_client(client, settings, "tab-filter")
    device = _mixed_device("tab-filter")

    response = _filter(client, device)

    assert response.status_code == 200
    html = response.content.decode()
    assert list(_rows(html)) == [1002]
    page_path = reverse("dcim:device_librenms_sync", args=[device.pk])
    assert response["HX-Push-Url"] == f"{page_path}?{urlencode(QUERY)}"
    # Every tab link opens its tab with the new filters; the Refresh button keeps them.
    links = re.findall(r'hx-get="([^"]+)"', _out_of_band(html, "librenmsSync"))
    assert {_query(link)["tab"][0] for link in links} == {"interfaces", "cables", "ipaddresses", "vlans", "modules"}
    assert all(urlsplit(unescape(link)).path == page_path for link in links)
    assert all(_query(link)["interfaces_q"] == ["eth1"] and _query(link)["cables_q"] == ["keep"] for link in links)
    (refresh,) = re.findall(r'<button[^>]*hx-post="([^"]+)"[^>]*hx-target="#interface-sync-content"', html)
    assert _query(refresh)["interfaces_q"] == ["eth1"]


def test_a_virtual_machine_filter_pushes_the_virtual_machine_page(client, settings):
    client = _superuser_client(client, settings, "tab-filter-vm")
    vm = _virtual_machine("tab-filter-vm")

    response = _filter(client, vm, "virtualmachine", query={**QUERY, "interfaces_q": "ens4"})

    assert response.status_code == 200
    assert list(_rows(response.content.decode())) == [3002]
    assert urlsplit(response["HX-Push-Url"]).path == reverse(
        "virtualization:virtualmachine_librenms_sync", args=[vm.pk]
    )
    links = re.findall(r'hx-get="([^"]+)"', _out_of_band(response.content.decode(), "librenmsSync"))
    assert {_query(link)["tab"][0] for link in links} == {"interfaces", "ipaddresses"}


def test_a_filter_of_a_controller_only_device_links_only_the_cables_tab(client, settings):
    """The page of a device with only a controller link has a pane for the cables tab alone."""
    client = _superuser_client(client, settings, "tab-filter-controller")
    device = make_device("tab-filter-controller", librenms_cf={SERVER_KEY: {"oob": {"id": 4711, "type": "bmc"}}})

    response = _filter(client, device, tab="cables", query={**QUERY, "tab": "cables"})

    assert response.status_code == 200
    links = re.findall(r'hx-get="([^"]+)"', _out_of_band(response.content.decode(), "librenmsSync"))
    assert [_query(link)["tab"][0] for link in links] == ["cables"]


def test_a_filter_keeps_the_link_of_its_tab_after_the_host_link_is_removed(client, settings):
    """The interfaces tab is still open, so its link stays beside the visible pane."""
    client = _superuser_client(client, settings, "tab-filter-host-removed")
    device = _mixed_device("tab-filter-host-removed")
    seed_stored_mapping(device, {SERVER_KEY: {"oob": {"id": 4712, "type": "bmc"}}}, save=True)

    response = _filter(client, device)

    assert response.status_code == 200
    navigation = _out_of_band(response.content.decode(), "librenmsSync")
    (active,) = re.findall(r'<a class="nav-link active[^>]*data-tab="([^"]+)"', navigation)
    assert active == "interfaces"


def test_a_tab_with_no_snapshot_answers_with_its_empty_state(client, settings):
    client = _superuser_client(client, settings, "tab-filter-empty")
    device = _mixed_device("tab-filter-empty")
    cache.delete(SyncInterfacesView().get_cache_key(device, "ports", SERVER_KEY))

    response = _filter(client, device)

    assert response.status_code == 200
    html = response.content.decode()
    assert not _rows(html)
    assert 'id="id_interfaces_q"' not in html
    assert 'class="btn btn-link sync-filter-clear"' not in html


def test_a_tab_whose_snapshot_the_status_withholds_answers_with_its_empty_state(client, settings):
    """A failed refresh keeps the old rows in the cache when their cleanup fails; the filter must not show them."""
    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab

    client = _superuser_client(client, settings, "tab-filter-withheld")
    device = _mixed_device("tab-filter-withheld")
    SyncCacheConsistency(device).mark_refresh_failure(SyncTab.INTERFACES, SERVER_KEY)

    response = _filter(client, device)

    assert response.status_code == 200
    html = response.content.decode()
    assert not _rows(html)
    assert 'data-filter-snapshot="false"' in html


@pytest.mark.parametrize("route", ["sync_tab_filter", "sync_cache_fragment"])
def test_the_vlans_of_a_server_that_left_the_configuration_do_not_show(client, settings, route):
    """Redis keeps the snapshot of a removed server until it expires, and an open page can still name that server."""
    client = _superuser_client(client, settings, f"tab-filter-removed-{route}")
    device = make_device(f"tab-filter-removed-{route}")
    vlans = [{"vlan_vlan": 431, "vlan_name": "removed-server-vlan", "vlan_state": 1}]
    for server in (SERVER_KEY, "removed"):
        seed_mapping(device, server, own=71)
        cache.set(SyncVLANsView().get_cache_key(device, "vlans", server), vlans, timeout=300)
        cache.set(SyncVLANsView().get_last_fetched_key(device, "vlans", server), timezone.now(), timeout=300)
    url = reverse(
        f"plugins:netbox_librenms_plugin:{route}", kwargs={"object_type": "device", "pk": device.pk, "tab": "vlans"}
    )

    shown, removed = (client.get(url, {"tab": "vlans", "server_key": server}) for server in (SERVER_KEY, "removed"))

    assert (shown.status_code, removed.status_code) == (200, 200)
    assert "removed-server-vlan" in shown.content.decode()
    assert "removed-server-vlan" not in removed.content.decode()


def test_the_modules_tab_has_no_filter(client, settings):
    client = _superuser_client(client, settings, "tab-filter-modules")
    device = _mixed_device("tab-filter-modules")

    assert _filter(client, device, tab="modules").status_code == 404


def test_a_user_who_cannot_view_the_device_gets_no_rows(client, settings):
    _superuser_client(client, settings, "tab-filter-denied")
    device = _mixed_device("tab-filter-denied")
    client.force_login(get_user_model().objects.create(username="tab-filter-no-grant"))

    response = _filter(client, device)

    assert response.status_code in (403, 404)
    assert "eth1" not in response.content.decode()
