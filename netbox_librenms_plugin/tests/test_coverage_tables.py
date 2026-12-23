"""Behavior tests for LibreNMS device and interface tables."""

import json
import re
from html import unescape
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory
from django.urls import reverse

from netbox_librenms_plugin.interface_rules import InterfaceRuleMatcher
from netbox_librenms_plugin.tests.conftest import (
    make_cluster,
    make_device,
    make_interface,
    make_superuser,
    make_virtual_chassis,
    make_vm,
    stamp_rule_decision,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping


def _import_record(device_id=4101, **validation):
    """Return one exact LibreNMS import-table record."""
    return {
        "device_id": device_id,
        "hostname": f"edge-{device_id}.example.test",
        "ip": "192.0.2.41",
        "sysName": f"edge-{device_id}",
        "location": "Test Lab",
        "hardware": "Test Router",
        "_validation": validation,
    }


def _port(port_id=42, **overrides):
    """Return one complete LibreNMS interface record."""
    record = {
        "port_id": port_id,
        "ifName": "Ethernet1",
        "ifDescr": "Ethernet1",
        "ifAlias": "Uplink",
        "ifType": "ethernetCsmacd",
        "ifSpeed": 1_000_000_000,
        "ifPhysAddress": "AA:BB:CC:DD:EE:FF",
        "ifMtu": 1500,
        "ifAdminStatus": "up",
        "untagged_vlan": None,
        "tagged_vlans": [],
        "missing_vlans": [],
        "vlan_group_map": {},
    }
    record.update(overrides)
    record.setdefault("synced_name", record["ifName"])
    # No rule matches unless a test stamps the record again after it stores rules.
    return stamp_rule_decision(record, rules=InterfaceRuleMatcher(()))


def _interface_table(device=None, *, data=None, server_key="default", interface_name_field="ifName"):
    from netbox_librenms_plugin.tables.interfaces import LibreNMSInterfaceTable

    return LibreNMSInterfaceTable(
        data=data or [],
        device=device,
        interface_name_field=interface_name_field,
        server_key=server_key,
    )


@pytest.mark.django_db
class TestDeviceStatusTable:
    @pytest.mark.parametrize(
        ("value", "css_class", "label"),
        [
            (True, "text-success", "Found"),
            (False, "text-danger", "Not Found"),
            (None, "text-secondary", "Unknown"),
        ],
    )
    def test_status_links_to_the_real_sync_route(self, value, css_class, label):
        from netbox_librenms_plugin.tables.device_status import DeviceStatusTable

        device = make_device(f"status-{label.lower().replace(' ', '-')}")
        table = DeviceStatusTable(type(device).objects.none())

        html = str(table.render_librenms_status(value, device))

        assert (
            reverse(
                "plugins:netbox_librenms_plugin:device_librenms_sync",
                kwargs={"pk": device.pk},
            )
            in html
        )
        assert css_class in html
        assert label in html

    @pytest.mark.parametrize("grant_action", ["view", "change", None], ids=["view", "change", "hidden"])
    def test_the_status_list_names_the_sync_member_only_to_its_viewer(
        self, client, settings, librenms_server, grant_action
    ):
        """A member row links to the chassis sync member only when the viewer may see that member."""
        from dcim.models import Device

        from netbox_librenms_plugin.models import LibreNMSSettings
        from netbox_librenms_plugin.tests.conftest import configure_librenms_servers
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        configure_librenms_servers(
            settings, {"default": {"librenms_url": librenms_server.url, "api_token": "t", "verify_ssl": False}}
        )
        viewed = make_device(f"status-vc-viewed-{grant_action}")
        # A device name is text from NetBox users, so the link must escape it.
        sync_member = make_device(f"status-vc-sync-{grant_action}<b>bold</b>")
        make_virtual_chassis(f"status-vc-{grant_action}", viewed, sync_member)
        seed_mapping(sync_member, own=4102, save=False)
        sync_member.save()
        user = make_user_with_perms(
            f"status-vc-{grant_action}", [("view", Device)], constraints={"pk": viewed.pk}, plugin_write=False
        )
        user = grant(user, "view", LibreNMSSettings)
        if grant_action:
            user = grant(user, grant_action, Device, constraints={"pk": sync_member.pk})
        client.force_login(user)

        response = client.get(reverse("plugins:netbox_librenms_plugin:device_status_list"), {"id": viewed.pk})

        assert response.status_code == 200
        body = response.content.decode()
        sync_url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": sync_member.pk})
        own_url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": viewed.pk})
        assert (sync_url in body) is bool(grant_action)
        assert (f"status-vc-sync-{grant_action}" in body) is bool(grant_action)
        assert "<b>bold</b>" not in body
        # The row names the delegation in each case; a hidden sync member gets a link to the member's own page.
        (delegated,) = re.findall(r'<a href="([^"]*)"><span class="text-info" data-delegated-sync>', body)
        assert delegated == (sync_url if grant_action else own_url)
        assert '<span class="text-danger"><i class="mdi mdi-close-circle"></i>' not in body

    @pytest.mark.parametrize("sync_member_visible", [True, False], ids=["visible", "hidden"])
    def test_the_status_list_checks_a_sync_member_once_for_all_its_rows(self, client, settings, sync_member_visible):
        """Three members of one chassis name the same sync member, so the page asks once whether the viewer sees it."""
        from dcim.models import Device
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.models import LibreNMSSettings
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        members = [make_device(f"status-scope-{index}-{sync_member_visible}") for index in range(4)]
        sync_member, *viewed = members
        make_virtual_chassis(f"status-scope-{sync_member_visible}", *members)
        seed_mapping(sync_member, own=4104, save=False)
        sync_member.save()
        shown = [device.pk for device in (members if sync_member_visible else viewed)]
        user = make_user_with_perms(
            f"status-scope-{sync_member_visible}",
            [("view", Device)],
            constraints={"pk__in": shown},
            plugin_write=False,
        )
        client.force_login(grant(user, "view", LibreNMSSettings))

        with CaptureQueriesContext(connection) as queries:
            response = client.get(
                reverse("plugins:netbox_librenms_plugin:device_status_list"),
                {"id": [device.pk for device in viewed]},
            )

        assert response.content.decode().count("data-delegated-sync") == 3
        scoped = [query for query in queries if f'"dcim_device"."id" IN ({sync_member.pk})' in query["sql"]]
        # The user holds no change permission, so a hidden member costs no second query.
        assert len(scoped) == 1

    def test_the_status_list_labels_an_unnamed_sync_member_as_netbox_does(self, client, settings, librenms_server):
        """NetBox allows a device without a name; the link shows the device label, not an empty name."""
        from django.utils.html import escape

        from netbox_librenms_plugin.tests.conftest import configure_librenms_servers

        configure_librenms_servers(
            settings, {"default": {"librenms_url": librenms_server.url, "api_token": "t", "verify_ssl": False}}
        )
        viewed = make_device("status-vc-unnamed-viewed")
        sync_member = make_device("status-vc-unnamed-sync")
        make_virtual_chassis("status-vc-unnamed", viewed, sync_member)
        type(sync_member).objects.filter(pk=sync_member.pk).update(name=None)
        sync_member.refresh_from_db()
        seed_mapping(sync_member, own=4103, save=False)
        sync_member.save()
        client.force_login(make_superuser("status-vc-unnamed-user"))

        response = client.get(reverse("plugins:netbox_librenms_plugin:device_status_list"), {"id": viewed.pk})

        (link_text,) = re.findall(r"data-delegated-sync><i [^>]*></i>([^<]*)</span>", response.content.decode())
        assert link_text.strip().endswith(escape(str(sync_member)))


@pytest.mark.django_db
class TestDeviceImportTable:
    def _table(self, data=None, **kwargs):
        from netbox_librenms_plugin.tables.device_status import DeviceImportTable

        kwargs.setdefault("user", make_superuser())
        return DeviceImportTable(data=data or [], **kwargs)

    def test_pagination_uses_import_query_namespace(self):
        table = self._table()

        assert table.tab == "import"
        assert table.prefix == "import_"

    def test_a_multi_row_table_scopes_disclosures_in_one_device_query(self):
        """One table must scope all of its import rows as a batch."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        user = make_superuser("batch-scoped-import-table-user")
        matches = [make_device(f"batch-scoped-import-{index}") for index in range(2)]
        rows = [_import_record(4200 + index, existing_device=match) for index, match in enumerate(matches)]

        with CaptureQueriesContext(connection) as queries:
            self._table(rows, user=user)

        repeated_device_queries = [query["sql"] for query in queries if 'FROM "dcim_device"' in query["sql"]]
        assert len(repeated_device_queries) == 1

    def test_selected_host_render_reuses_the_scoped_device(self, django_assert_num_queries):
        """Rendering a selected host must not fetch the already loaded Device again."""
        from dcim.models import Device

        user = make_superuser("selected-host-render-user")
        host = make_device("selected-host-render-device")
        selected_host = Device.objects.restrict(user, "view").get(pk=host.pk)
        table = self._table(user=user)
        record = _import_record(
            import_as_vm=True,
            vm_placement={"method": "host", "found": True, "host_device": selected_host},
        )

        with django_assert_num_queries(0):
            html = str(table.render_import_setup(None, record))

        assert 'name="host_device_4101"' in html
        assert f'value="{host.pk}"' in html
        assert host.name in html

    def test_bulk_import_builds_the_refreshed_table_outside_the_device_loop(self):
        """HTMX refreshes must pass the complete imported row batch to one table."""
        import ast
        import inspect
        import textwrap

        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        tree = ast.parse(textwrap.dedent(inspect.getsource(BulkImportDevicesView.post)))
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        table_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "DeviceImportTable"
        ]

        def ancestors(node):
            while node in parents:
                node = parents[node]
                yield node

        assert len(table_calls) == 1
        assert not any(
            isinstance(ancestor, (ast.For, ast.AsyncFor)) for call in table_calls for ancestor in ancestors(call)
        )

    @pytest.mark.parametrize(
        ("order_by", "field"),
        [
            ("hostname", "hostname"),
            ("sysname", "sysName"),
            ("location", "location"),
            ("hardware", "hardware"),
        ],
    )
    def test_supported_ordering_is_case_insensitive(self, order_by, field):
        first = _import_record(1)
        second = _import_record(2)
        first[field] = "zulu"
        second[field] = "Alpha"

        table = self._table([first, second], order_by=order_by)

        assert [row["device_id"] for row in table.data] == [2, 1]

    def test_descending_order_and_none_values_are_stable(self):
        records = [_import_record(1), _import_record(2), _import_record(3)]
        records[0]["hostname"] = None
        records[1]["hostname"] = "alpha"
        records[2]["hostname"] = "Zulu"

        table = self._table(records, order_by="-hostname")

        assert [row["device_id"] for row in table.data] == [3, 2, 1]

    def test_unknown_order_does_not_mutate_input(self):
        records = [_import_record(2), _import_record(1)]

        table = self._table(records, order_by="device_id")

        assert [row["device_id"] for row in table.data] == [2, 1]

    def test_selection_uses_the_netbox_toggle_column(self):
        from netbox.tables.columns import ToggleColumn

        table = self._table([_import_record(can_import=True)])

        assert isinstance(table.columns["selection"].column, ToggleColumn)

    @pytest.mark.parametrize(
        ("hostname", "sysname", "device_id", "accessible_name"),
        [
            ("edge.example.test", "edge", 4101, "edge.example.test"),
            ("", "edge", 4102, "edge"),
            ("", "", 4103, "4103"),
        ],
    )
    def test_selection_has_an_accessible_name(self, hostname, sysname, device_id, accessible_name):
        record = _import_record(device_id, can_import=True)
        record["hostname"] = hostname
        record["sysName"] = sysname
        table = self._table([record])

        html = str(table.rows[0].get_cell("selection"))

        assert f'aria-label="Select {accessible_name}"' in html

    def test_selection_and_hostname_escape_librenms_values(self):
        record = _import_record(5, can_import=True)
        record["hostname"] = '"><script>alert(1)</script>'
        record["sysName"] = '" onfocus="alert(2)'
        table = self._table([record])

        selection = str(table.rows[0].get_cell("selection"))
        hostname = str(table.render_hostname(record["hostname"], record))

        assert "<script>" not in selection
        assert "&lt;script&gt;" in selection
        assert 'onfocus="alert(2)' not in selection
        assert "<script>" not in hostname
        assert "&lt;script&gt;" in hostname

    def test_disabled_selection_keeps_its_static_name(self):
        table = self._table([_import_record(can_import=False)])

        html = str(table.rows[0].get_cell("selection"))

        assert "disabled" in html
        assert 'name="select"' in html

    def test_cluster_cells_use_real_vm_device_and_cluster_rows(self):
        cluster = make_cluster("Import table cluster")
        vm = make_vm("import-table-vm", cluster)
        device = make_device("import-table-device")
        table = self._table()

        vm_html = str(table.render_netbox_cluster(None, _import_record(existing_device=vm)))
        device_html = str(table.render_netbox_cluster(None, _import_record(existing_device=device)))
        select_html = str(
            table.render_netbox_cluster(
                None,
                _import_record(cluster={"found": True, "cluster": cluster}),
            )
        )

        assert cluster.name in vm_html
        assert "Device (not VM)" in device_html
        assert f'value="{cluster.pk}" selected' in select_html
        assert (
            reverse(
                "plugins:netbox_librenms_plugin:device_import_plan_update",
                kwargs={"device_id": 4101},
            )
            in select_html
        )

    @pytest.mark.parametrize(
        ("placement_method", "control_id"),
        [("cluster", "cluster_4101"), ("host", "host_device_4101")],
    )
    def test_vm_import_setup_label_targets_the_primary_control(self, placement_method, control_id):
        """The visible placement label must activate its cluster or host control."""
        from netbox_librenms_plugin.tests._html_helpers import open_tags

        cluster = make_cluster("Accessible import setup cluster")
        host = make_device("accessible-import-setup-host")
        validation = {
            "import_as_vm": True,
            "vm_placement": {
                "method": placement_method,
                "found": True,
                "host_device": host if placement_method == "host" else None,
            },
            "cluster": {"found": placement_method == "cluster", "cluster": cluster},
        }

        html = str(self._table().render_import_setup(None, _import_record(**validation)))
        primary_labels = [
            label for label in open_tags(html, "label") if "import-source-label" in label.get("class", "")
        ]
        controls = open_tags(html, "select")

        assert primary_labels == [{"class": "import-source-label text-secondary", "for": control_id}]
        assert any(control.get("id") == control_id for control in controls)

    def test_device_import_setup_label_targets_the_role_control(self):
        """The required Device role label must activate its select control."""
        from dcim.models import DeviceRole

        from netbox_librenms_plugin.tests._html_helpers import open_tags

        role = DeviceRole.objects.create(name="Accessible import role", slug="accessible-import-role")
        html = str(
            self._table().render_import_setup(
                None,
                _import_record(device_role={"found": True, "role": role}),
            )
        )
        primary_label = next(
            label for label in open_tags(html, "label") if "import-source-label" in label.get("class", "")
        )

        assert primary_label["for"] == "role_4101"
        assert any(control.get("id") == "role_4101" for control in open_tags(html, "select"))

    def test_import_option_labels_target_their_controls(self):
        """Role and rack option labels must activate the corresponding select controls."""
        from netbox_librenms_plugin.tests._html_helpers import open_tags

        site = make_device("import-option-label-source").site
        vm_html = str(
            self._table().render_import_setup(
                None,
                _import_record(
                    import_as_vm=True,
                    vm_placement={"method": "cluster", "found": False, "host_device": None},
                    cluster={"found": False, "cluster": None},
                ),
            )
        )
        device_html = str(
            self._table().render_import_setup(
                None,
                _import_record(site={"found": True, "site": site}, rack={"rack": None, "available_racks": []}),
            )
        )

        assert any(control.get("id") == "role_4101" for control in open_tags(vm_html, "select"))
        assert any(control.get("id") == "rack_4101" for control in open_tags(device_html, "select"))

    def test_matched_site_heading_is_not_a_label_for_an_unrelated_control(self):
        """Static matched-site text must not identify the placement-method select as its control."""
        from netbox_librenms_plugin.tests._html_helpers import open_tags

        site = make_device("matched-site-heading-source").site
        html = str(
            self._table().render_import_setup(
                None,
                _import_record(
                    import_as_vm=True,
                    vm_placement={"method": "site", "found": True, "host_device": None},
                    site={"found": True, "site": site},
                ),
            )
        )

        assert not any("import-source-label" in label.get("class", "") for label in open_tags(html, "label"))
        assert any("import-source-label" in element.get("class", "") for element in open_tags(html, "div"))

    def test_cluster_dropdown_only_caches_clusters_the_user_can_view(self):
        """The import table must not disclose clusters outside the viewer's object scope."""
        from virtualization.models import Cluster

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        visible = make_cluster("Visible import table cluster")
        make_cluster("Hidden import table cluster")
        user = make_user_with_perms("cluster-scoped-import-table-user", [])
        user = grant(user, "view", Cluster, constraints={"pk": visible.pk})

        table = self._table(user=user)

        assert table._cached_clusters == [visible]

    def test_role_dropdown_only_caches_roles_the_user_can_view(self):
        """The import table must not disclose roles outside the viewer's object scope."""
        from dcim.models import DeviceRole

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        visible = DeviceRole.objects.create(name="Visible import table role", slug="visible-import-table-role")
        hidden = DeviceRole.objects.create(name="Hidden import table role", slug="hidden-import-table-role")
        user = make_user_with_perms("role-scoped-import-table-user", [])
        user = grant(user, "view", DeviceRole, constraints={"pk": visible.pk})

        table = self._table(user=user)
        html = str(table.render_netbox_role(None, _import_record(import_as_vm=True)))

        assert table._cached_roles == [visible]
        assert visible.name in html
        assert hidden.name not in html

    def test_clusterless_vm_is_rendered_without_dereferencing_a_cluster(self):
        vm = make_vm("import-table-standalone-vm")
        vm.cluster = None
        vm.save()

        html = str(self._table().render_netbox_cluster(None, _import_record(existing_device=vm)))

        assert "VM (no cluster)" in html

    def test_role_dropdown_uses_real_roles_and_scoped_server_key(self):
        from dcim.models import DeviceRole

        selected = DeviceRole.objects.create(name="Import selected role", slug="import-selected-role", color="336699")
        DeviceRole.objects.create(name="Import other role", slug="import-other-role")
        table = self._table(server_key="secondary")

        html = str(
            table.render_netbox_role(
                None,
                _import_record(
                    device_role={"found": True, "role": selected},
                    _vc_detection_enabled=True,
                ),
            )
        )

        assert f'value="{selected.pk}" selected' in html
        assert "?enable_vc_detection=true" in html
        assert 'hx-vals="{&quot;server_key&quot;: &quot;secondary&quot;}"' in html

    @pytest.mark.parametrize(
        ("validation", "names"),
        [
            ({}, {"role", "rack", "object_type", "declared"}),
            (
                {"import_as_vm": True, "vm_placement": {"method": "cluster"}},
                {"role", "cluster", "vm_placement", "object_type", "declared"},
            ),
            (
                {"import_as_vm": True, "vm_placement": {"method": "host"}},
                {"role", "host_device", "vm_placement", "object_type", "declared"},
            ),
        ],
        ids=["device", "VM on a cluster", "VM on a host"],
    )
    def test_each_control_of_a_row_replaces_the_running_request_of_the_row(self, validation, names):
        """The request that stays posts the present value of every control."""
        from netbox_librenms_plugin.tests._html_helpers import open_tags

        site = make_device("import-row-controls").site
        record = {**_import_record(site={"found": True, "site": site}, **validation), "ip": ""}

        controls = open_tags(str(self._table().render_import_setup(None, record)), "select")

        assert {control["name"] for control in controls} == {f"{name}_4101" for name in names}
        assert {control["hx-sync"] for control in controls} == {"closest tr:replace"}
        for control in controls:
            assert {f"#device-row-4101 [name={name}_4101]" for name in names} <= set(control["hx-include"].split(", "))

    def test_existing_role_uses_the_real_role_color(self):
        from dcim.models import DeviceRole

        role = DeviceRole.objects.create(name="Rendered role", slug="rendered-role", color="123456")
        device = make_device("role-render-device")
        device.role = role
        device.save()

        html = str(self._table().render_netbox_role(None, _import_record(existing_device=device)))

        assert role.name in html
        assert "#123456" in html

    def test_vm_role_placeholder_is_optional(self):
        html = str(self._table().render_netbox_role(None, _import_record(import_as_vm=True)))

        assert "Select Role (Optional)" in html

    def test_legacy_netbox_labels_the_clustered_host_requirement(self, monkeypatch):
        """The host placement choice must explain the older NetBox constraint."""
        monkeypatch.setattr(
            "netbox_librenms_plugin.tables.device_status.netbox_allows_standalone_vm_host",
            lambda: False,
        )

        html = str(
            self._table().render_vm_placement_method(
                None,
                _import_record(import_as_vm=True),
            )
        )

        assert "Host device (clustered host required)" in html

    def test_rack_dropdown_uses_real_location_and_rack_once(self):
        from dcim.models import Location, Rack

        device = make_device("rack-table-device")
        location = Location.objects.create(
            name="Import floor",
            slug="import-floor",
            site=device.site,
            status="active",
        )
        rack = Rack.objects.create(
            name="Import rack",
            site=device.site,
            location=location,
            status="active",
        )
        table = self._table(server_key="secondary")

        html = str(
            table.render_netbox_rack(
                None,
                _import_record(
                    site={"found": True},
                    rack={"rack": rack, "available_racks": [rack]},
                    _vc_detection_enabled=True,
                ),
            )
        )

        assert html.count(f'<option value="{rack.pk}"') == 1
        assert f'value="{rack.pk}" selected' in html
        assert f"{location.name} - {rack.name}" in html
        assert "?enable_vc_detection=true" in html
        assert "secondary" in html

    def test_rack_cells_cover_vm_missing_site_and_existing_device(self):
        from dcim.models import Rack

        existing = make_device("existing-rack-device")
        rack = Rack.objects.create(name="Existing rack", site=existing.site, status="active")
        existing.rack = rack
        existing.save()
        table = self._table()

        assert "N/A (VM)" in str(table.render_netbox_rack(None, _import_record(import_as_vm=True)))
        assert ">--<" in str(table.render_netbox_rack(None, _import_record(site={"found": False})))
        assert rack.name in str(table.render_netbox_rack(None, _import_record(existing_device=existing)))

    @pytest.mark.parametrize(
        ("vc_data", "expected"),
        [
            ({}, "—"),
            ({"is_stack": True, "member_count": 1}, "—"),
            ({"is_stack": True, "member_count": 2, "detection_error": "timeout"}, "Error"),
            ({"is_stack": False, "detection_failed": True, "detection_error": "timeout"}, "Error"),
            ({"is_stack": True, "member_count": 3}, "Stack, 3"),
        ],
    )
    def test_virtual_chassis_states_use_the_real_details_route(self, vc_data, expected):
        table = self._table(server_key="server with space")

        html = str(table.render_virtual_chassis(None, _import_record(7, virtual_chassis=vc_data)))

        assert expected in html
        if expected != "—":
            assert (
                reverse(
                    "plugins:netbox_librenms_plugin:device_vc_details",
                    kwargs={"device_id": 7},
                )
                in html
            )
            assert "server_key=server+with+space" in html
            # A newer dialog request must end this one.
            assert 'hx-sync="#htmx-modal-content:replace"' in html
            # The live naming controls reach the dialog, so a change after the render still names the members.
            assert 'hx-include="#use-sysname-toggle, #strip-domain-toggle"' in html

    def test_validation_url_preserves_vm_cluster_intent_and_request_scope(self):
        """Preserve VM cluster placement and server scope in validation URLs."""
        cluster = make_cluster("Validation URL cluster")
        table = self._table(server_key="secondary server")

        url = table.validation_details_url(
            9,
            {
                "import_as_vm": True,
                "vm_placement": {"method": "cluster", "found": True, "host_device": None},
                "cluster": {"found": True, "cluster": cluster},
                "_vc_detection_enabled": True,
            },
        )
        parsed = urlparse(url)

        assert parsed.path == reverse(
            "plugins:netbox_librenms_plugin:device_validation_details",
            kwargs={"device_id": 9},
        )
        assert parse_qs(parsed.query) == {
            "cluster_9": [str(cluster.pk)],
            "enable_vc_detection": ["true"],
            "object_type_9": ["virtualmachine"],
            "server_key": ["secondary server"],
            "vm_placement_9": ["cluster"],
        }

    def test_validation_url_preserves_device_role_intent(self):
        """Preserve device role and rack selections in validation URLs."""
        from dcim.models import Rack

        source = make_device("validation-url-device")
        rack = Rack.objects.create(name="Validation URL rack", site=source.site, status="active")
        url = self._table().validation_details_url(
            10,
            {
                "device_role": {"found": True, "role": source.role},
                "rack": {"found": True, "rack": rack},
            },
        )

        assert parse_qs(urlparse(url).query) == {
            "object_type_10": ["device"],
            "rack_10": [str(rack.pk)],
            "role_10": [str(source.role_id)],
        }

    def test_validation_url_preserves_vm_host_intent(self):
        """Preserve VM host placement in validation URLs."""
        host = make_device("Validation URL host")
        url = self._table().validation_details_url(
            11,
            {
                "import_as_vm": True,
                "vm_placement": {"method": "host", "found": True, "host_device": host},
            },
        )

        assert parse_qs(urlparse(url).query) == {
            "host_device_11": [str(host.pk)],
            "object_type_11": ["virtualmachine"],
            "vm_placement_11": ["host"],
        }

    @pytest.mark.parametrize("state", [{"is_ready": True}, {"can_import": True}, {}])
    def test_the_details_button_takes_each_choice_from_the_controls_of_the_row(self, state):
        """A choice in the URL too reaches the parser twice."""
        from netbox_librenms_plugin.import_plan import import_row_hx_include
        from netbox_librenms_plugin.tests._html_helpers import open_tags

        cluster = make_cluster("Validation details button cluster")
        validation = {
            "import_as_vm": True,
            "vm_placement": {"method": "cluster", "found": True, "host_device": None},
            "cluster": {"found": True, "cluster": cluster},
        }

        html = str(self._table(server_key="secondary").render_actions(None, _import_record(**validation, **state)))

        (button,) = [tag for tag in open_tags(html, "button") if "hx-get" in tag]
        assert button["hx-include"] == import_row_hx_include(4101)
        assert parse_qs(urlparse(button["hx-get"]).query) == {"server_key": ["secondary"]}

    def test_actions_render_real_object_routes(self):
        device = make_device("actions-existing-device")
        vm = make_vm("actions-existing-vm")
        table = self._table(server_key="secondary")

        device_html = str(table.render_actions(None, _import_record(existing_device=device)))
        vm_html = str(table.render_actions(None, _import_record(existing_device=vm)))

        assert reverse("dcim:device", kwargs={"pk": device.pk}) in device_html
        assert "View Device in NetBox" in device_html
        assert reverse("virtualization:virtualmachine", kwargs={"pk": vm.pk}) in vm_html
        assert "View VM in NetBox" in vm_html
        assert "server_key=secondary" in device_html

    @pytest.mark.parametrize(
        ("validation", "marker"),
        [
            ({"device_type_mismatch": True}, "Conflict"),
            ({"existing_match_type": "hostname"}, "Conflict"),
            ({"existing_match_type": "librenms_id", "name_sync_available": True}, "Details"),
            (
                {"existing_match_type": "librenms_id", "librenms_id_needs_migration": True},
                "Legacy ID",
            ),
            ({"existing_match_type": "serial", "serial_action": "oob_candidate"}, " OOB"),
            (
                {
                    "existing_match_type": "librenms_oob",
                    "existing_librenms_link": {"host_id": 88},
                },
                "paired host: LibreNMS #88",
            ),
            (
                {
                    "existing_match_type": "librenms_id",
                    "existing_librenms_link": {"host_id": 41, "oob_id": 42, "oob_type": "BMC"},
                },
                " Host",
            ),
            ({"existing_match_type": "librenms_id"}, "btn-outline-success"),
        ],
    )
    def test_existing_device_action_states(self, validation, marker):
        existing = make_device(f"action-state-{abs(hash(marker))}")
        validation["existing_device"] = existing

        html = str(self._table().render_actions(None, _import_record(**validation)))

        assert marker in html

    def test_malformed_pair_metadata_never_leaks_raw_values(self):
        existing = make_device("malformed-pair-device")
        html = str(
            self._table().render_actions(
                None,
                _import_record(
                    existing_device=existing,
                    existing_match_type="librenms_id",
                    existing_librenms_link={"host_id": True, "oob_id": "bad"},
                ),
            )
        )

        assert "LibreNMS #bad" not in html
        assert "LibreNMS #1" not in html

    @pytest.mark.parametrize(
        ("validation", "marker"),
        [
            ({"is_ready": True, "can_import": True}, "device-ready"),
            ({"is_ready": False, "can_import": True}, "Review"),
            ({"is_ready": False, "can_import": False}, "disabled"),
        ],
    )
    def test_new_device_action_states(self, validation, marker):
        html = str(self._table().render_actions(None, _import_record(**validation)))

        assert marker in html

    def test_ready_stack_action_contains_an_escaped_complete_payload(self):
        validation = {
            "is_ready": True,
            "can_import": True,
            "virtual_chassis": {
                "is_stack": True,
                "member_count": 2,
                "members": [
                    {"position": 1, "serial": "A&1", "suggested_name": 'edge"1'},
                    {"position": 2, "serial": "B2", "suggested_name": "edge2"},
                ],
            },
        }
        record = _import_record(**validation)
        record["hostname"] = 'master"><script>'

        html = str(self._table().render_actions(None, record))

        assert 'data-vc-is-stack="true"' in html
        assert 'data-vc-member-count="2"' in html
        assert "&quot;members&quot;" in html
        assert "<script>" not in html

    def test_full_table_render_has_stable_row_identity_and_real_action_urls(self):
        from netbox_librenms_plugin.tables.device_status import DeviceImportTable

        record = _import_record(can_import=True, is_ready=True)
        table = DeviceImportTable([record], server_key="secondary", user=make_superuser())
        html = table.as_html(RequestFactory().get("/"))

        assert 'id="device-row-4101"' in html
        assert 'value="4101"' in html
        assert (
            reverse(
                "plugins:netbox_librenms_plugin:device_validation_details",
                kwargs={"device_id": 4101},
            )
            in html
        )

    def test_full_table_render_uses_the_focused_proposal_a_columns(self):
        record = _import_record(
            can_import=True,
            is_ready=True,
            resolved_name="edge-4101",
            naming_criteria={"source": "sysname", "strip_domain": True},
        )
        table = self._table([record], server_key="secondary")

        html = table.as_html(RequestFactory().get("/"))

        assert list(table.columns.names()) == [
            "selection",
            "netbox_object",
            "location",
            "hardware",
            "hostname",
            "sysname",
            "import_setup",
            "actions",
        ]
        assert "NetBox object" in html
        assert "Import setup" in html
        assert 'data-import-column="hostname"' in html
        assert 'data-import-column="sysname"' in html
        assert "From sysName, domain removed" in html
        assert "Role required" in html
        assert "Optional placement" in html
        assert "Object type" in html

    @pytest.mark.parametrize(
        ("sysname", "expected_name", "expected_source"),
        [
            ("999.1.2.3", "999", "sysName"),
            (".example.test", "device-42", "fallback name"),
        ],
    )
    def test_live_name_variants_come_from_the_importer_resolver(self, sysname, expected_name, expected_source):
        record = _import_record(42)
        record["sysName"] = sysname

        rendered = str(self._table().render_netbox_object(None, record))
        encoded_variants = re.search(r'data-import-name-variants="([^"]+)"', rendered).group(1)
        variants = json.loads(unescape(encoded_variants))

        assert variants["sysname_stripped"] == {
            "name": expected_name,
            "source": expected_source,
        }

    def test_vm_setup_keeps_cluster_inline_and_role_in_attached_options(self):
        cluster = make_cluster("Focused setup cluster")
        record = _import_record(
            import_as_vm=True,
            cluster={"found": True, "cluster": cluster},
            resolved_name="compute-4101",
        )
        table = self._table([record])

        html = str(table.rows[0].get_cell("import_setup"))

        assert "Cluster" in html
        assert f'value="{cluster.pk}" selected' in html
        assert "VM role" in html
        assert html.index(f'name="cluster_{record["device_id"]}"') < html.index("VM role")

    def test_virtual_chassis_summary_is_attached_to_the_netbox_object(self):
        record = _import_record(
            resolved_name="stack-4101",
            virtual_chassis={"is_stack": True, "member_count": 3},
        )
        table = self._table([record], server_key="secondary")

        html = str(table.rows[0].get_cell("netbox_object"))

        assert "Device" in html
        assert "Stack, 3" in html
        assert "device_vc_details" not in html
        assert (
            reverse(
                "plugins:netbox_librenms_plugin:device_vc_details",
                kwargs={"device_id": 4101},
            )
            in html
        )

    def test_full_table_render_keeps_row_metadata_off_the_header_checkbox(self):
        record = _import_record(can_import=True, is_ready=True)
        table = self._table([record], server_key="secondary")

        html = table.as_html(RequestFactory().get("/"))
        header = html[html.index("<thead") : html.index("</thead>")]
        row_tag = re.search(r'<tr[^>]*id="device-row-4101"[^>]*>', html)

        assert row_tag is not None
        assert 'data-device-id="4101"' in row_tag.group()
        assert 'data-hostname="edge-4101.example.test"' in row_tag.group()
        assert 'data-sysname="edge-4101"' in row_tag.group()
        assert "data-device-id" not in header
        assert "data-hostname" not in header
        assert "data-sysname" not in header


@pytest.mark.django_db
class TestInterfaceTableFields:
    def test_complete_record_renders_against_a_real_interface(self):
        from dcim.models import MACAddress
        from netbox_librenms_plugin.models import InterfaceTypeMapping

        device = make_device("interface-fields")
        interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
        interface.speed = 1_000_000
        interface.mtu = 1500
        interface.enabled = True
        interface.description = "Uplink"
        seed_mapping(interface, own=42, save=False)
        interface.save()
        mac = MACAddress.objects.create(mac_address="AA:BB:CC:DD:EE:FF")
        interface.mac_addresses.add(mac)
        # The sync also makes the MAC it writes the primary one, so an interface that is really
        # in sync has it set; without it the row differs and renders amber.
        interface.primary_mac_address = mac
        interface.save()
        InterfaceTypeMapping.objects.create(
            librenms_type="ethernetCsmacd",
            librenms_speed=1_000_000,
            netbox_type="1000base-t",
        )
        record = stamp_rule_decision(_port(exists_in_netbox=True, netbox_interface=interface))
        table = _interface_table(device)

        assert "text-success" in str(table.render_name(record["ifName"], record))
        assert "text-success" in str(table.render_type(record["ifType"], record))
        assert "text-success" in str(table.render_speed(record["ifSpeed"], record))
        assert "text-success" in str(table.render_mac_address(record["ifPhysAddress"], record))
        assert "text-success" in str(table.render_mtu(record["ifMtu"], record))
        assert "text-success" in str(table.render_enabled(record["ifAdminStatus"], record))
        assert "text-success" in str(table.render_description(record["ifAlias"], record))
        assert "text-success" in str(table.render_librenms_id(record["port_id"], record))

    def test_mismatched_real_interface_fields_render_as_warnings(self):
        device = make_device("interface-mismatches")
        interface = make_interface(device, "OtherName", iface_type="virtual")
        interface.speed = 1000
        interface.mtu = 9000
        interface.enabled = False
        interface.description = "Other description"
        interface.save()
        record = _port(exists_in_netbox=True, netbox_interface=interface)
        table = _interface_table(device)

        for rendered in (
            table.render_name(record["ifName"], record),
            table.render_speed(record["ifSpeed"], record),
            table.render_mac_address(record["ifPhysAddress"], record),
            table.render_mtu(record["ifMtu"], record),
            table.render_enabled(record["ifAdminStatus"], record),
            table.render_description(record["ifAlias"], record),
        ):
            assert "text-warning" in str(rendered)

    @pytest.mark.parametrize("value", ["up", "UP", True, None])
    def test_enabled_values_normalize_to_enabled(self, value):
        """An absent ifAdminStatus reads as enabled: that is the value a sync writes."""
        record = _port(exists_in_netbox=False, ifAdminStatus=value)
        html = str(_interface_table().render_enabled(value, record))

        assert "Enabled" in html
        assert "text-danger" in html

    @pytest.mark.parametrize("value", ["down", False])
    def test_disabled_values_normalize_to_disabled(self, value):
        record = _port(exists_in_netbox=False, ifAdminStatus=value)
        html = str(_interface_table().render_enabled(value, record))

        assert "Disabled" in html

    def test_untrusted_interface_values_are_escaped_at_each_html_sink(self):
        xss = '<img src=x onerror="alert(1)">'
        table = _interface_table()
        record = _port(
            exists_in_netbox=False,
            ifName=xss,
            untagged_vlan=xss,
            missing_vlans=[xss],
        )

        rendered = "".join(
            (
                str(table.render_name(xss, record)),
                str(table.render_librenms_id(xss, record)),
                str(table.render_vlans(None, record)),
            )
        )

        assert "<img" not in rendered
        assert "&lt;img" in rendered

    def test_oob_and_shared_lom_markers_render_in_the_relationships_column(self):
        """Both markers describe where the row came from, so they belong with the other pills.

        Rendering them beside the interface name crowded the column with a second, unrelated
        visual language (solid fills next to plain text).
        """
        table = _interface_table()
        record = _port(ifName="mgmt0", exists_in_netbox=False, _source="oob", _dedup_conflict=True)

        name_html = str(table.render_name("mgmt0", record))
        relationships_html = str(table.render_parent(None, record))

        assert "mgmt0" in name_html
        assert "badge" not in name_html, "the name column carries the name, not row markers"
        assert "From OOB controller" in relationships_html
        assert "Shared LOM" in relationships_html

    def test_a_derived_oob_name_is_reported_in_the_relationships_column(self):
        device = make_device("derived-name-pill-device")
        table = _interface_table(device)
        html = str(
            table.render_parent(
                None,
                _port(
                    ifName="eth0",
                    port_id=9301,
                    exists_in_netbox=False,
                    _source="oob",
                    synced_name="eth0-oob",
                    synced_name_is_derived=True,
                    synced_name_contested=False,
                    selected_object_id=device.pk,
                    selected_object_type="device",
                ),
            )
        )

        assert "Will sync as eth0-oob" in html
        assert "Name conflict" not in html
        assert "<button" not in html, "the informational pill does not offer an action"

    def test_a_contested_derived_name_is_reported_as_not_synced(self):
        table = _interface_table(make_device("contested-name-pill-device"))
        reason = "derived interface name is already used by another row"
        html = str(
            table.render_parent(
                None,
                _port(
                    ifName="eth0",
                    port_id=9302,
                    exists_in_netbox=False,
                    _source="oob",
                    synced_name="eth0-oob",
                    synced_name_is_derived=True,
                    synced_name_contested=True,
                    synced_name_rejection_reason=reason,
                ),
            )
        )

        assert "Name conflict" in html
        assert reason in html
        assert "not synced" in html

    def test_a_derived_oob_name_is_escaped_in_the_pill(self):
        table = _interface_table(make_device("escaped-derived-name-pill-device"))
        html = str(
            table.render_parent(
                None,
                _port(
                    ifName="eth0",
                    port_id=9304,
                    exists_in_netbox=False,
                    _source="oob",
                    synced_name='<img src=x onerror="alert(1)">-oob',
                    synced_name_is_derived=True,
                    synced_name_contested=False,
                ),
            )
        )

        assert "<img" not in html
        assert "&lt;img" in html

    def test_a_derived_name_that_matches_netbox_is_in_sync(self):
        from netbox_librenms_plugin.interface_diff import MATCHES

        device = make_device("derived-name-in-sync-device")
        interface = make_interface(device, "eth0-oob")
        record = _port(
            ifName="eth0",
            exists_in_netbox=True,
            netbox_interface=interface,
            _source="oob",
            synced_name="eth0-oob",
            synced_name_is_derived=True,
            synced_name_contested=False,
        )

        state = _interface_table(device).row_sync_state(record)

        assert state.verdict("name") == MATCHES

    def test_a_host_row_never_shows_a_name_collision(self):
        """The host owns the name, so it is never the row that has to move."""
        table = _interface_table(make_device("collision-pill-host"))
        html = str(table.render_parent(None, _port(ifName="eth0", port_id=9303, exists_in_netbox=False)))

        assert "Name conflict" not in html

    def test_the_row_marker_pills_match_the_relationship_pill_styling(self):
        """The markers sit in the same stack as LAG/Parent, so they read as one column.

        Tabler's light (-lt) variants carry their own readable text colour in both themes; a
        solid fill next to them is what made the column look unfinished.
        """
        table = _interface_table()
        html = str(
            table.render_parent(
                None,
                _port(ifName="mgmt0", exists_in_netbox=False, _source="oob", _dedup_conflict=True),
            )
        )

        assert "bg-purple-lt" in html, "the OOB pill keeps the purple the rest of the plugin uses"
        assert "bg-warning-lt" in html
        assert "bg-purple text-white" not in html, "the solid name-column fill must not follow it over"
        assert html.count('<div class="lh-sm">') == 2, "each marker stacks like a relationship pill"

    def test_real_librenms_id_states(self):

        device = make_device("interface-id-states")
        interface = make_interface(device, "Ethernet1")
        table = _interface_table(device)

        def _row(iface):
            # port_id is the column accessor, so the rendered value and the row carry the same id.
            return _port(port_id=42, exists_in_netbox=True, netbox_interface=iface, synced_name="Ethernet1")

        missing = str(table.render_librenms_id(42, _row(interface)))
        seed_mapping(interface, own=99, save=False)
        interface.save()
        interface = type(interface).objects.get(pk=interface.pk)
        mismatch = str(table.render_librenms_id(42, _row(interface)))
        seed_mapping(interface, "default", own=42)
        interface = type(interface).objects.get(pk=interface.pk)
        matched = str(table.render_librenms_id(42, _row(interface)))

        assert "No librenms_id" in missing
        assert "Existing LibreNMS ID: 99" in mismatch
        assert "text-success" in matched


@pytest.mark.django_db
class TestInterfaceTypeMappings:
    def test_exact_mapping_wins_over_type_only_fallback(self):
        from netbox_librenms_plugin.models import InterfaceTypeMapping

        InterfaceTypeMapping.objects.create(librenms_type="ethernetCsmacd", librenms_speed=None, netbox_type="virtual")
        InterfaceTypeMapping.objects.create(
            librenms_type="ethernetCsmacd",
            librenms_speed=1_000_000,
            netbox_type="1000base-t",
        )
        table = _interface_table()

        def _type_cell(**port):
            record = stamp_rule_decision(_port(exists_in_netbox=False, **port))
            return str(table.render_type(record["ifType"], record))

        assert "1000base-t" in _type_cell(ifSpeed=1_000_000_000)
        assert "virtual" in _type_cell(ifSpeed=10_000_000)
        assert "mdi-link-variant-off" in _type_cell(ifType="other", ifSpeed=1_000_000_000)

    def test_the_type_column_reads_the_stamped_decision_and_queries_nothing(self, django_assert_num_queries):
        from netbox_librenms_plugin.models import InterfaceTypeMapping

        InterfaceTypeMapping.objects.create(
            librenms_type="ethernetCsmacd",
            librenms_speed=None,
            netbox_type="virtual",
        )
        table = _interface_table()
        rules = InterfaceRuleMatcher.load()
        records = [stamp_rule_decision(_port(ifSpeed=speed), rules=rules) for speed in range(5)]

        with django_assert_num_queries(0):
            for record in records:
                table.render_type(record["ifType"], record)

    def test_mapping_tooltips_use_real_mapping_data(self):
        from netbox_librenms_plugin.models import InterfaceTypeMapping

        mapping = InterfaceTypeMapping.objects.create(
            librenms_type="ethernetCsmacd",
            librenms_speed=None,
            netbox_type="1000base-t",
        )
        table = _interface_table()
        mapped = stamp_rule_decision(_port(ifSpeed=1000))
        unmapped = stamp_rule_decision(_port(ifType="other", ifSpeed=1000))

        linked = str(table.render_type(mapped["ifType"], mapped))
        unlinked = str(table.render_type(unmapped["ifType"], unmapped))

        assert "1000base-t" in linked
        assert "mdi-link-variant" in linked
        assert f"Set by interface rule {mapping.pk} ({mapping})" in unescape(linked)
        assert "mdi-link-variant-off" in unlinked
        assert "No interface rule sets a type for ifType other" in unlinked


@pytest.mark.django_db
class TestInterfaceVlans:
    def test_real_vlan_assignments_drive_match_colors_and_hidden_inputs(self):
        from ipam.models import VLAN, VLANGroup

        device = make_device("interface-vlans")
        interface = make_interface(device, "Ethernet1")
        group = VLANGroup.objects.create(name="Interface VLAN group", slug="interface-vlan-group")
        untagged = VLAN.objects.create(vid=100, name="Untagged 100", group=group, status="active")
        tagged = VLAN.objects.create(vid=200, name="Tagged 200", group=group, status="active")
        # NetBox clears untagged_vlan on save unless the interface carries a mode.
        interface.mode = "tagged"
        interface.untagged_vlan = untagged
        interface.save()
        interface.tagged_vlans.add(tagged)
        table = _interface_table(device)
        record = _port(
            port_id="010",
            exists_in_netbox=True,
            netbox_interface=interface,
            untagged_vlan=100,
            tagged_vlans=[200],
            vlan_group_map={
                100: {"group_id": str(group.pk), "group_name": group.name},
                200: {"group_id": str(group.pk), "group_name": group.name},
            },
            vlan_groups=[group],
        )

        html = str(table.render_vlans(None, record))

        assert "100(U)" in html
        assert "200(T)" in html
        assert '<span class="text-success">100(U)' in html
        assert '<span class="text-success">200(T)' in html
        assert 'name="vlan_group_10_100"' in html
        assert 'name="vlan_group_10_200"' in html
        assert group.name in html

    def test_empty_and_long_vlan_sets_render_compactly(self):
        table = _interface_table()

        assert str(table.render_vlans(None, _port())) == "—"
        html = str(
            table.render_vlans(
                None,
                _port(
                    exists_in_netbox=False,
                    untagged_vlan=100,
                    tagged_vlans=[200, 300, 400],
                ),
            )
        )
        assert "+1 more" in html

    def test_missing_vlan_warning_and_unresolvable_scope(self):
        table = _interface_table()
        record = _port(
            exists_in_netbox=False,
            untagged_vlan=100,
            missing_vlans=[100],
            sync_target_resolvable=False,
        )

        html = str(table.render_vlans(None, record))

        assert "100(U)" in html
        assert "vlan-edit-btn" not in html
        assert "vlan-group-hidden" not in html

    def test_the_tooltip_names_the_group_of_each_vlan_and_flags_the_missing_ones(self):
        """The title attribute is the only place the per-VLAN group resolution is shown."""
        from html import unescape

        from ipam.models import VLANGroup

        group = VLANGroup.objects.create(name="vlan-tooltip-group", slug="vlan-tooltip-group")
        table = _interface_table(make_device("vlan-tooltip-device"))
        record = _port(
            untagged_vlan=100,
            tagged_vlans=[200],
            missing_vlans=[200],
            vlan_group_map={100: {"group_id": str(group.pk), "group_name": group.name}},
            vlan_groups=[group],
        )

        html = unescape(str(table.render_vlans(None, record)))

        assert f"VLAN 100(U) \u2192 {group.name}" in html
        assert "VLAN 200(T) \u2192 \u26a0 Not in NetBox" in html

    def test_a_vlan_with_no_group_entry_falls_back_to_global_in_the_tooltip(self):
        from html import unescape

        table = _interface_table(make_device("vlan-global-device"))
        record = _port(untagged_vlan=100, vlan_group_map={})

        html = unescape(str(table.render_vlans(None, record)))

        assert "VLAN 100(U) \u2192 Global" in html

    def test_the_modal_payload_carries_one_entry_per_vlan_with_its_css_and_group(self):
        """data-vlans drives the edit modal, so every field it reads must survive."""
        import json
        from html import unescape

        from ipam.models import VLANGroup

        group = VLANGroup.objects.create(name="vlan-modal-group", slug="vlan-modal-group")
        table = _interface_table(make_device("vlan-modal-device"))
        record = _port(
            untagged_vlan=100,
            tagged_vlans=[200],
            missing_vlans=[200],
            vlan_group_map={100: {"group_id": str(group.pk), "group_name": group.name}},
            vlan_groups=[group],
        )

        html = str(table.render_vlans(None, record))
        payload = json.loads(unescape(html.split("data-vlans='")[1].split("'")[0]))

        assert [entry["vid"] for entry in payload] == [100, 200]
        assert [entry["type"] for entry in payload] == ["U", "T"]
        assert payload[0]["group_name"] == group.name
        assert payload[0]["group_id"] == str(group.pk)
        assert payload[0]["missing"] is False
        # A missing VLAN is labelled in the modal, not silently shown as Global.
        assert payload[1]["group_name"] == "Not in NetBox"
        assert payload[1]["missing"] is True

    def test_the_modal_css_matches_the_inline_css_for_the_same_vlan(self):
        """The inline summary and the modal derive the class separately; they must agree."""
        import json
        import re
        from html import unescape

        table = _interface_table(make_device("vlan-csspair-device"))
        record = _port(exists_in_netbox=False, untagged_vlan=100, tagged_vlans=[200])

        html = str(table.render_vlans(None, record))
        payload = json.loads(unescape(html.split("data-vlans='")[1].split("'")[0]))
        inline = dict(re.findall(r'<span class="([^"]+)">(\d+)\(', html))

        by_vid = {str(entry["vid"]): entry["css"] for entry in payload}
        assert by_vid, "the modal payload must carry a css class per VLAN"
        for css, vid in inline.items():
            assert by_vid[vid] == css, f"VLAN {vid} renders {css} inline but {by_vid[vid]} in the modal"

    def test_the_group_dropdown_offers_the_global_option_first(self):
        import json
        from html import unescape

        from ipam.models import VLANGroup

        group = VLANGroup.objects.create(name="vlan-options-group", slug="vlan-options-group")
        table = _interface_table(make_device("vlan-options-device"))
        record = _port(untagged_vlan=100, vlan_groups=[group])

        html = str(table.render_vlans(None, record))
        options = json.loads(unescape(html.split("data-vlan-groups='")[1].split("'")[0]))

        assert options[0] == {"id": "", "name": "-- No Group (Global) --", "scope": ""}
        assert {"id": str(group.pk), "name": group.name, "scope": ""} in options

    def test_the_edit_button_targets_the_row_selected_device_when_one_is_chosen(self):
        """A VC member override must not submit VLAN edits against the page device."""
        page = make_device("vlan-device-page")
        member = make_device("vlan-device-member")
        table = _interface_table(page)
        record = _port(untagged_vlan=100, selected_object_id=member.pk)

        html = str(table.render_vlans(None, record))

        assert f'data-device-id="{member.pk}"' in html

    def test_the_edit_button_falls_back_to_the_page_device(self):
        page = make_device("vlan-device-fallback")
        table = _interface_table(page)
        record = _port(untagged_vlan=100)

        html = str(table.render_vlans(None, record))

        assert f'data-device-id="{page.pk}"' in html

    def test_missing_port_id_does_not_render_literal_none_form_keys(self):
        table = _interface_table(make_device("vlan-missing-port-id"))
        record = _port(
            port_id=None,
            untagged_vlan=100,
        )

        html = str(table.render_vlans(None, record))

        assert "vlan_group_None_100" not in html
        assert "vlan_group__100" in html


@pytest.mark.django_db
class TestInterfaceRelationships:
    def test_device_table_renders_lag_and_parent_buttons_with_real_routes(self):
        device = make_device("relationship-device")
        interface = make_interface(device, "Ethernet1")
        record = _port(
            netbox_interface=interface,
            lag_sync_status="missing_nb",
            librenms_lag_name="Port-Channel1",
            librenms_lag_port_id=81,
            parent_sync_status="mismatch",
            librenms_parent_name="Ethernet1.100",
            librenms_parent_port_id=82,
        )
        table = _interface_table(device)

        html = str(table.render_parent(None, record))

        assert "LAG Port-Channel1" in html
        assert "Parent Ethernet1.100" in html
        assert "lag-sync-btn" in html
        assert "parent-sync-btn" in html
        assert f'data-object-id="{device.pk}"' in html
        assert (
            reverse(
                "plugins:netbox_librenms_plugin:sync_interface_lag",
                kwargs={"object_type": "device", "object_id": device.pk},
            )
            in html
        )

    def test_migrated_mode_and_unresolvable_targets_keep_status_without_actions(self):
        device = make_device("relationship-donor")
        interface = make_interface(device, "Ethernet1")
        record = _port(
            netbox_interface=interface,
            lag_sync_status="mismatch",
            librenms_lag_name="Port-Channel1",
            librenms_lag_port_id=81,
            parent_sync_status="missing_nb",
            librenms_parent_name="Ethernet1.100",
            librenms_parent_port_id=82,
            parent_target_resolvable=False,
        )
        table = _interface_table(device)
        table.migrated_to_marker = True

        html = str(table.render_parent(None, record))

        assert "LAG Port-Channel1" in html
        assert "Parent Ethernet1.100" in html
        assert "sync-btn" not in html

    def test_vm_table_hides_lag_but_keeps_parent_sync(self):
        from virtualization.models import VMInterface
        from netbox_librenms_plugin.tables.interfaces import LibreNMSVMInterfaceTable

        vm = make_vm("relationship-vm")
        interface = VMInterface.objects.create(virtual_machine=vm, name="eth0.100")
        table = LibreNMSVMInterfaceTable(data=[], device=vm, interface_name_field="ifName")
        record = _port(
            netbox_interface=interface,
            lag_sync_status="missing_nb",
            librenms_lag_name="bond0",
            librenms_lag_port_id=80,
            parent_sync_status="missing_nb",
            librenms_parent_name="eth0",
            librenms_parent_port_id=81,
        )

        html = str(table.render_parent(None, record))

        assert "lag-sync-btn" not in html
        assert "parent-sync-btn" in html
        assert 'data-object-type="virtualmachine"' in html
        assert f'data-object-id="{vm.pk}"' in html


@pytest.mark.django_db
class TestInterfaceFormatting:
    def test_the_formatted_row_keeps_the_resolved_interface(self):
        """The verify view resolves the interface by port_id first, so formatting must not change it."""
        device = make_device("format-interface")
        interface = make_interface(device, "Ethernet1")
        main = _port(netbox_interface=interface, exists_in_netbox=True, _source="main")

        main_result = _interface_table(device).format_interface_data(main, device)

        assert main["netbox_interface"] == interface
        assert main["exists_in_netbox"] is True
        assert set(main_result) == {
            "selection",
            "rule_state",
            "name",
            "type",
            "speed",
            "mac_address",
            "mtu",
            "enabled",
            "description",
            "vlans",
            "librenms_id",
            "parent",
            "actions",
            "librenms_lag_port_id",
            "librenms_lag_name",
            "librenms_parent_port_id",
            "librenms_parent_name",
            "librenms_bridge_port_id",
            "librenms_bridge_name",
        }

    def test_matching_alias_is_cleared_in_the_real_formatted_result(self):
        device = make_device("format-alias")
        record = _port(ifAlias="Ethernet1")

        result = _interface_table(device).format_interface_data(record, device)

        assert record["ifAlias"] == ""
        assert ">Ethernet1<" not in str(result["description"])

    def test_constructor_state_is_per_instance(self):
        device = make_device("table-instance-state")
        first = _interface_table(device, interface_name_field="ifDescr", server_key="primary")
        second = _interface_table(device, interface_name_field="ifName")

        assert str(first.columns["name"].accessor) == "ifDescr"
        assert str(second.columns["name"].accessor) == "ifName"
        assert first.server_key == "primary"
        assert second.server_key == "default"
        assert first.row_attrs is not second.row_attrs

    def test_configure_uses_the_real_request_and_paginator(self):
        table = _interface_table(data=[_port()])
        request = RequestFactory().get("/", {"interfaces_per_page": "1"})
        request.user = AnonymousUser()

        table.configure(request)

        assert table.page.paginator.per_page == 1

    def test_null_port_id_row_attr_stays_empty(self):
        table = _interface_table(make_device("row-attr-empty-port-id"))

        assert table.row_attrs["data-port-id"](_port(port_id=None)) == ""

    def test_real_port_id_row_attr_is_preserved(self):
        table = _interface_table(make_device("row-attr-real-port-id"))

        assert table.row_attrs["data-port-id"](_port(port_id=42)) == "42"


@pytest.mark.django_db
class TestVirtualChassisInterfaceTable:
    def _members(self, tag):
        first = make_device(f"{tag}-1")
        second = make_device(f"{tag}-2")
        make_virtual_chassis(f"{tag}-vc", first, second)
        return first, second

    def test_each_header_names_its_column_for_the_table_fit_script(self):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first, _second = self._members("vc-fit-headers")
        table = VCInterfaceTable(data=[], device=first, interface_name_field="ifName")

        headers = {column.name: column.attrs["th"] for column in table.columns}

        assert "device_selection" in headers
        assert {name: th.get("data-col") for name, th in headers.items()} == {
            column.name: column.attrs["td"]["data-col"] for column in table.columns
        }
        assert all("text-wrap" in th["class"].split() for th in headers.values())

    def test_every_vc_member_column_opts_into_the_shared_width_class(self):
        from netbox_librenms_plugin.tables.cables import VCCableTable
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable
        from netbox_librenms_plugin.tables.modules import VCModuleTable

        for table_class in (VCInterfaceTable, VCModuleTable, VCCableTable):
            td = table_class.base_columns["device_selection"].attrs["td"]
            assert "device-selection-col" in td.get("class", "").split(), table_class.__name__
            assert td["data-col"] == "device_selection"

    def test_physical_rows_select_the_named_member_and_logical_rows_use_the_viewed_member(self):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first, second = self._members("vc-selection")
        table = VCInterfaceTable(data=[], device=first, interface_name_field="ifName")

        physical = str(table.render_device_selection(None, _port(ifName="Ethernet2", ifDescr="Ethernet2")))
        logical = str(table.render_device_selection(None, _port(ifName="Vlan2", ifType="l3ipvlan")))

        assert f'value="{second.pk}" selected' in physical
        assert f'value="{first.pk}" selected' in logical
        assert f'value="{second.pk}" selected' not in logical

    def test_real_matched_interface_keeps_button_and_dropdown_on_the_same_owner(self):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first, second = self._members("vc-owner")
        interface = make_interface(second, "Vlan100", iface_type="virtual")
        table = VCInterfaceTable(data=[], device=first, interface_name_field="ifName")
        record = _port(
            ifName="Vlan100",
            ifType="l3ipvlan",
            netbox_interface=interface,
            parent_sync_status="mismatch",
            librenms_parent_name="Bdi1",
            librenms_parent_port_id=60,
        )

        dropdown = str(table.render_device_selection(None, record))
        relationship = str(table.render_parent(None, record))

        assert f'value="{second.pk}" selected' in dropdown
        assert f'data-object-id="{second.pk}"' in relationship

    def test_member_query_is_reused_across_rows(self, django_assert_num_queries):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first, second = self._members("vc-query")
        table = VCInterfaceTable(data=[], device=first, interface_name_field="ifName")

        with django_assert_num_queries(1):
            owners = [
                table._resolve_row_member_id(_port(ifName=f"Ethernet{position}", ifDescr=f"Ethernet{position}"))
                for position in (1, 2, 1, 2)
            ]
            table.render_device_selection(None, _port(ifName="Ethernet2"))

        assert owners == [first.pk, second.pk, first.pk, second.pk]

    def test_duplicate_display_names_still_use_port_ids_as_form_keys(self):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first, _second = self._members("vc-keys")
        records = [
            _port(10, ifName="Ethernet1", ifDescr="Ethernet"),
            _port(11, ifName="Ethernet2", ifDescr="Ethernet"),
        ]
        table = VCInterfaceTable(data=records, device=first, interface_name_field="ifDescr")

        selections = [str(row.get_cell("selection")) for row in table.rows]
        dropdowns = [str(table.render_device_selection(None, record)) for record in records]

        assert 'name="select" value="10"' in selections[0]
        assert 'name="select" value="11"' in selections[1]
        assert 'name="device_selection_10"' in dropdowns[0]
        assert 'name="device_selection_11"' in dropdowns[1]

    def test_missing_port_id_does_not_render_literal_none_dropdown_key(self):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first, _second = self._members("vc-missing-port-id")
        table = VCInterfaceTable(data=[], device=first, interface_name_field="ifName")

        html = str(table.render_device_selection(None, _port(port_id=None)))

        assert "device_selection_None" not in html
        assert 'name="device_selection_"' in html

    def test_member_names_are_escaped_in_dropdown_options(self):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first = make_device("vc-escape-first")
        hostile = make_device('<script>alert("xss")</script>')
        make_virtual_chassis("vc-escape", first, hostile)
        table = VCInterfaceTable(data=[], device=first, interface_name_field="ifName")

        html = str(table.render_device_selection(None, _port(ifType="l3ipvlan")))

        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_formatting_adds_the_real_member_selector(self):
        from netbox_librenms_plugin.tables.interfaces import VCInterfaceTable

        first, _second = self._members("vc-format")
        table = VCInterfaceTable(data=[], device=first, interface_name_field="ifName")

        result = table.format_interface_data(_port(), first)

        assert "vc-member-select" in str(result["device_selection"])


@pytest.mark.django_db
class TestVMInterfaceTable:
    def test_vm_columns_and_routes_match_vm_capabilities(self):
        from netbox_librenms_plugin.tables.interfaces import LibreNMSVMInterfaceTable

        vm = make_vm("vm-table-columns")
        table = LibreNMSVMInterfaceTable(data=[], device=vm, interface_name_field="ifName")

        assert "type" not in table.columns
        assert "speed" not in table.columns
        assert "parent" in table.columns
        assert table.sync_object_type == "virtualmachine"


class TestSharedOobBadges:
    def test_interface_module_and_cable_rows_share_oob_badge_semantics(self):
        from netbox_librenms_plugin.tables.cables import LibreNMSCableTable
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        # The interface table marks the row in its relationships column; modules and cables
        # still mark it beside the name. The wording is what has to stay shared.
        interface_html = str(
            _interface_table().render_parent(
                None,
                _port(ifName="mgmt0", exists_in_netbox=False, _source="oob"),
            )
        )
        module_html = str(object.__new__(LibreNMSModuleTable).render_name("PSU 1", {"_source": "oob", "depth": 0}))
        cable_html = str(object.__new__(LibreNMSCableTable).render_local_port("Gi0/1", {"_source": "oob"}))

        for html in (interface_html, module_html, cable_html):
            assert "From OOB controller" in html

    def test_plain_rows_do_not_receive_oob_badges(self):
        from netbox_librenms_plugin.tables.cables import LibreNMSCableTable
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        table = _interface_table()
        host_row = _port(exists_in_netbox=False, _source="main")
        interface_html = str(table.render_name("Ethernet1", host_row)) + str(table.render_parent(None, host_row))
        module_html = str(object.__new__(LibreNMSModuleTable).render_name("PSU 1", {"depth": 0}))
        cable_html = str(object.__new__(LibreNMSCableTable).render_local_port("Gi0/1", {"_source": "main"}))

        for html in (interface_html, module_html, cable_html):
            assert "From OOB controller" not in html


@pytest.mark.django_db
@pytest.mark.parametrize("failure", [{"detection_failed": True}, {"detection_error": "Inventory unavailable"}])
def test_import_summary_displays_stack_detection_failures(failure):
    from netbox_librenms_plugin.tables.device_status import DeviceImportTable

    record = _import_record(virtual_chassis={"is_stack": False, "member_count": 0, **failure})
    table = DeviceImportTable(data=[record], user=make_superuser())
    assert "Stack Error" in str(table.render_netbox_object(None, record))


@pytest.mark.django_db
@pytest.mark.parametrize("refusal", ["host_name_collision", "_dedup_conflict"])
def test_oob_rows_that_cannot_sync_have_no_row_sync_action(refusal):
    table = _interface_table(make_device("oob-row-action"))
    row = _port(_source="oob", exists_in_netbox=False, **{refusal: True})
    assert table.render_actions(None, row) == ""
    row["_source"] = "main"
    assert 'name="sync_one"' in str(table.render_actions(None, row))
