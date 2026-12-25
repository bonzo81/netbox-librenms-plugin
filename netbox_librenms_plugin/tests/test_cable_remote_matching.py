"""The far end of a cable row: matching it, and creating it when NetBox has no port for it.

Two defects, both "the row said not found, or said it twice, because the matching is wrong":

* The local end resolves against the displayed port name *and* its ifName/ifDescr counterpart
  (issue #88), while the remote end only ever had the neighbour-advertised string. A remote
  interface that exists in NetBox under the other LibreNMS name field therefore read as
  "Remote Interface Not Found in Netbox".
* LibreNMS returns one row per discovery protocol, so a neighbour seen over both CDP and LLDP
  renders twice and offers two Sync Cable buttons for one physical link.

Then the action that follows from the first: when the neighbour IS modelled and its port is not,
the row can never be synced, so it offers to create the far end and the cable together.
"""

import json
import time

import pytest

from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.tests.conftest import (
    _PORT_KEYS_UNSET,
    configured_server_key,
    make_device,
    make_interface,
    map_device_to_librenms,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import mapping_from_change_record
from netbox_librenms_plugin.tests.test_serial_cables_view import _make_view


def _ports_payload(*ports):
    """A LibreNMS get_ports body."""
    return {"status": "ok", "ports": list(ports)}


def _requested_paths(server):
    """Every path the loopback LibreNMS was asked for, in order."""
    return [request["path"] for request in server.requests]


def _port(port_id, if_name, if_descr):
    """One LibreNMS port record."""
    return {"port_id": port_id, "ifName": if_name, "ifDescr": if_descr}


def _row(**overrides):
    """One collected cable row, as _collect_cable_links builds it."""
    row = {
        "local_port": "eth0",
        "local_port_id": 100,
        "local_port_alt": None,
        "link_id": 1,
        "protocol": "lldp",
        "remote_port": "Gi0/1",
        "remote_device": "peer-switch",
        "remote_port_id": 500,
        "remote_device_id": 9,
        "_source": "main",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# The remote port's other LibreNMS names
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRemotePortAliases:
    """A remote port answers to both ifName and ifDescr; the row must carry both."""

    def test_remote_device_name_and_port_alias_resolve_in_one_row(self):
        """A name-only neighbour still resolves when its port uses an alternate name."""
        server_key = configured_server_key()
        remote_device = make_device("alias-remote-device")
        interface = make_interface(remote_device, "GigabitEthernet0/1")
        link = _row(
            remote_device=" ALIAS-REMOTE-DEVICE.example.test ",
            remote_device_id=None,
            remote_port_aliases=["GigabitEthernet0/1"],
        )
        view = _make_view()

        by_name, by_id, visible_ids = view._load_remote_device_catalog([link], server_key)
        matched = view._resolve_remote_devices([link], by_name, by_id, visible_ids, "default")[id(link)]
        view.enrich_remote_port(link, matched, server_key=server_key)

        assert matched == remote_device
        assert link["netbox_remote_interface_id"] == interface.pk

    def test_the_alternate_name_resolves_the_remote_interface(self):
        """The defect: NetBox holds the ifDescr name, LLDP advertised the ifName one."""
        server_key = configured_server_key()
        remote_device = make_device("alias-remote-a")
        interface = make_interface(remote_device, "GigabitEthernet0/1")

        link = _row(remote_port="Gi0/1", remote_port_aliases=["GigabitEthernet0/1"])
        _make_view().enrich_remote_port(link, remote_device, server_key=server_key)

        assert link["netbox_remote_interface_id"] == interface.pk

    def test_the_advertised_name_still_wins_when_it_matches(self):
        """Positive control: the aliases only widen the fallback, they never replace it."""
        server_key = configured_server_key()
        remote_device = make_device("alias-remote-b")
        interface = make_interface(remote_device, "Gi0/1")

        link = _row(remote_port="Gi0/1", remote_port_aliases=["GigabitEthernet0/1"])
        _make_view().enrich_remote_port(link, remote_device, server_key=server_key)

        assert link["netbox_remote_interface_id"] == interface.pk

    def test_an_unresolved_remote_port_still_names_itself(self):
        """The Remote Port column reads remote_port_name, so an unresolved row rendered blank."""
        server_key = configured_server_key()
        remote_device = make_device("alias-remote-unnamed")

        link = _row(remote_port="Gi0/1")
        _make_view().enrich_remote_port(link, remote_device, server_key=server_key)

        assert link["remote_port_name"] == "Gi0/1"

    def test_an_ambiguous_pair_of_names_resolves_nothing(self):
        """Both names exist as separate interfaces: refuse rather than pick one."""
        server_key = configured_server_key()
        remote_device = make_device("alias-remote-c")
        make_interface(remote_device, "Gi0/1")
        make_interface(remote_device, "GigabitEthernet0/1")

        link = _row(remote_port="Gi0/1", remote_port_aliases=["GigabitEthernet0/1"])
        _make_view().enrich_remote_port(link, remote_device, server_key=server_key)

        assert "netbox_remote_interface_id" not in link


@pytest.mark.django_db
class TestRemotePortAliasesAreFetched:
    """get_links_data reads the neighbour's ports once and carries their names onto the rows."""

    def _device_on_server(self, name, librenms_id, librenms_server, settings):
        """A NetBox device mapped to a loopback LibreNMS."""
        from netbox_librenms_plugin.tests.conftest import bind_librenms_server

        server_key = configured_server_key()
        bind_librenms_server(settings, librenms_server, server_key=server_key)
        device = make_device(name)
        map_device_to_librenms(device, librenms_id, server_key=server_key)
        return device, server_key

    def test_an_explicit_refresh_reads_the_neighbours_recreated_port(self, librenms_server, settings):
        """A fresh port ID must replace the record cached by the previous refresh."""
        device, server_key = self._device_on_server("alias-refresh", 31, librenms_server, settings)
        librenms_server.register("/api/v0/devices/31/ports", _ports_payload(_port(100, "eth0", "eth0")))
        link = {
            "id": 1,
            "protocol": "lldp",
            "local_port_id": 100,
            "remote_port": "Gi0/1",
            "remote_hostname": "peer.example.test",
            "remote_port_id": 500,
            "remote_device_id": 9,
        }
        librenms_server.register("/api/v0/devices/31/links", {"status": "ok", "links": [link]})
        librenms_server.register("/api/v0/devices/9/ports", _ports_payload(_port(500, "Gi0/1", "Old name")))
        first = _make_view().get_links_data(device, server_key=server_key)
        assert first[0]["remote_port_key"] == 500

        link["remote_port_id"] = 501
        librenms_server.register("/api/v0/devices/31/links", {"status": "ok", "links": [link]})
        librenms_server.register("/api/v0/devices/9/ports", _ports_payload(_port(501, "Gi0/1", "New name")))
        refreshed = _make_view().get_links_data(device, server_key=server_key)

        assert refreshed[0]["remote_port_key"] == 501
        assert refreshed[0]["remote_port_aliases"] == ["New name"]
        assert _requested_paths(librenms_server).count("/api/v0/devices/9/ports") == 2

    def test_the_other_name_field_lands_on_the_row(self, librenms_server, settings):
        """One /devices/<remote>/ports read turns 'Gi0/1' into a pair of candidate names."""
        device, server_key = self._device_on_server("alias-fetch-a", 11, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/11/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Gi0/1",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/11/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1")),
        )

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert rows[0]["remote_port_aliases"] == ["GigabitEthernet0/1"]

    def test_a_neighbour_that_is_not_in_librenms_is_never_fetched(self, librenms_server, settings):
        """remote_device_id 0 means LibreNMS has no port record to read."""
        device, server_key = self._device_on_server("alias-fetch-b", 12, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/12/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Eth1/8",
                        "remote_hostname": "not-monitored",
                        "remote_port_id": None,
                        "remote_device_id": 0,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/12/ports", _ports_payload(_port(100, "eth0", "eth0")))

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert not rows[0].get("remote_port_aliases")
        assert not any(path.endswith("/devices/0/ports") for path in _requested_paths(librenms_server))

    def test_many_rows_on_one_neighbour_cost_one_fetch(self, librenms_server, settings):
        """A LAG to one neighbour must not issue a ports read per member."""
        device, server_key = self._device_on_server("alias-fetch-c", 13, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/13/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": index,
                        "protocol": "lldp",
                        "local_port_id": 100 + index,
                        "remote_port": f"Gi0/{index}",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500 + index,
                        "remote_device_id": 9,
                    }
                    for index in (1, 2, 3)
                ],
            },
        )
        librenms_server.register(
            "/api/v0/devices/13/ports",
            _ports_payload(*(_port(100 + index, f"eth{index}", f"eth{index}") for index in (1, 2, 3))),
        )
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(*(_port(500 + index, f"Gi0/{index}", f"GigabitEthernet0/{index}") for index in (1, 2, 3))),
        )

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert [row["remote_port_aliases"] for row in rows] == [
            ["GigabitEthernet0/1"],
            ["GigabitEthernet0/2"],
            ["GigabitEthernet0/3"],
        ]
        assert _requested_paths(librenms_server).count("/api/v0/devices/9/ports") == 1

    def test_an_advertised_name_that_matches_neither_field_carries_both(self, librenms_server, settings):
        """CDP can advertise a string that is no port field at all; keep both real names."""
        device, server_key = self._device_on_server("alias-fetch-d", 14, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/14/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "cdp",
                        "local_port_id": 100,
                        "remote_port": "0c:42:a1:00:00:01",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/14/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1")),
        )

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert sorted(rows[0]["remote_port_aliases"]) == ["Gi0/1", "GigabitEthernet0/1"]

    def test_the_advertised_name_finds_the_port_when_librenms_gives_no_port_id(self, librenms_server, settings):
        """LibreNMS knows the neighbour but matched no port record: fall back to the name.

        The advertised case differs from the port record's, as neighbour advertisements do.
        """
        device, server_key = self._device_on_server("alias-fetch-h", 18, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/18/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "GI0/1",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": None,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/18/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1")),
        )

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert sorted(rows[0]["remote_port_aliases"]) == ["Gi0/1", "GigabitEthernet0/1"]

    def test_a_name_two_ports_share_attaches_no_alias(self, librenms_server, settings):
        """A repeated ifDescr ("Ethernet adapter") must never bind the row to the first port."""
        device, server_key = self._device_on_server("alias-fetch-i", 19, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/19/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Ethernet adapter",
                        "remote_hostname": "peer-host",
                        "remote_port_id": None,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/19/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(
                _port(500, "eth0", "Ethernet adapter"),
                _port(501, "eth1", "Ethernet adapter"),
            ),
        )

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert not rows[0].get("remote_port_aliases")
        assert not rows[0].get("remote_port_key")

    def test_a_shared_name_does_not_spoil_the_port_id_lookup(self, librenms_server, settings):
        """The stable port id still answers, even where the names are ambiguous."""
        device, server_key = self._device_on_server("alias-fetch-j", 20, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/20/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Ethernet adapter",
                        "remote_hostname": "peer-host",
                        "remote_port_id": 501,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/20/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(
                _port(500, "eth0", "Ethernet adapter"),
                _port(501, "eth1", "Ethernet adapter"),
            ),
        )

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert rows[0]["remote_port_aliases"] == ["eth1"]
        assert rows[0]["remote_port_key"] == 501

    def test_a_malformed_neighbour_payload_is_not_cached(self, librenms_server, settings):
        """A glitched read must not silence the far end until the cache expires."""
        device, server_key = self._device_on_server("alias-fetch-k", 21, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/21/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Gi0/1",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/21/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register(
            "/api/v0/devices/9/ports",
            {"status": "ok", "ports": [None, {"port_id": 500, "ifName": None, "ifDescr": None}]},
        )

        _make_view().get_links_data(device, server_key=server_key)
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1")),
        )
        rows = _make_view().get_links_data(device, server_key=server_key)

        assert rows[0]["remote_port_aliases"] == ["GigabitEthernet0/1"]

    def test_an_empty_neighbour_port_list_is_refreshed(self, librenms_server, settings):
        """A neighbour can acquire its first port between two explicit refreshes."""
        device, server_key = self._device_on_server("alias-fetch-l", 22, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/22/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Gi0/1",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/22/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register("/api/v0/devices/9/ports", _ports_payload())

        _make_view().get_links_data(device, server_key=server_key)
        _make_view().get_links_data(device, server_key=server_key)

        assert _requested_paths(librenms_server).count("/api/v0/devices/9/ports") == 2

    def test_the_neighbour_reads_stop_at_the_time_budget(self, librenms_server, settings, monkeypatch):
        """A refresh must not sit through one timeout per neighbour on a well-connected device."""
        import netbox_librenms_plugin.views.base.cables_view as module

        device, server_key = self._device_on_server("alias-fetch-m", 23, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/23/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": index,
                        "protocol": "lldp",
                        "local_port_id": 100 + index,
                        "remote_port": "Gi0/1",
                        "remote_hostname": f"peer-{index}",
                        "remote_port_id": 500,
                        "remote_device_id": 8 + index,
                    }
                    for index in (1, 2)
                ],
            },
        )
        librenms_server.register(
            "/api/v0/devices/23/ports",
            _ports_payload(*(_port(100 + index, f"eth{index}", f"eth{index}") for index in (1, 2))),
        )

        def slow_ports(**request):
            time.sleep(0.4)
            return 200, _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1"))

        librenms_server.register("/api/v0/devices/9/ports", slow_ports)
        librenms_server.register(
            "/api/v0/devices/10/ports",
            _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1")),
        )
        monkeypatch.setattr(module, "REMOTE_ALIAS_FETCH_BUDGET_SECONDS", 0.2)

        rows = _make_view().get_links_data(device, server_key=server_key)

        # The first neighbour spent the budget, so the second is not read at all.
        assert _requested_paths(librenms_server).count("/api/v0/devices/10/ports") == 0
        assert rows[0]["remote_port_aliases"] == ["GigabitEthernet0/1"]
        assert not rows[1].get("remote_port_aliases")

    def test_a_second_refresh_reads_the_neighbour_again(self, librenms_server, settings):
        """Each explicit refresh reads current names even when the previous read succeeded."""
        device, server_key = self._device_on_server("alias-fetch-f", 16, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/16/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Gi0/1",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/16/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1")),
        )

        _make_view().get_links_data(device, server_key=server_key)
        rows = _make_view().get_links_data(device, server_key=server_key)

        assert rows[0]["remote_port_aliases"] == ["GigabitEthernet0/1"]
        assert _requested_paths(librenms_server).count("/api/v0/devices/9/ports") == 2

    def test_a_failed_neighbour_read_is_not_cached(self, librenms_server, settings):
        """An outage must not silence the far end for the whole cache lifetime."""
        device, server_key = self._device_on_server("alias-fetch-g", 17, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/17/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Gi0/1",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/17/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register("/api/v0/devices/9/ports", {"status": "error"}, status=500)

        _make_view().get_links_data(device, server_key=server_key)
        librenms_server.register(
            "/api/v0/devices/9/ports",
            _ports_payload(_port(500, "Gi0/1", "GigabitEthernet0/1")),
        )
        rows = _make_view().get_links_data(device, server_key=server_key)

        assert rows[0]["remote_port_aliases"] == ["GigabitEthernet0/1"]

    def test_a_failed_neighbour_fetch_leaves_the_row_alone(self, librenms_server, settings):
        """A neighbour LibreNMS cannot serve must not break the tab."""
        device, server_key = self._device_on_server("alias-fetch-e", 15, librenms_server, settings)
        librenms_server.register(
            "/api/v0/devices/15/links",
            {
                "status": "ok",
                "links": [
                    {
                        "id": 1,
                        "protocol": "lldp",
                        "local_port_id": 100,
                        "remote_port": "Gi0/1",
                        "remote_hostname": "peer-switch",
                        "remote_port_id": 500,
                        "remote_device_id": 9,
                    }
                ],
            },
        )
        librenms_server.register("/api/v0/devices/15/ports", _ports_payload(_port(100, "eth0", "eth0")))
        librenms_server.register("/api/v0/devices/9/ports", {"status": "error"}, status=404)

        rows = _make_view().get_links_data(device, server_key=server_key)

        assert rows[0]["remote_port"] == "Gi0/1"
        assert not rows[0].get("remote_port_aliases")


# ---------------------------------------------------------------------------
# One physical link reported over two protocols
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_link_context_reads_a_page_of_ids_with_one_regex_per_path():
    """A page of neighbours costs one regex per JSON path per query, and each row finds its own end."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

    server_key = configured_server_key()
    local = make_device("regex-count-local")
    links, expected = [], {}
    for index in range(12):
        remote = make_device(f"regex-count-peer-{index}")
        map_device_to_librenms(remote, 7300 + index, server_key=server_key)
        interface = make_interface(remote, "Gi0/1")
        seed_mapping(interface, server_key, own=5300 + index)
        expected[(remote.pk, 5300 + index)] = [interface]
        links.append(
            _row(
                remote_device=remote.name,
                remote_device_id=7300 + index,
                remote_port_id=5300 + index,
                local_port_id=100 + index,
                link_id=index,
            )
        )

    with CaptureQueriesContext(connection) as queries:
        context = _make_view()._build_normal_link_context(links, local, server_key)

    regex_counts = [query["sql"].count(" ~ ") for query in queries if " ~ " in query["sql"]]
    assert regex_counts and max(regex_counts) <= 4
    assert {key: context["interface_ids_by_device"][key] for key in expected} == expected


def _dedupe(rows):
    """Run the real protocol de-duplication over already-enriched rows."""
    from netbox_librenms_plugin.views.base.cables_view import BaseCableTableView

    return BaseCableTableView._dedupe_protocol_duplicates(rows)


class TestProtocolDuplicates:
    """CDP and LLDP describe the same adjacency; the table must show it once."""

    def test_the_same_neighbour_over_two_protocols_collapses(self):
        """The defect: one link, two rows, two Sync Cable buttons."""
        rows = _dedupe([_row(protocol="lldp"), _row(protocol="cdp", remote_port="GigabitEthernet0/1")])

        assert len(rows) == 1

    def test_the_dropped_protocol_stays_visible(self):
        """Never silently discard evidence: the survivor names the protocol it absorbed."""
        rows = _dedupe([_row(protocol="lldp"), _row(protocol="cdp", remote_port="GigabitEthernet0/1")])

        assert rows[0]["also_reported_by"] == ["cdp"]

    def test_the_resolved_row_survives(self):
        """Resolution is the better evidence, whichever protocol carried it."""
        rows = _dedupe(
            [
                _row(protocol="cdp", remote_port="GigabitEthernet0/1"),
                _row(protocol="lldp", netbox_remote_interface_id=77),
            ]
        )

        assert [row["netbox_remote_interface_id"] for row in rows] == [77]

    def test_two_rows_resolving_to_different_interfaces_both_survive(self):
        """Different NetBox ports on one neighbour are two links, not one seen twice."""
        rows = _dedupe(
            [
                _row(protocol="lldp", netbox_remote_interface_id=77),
                _row(protocol="cdp", remote_port="Gi0/2", remote_port_id=501, netbox_remote_interface_id=78),
            ]
        )

        assert sorted(row["netbox_remote_interface_id"] for row in rows) == [77, 78]

    def test_a_malformed_survivor_protocol_does_not_break_the_collapse(self):
        """LibreNMS `protocol` is copied unvalidated: an unhashable one must not 500 the table."""
        rows = _dedupe(
            [
                _row(protocol=[], netbox_remote_interface_id=77),
                _row(protocol="cdp", link_id=2, remote_port="GigabitEthernet0/1"),
            ]
        )

        assert len(rows) == 1
        assert rows[0]["also_reported_by"] == ["cdp"]

    def test_an_unresolved_row_is_kept_beside_two_resolved_ones(self):
        """Two resolved remote interfaces: an unresolved row belongs to neither, so keep it."""
        rows = _dedupe(
            [
                _row(protocol="lldp", netbox_remote_interface_id=77),
                _row(protocol="lldp", remote_port="Gi0/2", remote_port_id=501, netbox_remote_interface_id=78),
                _row(protocol="cdp", remote_port="GigabitEthernet0/3", remote_port_id=502),
            ]
        )

        assert len(rows) == 3

    def test_serial_rows_pass_through(self):
        """A serial row carries no discovery protocol, so it is never a protocol duplicate."""
        rows = _dedupe(
            [
                _row(protocol=None, _source="serial", local_port_id="serial:1"),
                _row(protocol=None, _source="serial", local_port_id="serial:2"),
            ]
        )

        assert len(rows) == 2

    def test_an_unresolved_pair_prefers_a_usable_remote_port_id(self):
        """One endpoint, nothing resolved: keep the row LibreNMS itself pointed at a port."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port_id=None, remote_port_key=500),
                _row(protocol="cdp", remote_port="GigabitEthernet0/1", remote_port_id=500),
            ]
        )

        assert [row["protocol"] for row in rows] == ["cdp"]
        assert rows[0]["also_reported_by"] == ["lldp"]

    def test_an_unresolved_pair_otherwise_prefers_lldp(self):
        """LLDP is the standard; CDP is the fallback."""
        rows = _dedupe(
            [
                _row(protocol="cdp", remote_port="GigabitEthernet0/1", remote_port_id=500),
                _row(protocol="lldp", remote_port_id=500),
            ]
        )

        assert [row["protocol"] for row in rows] == ["lldp"]

    def test_two_neighbours_on_one_local_port_both_survive(self):
        """A hub or a phone-plus-PC port reports two distinct devices."""
        rows = _dedupe([_row(protocol="lldp"), _row(protocol="cdp", remote_device_id=10)])

        assert len(rows) == 2

    def test_two_ports_of_one_neighbour_over_one_protocol_both_survive(self):
        """Same protocol means no duplication to collapse: this is real breakout evidence."""
        rows = _dedupe([_row(protocol="lldp"), _row(protocol="lldp", remote_port="Gi0/2", remote_port_id=501)])

        assert len(rows) == 2

    def test_different_local_ports_never_collapse(self):
        """The adjacency identity includes the local port."""
        rows = _dedupe([_row(protocol="lldp"), _row(protocol="cdp", local_port_id=101)])

        assert len(rows) == 2

    def test_a_row_with_no_remote_identity_is_left_alone(self):
        """Nothing to group on means nothing to collapse."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_device_id=0, remote_device=None),
                _row(protocol="cdp", remote_device_id=0, remote_device=None),
            ]
        )

        assert len(rows) == 2

    def test_a_third_port_is_not_swallowed_by_a_protocol_duplicate(self):
        """Adding one CDP row must not cost an independent LLDP report of another port."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port="Gi0/1", remote_port_id=500),
                _row(protocol="lldp", remote_port="Gi0/2", remote_port_id=501),
                _row(protocol="cdp", remote_port="GigabitEthernet0/1", remote_port_id=500),
            ]
        )

        assert sorted(row["remote_port_id"] for row in rows) == [500, 501]

    def test_only_the_row_for_the_same_port_records_the_other_protocol(self):
        """Evidence belongs to the endpoint it was reported for, not to the whole neighbour."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port="Gi0/1", remote_port_id=500),
                _row(protocol="lldp", remote_port="Gi0/2", remote_port_id=501),
                _row(protocol="cdp", remote_port="GigabitEthernet0/1", remote_port_id=500),
            ]
        )

        by_port = {row["remote_port_id"]: row for row in rows}
        assert by_port[500]["also_reported_by"] == ["cdp"]
        assert "also_reported_by" not in by_port[501]

    def test_two_different_ports_never_collapse_across_protocols(self):
        """Different LibreNMS ports are different links, whichever protocol reported them."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port="Gi0/1", remote_port_id=500),
                _row(protocol="cdp", remote_port="Gi0/2", remote_port_id=501),
            ]
        )

        assert len(rows) == 2

    def test_two_rows_naming_one_port_record_collapse_without_a_port_id(self):
        """CDP and LLDP spell the name differently, but both matched the same LibreNMS port."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port="Gi0/1", remote_port_id=None, remote_port_key=500),
                _row(
                    protocol="cdp",
                    remote_port="GigabitEthernet0/1",
                    remote_port_id=None,
                    remote_port_key=500,
                ),
            ]
        )

        assert len(rows) == 1
        assert rows[0]["also_reported_by"] == ["cdp"]

    def test_two_unprovable_rows_both_survive(self):
        """No port id and no matched port record: nothing proves these are one link."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port="Gi0/1", remote_port_id=None),
                _row(protocol="cdp", remote_port="GigabitEthernet0/1", remote_port_id=None),
            ]
        )

        assert len(rows) == 2

    def test_a_resolved_row_absorbs_the_unresolved_row_for_the_same_port(self):
        """One endpoint: the row that resolved wins even when the other is the preferred protocol.

        CDP carries the resolution here, so only the resolved-first rule can decide it.
        """
        rows = _dedupe(
            [
                _row(
                    protocol="cdp", remote_port="GigabitEthernet0/1", remote_port_id=500, netbox_remote_interface_id=77
                ),
                _row(protocol="lldp", remote_port="Gi0/1", remote_port_id=500),
            ]
        )

        assert [row.get("netbox_remote_interface_id") for row in rows] == [77]
        assert rows[0]["also_reported_by"] == ["lldp"]

    def test_an_interface_hidden_by_permissions_keeps_its_own_row(self):
        """A row that resolved nothing must not be absorbed into another port's resolved row."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port="Gi0/1", remote_port_id=500, netbox_remote_interface_id=77),
                _row(protocol="cdp", remote_port="Gi0/2", remote_port_id=501),
            ]
        )

        assert len(rows) == 2

    def test_a_row_with_no_protocol_is_not_a_protocol(self):
        """A links payload without a protocol field must not crash the sort or claim a badge."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_port_id=500),
                _row(protocol="cdp", remote_port_id=500),
                _row(protocol=None, remote_port_id=500),
            ]
        )

        assert len(rows) == 1
        assert rows[0]["also_reported_by"] == ["cdp"]

    def test_a_hostname_only_neighbour_still_groups(self):
        """No LibreNMS device id: the case-folded hostname is the identity."""
        rows = _dedupe(
            [
                _row(protocol="lldp", remote_device_id=0, remote_device="Peer-Switch", remote_port_id=500),
                _row(protocol="cdp", remote_device_id=0, remote_device="peer-switch", remote_port_id=500),
            ]
        )

        assert len(rows) == 1


@pytest.mark.django_db
class TestDuplicatesAreGoneFromTheRenderedRows:
    """The wiring, not just the helper: enrichment is what the table and the sync path call."""

    def test_one_adjacency_over_two_protocols_enriches_to_one_row(self):
        """Two LibreNMS rows in, one table row out, with both ends resolved against NetBox."""
        server_key = configured_server_key()
        local_device = make_device("dedupe-e2e-local")
        local = make_interface(local_device, "eth0")
        remote_device = make_device("dedupe-e2e-remote")
        remote = make_interface(remote_device, "Gi0/1")
        map_device_to_librenms(remote_device, 9, server_key=server_key)

        rows = _make_view().enrich_links_data(
            [
                _row(protocol="lldp", local_port="eth0", remote_device=remote_device.name),
                _row(
                    protocol="cdp",
                    local_port="eth0",
                    remote_port="GigabitEthernet0/1",
                    remote_device=remote_device.name,
                ),
            ],
            local_device,
            server_key=server_key,
        )

        assert len(rows) == 1
        assert rows[0]["netbox_local_interface_id"] == local.pk
        assert rows[0]["netbox_remote_interface_id"] == remote.pk
        assert rows[0]["also_reported_by"] == ["cdp"]

    def test_two_protocols_grouped_by_the_port_record_resolve_one_interface(self):
        """The dedupe key and the table lookup read one far-end port: the matched record."""
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

        server_key = configured_server_key()
        local_device = make_device("dedupe-ref-local")
        make_interface(local_device, "eth0")
        remote_device = make_device("dedupe-ref-remote")
        map_device_to_librenms(remote_device, 9, server_key=server_key)
        matched = make_interface(remote_device, "port-a")
        seed_mapping(matched, server_key, own=500, save=False)
        matched.save()
        stale = make_interface(remote_device, "port-b")
        seed_mapping(stale, server_key, own=501, save=False)
        stale.save()

        rows = _make_view().enrich_links_data(
            [
                _row(protocol="lldp", remote_device=remote_device.name, remote_port_id=501, remote_port_key=500),
                _row(protocol="cdp", remote_device=remote_device.name, remote_port_id=None, remote_port_key=500),
            ],
            local_device,
            server_key=server_key,
        )

        assert len(rows) == 1
        assert rows[0]["netbox_remote_interface_id"] == matched.pk

    def test_two_real_neighbour_ports_still_render_as_two_rows(self):
        """Positive control: enrichment must not collapse two genuine links."""
        server_key = configured_server_key()
        local_device = make_device("dedupe-e2e-local2")
        make_interface(local_device, "eth0")
        remote_device = make_device("dedupe-e2e-remote2")
        make_interface(remote_device, "Gi0/1")
        make_interface(remote_device, "Gi0/2")
        map_device_to_librenms(remote_device, 9, server_key=server_key)

        rows = _make_view().enrich_links_data(
            [
                _row(protocol="lldp", local_port="eth0", remote_device=remote_device.name),
                _row(
                    protocol="cdp",
                    local_port="eth0",
                    remote_port="Gi0/2",
                    remote_port_id=501,
                    remote_device=remote_device.name,
                ),
            ],
            local_device,
            server_key=server_key,
        )

        assert len(rows) == 2


# ---------------------------------------------------------------------------
# Creating the far end LibreNMS reports and NetBox does not have
# ---------------------------------------------------------------------------


def _create_setup(name, *, remote_port_key=500, local="eth0", remote_iface=None):
    """A page device, a modelled neighbour, and one row whose remote port is missing."""
    server_key = configured_server_key()
    local_device = make_device(f"{name}-local")
    local_interface = make_interface(local_device, local)
    remote_device = make_device(f"{name}-remote")
    if remote_iface:
        make_interface(remote_device, remote_iface)
    row = _row(
        local_port=local,
        remote_device=remote_device.name,
        remote_port_key=remote_port_key,
        row_id="row-1",
        netbox_local_interface_id=local_interface.pk,
        netbox_local_device_id=local_device.pk,
        netbox_remote_device_id=remote_device.pk,
        remote_port_owner_id=remote_device.pk,
        device_id=local_device.pk,
    )
    return server_key, local_device, local_interface, remote_device, row


@pytest.mark.django_db
class TestTheCreateAffordance:
    """One rule decides which rows offer the action, and the endpoint reads the same rule."""

    def _affordance(self, row, device):
        view = _make_view()
        view._set_remote_create_affordance(row, device, configured_server_key())
        return row.get("remote_create_url")

    def test_a_modelled_neighbour_with_no_port_gets_the_action(self):
        """The case the action exists for."""
        _, local_device, _, _, row = _create_setup("create-offered")

        assert self._affordance(row, local_device)

    def test_a_migrated_owner_loses_the_remote_create_action(self):
        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change

        server_key, local_device, _, remote_device, row = _create_setup("create-migrated")
        assert self._affordance(row, local_device)
        apply_mapping_change(local_device, mark_migrated(local_device, remote_device.pk, server_key))
        local_device.save(update_fields=["custom_field_data"])

        _make_view()._disable_actions_for_migrated_owners([row], local_device, local_device, server_key)

        assert row.get("remote_create_url") is None

    def test_a_resolved_remote_interface_gets_nothing(self):
        """There is nothing to create: the row is already syncable."""
        _, local_device, _, _, row = _create_setup("create-resolved")
        row["netbox_remote_interface_id"] = 77

        assert self._affordance(row, local_device) is None

    def test_a_neighbour_that_is_not_in_netbox_gets_nothing(self):
        """No device to attach an interface to, so the action is absent, not failing."""
        _, local_device, _, _, row = _create_setup("create-no-device")
        del row["netbox_remote_device_id"]

        assert self._affordance(row, local_device) is None

    def test_a_row_with_no_local_end_gets_nothing(self):
        """There would be nothing to cable the new interface to."""
        _, local_device, _, _, row = _create_setup("create-no-local")
        del row["netbox_local_interface_id"]

        assert self._affordance(row, local_device) is None

    def test_a_row_with_no_librenms_port_record_gets_nothing(self):
        """Without a port record the name and type would both be guesses."""
        _, local_device, _, _, row = _create_setup("create-no-port", remote_port_key=None)

        assert self._affordance(row, local_device) is None

    def test_an_oob_row_gets_nothing(self):
        """OOB rows are context only and are never syncable in any state."""
        _, local_device, _, _, row = _create_setup("create-oob")
        row["_source"] = "oob"

        assert self._affordance(row, local_device) is None

    def test_a_manual_pick_gets_nothing(self):
        """The user already chose the far end by hand."""
        _, local_device, _, _, row = _create_setup("create-manual")
        row["manual_remote"] = True

        assert self._affordance(row, local_device) is None

    def test_a_read_only_user_gets_nothing(self):
        """The action writes, so it is not offered without the plugin's change permission."""
        from django.contrib.auth import get_user_model
        from uuid import uuid4

        _, local_device, _, _, row = _create_setup("create-readonly")
        view = _make_view()
        view.request.user = get_user_model().objects.create_user(username=f"ro-{uuid4().hex}", password="pw")
        view._set_remote_create_affordance(row, local_device, configured_server_key())

        assert row.get("remote_create_url") is None


def _seed_cable_row(device, row, server_key):
    """
    Put one raw snapshot row in the cables cache, the way a refresh would, and return its row id.

    The identity is derived from the row, not chosen by the caller, so the test submits exactly
    what the rendered table would ([[assign_cable_row_ids]]).
    """
    from django.core.cache import cache

    from netbox_librenms_plugin.utils import assign_cable_row_ids
    from netbox_librenms_plugin.views.base.cables_view import _RAW_LINK_KEYS

    raw = assign_cable_row_ids([{key: value for key, value in row.items() if key in _RAW_LINK_KEYS}])
    cache.set(
        _make_view().get_cache_key(device, "links", server_key),
        {"links": raw, "snapshot_token": "remote-create"},
        timeout=300,
    )
    return raw[0]["row_id"]


def _remote_create_url(device):
    """The endpoint under test."""
    from django.urls import reverse

    return reverse("plugins:netbox_librenms_plugin:cable_remote_create", args=[device.pk])


def _messages(response):
    """The flash messages a followed response left behind."""
    from django.contrib.messages import get_messages

    return [str(message) for message in get_messages(response.wsgi_request)]


def _logged_in(user):
    """A real test client for *user*."""
    from django.test import Client

    client = Client()
    client.force_login(user)
    return client


@pytest.mark.django_db
class TestCheckAndCreateTheRemoteEnd:
    """GET reports what would be created; POST creates it and the cable, or neither."""

    def _scenario(
        self, name, librenms_server, settings, *, port=None, advertised="Gi0/1", aliases=None, advertised_id=500
    ):
        """A page device, a modelled neighbour with no matching port, and a seeded cable row."""
        from netbox_librenms_plugin.tests.conftest import bind_librenms_server

        server_key = configured_server_key()
        bind_librenms_server(settings, librenms_server, server_key=server_key)
        local_device = make_device(f"{name}-local")
        local_interface = make_interface(local_device, "eth0")
        remote_device = make_device(f"{name}-remote")
        # Fixed ids, never the device pk: a local pk of 9 made the neighbour's id 9 ambiguous.
        map_device_to_librenms(local_device, 8, server_key=server_key)
        map_device_to_librenms(remote_device, 9, server_key=server_key)
        librenms_server.register(
            "/api/v0/ports/500",
            {
                "status": "ok",
                "port": [
                    {
                        "device_id": 9,
                        "deleted": 0,
                        **(port or {**_PORT_KEYS_UNSET, "port_id": 500, "ifName": "Gi0/1", "ifType": "ethernetCsmacd"}),
                    }
                ],
            },
        )
        row = _row(
            local_port="eth0",
            remote_device=remote_device.name,
            remote_port=advertised,
            remote_port_aliases=aliases,
            remote_port_id=advertised_id,
            remote_port_key=500,
        )
        row_id = _seed_cable_row(local_device, row, server_key)
        return server_key, local_device, local_interface, remote_device, row_id

    @pytest.mark.parametrize("method", ["get", "post"])
    @pytest.mark.parametrize("hx_header", [None, "false"])
    def test_non_htmx_expired_cache_returns_a_conflict(self, method, hx_header, librenms_server, settings):
        from django.core.cache import cache
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local, local_interface, _, row_id = self._scenario("expired-create", librenms_server, settings)
        cache.delete(_make_view().get_cache_key(local, "links", server_key))
        client = _logged_in(make_superuser("expired-create-user"))
        response = getattr(client, method)(
            _remote_create_url(local),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            **({"HTTP_HX_REQUEST": hx_header} if hx_header is not None else {}),
        )
        assert response.status_code == 409
        assert "Refresh" in response.content.decode()

    @pytest.mark.parametrize("refusal", ["expired", "local_changed", "row_missing", "server_removed"])
    def test_htmx_remote_create_refusals_close_the_modal_and_show_the_reason(self, refusal, librenms_server, settings):
        from dcim.models import Interface
        from django.core.cache import cache
        from netbox_librenms_plugin.tests.conftest import make_superuser

        key, local, interface, remote, row_id = self._scenario("refused-create", librenms_server, settings)
        data = {"expected_local_id": interface.pk, "row_id": row_id, "server_key": key}
        reason = {
            "expired": "Cached cable data expired",
            "local_changed": "The local interface changed",
            "row_missing": "Cable row not found",
            "server_removed": "Selected LibreNMS server is no longer configured",
        }[refusal]
        if refusal == "expired":
            cache.delete(_make_view().get_cache_key(local, "links", key))
        elif refusal == "local_changed":
            data["expected_local_id"] = interface.pk + 1000
        elif refusal == "row_missing":
            data["row_id"] = "missing-row"
        else:
            data["server_key"] = "removed-server"
        response = _logged_in(make_superuser("refused-create-user")).post(
            _remote_create_url(local), data, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        body = response.content.decode()
        assert reason in body
        assert 'id="htmx-modal-content" hx-swap-oob="innerHTML"' in body
        assert "closeHtmxModal()" in body
        assert not Interface.objects.filter(device=remote).exists()
        interface.refresh_from_db()
        assert interface.cable_id is None

    def test_the_check_reports_what_would_be_created(self, librenms_server, settings):
        """Step one: the far end is not modelled, so say what creating it would mean."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "chk-a", librenms_server, settings
        )

        response = _logged_in(make_superuser("remote-create-chk-a")).get(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert response.status_code == 200
        body = response.content.decode()
        assert "Gi0/1" in body
        assert remote_device.name in body

    def test_the_check_names_the_mapped_interface_type(self, librenms_server, settings):
        """The type comes from InterfaceTypeMapping, the same path the interface sync uses."""
        from netbox_librenms_plugin.models import InterfaceTypeMapping
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, _, row_id = self._scenario(
            "chk-b",
            librenms_server,
            settings,
            port={
                **_PORT_KEYS_UNSET,
                "port_id": 500,
                "ifName": "Gi0/1",
                "ifType": "ethernetCsmacd",
                "ifSpeed": 1000000000,
            },
        )
        InterfaceTypeMapping.objects.create(
            librenms_type="ethernetCsmacd", librenms_speed=1000000, netbox_type="1000base-t"
        )

        response = _logged_in(make_superuser("remote-create-chk-b")).get(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert "1000base-t" in response.content.decode()

    def test_the_check_flags_an_unmapped_type(self, librenms_server, settings):
        """Nothing maps it, so the interface would be created as "other": say so, do not hide it."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, _, row_id = self._scenario("chk-c", librenms_server, settings)

        body = (
            _logged_in(make_superuser("remote-create-chk-c"))
            .get(
                _remote_create_url(local_device),
                {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            )
            .content.decode()
        )

        assert "no interface rule" in body

    def test_the_check_refuses_when_librenms_returns_no_port_record(self, librenms_server, settings):
        """No record means no type the rules could decide, so the create is not offered."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "chk-no-port", librenms_server, settings
        )
        librenms_server.register("/api/v0/ports/500", {"status": "ok", "port": []})
        client = _logged_in(make_superuser("remote-create-chk-no-port"))

        data = {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key}
        check = client.get(_remote_create_url(local_device), data)
        create = client.post(_remote_create_url(local_device), data)

        assert check.status_code == create.status_code == 409
        assert "LibreNMS returned no record for the remote port" in check.content.decode()
        assert not Interface.objects.filter(device=remote_device).exists()

    @pytest.mark.parametrize(
        "record_override",
        [{"device_id": 77}, {"deleted": 1}, {"device_id": None}],
        ids=["another-device", "deleted", "no-device-id"],
    )
    def test_a_port_record_that_is_not_live_on_the_neighbour_is_refused(
        self, record_override, librenms_server, settings
    ):
        """A stale cached port key can name a deleted or renumbered port: neither step may bind to it."""
        from dcim.models import Cable, Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "chk-stale-port", librenms_server, settings
        )
        port = {**_PORT_KEYS_UNSET, "device_id": 9, "deleted": 0, "port_id": 500, "ifName": "Gi0/1"}
        port.update(ifType="ethernetCsmacd", **record_override)
        if port["device_id"] is None:
            del port["device_id"]
        librenms_server.register("/api/v0/ports/500", {"status": "ok", "port": [port]})
        client = _logged_in(make_superuser("remote-create-chk-stale-port"))

        data = {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key}
        check = client.get(_remote_create_url(local_device), data)
        create = client.post(_remote_create_url(local_device), data)

        assert not Interface.objects.filter(device=remote_device).exists()
        assert not Cable.objects.exists()
        assert check.status_code == create.status_code == 409
        assert (
            f"The remote port no longer exists in LibreNMS on {remote_device.name}. "
            "Refresh the cable data and try again." == check.content.decode() == create.content.decode()
        )

    def test_the_check_creates_nothing(self, librenms_server, settings):
        """Step one is read-only."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "chk-d", librenms_server, settings
        )

        _logged_in(make_superuser("remote-create-chk-d")).get(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert not Interface.objects.filter(device=remote_device).exists()

    def test_the_create_makes_the_interface_and_the_cable(self, librenms_server, settings):
        """Step two: one transaction, both objects."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-a", librenms_server, settings
        )

        _logged_in(make_superuser("remote-create-mk-a")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        created = Interface.objects.get(device=remote_device, name="Gi0/1")
        local_interface.refresh_from_db()
        assert local_interface.cable is not None
        assert created.cable_id == local_interface.cable_id

    def test_the_create_records_the_port_binding_with_its_before_state(self, librenms_server, settings):
        """The port is bound by a second, partial save of the new interface, and its change record has the before-state."""
        from core.models import ObjectChange
        from dcim.models import Interface
        from django.contrib.contenttypes.models import ContentType

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-log", librenms_server, settings
        )

        _logged_in(make_superuser("remote-create-mk-log")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        created = Interface.objects.get(device=remote_device, name="Gi0/1")
        changes = ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Interface), changed_object_id=created.pk
        ).order_by("time", "pk")
        assert changes.filter(action="create").count() == 1
        # The cable save that follows writes the whole row again, so only the change record shows the partial save.
        binding = changes.filter(action="update").first()
        assert mapping_from_change_record(binding, before=True) is None
        assert mapping_from_change_record(binding, before=False) == {server_key: 500}

    @pytest.mark.parametrize("drift", ["owner", "migration"])
    def test_remote_create_rechecks_the_local_owner_after_proposal_resolution(
        self, librenms_server, settings, monkeypatch, drift
    ):
        from dcim.models import Device, Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.sync.cables import CableRemoteCreateView

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            f"mk-owner-drift-{drift}", librenms_server, settings
        )
        original = CableRemoteCreateView._remote_port_record

        def drift_after_proposal(view, row):
            port = original(view, row)
            if drift == "owner":
                Interface.objects.filter(pk=local_interface.pk).update(device=make_device("mk-owner-drift-other"))
            else:
                fresh = Device.objects.get(pk=local_device.pk)
                apply_mapping_change(fresh, mark_migrated(fresh, remote_device.pk, server_key))
                fresh.save(update_fields=["custom_field_data"])
            return port

        monkeypatch.setattr(CableRemoteCreateView, "_remote_port_record", drift_after_proposal)
        _logged_in(make_superuser(f"remote-create-mk-owner-drift-{drift}")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert not Interface.objects.filter(device=remote_device, name="Gi0/1").exists()
        local_interface.refresh_from_db()
        assert local_interface.cable is None

    def test_remote_create_applies_the_page_cache_transition(
        self, librenms_server, settings, django_capture_on_commit_callbacks
    ):
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.views.base.cables_view import BaseCableTableView

        server_key, local_device, local_interface, _, row_id = self._scenario(
            "mk-cache-transition", librenms_server, settings
        )
        snapshot_key = BaseCableTableView().get_cache_key(local_device, "ip_addresses", server_key)
        cache.set(snapshot_key, {"ip_addresses": []}, timeout=300)

        with django_capture_on_commit_callbacks(execute=True):
            response = _logged_in(make_superuser("remote-create-mk-cache-transition")).post(
                _remote_create_url(local_device),
                {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
                HTTP_HX_REQUEST="true",
            )

        assert cache.get(snapshot_key) is None
        assert "librenmsCacheChanged" in response["HX-Trigger"]

    def test_migrated_cable_page_cannot_create_a_remote_interface(self, librenms_server, settings):
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-migrated", librenms_server, settings
        )
        apply_mapping_change(local_device, mark_migrated(local_device, remote_device.pk, server_key))
        local_device.save(update_fields=["custom_field_data"])

        response = _logged_in(make_superuser("remote-create-mk-migrated")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )

        assert not Interface.objects.filter(device=remote_device).exists()
        assert any("migrated and is read-only" in message for message in _messages(response))

    def test_migrated_cache_owner_cannot_create_a_remote_interface(self, librenms_server, settings, monkeypatch):
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.sync.cables import CableRemoteCreateView

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-cache-migrated", librenms_server, settings
        )
        cache_device = make_device("mk-cache-migrated-owner")
        apply_mapping_change(cache_device, mark_migrated(cache_device, remote_device.pk, server_key))
        cache_device.save(update_fields=["custom_field_data"])
        original = CableRemoteCreateView.get_cached_links_data

        def cached_from_migrated_owner(view, request, obj):
            links = original(view, request, obj)
            view._cache_device = cache_device
            return links

        monkeypatch.setattr(CableRemoteCreateView, "get_cached_links_data", cached_from_migrated_owner)
        response = _logged_in(make_superuser("remote-create-mk-cache-migrated")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )

        assert not Interface.objects.filter(device=remote_device).exists()
        assert any("migrated and is read-only" in message for message in _messages(response))

    def test_remote_create_closes_its_htmx_modal_after_the_action(self, librenms_server, settings):
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, _, row_id = self._scenario("mk-modal", librenms_server, settings)

        response = _logged_in(make_superuser("remote-create-mk-modal")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        body = response.content.decode()
        assert 'id="htmx-modal-content" hx-swap-oob="innerHTML"' in body
        assert "closeHtmxModal()" in body

    def test_verify_keeps_remote_create_action_after_member_selection(self, librenms_server, settings):
        from netbox_librenms_plugin.tests.test_cable_verify import _make_request, _make_view

        server_key, local_device, _, _, row_id = self._scenario("verify-create", librenms_server, settings)
        view = _make_view(server_key)
        request = _make_request({"device_id": local_device.pk, "row_id": row_id, "server_key": server_key})

        response = view.post(request)

        assert response.status_code == 200
        actions = json.loads(response.content)["formatted_row"]["actions"]
        assert "Create the remote interface and the cable" in actions
        assert "data-cable-picker-url" in actions

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_a_cabled_local_end_does_not_offer_or_create_a_remote_interface(self, method, librenms_server, settings):
        from dcim.models import Interface
        from netbox_librenms_plugin.tests.conftest import cable_together, make_superuser
        from netbox_librenms_plugin.tests.test_cable_verify import _make_request, _make_view

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "cabled-create", librenms_server, settings
        )
        cable = cable_together(local_interface, make_interface(make_device("existing-peer"), "eth0"))
        view = _make_view(server_key)
        request = _make_request(
            {
                "expected_local_id": local_interface.pk,
                "device_id": local_device.pk,
                "row_id": row_id,
                "server_key": server_key,
            }
        )
        response = view.post(request)
        assert response.status_code == 200
        actions = json.loads(response.content)["formatted_row"]["actions"]
        assert "Create the remote interface and the cable" not in actions

        response = getattr(_logged_in(make_superuser()), method)(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )
        assert response.status_code in (404, 409)
        assert not Interface.objects.filter(device=remote_device).exists()
        local_interface.refresh_from_db()
        assert local_interface.cable_id == cable.pk

    def test_a_constrained_cable_add_grant_rolls_back_the_remote_interface(self, librenms_server, settings):
        from dcim.models import Cable, Device, Interface
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "cable-add-scope", librenms_server, settings
        )
        user = make_user_with_perms(
            "cable-add-scope",
            [("view", Device), ("view", Interface), ("change", Interface), ("add", Interface), ("change", Cable)],
        )
        user = grant(user, "add", Cable, constraints={"label__startswith": "permitted-"})
        response = _logged_in(user).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )
        assert response.status_code == 200
        assert not Interface.objects.filter(device=remote_device).exists()
        local_interface.refresh_from_db()
        assert local_interface.cable_id is None
        errors = _messages(response)
        assert errors == ["Failed to create cable: You may not add this cable."]

    def test_remote_creation_without_interface_change_permission_reports_the_permission(
        self, librenms_server, settings
    ):
        from dcim.models import Cable, Device, Interface
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        server_key, local, local_interface, remote, row_id = self._scenario(
            "create-no-change", librenms_server, settings
        )
        user = make_user_with_perms(
            "create-no-change",
            [("view", Device), ("view", Interface), ("add", Interface), ("add", Cable), ("change", Cable)],
        )
        response = _logged_in(user).post(
            _remote_create_url(local),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )
        assert any("change_interface" in text for text in _messages(response))
        assert not Interface.objects.filter(device=remote).exists()

    def test_the_interface_is_named_from_the_port_record(self, librenms_server, settings):
        """CDP can advertise a string the device does not use; create the port's own name."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-h",
            librenms_server,
            settings,
            advertised="0c:42:a1:00:00:01",
            port={**_PORT_KEYS_UNSET, "port_id": 500, "ifName": "Gi0/1", "ifType": "ethernetCsmacd"},
        )

        _logged_in(make_superuser("remote-create-mk-h")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert list(Interface.objects.filter(device=remote_device).values_list("name", flat=True)) == ["Gi0/1"]

    @pytest.mark.parametrize(
        "advertised_id", [500, None, 777], ids=["advertised", "matched-by-name", "stale-advertised"]
    )
    def test_the_created_interface_carries_the_librenms_port_id(self, librenms_server, settings, advertised_id):
        """The row resolves by port id from now on, never by name luck: the matched record's port."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-b", librenms_server, settings, advertised_id=advertised_id
        )

        _logged_in(make_superuser("remote-create-mk-b")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        created = Interface.objects.get(device=remote_device, name="Gi0/1")
        assert read_mapping(created).own_id(server_key) == 500
        local_interface.refresh_from_db()
        assert local_interface.cable is not None
        assert created.cable_id == local_interface.cable_id

    def test_a_created_end_bound_to_another_port_before_the_lock_is_refused(
        self, librenms_server, settings, monkeypatch
    ):
        """The created end is port 500. A binder that moves it to port 901 before the lock makes the row stale."""
        from dcim.models import Cable, Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.views.sync.cables import SyncCablesView

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-rebound", librenms_server, settings
        )
        real_lock = SyncCablesView._lock_cable_terminations

        def rebind_then_lock(view, local_term, remote_term, **kwargs):
            rebound = Interface.objects.get(pk=remote_term.pk)
            seed_mapping(rebound, server_key, own=901, save=False)
            rebound.save()
            return real_lock(view, local_term, remote_term, **kwargs)

        monkeypatch.setattr(SyncCablesView, "_lock_cable_terminations", rebind_then_lock)
        response = _logged_in(make_superuser("remote-create-mk-rebound")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert "The cable row changed. Refresh the cable data and try again." in _messages(response)
        assert not Interface.objects.filter(device=remote_device).exists()
        assert not Cable.objects.exists()

    def test_a_hidden_renamed_remote_port_cannot_be_bound_twice(self, librenms_server, settings):
        from dcim.models import Cable, Device, Interface
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

        server_key, local, near, remote, row_id = self._scenario("hidden-bound-port", librenms_server, settings)
        existing = make_interface(remote, "renamed-port")
        seed_mapping(existing, server_key, own=500, save=False)
        existing.save()
        user = make_user_with_perms(
            "hidden-bound-port",
            [
                ("view", Device),
                ("change", Interface),
                ("add", Interface),
                ("add", Cable),
                ("change", Cable),
                ("view", Cable),
            ],
        )
        user = grant(user, "view", Interface, constraints={"pk": near.pk})
        response = _logged_in(user).post(
            _remote_create_url(local),
            {"expected_local_id": near.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )
        assert response.status_code == 404
        assert response.content.decode() == "Cable row not found."
        assert list(Interface.objects.filter(device=remote).values_list("pk", flat=True)) == [existing.pk]
        assert not Cable.objects.exists()
        assert "renamed-port" not in response.content.decode()

    def test_a_name_that_is_already_taken_is_refused(self, librenms_server, settings):
        """The row was offered on the premise that the port is missing. If it is not, stop.

        Two interfaces make the name ambiguous, so the row does not resolve and still offers the
        action; creating or adopting either one would be a guess.
        """
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-c", librenms_server, settings, aliases=["GigabitEthernet0/1"]
        )
        make_interface(remote_device, "Gi0/1", iface_type="10gbase-x-sfpp")
        make_interface(remote_device, "GigabitEthernet0/1")

        response = _logged_in(make_superuser("remote-create-mk-c")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )

        assert Interface.objects.filter(device=remote_device).count() == 2
        assert Interface.objects.get(device=remote_device, name="Gi0/1").cable is None
        assert any("already has an interface named Gi0/1" in text for text in _messages(response))

    def test_a_name_held_outside_the_view_scope_is_refused(self, librenms_server, settings):
        """A name the user may not see still refuses, with the same message as a visible one."""
        from dcim.models import Cable, Device, Interface
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        server_key, local, near, remote, row_id = self._scenario("hidden-taken-name", librenms_server, settings)
        hidden = make_interface(remote, "Gi0/1")
        user = make_user_with_perms(
            "hidden-taken-name",
            [("view", Device), ("change", Interface), ("add", Interface), ("add", Cable), ("change", Cable)],
        )
        user = grant(user, "view", Interface, constraints={"pk": near.pk})

        response = _logged_in(user).post(
            _remote_create_url(local),
            {"expected_local_id": near.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )

        assert list(Interface.objects.filter(device=remote).values_list("pk", flat=True)) == [hidden.pk]
        assert not Cable.objects.exists()
        assert any("already has an interface named Gi0/1" in text for text in _messages(response))

    def test_a_name_netbox_will_not_accept_is_refused(self, librenms_server, settings):
        """LibreNMS is not bound by NetBox's field limits; a bad name must not 500 the tab."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-i",
            librenms_server,
            settings,
            port={**_PORT_KEYS_UNSET, "port_id": 500, "ifName": "x" * 200, "ifType": "ethernetCsmacd"},
        )

        response = _logged_in(make_superuser("remote-create-mk-i")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )

        assert not Interface.objects.filter(device=remote_device).exists()
        assert any("will not accept" in text for text in _messages(response))

    def test_a_failed_cable_rolls_the_interface_back(self, librenms_server, settings):
        """Both or neither: a half-done create leaves a stray interface nobody asked for."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import cable_together, make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-d", librenms_server, settings
        )
        # The local end is already cabled elsewhere, so the cable create must fail.
        cable_together(local_interface, make_interface(make_device("mk-d-occupier"), "eth9"))

        _logged_in(make_superuser("remote-create-mk-d")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert not Interface.objects.filter(device=remote_device, name="Gi0/1").exists()

    def test_a_user_without_add_interface_is_refused_by_name(self, librenms_server, settings):
        """The action writes to a device the user is not even looking at."""
        from dcim.models import Cable, Device, Interface

        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-e", librenms_server, settings
        )
        user = make_user_with_perms(
            "remote-create-mk-e",
            [("view", Device), ("view", Interface), ("change", Interface), ("add", Cable), ("change", Cable)],
        )

        response = _logged_in(user).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )

        assert not Interface.objects.filter(device=remote_device, name="Gi0/1").exists()
        assert any("add_interface" in text for text in _messages(response))

    def test_a_constrained_add_grant_cannot_reach_the_remote_device(self, librenms_server, settings):
        """The model-level grant says nothing about WHICH devices; the constraint does.

        The user passes every model-level gate, so only the re-read of the saved object through
        their own 'add' constraints can stop this.
        """
        from dcim.models import Cable, Device, Interface

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-f", librenms_server, settings
        )
        user = make_user_with_perms(
            "remote-create-mk-f",
            [("view", Device), ("view", Interface), ("change", Interface), ("add", Cable), ("change", Cable)],
        )
        # May add interfaces, but only on the device being viewed, never on the neighbour.
        user = grant(user, "add", Interface, constraints={"device__name": local_device.name})

        response = _logged_in(user).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
            follow=True,
        )

        assert not Interface.objects.filter(device=remote_device, name="Gi0/1").exists()
        assert any(remote_device.name in text and "may not add" in text for text in _messages(response))

    def test_a_row_that_never_offered_the_action_is_refused(self, librenms_server, settings):
        """The affordance is the eligibility rule; the endpoint does not re-derive it."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key, local_device, local_interface, remote_device, row_id = self._scenario(
            "mk-g", librenms_server, settings
        )
        # An interface the row resolves to: the row becomes syncable, so the action is absent.
        make_interface(remote_device, "Gi0/1")

        response = _logged_in(make_superuser("remote-create-mk-g")).post(
            _remote_create_url(local_device),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )

        assert response.status_code == 404
        assert Interface.objects.filter(device=remote_device).count() == 1


# ---------------------------------------------------------------------------
# The inline verify renders the far end the same way the table does
# ---------------------------------------------------------------------------


def _seed_cable_rows(device, rows, server_key, snapshot_token="verify-render"):
    """Put raw snapshot rows in the cables cache, the way a refresh would, and return their ids."""
    from django.core.cache import cache

    from netbox_librenms_plugin.utils import assign_cable_row_ids
    from netbox_librenms_plugin.views.base.cables_view import _RAW_LINK_KEYS

    raw = assign_cable_row_ids([{key: value for key, value in row.items() if key in _RAW_LINK_KEYS} for row in rows])
    cache.set(
        _make_view().get_cache_key(device, "links", server_key),
        {"links": raw, "snapshot_token": snapshot_token},
        timeout=300,
    )
    return [entry["row_id"] for entry in raw]


def _verify(client, device, row_id, server_key):
    """POST one row to the inline verify endpoint and return its formatted row."""
    import json

    from django.urls import reverse

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_cable"),
        data=json.dumps({"device_id": device.pk, "row_id": row_id, "server_key": server_key}),
        content_type="application/json",
    )
    assert response.status_code == 200
    return response.json()["formatted_row"]


@pytest.mark.django_db
class TestTheVerifiedRowRendersLikeTheTable:
    """Changing the VC member re-renders one row; it must not lose the badges the table draws."""

    def test_the_verified_row_keeps_the_protocol_badge(self):
        """The defect: an inline verify dropped the "also reported over CDP" evidence."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key = configured_server_key()
        # No local interface: this is the branch that renders an unresolved local end.
        local_device = make_device("verify-badge-local")
        remote_device = make_device("verify-badge-remote")
        map_device_to_librenms(remote_device, 9, server_key=server_key)
        lldp_id, _cdp_id = _seed_cable_rows(
            local_device,
            [
                _row(protocol="lldp", remote_device=remote_device.name),
                _row(
                    protocol="cdp",
                    link_id=2,
                    remote_port="GigabitEthernet0/1",
                    remote_device=remote_device.name,
                ),
            ],
            server_key,
        )

        formatted = _verify(_logged_in(make_superuser("verify-badge-a")), local_device, lldp_id, server_key)

        assert "mdi-lan-connect" in formatted["remote_port"]
        assert "Also reported over CDP" in formatted["remote_port"]

    def test_a_row_reported_once_gets_no_protocol_badge(self):
        """Positive control: the badge claims a second protocol, so it must not appear alone."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key = configured_server_key()
        local_device = make_device("verify-solo-local")
        remote_device = make_device("verify-solo-remote")
        map_device_to_librenms(remote_device, 9, server_key=server_key)
        (row_id,) = _seed_cable_rows(
            local_device, [_row(protocol="lldp", remote_device=remote_device.name)], server_key
        )

        formatted = _verify(_logged_in(make_superuser("verify-solo")), local_device, row_id, server_key)

        assert "mdi-lan-connect" not in formatted["remote_port"]

    def test_the_verified_row_keeps_the_manual_pick_badge(self):
        """The badge the verify path was already dropping before the protocol one existed."""
        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.utils import cable_manual_pick_cache_key

        server_key = configured_server_key()
        local_device = make_device("verify-manual-local")
        make_interface(local_device, "eth0")
        remote_device = make_device("verify-manual-remote")
        picked = make_interface(remote_device, "Gi0/9")
        map_device_to_librenms(remote_device, 9, server_key=server_key)
        (row_id,) = _seed_cable_rows(
            local_device, [_row(remote_device=remote_device.name)], server_key, snapshot_token="verify-manual"
        )

        from django.core.cache import cache

        user = make_superuser("verify-manual")
        cache.set(
            cable_manual_pick_cache_key(
                _make_view().get_cache_key(local_device, "links", server_key),
                "verify-manual",
                user.pk,
                row_id,
            ),
            {"manual_remote_id": picked.pk},
            timeout=300,
        )

        formatted = _verify(_logged_in(user), local_device, row_id, server_key)

        assert "mdi-gesture-tap-button" in formatted["remote_port"]
        assert "Gi0/9" in formatted["remote_port"]

    def test_a_malformed_protocol_does_not_break_the_verified_row(self):
        """LibreNMS `protocol` is copied unvalidated; an unhashable one must not 500 the verify."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key = configured_server_key()
        local_device = make_device("verify-badproto-local")
        remote_device = make_device("verify-badproto-remote")
        map_device_to_librenms(remote_device, 9, server_key=server_key)
        (row_id,) = _seed_cable_rows(local_device, [_row(protocol=[], remote_device=remote_device.name)], server_key)

        formatted = _verify(_logged_in(make_superuser("verify-badproto")), local_device, row_id, server_key)

        assert "mdi-lan-connect" not in formatted["remote_port"]

    def test_the_remote_port_name_is_escaped_with_no_link_and_no_badge(self):
        """The bare cell is injected as HTML by the page, so it escapes like every other branch."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key = configured_server_key()
        local_device = make_device("verify-escape-local")
        (row_id,) = _seed_cable_rows(
            local_device,
            [_row(remote_port="<img src=x onerror=alert(1)>", remote_device="not-in-netbox", remote_device_id=None)],
            server_key,
        )

        formatted = _verify(_logged_in(make_superuser("verify-escape")), local_device, row_id, server_key)

        assert "<img" not in formatted["remote_port"]
        assert "&lt;img" in formatted["remote_port"]

    @pytest.mark.parametrize("local_resolves", [True, False])
    def test_a_neighbour_with_no_hostname_renders_an_empty_device_cell(self, local_resolves):
        """LibreNMS can report no neighbour hostname, so the row carries remote_device=None."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        server_key = configured_server_key()
        tag = "resolved" if local_resolves else "unresolved"
        local_device = make_device(f"verify-nohost-{tag}")
        if local_resolves:
            make_interface(local_device, "eth0")
        (row_id,) = _seed_cable_rows(local_device, [_row(remote_device=None, remote_device_id=None)], server_key)

        formatted = _verify(_logged_in(make_superuser(f"verify-nohost-{tag}")), local_device, row_id, server_key)

        assert formatted["remote_device"] == ""
        if not local_resolves:
            assert formatted["cable_status"] == "Missing Interface"


@pytest.mark.django_db
@pytest.mark.parametrize("advertised_id", [None, 501])
@pytest.mark.parametrize("patch_path", [False, True])
def test_remote_port_identity_resolves_a_renamed_interface(client, advertised_id, patch_path):
    from netbox_librenms_plugin.tests.conftest import cable_together, make_patch_panel, make_superuser
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

    key = configured_server_key()
    local = make_device("port-identity-local")
    near = make_interface(local, "eth0")
    remote = make_device("port-identity-remote")
    map_device_to_librenms(remote, 9, server_key=key)
    # The matched port record (key 500) names the far end; an advertised ID it overrides is stale.
    far = make_interface(remote, "renamed-interface")
    seed_mapping(far, key, own=500, save=False)
    far.save()
    if advertised_id is not None:
        other = make_interface(remote, "other-interface")
        seed_mapping(other, key, own=advertised_id, save=False)
        other.save()
    if patch_path:
        _panel, front, rear = make_patch_panel("port-identity-panel")
        cable_together(near, front)
        cable_together(rear, far)
    row = _row(remote_device=remote.name, remote_port_id=advertised_id, remote_port_key=500)
    row_id = _seed_cable_row(local, row, key)
    user = make_superuser("port-identity-user")
    client.force_login(user)

    formatted = _verify(client, local, row_id, key)

    assert far.get_absolute_url() in formatted["remote_port"]
    assert far.name in formatted["remote_port"]
    if patch_path:
        assert "Connected via Patch Path" in formatted["cable_status"]
    else:
        assert formatted["can_create_cable"]

    direct = dict(row)
    _make_view().enrich_remote_port(direct, remote, server_key=key)
    assert direct["netbox_remote_interface_id"] == far.pk


class TestTheRemotePortCellHasOneDefinition:
    """The table column and the verify formatter must read the same renderer."""

    def test_the_table_column_only_delegates(self):
        """A drift guard: comparing output would pass against a re-inlined copy, so read the source."""
        import ast
        import inspect

        from netbox_librenms_plugin.tables import cables

        (column,) = [
            node
            for node in ast.walk(ast.parse(inspect.getsource(cables)))
            if isinstance(node, ast.FunctionDef) and node.name == "render_remote_port"
        ]
        # Docstring, then one `return remote_port_html(...)`: no second copy of the badge rules.
        body = [node for node in column.body if not isinstance(node, ast.Expr)]

        assert len(body) == 1
        assert isinstance(body[0], ast.Return)
        assert isinstance(body[0].value, ast.Call)
        assert body[0].value.func.id == "remote_port_html"

    def test_the_table_column_renders_what_the_shared_renderer_returns(self):
        """The delegation is real: the column's output is the helper's, badges included."""
        from netbox_librenms_plugin.tables.cables import LibreNMSCableTable
        from netbox_librenms_plugin.utils import remote_port_html

        record = {"manual_remote": True, "also_reported_by": ["cdp"], "remote_port_url": "/dcim/interfaces/1/"}

        table = LibreNMSCableTable([], device=None)

        assert table.render_remote_port("Gi0/1", record) == remote_port_html("Gi0/1", record)

    def test_a_name_with_no_link_and_no_badge_is_escaped(self):
        """The branch that used to return the raw string: the verify path injects it as HTML."""
        from netbox_librenms_plugin.utils import remote_port_html

        assert remote_port_html("<b>x</b>", {}) == "&lt;b&gt;x&lt;/b&gt;"


class TestTheFarEndPortHasOneRule:
    """Every reader that decides a row's far-end LibreNMS port goes through ``remote_port_ref``."""

    # Writers, the evidence rank, the create's record requirement, and the raw row identity.
    ALLOWED_READERS = frozenset(
        {
            ("utils.py", "assign_cable_row_ids"),
            ("views/base/cables_view.py", "_RAW_LINK_KEYS"),
            ("views/base/cables_view.py", "remote_port_ref"),
            ("views/base/cables_view.py", "BaseCableTableView._collect_cable_links"),
            ("views/base/cables_view.py", "BaseCableTableView._attach_remote_port_aliases"),
            ("views/base/cables_view.py", "BaseCableTableView._best_duplicate_row"),
            ("views/base/cables_view.py", "BaseCableTableView._set_remote_create_affordance"),
            ("views/base/cables_view.py", "cable_row_ports"),
        }
    )

    @staticmethod
    def _readers_in(tree, module):
        """Return (module, qualified outermost function or assigned name) for each use of the two far-end port keys."""
        import ast

        readers = set()

        def visit(node, outer, scope):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.ClassDef):
                    visit(child, outer, f"{scope}{child.name}.")
                    continue
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit(child, outer or f"{scope}{child.name}", scope)
                    continue
                if outer is None and isinstance(child, (ast.Assign, ast.AnnAssign)):
                    targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                    names = [target.id for target in targets if isinstance(target, ast.Name)]
                    visit(child, f"{scope}{names[0]}" if len(names) == len(targets) == 1 else None, scope)
                    continue
                if isinstance(child, ast.Constant) and child.value in ("remote_port_key", "remote_port_id"):
                    readers.add((module, outer or f"{scope}<body>"))
                visit(child, outer, scope)

        visit(tree, None, "")
        return readers

    @classmethod
    def _readers(cls):
        """Return the far-end port key readers of every plugin module outside the tests and data shapes."""
        import ast
        from pathlib import Path

        import netbox_librenms_plugin

        root = Path(netbox_librenms_plugin.__file__).parent
        readers = set()
        for path in sorted(root.rglob("*.py")):
            relative = path.relative_to(root)
            if relative.parts[0] in ("tests", "data_shapes"):
                continue
            readers |= cls._readers_in(ast.parse(path.read_text()), relative.as_posix())
        return readers

    def test_no_other_function_reads_the_far_end_port_keys(self):
        """A drift guard: a second order of the two keys made the dedupe and the lookup disagree."""
        assert self._readers() == self.ALLOWED_READERS

    def test_a_reader_is_keyed_by_its_class_and_assigned_name(self):
        """An allowed method name in another class, or another module-level name, is not allowed."""
        import ast

        source = (
            "class Other:\n"
            "    def _create_remote_interface(self, row):\n"
            "        return row['remote_port_key']\n"
            "    LOOKUP = 'remote_port_id'\n"
            "OTHER_KEYS = {'remote_port_key'}\n"
            "print('remote_port_id')\n"
        )
        readers = self._readers_in(ast.parse(source), "views/sync/cables.py")

        assert readers == {
            ("views/sync/cables.py", "Other._create_remote_interface"),
            ("views/sync/cables.py", "Other.LOOKUP"),
            ("views/sync/cables.py", "OTHER_KEYS"),
            ("views/sync/cables.py", "<body>"),
        }
        assert not readers & self.ALLOWED_READERS


@pytest.mark.django_db
@pytest.mark.parametrize("hostname", ["missing-neighbour.example.test", ""])
@pytest.mark.parametrize("cabled", [True, False])
def test_an_unmodelled_neighbour_keeps_the_local_cable_report(client, hostname, cabled):
    from django.urls import reverse
    from netbox_librenms_plugin.tests.conftest import cable_together, make_superuser

    server_key = configured_server_key()
    local_device = make_device("unmodelled-cable-local")
    local = make_interface(local_device, "eth0")
    peer = make_interface(make_device("unmodelled-cable-peer"), "eth1")
    cable = cable_together(local, peer) if cabled else None
    row = _row(remote_device=hostname, remote_device_id=None)
    row_id = _seed_cable_row(local_device, row, server_key)
    enriched = _make_view().enrich_links_data([dict(row)], local_device, server_key=server_key)[0]
    if cabled:
        assert enriched["cable_url"] == cable.get_absolute_url()
        assert enriched["cable_status"] == f"Cabled to {peer.device.name}"
    else:
        assert not enriched.get("cable_url")
        if hostname:
            assert enriched["cable_status"] == "Device Not Found in NetBox"
    assert not enriched.get("can_create_cable")

    client.force_login(make_superuser("unmodelled-cable-user"))
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_cable"),
        data=json.dumps({"device_id": local_device.pk, "row_id": row_id, "server_key": server_key}),
        content_type="application/json",
    )
    assert response.status_code == 200
    formatted = response.json()["formatted_row"]
    if cabled:
        assert formatted["cable_status"] == f'<a href="{cable.get_absolute_url()}">Cabled to {peer.device.name}</a>'
    else:
        assert "Cabled to" not in formatted["cable_status"]
    assert not formatted["can_create_cable"]


@pytest.mark.django_db
def test_one_sided_rows_to_one_peer_read_its_device_once():
    """A management switch is the peer of many one-sided rows; its device must not load per row."""
    import re

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from netbox_librenms_plugin.tests.conftest import cable_together

    server_key = configured_server_key()
    device_reads = re.compile(r'FROM "dcim_device"')

    def device_queries(port_count):
        local_device = make_device(f"one-peer-local-{port_count}")
        peer_device = make_device(f"one-peer-switch-{port_count}")
        rows = []
        for index in range(port_count):
            local = make_interface(local_device, f"eth{index}")
            cable_together(local, make_interface(peer_device, f"ge-0/0/{index}"))
            rows.append(
                _row(
                    local_port=local.name,
                    local_port_id=100 + index,
                    link_id=index + 1,
                    remote_device="",
                    remote_device_id=None,
                )
            )
        with CaptureQueriesContext(connection) as captured:
            enriched = _make_view().enrich_links_data(rows, local_device, server_key=server_key)
        assert [row["cable_status"] for row in enriched] == [f"Cabled to {peer_device.name}"] * port_count
        return sum(1 for query in captured.captured_queries if device_reads.search(query["sql"]))

    assert device_queries(5) == device_queries(2)


@transactional_db_with_all_apps()
@pytest.mark.parametrize("remote_chassis", [False, True])
def test_remote_creation_locks_all_owners_before_inserting_an_interface(librenms_server, settings, remote_chassis):
    from django.db import DatabaseError, connection, connections
    from netbox_librenms_plugin.tests.conftest import make_superuser, make_virtual_chassis

    evidence_owner = make_device("create-owner-evidence") if remote_chassis else None
    server_key, local, local_interface, remote, row_id = TestCheckAndCreateTheRemoteEnd()._scenario(
        "create-owner-lock", librenms_server, settings
    )
    if remote_chassis:
        make_virtual_chassis("create-owner-chassis", remote, evidence_owner)
        row_id = _seed_cable_row(
            local,
            _row(remote_device=remote.name, remote_port="Gi2/0/1", remote_port_key=500),
            server_key,
        )
    owners = [local, evidence_owner] if remote_chassis else [local, remote]
    client = _logged_in(make_superuser("create-owner-lock-user"))
    observed = []

    def inspect_owner_locks(execute, sql, params, many, context):
        if sql.startswith('INSERT INTO "dcim_interface"'):
            for owner in owners:
                other = connections.create_connection("default")
                other.set_autocommit(False)
                try:
                    with other.cursor() as cursor:
                        cursor.execute('SELECT id FROM "dcim_device" WHERE id = %s FOR UPDATE NOWAIT', [owner.pk])
                except DatabaseError as exc:
                    observed.append((owner.pk, exc.__cause__.sqlstate))
                finally:
                    other.rollback()
                    other.close()
            assert observed == [(owner.pk, "55P03") for owner in owners]
        return execute(sql, params, many, context)

    with connection.execute_wrapper(inspect_owner_locks):
        response = client.post(
            _remote_create_url(local),
            {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": server_key},
        )
    assert response.status_code == 302
    assert len(observed) == len(owners)


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["manual", "ambiguous"])
def test_specific_remote_failure_survives_a_visible_local_cable(failure):
    from django.core.cache import cache
    from netbox_librenms_plugin.utils import cable_manual_pick_cache_key
    from netbox_librenms_plugin.tests.conftest import cable_together, make_superuser

    key = configured_server_key()
    local = make_device("failure-status-local")
    interface = make_interface(local, "eth0")
    cable_together(interface, make_interface(make_device("failure-status-peer"), "eth1"))
    user = make_superuser("failure-status-user")
    row = _row(remote_device="failure-status-remote", remote_device_id=9)
    if failure == "ambiguous":
        for name in ("failure-status-first", "failure-status-second"):
            map_device_to_librenms(make_device(name), 9, server_key=key)
        expected = "Multiple devices found with the same LibreNMS ID"
    else:
        expected = "Selected remote port is no longer available"
    row_id = _seed_cable_row(local, row, key)
    if failure == "manual":
        raw_key = _make_view().get_cache_key(local, "links", key)
        payload = cache.get(raw_key)
        cache.set(
            cable_manual_pick_cache_key(raw_key, payload["snapshot_token"], user.pk, row_id),
            {"manual_remote_id": 999999999},
            timeout=300,
        )
        enriched = _make_view().enrich_links_data([{**row, "manual_remote_id": 999999999}], local, server_key=key)[0]
        assert enriched["cable_status"] == expected
    formatted = _verify(_logged_in(user), local, row_id, key)
    assert expected in formatted["cable_status"]
    assert "Cabled to" not in formatted["cable_status"]


@pytest.mark.django_db
@pytest.mark.parametrize("port_name", ["Gi2/0/1", "unresolved-port"])
def test_remote_create_uses_the_resolved_chassis_member(librenms_server, settings, port_name):
    from dcim.models import Interface, VirtualChassis
    from netbox_librenms_plugin.tests.conftest import make_superuser

    key, local, local_interface, advertised, _ = TestCheckAndCreateTheRemoteEnd()._scenario(
        "create-resolved-member", librenms_server, settings
    )
    chassis = VirtualChassis.objects.create(name="create-resolved-chassis")
    advertised.virtual_chassis, advertised.vc_position = chassis, 1
    advertised.save()
    member = make_device("create-resolved-member-two")
    member.virtual_chassis, member.vc_position = chassis, 2
    member.save()
    row = _row(remote_device=advertised.name, remote_device_id=9, remote_port=port_name, remote_port_key=500)
    row_id = _seed_cable_row(local, row, key)
    enriched = _make_view().enrich_links_data([dict(row)], local, server_key=key)[0]
    client = _logged_in(make_superuser("create-resolved-member-user"))
    if port_name == "unresolved-port":
        assert not enriched.get("remote_create_url")
    else:
        assert enriched.get("remote_create_url")
    response = client.post(
        _remote_create_url(local), {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": key}
    )
    assert not Interface.objects.filter(device=advertised).exists()
    local_interface.refresh_from_db()
    if port_name == "unresolved-port":
        assert response.status_code == 404
        assert local_interface.cable_id is None
    else:
        created = Interface.objects.get(device=member, name="Gi0/1")
        assert created.cable_id == local_interface.cable_id is not None


@pytest.mark.django_db
def test_remote_create_is_not_offered_for_a_chassis_member_out_of_view(librenms_server, settings):
    """The endpoint refuses an owner the request may not view, so the table must not offer it."""
    from dcim.models import Cable, Device, Interface, VirtualChassis
    from django.urls import reverse
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    key, local, _local_interface, advertised, _ = TestCheckAndCreateTheRemoteEnd()._scenario(
        "create-hidden-member", librenms_server, settings
    )
    chassis = VirtualChassis.objects.create(name="create-hidden-chassis")
    advertised.virtual_chassis, advertised.vc_position = chassis, 1
    advertised.save()
    member = make_device("create-hidden-member-two")
    member.virtual_chassis, member.vc_position = chassis, 2
    member.save()
    row = _row(remote_device=advertised.name, remote_device_id=9, remote_port="Gi2/0/1", remote_port_key=500)
    row_id = _seed_cable_row(local, row, key)
    user = make_user_with_perms(
        "create-hidden-member",
        [("view", Interface), ("change", Interface), ("add", Interface), ("add", Cable), ("change", Cable)],
    )
    user = grant(user, "view", Device, constraints={"pk__in": [local.pk, advertised.pk]})

    view = _make_view()
    view.request.user = user
    enriched = view.enrich_links_data([dict(row)], local, server_key=key)[0]
    assert enriched.get("remote_port_owner_id") is None
    assert not enriched.get("remote_create_url")

    formatted = _verify(_logged_in(user), local, row_id, key)
    create_path = reverse("plugins:netbox_librenms_plugin:cable_remote_create", args=[local.pk])
    assert create_path not in json.dumps(formatted)


@pytest.mark.django_db
def test_remote_create_refuses_a_port_already_bound_on_another_device(librenms_server, settings):
    from dcim.models import Interface
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

    key, local, local_interface, remote, row_id = TestCheckAndCreateTheRemoteEnd()._scenario(
        "create-foreign-port", librenms_server, settings
    )
    holder = make_interface(make_device("create-foreign-holder"), "private-held-port")
    seed_mapping(holder, key, own=500, save=False)
    holder.save()
    response = _logged_in(make_superuser("create-foreign-port-user")).post(
        _remote_create_url(local), {"expected_local_id": local_interface.pk, "row_id": row_id, "server_key": key}
    )
    assert response.status_code in (302, 404)
    assert not Interface.objects.filter(device=remote).exists()
    local_interface.refresh_from_db()
    assert local_interface.cable_id is None


@pytest.mark.django_db
@pytest.mark.parametrize("different_member", [False, True])
def test_remote_create_binds_the_verified_local_interface(librenms_server, settings, different_member):
    import html
    import re
    from urllib.parse import parse_qs, urlsplit

    from dcim.models import Interface, VirtualChassis
    from netbox_librenms_plugin.tests.conftest import make_superuser

    key, page, first, remote, _ = TestCheckAndCreateTheRemoteEnd()._scenario(
        "verified-local-owner", librenms_server, settings
    )
    chassis = VirtualChassis.objects.create(name="verified-local-chassis", master=page)
    page.virtual_chassis, page.vc_position = chassis, 1
    page.save()
    first.name = "Gi1/0/1"
    first.save()
    member = make_device("verified-local-second")
    member.virtual_chassis, member.vc_position = chassis, 2
    member.save()
    second = make_interface(member, first.name)
    row_id = _seed_cable_row(page, _row(local_port=first.name, remote_device=remote.name, remote_port_key=500), key)
    client = _logged_in(make_superuser("verified-local-user"))
    selected = member if different_member else page
    formatted = _verify(client, selected, row_id, key)
    action = html.unescape(re.search(r'data-cable-picker-url="([^"]+)"', formatted["actions"])[1])
    data = {k: values[0] for k, values in parse_qs(urlsplit(action).query).items()}
    expected = second if different_member else first
    # Both steps must refuse a row that now resolves to a different local end.
    response = client.get(action)
    if different_member:
        assert response.status_code == 409
        response = client.post(urlsplit(action).path, data)
        assert response.status_code == 409
        assert not Interface.objects.filter(device=remote).exists()
        for interface in (first, second):
            interface.refresh_from_db()
            assert interface.cable_id is None
    else:
        assert response.status_code == 200
        assert data["expected_local_id"] == str(expected.pk)
        assert f'name="expected_local_id" value="{expected.pk}"' in response.content.decode()
        response = client.post(urlsplit(action).path, data)
        assert response.status_code == 302
        expected.refresh_from_db()
        assert Interface.objects.get(device=remote).cable_id == expected.cable_id is not None


@pytest.mark.django_db
@pytest.mark.parametrize("expected", [None, "", "invalid", "999999999"])
def test_remote_create_requires_a_valid_local_precondition(librenms_server, settings, expected):
    from dcim.models import Interface
    from netbox_librenms_plugin.tests.conftest import make_superuser

    key, local, interface, remote, row_id = TestCheckAndCreateTheRemoteEnd()._scenario(
        "local-precondition", librenms_server, settings
    )
    data = {"row_id": row_id, "server_key": key}
    if expected is not None:
        data["expected_local_id"] = expected
    client = _logged_in(make_superuser("local-precondition-user"))
    for method in (client.get, client.post):
        response = method(_remote_create_url(local), data)
        assert response.status_code == 409
    assert not Interface.objects.filter(device=remote).exists()
    interface.refresh_from_db()
    assert interface.cable_id is None


def test_remote_port_record_uses_the_shared_identity_resolver():
    """Keep the endpoint's deciding reader on the same rule as the cable table."""
    import ast
    import inspect

    from netbox_librenms_plugin.views.sync import cables

    (reader,) = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(cables)))
        if isinstance(node, ast.FunctionDef) and node.name == "_remote_port_record"
    ]
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "remote_port_ref"
        for node in ast.walk(reader)
    )
    assert not any(
        isinstance(node, ast.Constant) and node.value in ("remote_port_key", "remote_port_id")
        for node in ast.walk(reader)
    )


@transactional_db_with_all_apps()
@pytest.mark.parametrize("htmx", [False, True])
def test_committed_cable_follow_up_failure_reports_saved_and_invalidates_cache(client, htmx):
    from dcim.models import Cable
    from django.core.cache import cache
    from django.db import transaction
    from django.db.models.signals import post_save
    from django.urls import reverse

    from netbox_librenms_plugin.middleware import FOLLOW_UP_FAILED_MESSAGE
    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState
    from netbox_librenms_plugin.tests.conftest import configured_server_key, make_serial_device, make_superuser
    from netbox_librenms_plugin.tests.test_cable_overwrite import _rendered_sync_data
    from netbox_librenms_plugin.views.sync.cables import SyncCablesView

    key = configured_server_key()
    local, (csp,), _ = make_serial_device("saved-follow-up-local", csp_names=["ttyS5"])
    remote, _, (cp,) = make_serial_device("saved-follow-up-remote", cp_names=["console"])
    row_id = f"serial:{csp.pk}-s"
    row = {
        "local_port": csp.name,
        "local_port_id": row_id,
        "_source": "serial",
        "device_id": local.pk,
        "remote_device": remote.name,
        "netbox_local_interface_id": csp.pk,
        "netbox_remote_interface_id": cp.pk,
        "can_create_cable": True,
        "is_configured": True,
        "sensor_id": 1,
        "sensor_index_int": 5,
    }
    cache.set(SyncCablesView().get_cache_key(local, "links", key), {"links": [row]}, timeout=300)
    client.force_login(make_superuser("saved-follow-up-user"))
    data = _rendered_sync_data(client, local, row_id, key)
    consistency = SyncCacheConsistency(local)
    before = cache.get(consistency.state_key(SyncTab.CABLES, key))
    interfaces_key = consistency.snapshot_key(SyncTab.INTERFACES, key)
    cache.set(interfaces_key, {"ports": []}, timeout=300)
    callbacks = []

    def fail_follow_up():
        callbacks.append("failed")
        raise RuntimeError("test commit callback failed")

    def queue_follow_up(sender, instance, created, **kwargs):
        if created:
            transaction.on_commit(fail_follow_up)

    post_save.connect(queue_follow_up, sender=Cable, weak=False)
    try:
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[local.pk]),
            data,
            **({"HTTP_HX_REQUEST": "true"} if htmx else {}),
        )
    finally:
        post_save.disconnect(queue_follow_up, sender=Cable)

    csp.refresh_from_db()
    cp.refresh_from_db()
    assert csp.cable_id is not None and csp.cable_id == cp.cable_id
    assert callbacks == ["failed"]
    assert response.status_code == (200 if htmx else 302)
    messages = [str(message) for message in response.wsgi_request._messages]
    assert any(FOLLOW_UP_FAILED_MESSAGE in message for message in messages)
    assert not any("Failed to sync cables" in message for message in messages)
    after = cache.get(consistency.state_key(SyncTab.CABLES, key))
    assert after["revision"] != (before or {}).get("revision")
    assert (after["state"], after["source_tab"]) == (SyncTabState.LOCALLY_CHANGED, SyncTab.CABLES)
    assert not cache.has_key(interfaces_key)
    interfaces_state = cache.get(consistency.state_key(SyncTab.INTERFACES, key))
    assert (interfaces_state["state"], interfaces_state["source_tab"]) == (SyncTabState.INVALIDATED, SyncTab.CABLES)
