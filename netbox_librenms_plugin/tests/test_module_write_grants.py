"""
Module writers act only on the rows the Modules table rendered, under the policy it rendered them with.

Each test renders the real Modules tab over HTTP from a recording, takes the grant the rendered page
carries, changes one input, and posts the form. A writer must refuse a changed input before any write.
"""

import json
import re
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

import pytest

from netbox_librenms_plugin.tests.test_inventory_rule_filters import (
    FRONT_PANEL,
    MODEL_RULE,
    REAL_NIM,
    SERVICE_MODULE,
    _entities,
    c8300_device,
    contrib_rule,
    messages_of,
    written_state,
)
from netbox_librenms_plugin.views.sync.modules import REPLACE_NO_TYPE
from netbox_librenms_plugin.tests.view_test_helpers import (
    STACK_ROOT_INDEX,
    assert_unattributed_module_row,
    module_tab_forms,
    rendered_module_form,
    rendered_preview_url,
)

pytestmark = pytest.mark.django_db

SERVER_KEY = "grants"


def _recording():
    from netbox_librenms_plugin.data_shapes.recordings_store import load_recording

    return deepcopy(load_recording("iosxe-c8300"))


@pytest.fixture
def ui(client):
    from netbox_librenms_plugin.tests.conftest import make_superuser

    client.force_login(make_superuser("module-grants-ui"))
    return client


@pytest.fixture
def c8300(settings, recording_server):
    """Map a C8300 to a recording server whose built-in units the seeded model rule hides."""
    from netbox_librenms_plugin.tests.conftest import configure_librenms_servers

    recording = _recording()
    server, _api = recording_server(recording, server_key=SERVER_KEY)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    device = c8300_device("c8300-grants", recording, SERVER_KEY)
    contrib_rule(MODEL_RULE)
    return device, _entities(recording)


def render(client, device):
    """Refresh the Modules tab through its real HTMX endpoint and return the rendered fragment."""
    from django.urls import reverse

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_module_sync", args=[device.pk]),
        {"server_key": SERVER_KEY},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    return response.content.decode()


def post(client, action, fields):
    return client.post(action, fields)


def install_module(device, bay_name, model, serial):
    """Install a module the way an operator would have before the page was rendered."""
    from dcim.models import Module, ModuleBay, ModuleType

    return Module.objects.create(
        device=device,
        module_bay=ModuleBay.objects.get(device=device, name=bay_name),
        module_type=ModuleType.objects.get(model=model),
        serial=serial,
    )


def cache_key(device):
    from netbox_librenms_plugin.views.mixins import CacheMixin

    return CacheMixin().get_cache_key(device, "inventory", SERVER_KEY)


def edit_cached_row(device, index, **fields):
    """Change one row of the cached snapshot, as the next refresh would after LibreNMS reported it."""
    from django.core.cache import cache

    payload = cache.get(cache_key(device))
    for item in payload["inventory"]:
        if item["entPhysicalIndex"] == index:
            item.update(fields)
    cache.set(cache_key(device), payload)


# --- The six writers -------------------------------------------------------------------------------


def _install_form(client, device, entities):
    return rendered_module_form(render(client, device), "install-module", REAL_NIM)


def _branch_form(client, device, entities):
    return rendered_module_form(render(client, device), "install-branch", FRONT_PANEL)


def _selected_form(client, device, entities):
    action, fields = rendered_module_form(render(client, device), "install-selected")
    return action, {**fields, "select": [str(REAL_NIM)]}


def _serial_form(client, device, entities):
    install_module(
        device, entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"], *_nim(entities, "OLD")
    )
    return rendered_module_form(render(client, device), "update-module-serial", REAL_NIM)


def _adoptable_nim(device, entities):
    """Install the NIM beside a standalone interface of its template name, which Update Interface adopts."""
    from dcim.models import Interface, InterfaceTemplate, ModuleType

    model, serial = _nim(entities)
    InterfaceTemplate.objects.create(
        module_type=ModuleType.objects.get(model=model), name="grant-uplink", type="1000base-t"
    )
    module = install_module(
        device, entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"], model, serial
    )
    Interface.objects.filter(module=module).update(module=None)


def _interface_form(client, device, entities):
    _adoptable_nim(device, entities)
    return rendered_module_form(render(client, device), "update-module-interface", REAL_NIM)


def _replace_form(client, device, entities):
    model, serial = _nim(entities, "OLD")
    install_module(
        device,
        entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"],
        entities[SERVICE_MODULE]["entPhysicalModelName"],
        serial,
    )
    preview = client.get(rendered_preview_url(render(client, device), REAL_NIM), HTTP_HX_REQUEST="true")
    assert preview.status_code == 200, preview.content
    return rendered_module_form(preview.content.decode(), "replace-module", REAL_NIM)


def _nim(entities, serial=None):
    return entities[REAL_NIM]["entPhysicalModelName"], serial or entities[REAL_NIM]["entPhysicalSerialNum"]


WRITERS = {
    "install": _install_form,
    "branch": _branch_form,
    "selected": _selected_form,
    "serial": _serial_form,
    "interface": _interface_form,
    "replace": _replace_form,
}


def _mutate_rule(device, entities, form, writer):
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    InventoryIgnoreRule.objects.create(
        name="Unrelated skip", match_type="contains", pattern="no-such-entity", action="skip"
    )
    return "Inventory rules or device identity changed. Refresh Modules and try again."


def _mutate_numbering_rule(device, entities, form, writer):
    from netbox_librenms_plugin.models import VCMemberNumberingRule

    VCMemberNumberingRule.objects.create(device_type_pattern="NO-SUCH-MODEL", numbering_mode="one_based")
    return "Inventory rules or device identity changed. Refresh Modules and try again."


def _mutate_serial(device, entities, form, writer):
    from dcim.models import Device

    Device.objects.filter(pk=device.pk).update(serial="NEW-CHASSIS-SERIAL")
    return "Inventory rules or device identity changed. Refresh Modules and try again."


def _mutate_ancestor(device, entities, form, writer):
    # Only an ancestor of the acted-on rows changes: the chassis above every row.
    edit_cached_row(device, 1, entPhysicalDescr="replaced chassis description")
    return "The LibreNMS inventory changed since the Modules table was rendered. Refresh Modules and try again."


MUTATIONS = {
    "rule-added": _mutate_rule,
    "numbering-rule-added": _mutate_numbering_rule,
    "device-serial": _mutate_serial,
    "ancestor-row": _mutate_ancestor,
}


def _changed(before, after):
    return before != after


@pytest.mark.parametrize("writer", list(WRITERS))
def test_each_writer_acts_on_the_state_the_table_rendered(ui, c8300, writer):
    device, entities = c8300
    action, fields = WRITERS[writer](ui, device, entities)
    before = written_state(device)

    response = post(ui, action, fields)

    assert response.status_code == 302
    assert _changed(before, written_state(device)), messages_of(response)


@pytest.mark.parametrize("mutation", list(MUTATIONS))
@pytest.mark.parametrize("writer", list(WRITERS))
def test_each_writer_refuses_a_changed_input_before_any_write(ui, c8300, writer, mutation):
    device, entities = c8300
    form = WRITERS[writer](ui, device, entities)
    expected = MUTATIONS[mutation](device, entities, form, writer)
    before = written_state(device)

    response = post(ui, *form)

    assert expected in messages_of(response)
    assert written_state(device) == before


@pytest.mark.parametrize("writer", list(WRITERS))
def test_each_writer_refuses_a_row_its_include_rule_no_longer_admits(ui, c8300, writer):
    from netbox_librenms_plugin.models import InventoryIgnoreRule
    from netbox_librenms_plugin.module_grants import GrantRefusal

    device, entities = c8300
    form = WRITERS[writer](ui, device, entities)
    assert InventoryIgnoreRule.objects.filter(name="Inventory class: module").update(enabled=False) == 1
    assert not any(
        str(REAL_NIM) in (rendered["fields"].get("ent_index"), rendered["fields"].get("parent_index"))
        for rendered in module_tab_forms(render(ui, device)).forms
    )
    before = written_state(device)

    response = post(ui, *form)

    assert GrantRefusal.POLICY.message in messages_of(response)
    assert written_state(device) == before


# --- Rows the table does not render ----------------------------------------------------------------

BUILT_IN_UNIT = 1000  # module 0: the seeded model rule makes it transparent, so the table hides it.


@pytest.mark.parametrize("change", ["module-type", "module-bay", "module-serial", "replacement-type-mapping"])
def test_replace_refuses_a_module_changed_after_its_preview(ui, c8300, change):
    from dcim.models import Module, ModuleBay, ModuleType

    from netbox_librenms_plugin.models import ModuleTypeMapping
    from netbox_librenms_plugin.module_grants import GrantRefusal

    device, entities = c8300
    form = _replace_form(ui, device, entities)
    module = Module.objects.get(device=device, pk=form[1]["module_id"])
    if change == "module-type":
        Module.objects.filter(pk=module.pk).update(module_type=ModuleType.objects.get(model=_nim(entities)[0]))
    elif change == "module-serial":
        Module.objects.filter(pk=module.pk).update(serial="CHANGED-AFTER-PREVIEW")
    elif change == "replacement-type-mapping":
        # The preview resolved the row to the NIM type; a new mapping now resolves it to another type.
        other = ModuleType.objects.create(manufacturer=module.module_type.manufacturer, model="GRANT-OTHER")
        ModuleTypeMapping.objects.create(librenms_model=_nim(entities)[0], netbox_module_type=other)
    else:
        free_bay = (
            ModuleBay.objects.filter(device=device, installed_module__isnull=True)
            .exclude(pk=module.module_bay_id)
            .first()
        )
        Module.objects.filter(pk=module.pk).update(module_bay=free_bay)
    before = written_state(device)

    response = post(ui, *form)

    # The policy fingerprint signs the type mappings, so a new mapping refuses as a policy change.
    refusal = GrantRefusal.POLICY if change == "replacement-type-mapping" else GrantRefusal.STALE
    assert refusal.message in messages_of(response)
    assert written_state(device) == before


def test_replace_refuses_a_serial_conflict_that_appeared_after_its_preview(ui, c8300):
    """The preview showed no conflict, so the replace must not delete a module that holds the serial since."""
    from dcim.models import Module

    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    device, entities = c8300
    form = _replace_form(ui, device, entities)
    elsewhere_device = make_device_with_module_bays("c8300-grants-elsewhere", ["Slot 1"])
    elsewhere = install_in_bay(elsewhere_device, "Slot 1", "GRANT-ELSEWHERE-CARD", serial=_nim(entities)[1])
    before = written_state(device)

    response = post(ui, *form)

    assert GrantRefusal.STALE.message in messages_of(response)
    assert written_state(device) == before
    assert Module.objects.filter(pk=elsewhere.pk, device=elsewhere_device).exists()


# No real Module lookup gives the Replace holder an Unavailable result; the writer refuses that state anyway.


def test_replace_installs_the_reported_serial_when_no_module_holds_it(ui, c8300):
    from dcim.models import Module

    from netbox_librenms_plugin.views.sync.modules import REPLACE_SERIAL_UNAVAILABLE

    device, entities = c8300
    action, fields = _replace_form(ui, device, entities)
    installed = Module.objects.get(pk=fields["module_id"])

    response = post(ui, action, fields)

    assert REPLACE_SERIAL_UNAVAILABLE.format(serial=_nim(entities)[1]) not in messages_of(response)
    replacement = Module.objects.get(device=device, module_bay_id=installed.module_bay_id)
    assert replacement.pk != installed.pk
    assert replacement.serial == _nim(entities)[1]


@pytest.mark.parametrize(
    ("reported_serial", "admitted"),
    [("TAG 12", False), ("TAG CARD123", True)],
    ids=["unadmitted", "admitted"],
)
def test_replace_only_removes_a_holder_when_the_target_admits_the_serial(
    ui, settings, librenms_server, reported_serial, admitted
):
    from dcim.models import Module

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import (
        configure_librenms_servers,
        install_module as install_in_bay,
        make_device_with_module_bays,
    )

    recording = _recording()
    entities = _entities(recording)
    entities[REAL_NIM]["entPhysicalSerialNum"] = reported_serial
    librenms_server.load_recording(recording)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": librenms_server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    device = c8300_device("c8300-replace-serial", recording, SERVER_KEY)
    contrib_rule(MODEL_RULE)
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=device.device_type.manufacturer
    )
    remote = make_device_with_module_bays("replace-serial-holder", ["Slot 1"])
    holder = install_in_bay(remote, "Slot 1", "REMOTE-CARD", serial=reported_serial, child_bays=["Child"])
    child = install_in_bay(remote, "Child", "REMOTE-CHILD", serial="CHILD123", parent_module=holder)

    action, fields = _replace_form(ui, device, entities)
    installed = Module.objects.get(pk=fields["module_id"])
    response = post(ui, action, fields)

    assert response.status_code == 302
    replacement = Module.objects.get(device=device, module_bay_id=installed.module_bay_id)
    assert replacement.pk != installed.pk
    assert replacement.module_type.model == _nim(entities)[0]
    remote_pks = {holder.pk, child.pk}
    remaining_pks = set(Module.objects.filter(pk__in=remote_pks).values_list("pk", flat=True))
    assert fields.get("conflict_module_id") == (str(holder.pk) if admitted else None)
    assert remaining_pks == (set() if admitted else remote_pks)
    assert replacement.serial == reported_serial


def _bay_name(entities, index):
    return entities[entities[index]["entPhysicalContainedIn"]]["entPhysicalName"]


def _tagged_holder(device, entities, *, owns_destination):
    """Install a card that stores "TAG <NIM serial>" under a rule that strips "TAG "; it can own the NIM bay."""
    from netbox_librenms_plugin.models import NormalizationRule

    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=device.device_type.manufacturer
    )
    holder = install_module(
        device,
        _bay_name(entities, SERVICE_MODULE),
        entities[SERVICE_MODULE]["entPhysicalModelName"],
        f"TAG {_nim(entities)[1]}",
    )
    if owns_destination:
        _own_the_nim_bay(device, entities, holder)
    return holder


def _own_the_nim_bay(device, entities, holder):
    from dcim.models import ModuleBay

    ModuleBay.objects.filter(device=device, name=_bay_name(entities, REAL_NIM)).update(module=holder)


def _replace_forms(html):
    return [form for form in module_tab_forms(html).forms if "replace-module" in form["action"]]


@pytest.mark.parametrize("owns_destination", [True, False], ids=["ancestor", "sibling"])
def test_the_preview_offers_replace_only_when_the_serial_holder_does_not_own_the_bay(ui, c8300, owns_destination):
    """Replace deletes the serial holder; a holder above the destination bay would delete that bay too."""
    device, entities = c8300
    holder = _tagged_holder(device, entities, owns_destination=owns_destination)
    install_module(device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD")

    preview = ui.get(rendered_preview_url(render(ui, device), REAL_NIM), HTTP_HX_REQUEST="true")

    assert preview.status_code == 200, preview.content
    html = preview.content.decode()
    forms = _replace_forms(html)
    if owns_destination:
        assert forms == []
        # Move would put the holder into a bay of its own subtree.
        assert [form for form in module_tab_forms(html).forms if "move-module" in form["action"]] == []
    else:
        assert [form["fields"].get("conflict_module_id") for form in forms] == [str(holder.pk)]


@pytest.mark.parametrize("replacement", ["other-type", "same-type", "no-type"])
def test_the_preview_offers_replace_only_for_a_model_that_resolves_to_a_module_type(ui, c8300, replacement):
    """The Replace POST installs the resolved type, so a model that resolves to no type offers no Replace."""
    from dcim.models import ModuleType

    device, entities = c8300
    installed_model = (
        _nim(entities)[0] if replacement == "same-type" else entities[SERVICE_MODULE]["entPhysicalModelName"]
    )
    install_module(device, _bay_name(entities, REAL_NIM), installed_model, "OLD")
    table = render(ui, device)
    if replacement == "no-type":
        # The table offered Replace for a resolved type; the type is gone when the dialog opens.
        ModuleType.objects.get(model=_nim(entities)[0]).delete()

    preview = ui.get(rendered_preview_url(table, REAL_NIM), HTTP_HX_REQUEST="true")

    assert preview.status_code == 200, preview.content
    html = preview.content.decode()
    assert len(_replace_forms(html)) == (0 if replacement == "no-type" else 1)
    assert (REPLACE_NO_TYPE in html) is (replacement == "no-type")


def _user_with_permissions(name, permissions):
    """Create a user who may view the Modules tab and holds the object *permissions*, ``(action, model)`` pairs."""
    from dcim.models import Device, Module

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    user = make_user_with_perms(name, [("view", Device)])
    for action, model in {("view", Module), *permissions}:
        user = grant(user, action, model)
    return user


@pytest.mark.parametrize(
    "missing",
    [None, ("change", "Interface"), ("view", "ModuleType")],
    ids=["every-grant", "no-interface-change", "no-type-view"],
)
def test_the_dialog_offers_replace_only_with_every_permission_of_its_writer(client, c8300, missing):
    """The Replace writer needs the Interface grants and the type view, so the dialog offers Replace only with them."""
    from dcim.models import ModuleBay
    from django.apps import apps

    from netbox_librenms_plugin.views.sync.modules import replace_permissions

    device, entities = c8300
    install_module(device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD")
    omitted = missing and (missing[0], apps.get_model("dcim", missing[1]))
    assert omitted is None or omitted in replace_permissions()
    permissions = [grant for grant in replace_permissions() if grant != omitted]
    client.force_login(_user_with_permissions(f"replace-grants-{missing}", [*permissions, ("view", ModuleBay)]))

    # The user still may move a module, so the table opens the dialog for each of them.
    assert bool(_replace_forms(_preview_html(client, device))) is (missing is None)


@pytest.mark.parametrize("viewer", ["all-types", "installed-type-only"])
def test_the_preview_offers_replace_only_for_a_module_type_the_user_can_view(client, c8300, viewer):
    """The Replace POST refuses a resolved type outside the user's view scope, so the dialog withholds Replace too."""
    device, entities = c8300
    installed_model = entities[SERVICE_MODULE]["entPhysicalModelName"]
    install_module(device, _bay_name(entities, REAL_NIM), installed_model, "OLD")
    type_scope = None if viewer == "all-types" else {"model": installed_model}
    client.force_login(_module_writer(f"replace-type-{viewer}", type_scope=type_scope))

    html = _preview_html(client, device)

    hidden = viewer == "installed-type-only"
    assert len(_replace_forms(html)) == (0 if hidden else 1)
    assert (REPLACE_NO_TYPE in html) is hidden


@pytest.mark.parametrize("bay_view", [True, False], ids=["every-grant", "no-bay-view"])
def test_the_table_and_the_dialog_offer_move_only_with_every_permission_of_its_writer(
    client, c8300, monkeypatch, bay_view
):
    """The Move writer needs the ModuleBay view, so neither the table nor the mismatch dialog offers Move without it."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.views.base.modules_view import move_permissions
    from netbox_librenms_plugin.views.sync.modules import replace_permissions

    # The test only renders the offers, so each NetBox version checks them as a relocating one.
    for gate in ("views.base.modules_view", "views.sync.modules"):
        monkeypatch.setattr(f"netbox_librenms_plugin.{gate}.netbox_relocates_module_subtree", lambda: True)
    device, entities = c8300
    _tagged_holder(device, entities, owns_destination=False)
    permissions = {*replace_permissions(), *move_permissions()} - (set() if bay_view else {("view", ModuleBay)})
    client.force_login(_user_with_permissions(f"move-grants-{bay_view}", permissions))
    table = render(client, device)
    # The dialog of the occupied bay offers the Move of the holder too.
    install_module(device, _bay_name(entities, REAL_NIM), _nim(entities)[0], "OLD")
    dialog = client.get(rendered_preview_url(render(client, device), REAL_NIM), HTTP_HX_REQUEST="true")

    assert dialog.status_code == 200, dialog.content
    assert (bool(_move_forms(table)), bool(_move_forms(dialog.content.decode()))) == (bay_view, bay_view)


@pytest.mark.parametrize("owns_destination", [True, False], ids=["ancestor", "sibling"])
def test_the_table_offers_move_only_when_the_serial_holder_does_not_own_the_bay(ui, c8300, owns_destination):
    """The table offers the same Move as the preview: never into a bay of the holder's own subtree."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder = _tagged_holder(device, entities, owns_destination=owns_destination)

    holders = [form["fields"].get("conflict_module_id") for form in _move_forms(render(ui, device))]

    assert holders == ([] if owns_destination else [str(holder.pk)])


def test_the_table_offers_move_only_into_an_empty_bay(ui, c8300):
    """The table Move removes no occupant, so it always refuses for an occupied bay; the dialog covers that case."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    _tagged_holder(device, entities, owns_destination=False)
    install_module(device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD")

    assert _move_forms(render(ui, device)) == []


def test_replace_refuses_a_serial_holder_that_owns_the_bay_since_its_preview(ui, c8300):
    from dcim.models import Module

    from netbox_librenms_plugin.views.sync.modules import HOLDER_OWNS_BAY

    device, entities = c8300
    holder = _tagged_holder(device, entities, owns_destination=False)
    form = _replace_form(ui, device, entities)
    assert form[1]["conflict_module_id"] == str(holder.pk)
    _own_the_nim_bay(device, entities, holder)
    before = written_state(device)

    response = post(ui, *form)

    assert HOLDER_OWNS_BAY.format(serial=_nim(entities)[1]) in messages_of(response)
    assert written_state(device) == before
    assert Module.objects.filter(pk=holder.pk).exists()


@pytest.mark.parametrize("parent", ["holder", "installed"])
def test_replace_refuses_a_module_added_below_a_removal_tree_after_its_preview(ui, c8300, parent):
    """The preview showed the removal trees; a child added since would be deleted without confirmation."""
    from dcim.models import Module, ModuleBay

    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    device, entities = c8300
    remote = make_device_with_module_bays("replace-tree-holder", ["Slot 1"])
    holder = install_in_bay(remote, "Slot 1", "TREE-CARD", serial=_nim(entities)[1], child_bays=["Child"])
    form = _replace_form(ui, device, entities)
    assert form[1]["conflict_module_id"] == str(holder.pk)
    if parent == "holder":
        child = install_in_bay(remote, "Child", "TREE-CHILD", serial="TREE-CHILD-1", parent_module=holder)
    else:
        installed = Module.objects.get(pk=form[1]["module_id"])
        ModuleBay.objects.create(device=device, module=installed, name="Added child")
        child = install_in_bay(device, "Added child", "TREE-CHILD", serial="TREE-CHILD-1", parent_module=installed)
    before = written_state(device)

    response = post(ui, *form)

    assert GrantRefusal.STALE.message in messages_of(response)
    assert written_state(device) == before
    assert set(Module.objects.filter(pk__in=[holder.pk, child.pk]).values_list("pk", flat=True)) == {
        holder.pk,
        child.pk,
    }


@pytest.mark.parametrize("parent", ["holder", "installed"])
def test_replace_signs_the_removal_trees_that_its_preview_summarized(ui, c8300, parent, monkeypatch):
    """A child added between two preview reads of a removal tree must not enter the grant without the dialog."""
    from dcim.models import Module, ModuleBay

    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.serial_identity import module_subtree_serials
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    device, entities = c8300
    remote = make_device_with_module_bays("replace-tree-holder", ["Slot 1"])
    holder = install_in_bay(remote, "Slot 1", "TREE-CARD", serial=_nim(entities)[1], child_bays=["Child"])
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    ModuleBay.objects.create(device=device, module=installed, name="Added child")
    root, bay_device, bay_name = (holder, remote, "Child") if parent == "holder" else (installed, device, "Added child")
    added = []

    def read_then_add_a_child(module_pk):
        tree = module_subtree_serials(module_pk)
        if module_pk == root.pk and not added:
            added.append(install_in_bay(bay_device, bay_name, "TREE-CHILD", serial="TREE-CHILD-1", parent_module=root))
        return tree

    preview_url = rendered_preview_url(render(ui, device), REAL_NIM)
    with monkeypatch.context() as reading:
        reading.setattr("netbox_librenms_plugin.views.sync.modules.module_subtree_serials", read_then_add_a_child)
        preview = ui.get(preview_url, HTTP_HX_REQUEST="true")
    assert preview.status_code == 200, preview.content
    form = rendered_module_form(preview.content.decode(), "replace-module", REAL_NIM)
    assert form[1]["conflict_module_id"] == str(holder.pk)
    [child] = added
    # The dialog summarized the same first reads that the grant signed: two roots, without the added child.
    assert re.findall(r'data-replace-removes="(\d+)"', preview.content.decode()) == ["2"]
    assert child.module_type.model not in preview.content.decode()
    before = written_state(device)

    response = post(ui, *form)

    assert GrantRefusal.STALE.message in messages_of(response)
    assert written_state(device) == before
    assert set(Module.objects.filter(pk__in=[holder.pk, installed.pk, child.pk]).values_list("pk", flat=True)) == {
        holder.pk,
        installed.pk,
        child.pk,
    }


def _remote_holder_with_child(device, entities, parent):
    """Hold the NIM serial on another device; install a child below the holder or below the module in the NIM bay."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    remote = make_device_with_module_bays("replace-tree-holder", ["Slot 1"])
    holder = install_in_bay(remote, "Slot 1", "TREE-CARD", serial=_nim(entities)[1], child_bays=["Child"])
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    if parent == "holder":
        child = install_in_bay(remote, "Child", "TREE-CHILD", serial="TREE-CHILD-1", parent_module=holder)
    else:
        ModuleBay.objects.create(device=device, module=installed, name="Added child")
        child = install_in_bay(device, "Added child", "TREE-CHILD", serial="TREE-CHILD-1", parent_module=installed)
    return holder, installed, child


def _previewed_replace_form(client, device):
    preview = client.get(rendered_preview_url(render(client, device), REAL_NIM), HTTP_HX_REQUEST="true")
    assert preview.status_code == 200, preview.content
    return rendered_module_form(preview.content.decode(), "replace-module", REAL_NIM)


def _preview_html(client, device):
    preview = client.get(rendered_preview_url(render(client, device), REAL_NIM), HTTP_HX_REQUEST="true")
    assert preview.status_code == 200, preview.content
    return preview.content.decode()


def _move_forms(html):
    return [form for form in module_tab_forms(html).forms if "move-module" in form["action"]]


def _module_writer(
    name, *, device_scope=None, delete_scope=None, change_scope=None, view_scope=None, type_scope=None, bay_scope=None
):
    """Create a user with the Replace and Move permissions; a scope constrains Device views or a model's grants."""
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    user = make_user_with_perms(name, [("view", Device)], constraints=device_scope)
    user = grant(user, "delete", Module, constraints=delete_scope, name=f"{name}-module-delete")
    user = grant(user, "view", Module, constraints=view_scope)
    user = grant(user, "view", ModuleType, constraints=type_scope)
    user = grant(user, "view", ModuleBay, constraints=bay_scope)
    user = grant(user, "add", Module)
    user = grant(user, "change", Module, constraints=change_scope)
    for action, model in [("add", Interface), ("change", Interface), ("delete", Interface)]:
        user = grant(user, action, model)
    return user


def _module_places(*modules):
    from dcim.models import Module

    pks = [module.pk for module in modules]
    return dict(
        (pk, (device, bay))
        for pk, device, bay in Module.objects.filter(pk__in=pks).values_list("pk", "device_id", "module_bay_id")
    )


def test_the_replace_offer_counts_a_holder_inside_the_installed_module_once(ui, c8300):
    """The holder sits below the installed module, so both removal trees hold it; it is one module."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay

    device, entities = c8300
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    ModuleBay.objects.create(device=device, module=installed, name="Holder bay")
    install_in_bay(device, "Holder bay", "INNER-CARD", serial=_nim(entities)[1], parent_module=installed)

    html = _preview_html(ui, device)

    assert len(_replace_forms(html)) == 1
    assert re.findall(r'data-replace-removes="(\d+)"', html) == ["2"]


def _removal_viewer(name, viewer, roots):
    """Create a writer; *roots-only* sees only the *roots*, *change-only* sees the others through a change grant."""
    roots_scope = {"pk__in": [root.pk for root in roots]}
    view_scope = None if viewer == "all" else roots_scope
    change_scope = roots_scope if viewer == "roots-only" else None
    return _module_writer(name, view_scope=view_scope, change_scope=change_scope)


@pytest.mark.parametrize("viewer", ["all", "roots-only", "change-only"])
def test_the_replace_offer_states_how_many_modules_it_deletes(client, c8300, viewer):
    """Replace deletes the installed tree and the holder's tree; the dialog counts both, naming only visible ones."""
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    client.force_login(_removal_viewer(f"replace-removes-{viewer}", viewer, [installed, holder]))

    html = _preview_html(client, device)

    assert len(_replace_forms(html)) == 1
    assert re.findall(r'data-replace-removes="(\d+)"', html) == ["3"]
    assert (child.module_type.model in html) is (viewer != "roots-only")


@pytest.mark.parametrize("viewer", ["all", "roots-only", "change-only"])
def test_the_move_offer_states_how_many_modules_it_deletes(client, c8300, viewer):
    """Move deletes the occupant and its children; the dialog counts them and names only the visible ones."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "installed")
    client.force_login(_removal_viewer(f"move-removes-{viewer}", viewer, [installed, holder]))

    html = _preview_html(client, device)

    assert len(_move_forms(html)) == 1
    summaries = re.findall(r'data-move-removes="(\d+)">(.*?)</span>', html, re.DOTALL)
    assert [count for count, _text in summaries] == ["2"]
    assert (child.module_type.model in summaries[0][1]) is (viewer != "roots-only")


def test_move_refuses_a_source_module_whose_serial_changed_after_its_preview(ui, c8300):
    """The dialog offered to move the module that held the serial; a module that stores another serial since is not it."""
    from dcim.models import Module

    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    Module.objects.filter(pk=child.pk).delete()
    form = _previewed_move_form(ui, device)
    Module.objects.filter(pk=holder.pk).update(serial="OTHER456")
    before, places = written_state(device), _module_places(holder)

    response = post(ui, *form)

    assert MOVE_STALE in messages_of(response)
    assert written_state(device) == before
    assert _module_places(holder) == places
    assert Module.objects.get(pk=holder.pk).serial == "OTHER456"


def test_the_table_move_refuses_a_source_module_whose_serial_changed_after_render(ui, c8300):
    """The table offered to move the module that held the serial into an empty bay; a changed source is not it."""
    from dcim.models import Module

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    remote = make_device_with_module_bays("table-source-holder", ["Slot 1"])
    holder = install_in_bay(remote, "Slot 1", "TABLE-SOURCE-CARD", serial=_nim(entities)[1])
    (form,) = _move_forms(render(ui, device))
    Module.objects.filter(pk=holder.pk).update(serial="OTHER456")
    before, places = written_state(device), _module_places(holder)

    response = post(ui, form["action"], dict(form["fields"]))

    assert MOVE_STALE in messages_of(response)
    assert written_state(device) == before
    assert _module_places(holder) == places


def test_move_refuses_a_source_and_an_occupant_taken_from_two_offers(ui, c8300):
    """Each dialog signs one Move; the source of one offer and the occupant of another are no offer at all."""
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    service_model = entities[SERVICE_MODULE]["entPhysicalModelName"]
    offers = {}
    for index in (REAL_NIM, SERVICE_MODULE):
        remote = make_device_with_module_bays(f"paired-offer-holder-{index}", ["Slot 1"])
        holder = install_in_bay(
            remote, "Slot 1", f"PAIRED-CARD-{index}", serial=entities[index]["entPhysicalSerialNum"]
        )
        occupant = install_module(device, _bay_name(entities, index), service_model, f"OLD-{index}")
        offers[index] = holder, occupant
    table = render(ui, device)
    forms = {}
    for index in offers:
        preview = ui.get(rendered_preview_url(table, index), HTTP_HX_REQUEST="true")
        (form,) = _move_forms(preview.content.decode())
        forms[index] = form
    # The occupant and bay of the second offer, with the source and every source-side field of the first.
    crafted = dict(forms[SERVICE_MODULE]["fields"])
    crafted["conflict_module_id"] = str(offers[REAL_NIM][0].pk)
    for name, value in forms[REAL_NIM]["fields"].items():
        if name.endswith("token") and name != "occupant_tree_token":
            crafted[name] = value
    modules = [module for pair in offers.values() for module in pair]
    before, places = written_state(device), _module_places(*modules)

    response = post(ui, forms[SERVICE_MODULE]["action"], crafted)

    assert MOVE_STALE in messages_of(response)
    assert written_state(device) == before
    assert _module_places(*modules) == places


@pytest.mark.parametrize("change", ["deleted", "moved"])
def test_move_refuses_an_occupant_that_left_the_bay_after_its_preview(ui, c8300, change):
    """The dialog signed an occupant; a bay that is empty since is not the state the operator confirmed."""
    from dcim.models import Module, ModuleBay

    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    Module.objects.filter(pk=child.pk).delete()
    form = _previewed_move_form(ui, device)
    if change == "deleted":
        Module.objects.filter(pk=installed.pk).delete()
    else:
        free = ModuleBay.objects.get(device=device, name=_bay_name(entities, SERVICE_MODULE))
        Module.objects.filter(pk=installed.pk).update(module_bay=free)
    # The helper leaves out a deleted row, so the deleted case still compares the holder alone.
    places = _module_places(holder, installed)

    response = post(ui, *form)

    assert MOVE_STALE in messages_of(response)
    assert _module_places(holder, installed) == places


def test_move_refuses_an_occupant_that_contains_the_holder(ui, c8300):
    """Move deletes the occupant first; an occupant above the holder would delete the module that Move keeps."""
    from dcim.models import ModuleBay
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import MOVE_OCCUPANT_HOLDS_MODULE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    ModuleBay.objects.create(device=device, module=installed, name="Holder bay")
    holder = install_in_bay(device, "Holder bay", "INNER-CARD", serial=_nim(entities)[1], parent_module=installed)

    assert _move_forms(_preview_html(ui, device)) == []
    before = written_state(device)

    response = post(
        ui,
        reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk]),
        {
            "server_key": SERVER_KEY,
            "selected_device_id": str(device.pk),
            "module_id": str(installed.pk),
            "conflict_module_id": str(holder.pk),
            "target_bay_id": str(installed.module_bay_id),
            **move_offer_fields(installed, holder, server_key=SERVER_KEY),
        },
    )

    assert MOVE_OCCUPANT_HOLDS_MODULE in messages_of(response)
    assert written_state(device) == before


def test_move_refuses_a_moved_subtree_with_a_module_outside_the_change_scope(client, c8300):
    """A cross-device Move changes the Device of every module below the holder, so the scope must cover them."""
    from users.models import ObjectPermission

    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import MOVE_OUTSIDE_CHANGE_SCOPE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    covering = {"pk__in": [installed.pk, holder.pk, child.pk]}
    client.force_login(_module_writer("move-change-subtree", change_scope=covering))
    form = _previewed_move_form(client, device)
    # The scope now misses the child below the holder.
    ObjectPermission.objects.filter(name__startswith="move-change-subtree-change-module").update(
        constraints={"pk__in": [installed.pk, holder.pk]}
    )
    assert _move_forms(_preview_html(client, device)) == []
    before, places = written_state(device), _module_places(holder, child, installed)

    response = post(client, *form)

    assert MOVE_OUTSIDE_CHANGE_SCOPE in messages_of(response)
    assert written_state(device) == before
    assert _module_places(holder, child, installed) == places


def test_move_refuses_a_holder_that_the_save_takes_outside_the_change_scope(client, c8300):
    """The change scope covers the holder on its source Device only; the saved row must still be in scope."""
    from dcim.models import Module

    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import MOVE_OUTSIDE_CHANGE_SCOPE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    Module.objects.filter(pk=child.pk).delete()
    client.force_login(_module_writer("move-change-place", change_scope={"device_id": holder.device_id}))
    form = _previewed_move_form(client, device)
    before, places = written_state(device), _module_places(holder, installed)

    response = post(client, *form)

    assert MOVE_OUTSIDE_CHANGE_SCOPE in messages_of(response)
    assert written_state(device) == before
    assert _module_places(holder, installed) == places


@pytest.mark.parametrize("scope", ["covers", "misses"])
@pytest.mark.parametrize("where", ["table", "dialog"])
def test_move_is_offered_only_when_the_change_scope_covers_the_holder(client, c8300, where, scope):
    """Move changes the holder, so the offer reads the change scope with the same queryset as the Move POST."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    if where == "table":
        holder = _tagged_holder(device, entities, owns_destination=False)
    else:
        holder, _installed, _child = _remote_holder_with_child(device, entities, "holder")
    change_scope = None if scope == "covers" else {"serial__in": ["OLD"]}
    client.force_login(_module_writer(f"move-change-{where}-{scope}", change_scope=change_scope))

    html = render(client, device) if where == "table" else _preview_html(client, device)

    holders = [form["fields"].get("conflict_module_id") for form in _move_forms(html)]
    assert holders == ([str(holder.pk)] if scope == "covers" else [])


def test_the_preview_names_no_holder_on_a_device_the_user_cannot_view(client, c8300):
    """The table names a holder only with view on its Device; the preview must not show its place either."""
    device, entities = c8300
    holder, _installed, _child = _remote_holder_with_child(device, entities, "holder")
    client.force_login(_module_writer("preview-hidden-device", device_scope={"pk": device.pk}))

    html = _preview_html(client, device)

    assert holder.device.name not in html
    assert _replace_forms(html) == []
    assert _move_forms(html) == []


HIDDEN_SOURCE_BAY = "Bay Scope Source"


def _holder_in_a_named_bay(device, entities, *, installed):
    """Hold the NIM serial on another device in the bay HIDDEN_SOURCE_BAY; *installed* fills the NIM bay too."""
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    remote = make_device_with_module_bays("bay-scope-holder", [HIDDEN_SOURCE_BAY])
    holder = install_in_bay(remote, HIDDEN_SOURCE_BAY, "BAY-SCOPE-CARD", serial=_nim(entities)[1])
    if installed:
        install_module(device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD")
    return holder


@pytest.mark.parametrize("bay_view", ["covers", "misses"])
@pytest.mark.parametrize("where", ["table", "dialog"])
def test_the_table_and_the_dialog_name_the_holder_bay_only_with_view_on_that_bay(client, c8300, where, bay_view):
    """The user may view the holder and its device; the bay of the holder is named only when the bay grant covers it."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_BAY_LABEL

    if where == "table" and not netbox_relocates_module_subtree():
        pytest.skip("The table names the holder bay only on its Move, which NetBox offers from 4.7.")
    device, entities = c8300
    holder = _holder_in_a_named_bay(device, entities, installed=where == "dialog")
    # The bay grant covers the destination bays on the page device only.
    bay_scope = None if bay_view == "covers" else {"device": device.pk}
    client.force_login(_module_writer(f"bay-scope-{where}-{bay_view}", bay_scope=bay_scope))

    html = render(client, device) if where == "table" else _preview_html(client, device)

    assert holder.device.name in html
    assert (HIDDEN_SOURCE_BAY in html) is (bay_view == "covers")
    assert (RESTRICTED_BAY_LABEL in html) is (bay_view == "misses")
    assert holder.module_bay.get_absolute_url() not in html
    if netbox_relocates_module_subtree():
        assert [form["fields"].get("conflict_module_id") for form in _move_forms(html)] == [str(holder.pk)]


@pytest.mark.parametrize("bay_view", ["covers", "misses"])
@pytest.mark.parametrize("action", ["replace", "move"])
def test_the_write_message_names_the_holder_bay_only_with_view_on_that_bay(client, c8300, action, bay_view):
    """Replace and Move report the place of the holder; its bay is named only when the bay grant covers it."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_BAY_LABEL

    if action == "move" and not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder = _holder_in_a_named_bay(device, entities, installed=True)
    bay_scope = None if bay_view == "covers" else {"device": device.pk}
    client.force_login(_module_writer(f"bay-scope-{action}-{bay_view}", bay_scope=bay_scope))
    form = _previewed_move_form(client, device) if action == "move" else _previewed_replace_form(client, device)

    texts = " ".join(messages_of(post(client, *form)))

    assert holder.device.name in texts
    assert (HIDDEN_SOURCE_BAY in texts) is (bay_view == "covers")
    assert (RESTRICTED_BAY_LABEL in texts) is (bay_view == "misses")


@pytest.mark.parametrize("bay_view", ["covers", "misses"])
def test_the_unmatched_bay_cell_names_the_holder_bay_only_with_view_on_that_bay(client, c8300, bay_view):
    """A row without a bay states where its serial is installed; the holder bay is named only with view on it."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_BAY_LABEL

    device, entities = c8300
    holder = _holder_in_a_named_bay(device, entities, installed=False)
    ModuleBay.objects.filter(device=device, name=_bay_name(entities, REAL_NIM)).delete()
    bay_scope = None if bay_view == "covers" else {"device": device.pk}
    client.force_login(_module_writer(f"unmatched-bay-scope-{bay_view}", bay_scope=bay_scope))

    html = render(client, device)

    assert holder.get_absolute_url() in html
    assert (HIDDEN_SOURCE_BAY in html) is (bay_view == "covers")
    assert (RESTRICTED_BAY_LABEL in html) is (bay_view == "misses")
    assert holder.module_bay.get_absolute_url() not in html


HIDDEN_TYPE = "Scoped NIM Type"


def _nim_bay(device, entities):
    from dcim.models import ModuleBay

    return ModuleBay.objects.get(device=device, name=_bay_name(entities, REAL_NIM))


def _all_but(model, *hidden):
    """Return a constraint that covers every object of *model* except *hidden*."""
    return {"pk__in": list(model.objects.exclude(pk__in=[obj.pk for obj in hidden]).values_list("pk", flat=True))}


def _posted_values(html, name):
    return {form["fields"].get(name) for form in module_tab_forms(html).forms}


@pytest.mark.parametrize("scope", ["covers", "misses"])
@pytest.mark.parametrize("hidden", ["bay", "type"])
def test_the_table_names_links_and_posts_the_matched_bay_and_type_only_with_view_on_them(client, c8300, hidden, scope):
    """The bay match and the type match read every object; the table names, links and posts only viewable ones."""
    from dcim.models import ModuleBay, ModuleType

    from netbox_librenms_plugin.models import ModuleTypeMapping
    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_BAY_LABEL, RESTRICTED_TYPE_LABEL

    device, entities = c8300
    # The NetBox model differs from the LibreNMS model, so only the type match puts it on the page.
    module_type = ModuleType.objects.get(model=_nim(entities)[0])
    ModuleType.objects.filter(pk=module_type.pk).update(model=HIDDEN_TYPE)
    ModuleTypeMapping.objects.create(librenms_model=_nim(entities)[0], netbox_module_type=module_type)
    if hidden == "bay":
        obj, model, label, field = _nim_bay(device, entities), ModuleBay, RESTRICTED_BAY_LABEL, "module_bay_id"
    else:
        obj, model, label, field = module_type, ModuleType, RESTRICTED_TYPE_LABEL, "module_type_id"
    name = obj.name if hidden == "bay" else HIDDEN_TYPE
    constraint = None if scope == "covers" else _all_but(model, obj)
    client.force_login(_module_writer(f"table-{hidden}-{scope}", **{f"{hidden}_scope": constraint}))

    html = render(client, device)

    assert (name in html) is (scope == "covers")
    assert (obj.get_absolute_url() in html) is (scope == "covers")
    assert (str(obj.pk) in _posted_values(html, field)) is (scope == "covers")
    assert (label in html) is (scope == "misses")
    if hidden == "bay":
        from netbox_librenms_plugin.module_grants import ACTION_INSTALL_SELECTED, read_module_grant

        _action, fields = rendered_module_form(html, "install-selected")
        manifest = read_module_grant(
            fields["inventory_binding"], action=ACTION_INSTALL_SELECTED, page_device_id=device.pk, server_key=SERVER_KEY
        )
        # The selection manifest is readable base64 JSON, so it signs only the bays that the user may see.
        assert (obj.pk in {placement.bay_id for placement in manifest.placements.values()}) is (scope == "covers")


@pytest.mark.parametrize("hidden", ["none", "bay", "type"])
def test_the_dialog_names_and_links_the_bay_and_the_types_only_with_view_on_them(client, c8300, hidden):
    """The dialog names the bay and type of the installed module and the types that Replace deletes."""
    from dcim.models import Module, ModuleBay, ModuleType

    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_BAY_LABEL, RESTRICTED_TYPE_LABEL

    device, entities = c8300
    holder = _holder_in_a_named_bay(device, entities, installed=True)
    bay = _nim_bay(device, entities)
    installed = Module.objects.get(module_bay=bay)
    types = [installed.module_type, holder.module_type]
    client.force_login(
        _module_writer(
            f"dialog-scope-{hidden}",
            bay_scope=_all_but(ModuleBay, bay) if hidden == "bay" else None,
            type_scope=_all_but(ModuleType, *types) if hidden == "type" else None,
        )
    )

    html = _preview_html(client, device)

    assert len(_replace_forms(html)) == 1
    assert (bay.name in html) is (hidden != "bay")
    assert (RESTRICTED_BAY_LABEL in html) is (hidden == "bay")
    assert [module_type.model in html for module_type in types] == [hidden != "type"] * 2
    assert (installed.module_type.get_absolute_url() in html) is (hidden != "type")
    assert (RESTRICTED_TYPE_LABEL in html) is (hidden == "type")


@pytest.mark.parametrize("bay_view", ["covers", "misses", "change-only"])
def test_the_dialog_offers_move_only_into_a_bay_that_the_user_may_view(client, c8300, bay_view):
    """The Move form of the dialog posts the destination bay pk, so a bay that the user cannot view gets no Move."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder = _holder_in_a_named_bay(device, entities, installed=True)
    bay = _nim_bay(device, entities)
    bay_scope = None if bay_view == "covers" else _all_but(ModuleBay, bay)
    user = _module_writer(f"dialog-move-bay-{bay_view}", bay_scope=bay_scope)
    if bay_view == "change-only":
        from netbox_librenms_plugin.tests.view_test_helpers import grant

        # The Move writer reads the bay through the view scope, so a change grant on it is not enough.
        user = grant(user, "change", ModuleBay)
    client.force_login(user)

    html = _preview_html(client, device)

    expected = [(str(holder.pk), str(bay.pk))] if bay_view == "covers" else []
    assert [(form["fields"]["conflict_module_id"], form["fields"]["target_bay_id"]) for form in _move_forms(html)] == (
        expected
    )
    assert (str(bay.pk) in _posted_values(html, "target_bay_id")) is (bay_view == "covers")


def _module_ids(html):
    """Return the module pks that the forms post and the hx-get controls send."""
    tab = module_tab_forms(html)
    linked = {parse_qs(urlsplit(link["hx-get"]).query).get("module_id", [None])[0] for link in tab.links}
    return ({form["fields"].get("module_id") for form in tab.forms} | linked) - {None}


@pytest.mark.parametrize("module_view", ["covers", "misses"])
@pytest.mark.parametrize("mismatch", ["type", "serial"])
def test_the_table_sends_the_installed_module_pk_only_with_view_on_that_module(client, c8300, mismatch, module_view):
    """The comparison and the serial controls send the installed module pk; each needs view or change on it."""
    from dcim.models import Module

    device, entities = c8300
    model = entities[SERVICE_MODULE if mismatch == "type" else REAL_NIM]["entPhysicalModelName"]
    installed = install_module(device, _bay_name(entities, REAL_NIM), model, "OLD")
    scope = None if module_view == "covers" else _all_but(Module, installed)
    client.force_login(_module_writer(f"installed-view-{mismatch}-{module_view}", view_scope=scope, change_scope=scope))

    html = render(client, device)

    comparisons = [link for link in module_tab_forms(html).links if "module-mismatch-preview" in link["hx-get"]]
    assert bool(comparisons) is (module_view == "covers")
    assert (str(installed.pk) in _module_ids(html)) is (module_view == "covers")


@pytest.mark.parametrize("hidden", ["none", "bay", "type", "bay-change", "type-change"])
def test_the_table_offers_a_fix_a_carrier_and_a_bay_suggestion_only_with_view_on_the_bay_and_type(rf, hidden):
    """The Fix Model badge, the carrier install and the type mapping text name a bay or a type and post its pk."""
    from dcim.models import ModuleBay, ModuleBayTemplate, ModuleType

    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type_with_bays
    from netbox_librenms_plugin.tests.view_test_helpers import grant
    from netbox_librenms_plugin.views.base.modules_view import WriteScope
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    device = make_device_with_module_bays("display-scope", ["Scoped Carrier Slot"])
    bay = ModuleBay.objects.get(device=device)
    module_type = make_module_type_with_bays("SCOPED-CARRIER")
    view = DeviceModuleTableView()
    view.request = rf.get("/")
    user = _module_writer(
        f"display-scope-{hidden}",
        bay_scope=_all_but(ModuleBay, bay) if hidden.startswith("bay") else None,
        type_scope=_all_but(ModuleType, module_type) if hidden.startswith("type") else None,
    )
    # A change grant shows a bay or a type, but the Move and Install writers read only the view scope.
    if hidden.endswith("-change"):
        user = grant(user, "change", ModuleBay if hidden.startswith("bay") else ModuleType)
    # Without the target pk, this grant makes the badge a link to the type URL.
    view.request.user = grant(user, "add", ModuleBayTemplate)
    view._active_server_key = "default"
    item = {"entPhysicalModelName": "LIBRENMS-PID", "entPhysicalDescr": "A card"}
    type_url = module_type.get_absolute_url()
    rows = [
        {"module_bay_id": bay.pk, "model": "LIBRENMS-PID", "description": "A card", "can_move_from": True},
        {
            "status": "Installed",
            "model_incomplete": True,
            "model_incomplete_target_pk": module_type.pk,
            "model_incomplete_name": str(module_type),
            "model_incomplete_url": type_url,
        },
        {"carrier_install_options": [{"bay_id": bay.pk, "module_type_id": module_type.pk}]},
    ]
    rows[0]["type_suggestion"] = DeviceModuleTableView._suggest_type_mapping(item, bay)

    shown = view._module_display(rows)
    writable = WriteScope(view, rows)
    view._decide_installs(rows, writable)
    view._show_viewable_objects(rows, shown, writable)

    assert (bay.name in rows[0]["type_suggestion"]["description"]) is (hidden != "bay")
    assert rows[0]["can_move_from"] is not hidden.startswith("bay")
    assert ("carrier_install_options" in rows[2]) is (hidden == "none")
    cell = str(view.get_table(rows, device).rows[1].get_cell("status"))
    fix_model = [link["hx-get"] for link in module_tab_forms(cell).links if link["action"] == "fix-model"]
    if hidden == "type":
        assert 'data-action="fix-model"' not in cell
        assert module_type.model not in cell
        assert type_url not in cell
    else:
        assert module_type.model in cell
        assert parse_qs(urlsplit(*fix_model).query)["target_pk"] == [str(module_type.pk)]


def _messages_after(client, device, entities, action, hidden):
    """Log in with *hidden* withheld, post *action*, and return the messages with the bays and types they name."""
    from dcim.models import Module, ModuleBay, ModuleType

    bay = _nim_bay(device, entities)
    if action in ("replace", "move"):
        holder = _holder_in_a_named_bay(device, entities, installed=True)
        types = [Module.objects.get(module_bay=bay).module_type, holder.module_type]
    else:
        if action == "interface":
            _adoptable_nim(device, entities)
        else:
            install_module(device, bay.name, *_nim(entities, "OLD"))
        types = [ModuleType.objects.get(model=_nim(entities)[0])]
    client.force_login(
        _module_writer(
            f"message-scope-{action}-{hidden}",
            bay_scope=_all_but(ModuleBay, bay) if hidden == "bay" else None,
            type_scope=_all_but(ModuleType, *types) if hidden == "type" else None,
        )
    )
    if action == "move":
        form = _previewed_move_form(client, device)
    elif action == "replace":
        form = _previewed_replace_form(client, device)
    else:
        form = rendered_module_form(render(client, device), f"update-module-{action}", REAL_NIM)
    return " ".join(messages_of(post(client, *form))), bay, types


@pytest.mark.parametrize(
    ("action", "hidden"),
    [(action, hidden) for action in ("replace", "serial", "interface") for hidden in ("none", "bay", "type")]
    + [("move", "none"), ("move", "type")],
)
def test_the_write_messages_name_the_bay_and_the_types_only_with_view_on_them(client, c8300, action, hidden):
    """Replace, Move, the serial update and Update Interface report the bay and the types; each needs view on it."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_BAY_LABEL, RESTRICTED_TYPE_LABEL

    if action == "move" and not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300

    texts, bay, types = _messages_after(client, device, entities, action, hidden)

    assert [module_type.model in texts for module_type in types] == [hidden != "type"] * len(types)
    assert (RESTRICTED_TYPE_LABEL in texts) is (hidden == "type")
    # Move fills a bay that the user may view; the source bay has its own test.
    assert (bay.name in texts) is (hidden != "bay")
    assert (RESTRICTED_BAY_LABEL in texts) is (hidden == "bay")


def test_replace_refuses_a_holder_whose_device_the_user_can_no_longer_view(client, c8300):
    from dcim.models import Module
    from users.models import ObjectPermission

    from netbox_librenms_plugin.views.sync.modules import REPLACE_HOLDER_UNAVAILABLE

    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    user = _module_writer("replace-hidden-device")
    client.force_login(user)
    form = _previewed_replace_form(client, device)
    assert form[1]["conflict_module_id"] == str(holder.pk)
    ObjectPermission.objects.filter(name__startswith="replace-hidden-device-view-device").update(
        constraints={"pk": device.pk}
    )
    before = written_state(device)

    response = post(client, *form)

    texts = messages_of(response)
    assert REPLACE_HOLDER_UNAVAILABLE.format(serial=_nim(entities)[1]) in texts
    assert holder.device.name not in " ".join(texts)
    assert written_state(device) == before
    kept = {holder.pk, installed.pk, child.pk}
    assert set(Module.objects.filter(pk__in=kept).values_list("pk", flat=True)) == kept


@pytest.mark.parametrize(
    "remote_view, holder_view",
    [(False, True), (True, True), (True, False)],
    ids=["remote-change-only", "remote-view", "holder-not-viewable"],
)
def test_replace_deletes_a_holder_only_on_a_device_in_the_view_scope(client, c8300, remote_view, holder_view):
    """Replace deletes a holder only on a Device the user views, and only a holder in the Module view scope."""
    from core.models import ObjectType
    from dcim.models import Device, Module
    from users.models import ObjectPermission

    from netbox_librenms_plugin.tests.view_test_helpers import grant
    from netbox_librenms_plugin.views.sync.modules import REPLACE_HOLDER_UNAVAILABLE

    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    name = f"replace-remote-{'view' if remote_view else 'change'}-{holder_view}"
    client.force_login(grant(_module_writer(name), "change", Device, constraints={"pk": holder.device_id}))
    form = _previewed_replace_form(client, device)
    assert form[1]["conflict_module_id"] == str(holder.pk)
    if not remote_view:
        ObjectPermission.objects.filter(name__startswith=f"{name}-view-device").update(constraints={"pk": device.pk})
    if not holder_view:
        ObjectPermission.objects.filter(
            users__username=name, actions=["view"], object_types=ObjectType.objects.get_for_model(Module)
        ).update(constraints=_all_but(Module, holder))
    removed = remote_view and holder_view
    before = written_state(device)

    response = post(client, *form)

    texts = messages_of(response)
    assert (REPLACE_HOLDER_UNAVAILABLE.format(serial=_nim(entities)[1]) in texts) is (not removed)
    assert (written_state(device) == before) is (not removed)
    assert set(Module.objects.filter(pk__in=[holder.pk, child.pk]).values_list("pk", flat=True)) == (
        set() if removed else {holder.pk, child.pk}
    )


@pytest.mark.parametrize(
    "remote_view, remote_change, holder_view",
    [(False, True, True), (True, True, True), (True, True, False), (False, False, True)],
    ids=["remote-change-only", "remote-view", "holder-not-viewable", "remote-hidden"],
)
def test_the_preview_offers_replace_only_for_a_holder_on_a_device_in_the_view_scope(
    client, c8300, remote_view, remote_change, holder_view
):
    """The dialog offers no Replace that its writer refuses: a Device change grant alone does not authorize it."""
    from dcim.models import Device, Module

    from netbox_librenms_plugin.tests.view_test_helpers import grant

    device, entities = c8300
    holder, _installed, _child = _remote_holder_with_child(device, entities, "holder")
    device_scope = {"pk__in": [device.pk, holder.device_id] if remote_view else [device.pk]}
    module_scope = None if holder_view else _all_but(Module, holder)
    user = _module_writer(
        f"replace-offer-remote-{remote_view}-{remote_change}-{holder_view}",
        device_scope=device_scope,
        view_scope=module_scope,
    )
    if remote_change:
        user = grant(user, "change", Device, constraints={"pk": holder.device_id})
    client.force_login(user)

    html = _preview_html(client, device)

    assert len(_replace_forms(html)) == (remote_view and holder_view)
    # A view or change grant on the remote device shows its name; Replace still needs the view grant.
    assert (holder.device.name in html) is (remote_view or remote_change)


def _previewed_move_form(client, device):
    forms = _move_forms(_preview_html(client, device))
    assert len(forms) == 1, forms
    return forms[0]["action"], dict(forms[0]["fields"])


def test_move_refuses_an_occupant_tree_with_a_module_outside_the_delete_scope(client, c8300):
    """Move deletes the occupant of the destination bay and the modules below it, so the scope must cover them."""
    from dcim.models import Module
    from users.models import ObjectPermission

    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import MOVE_REMOVAL_OUTSIDE_DELETE_SCOPE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "installed")
    roots = ["OLD", _nim(entities)[1]]
    client.force_login(_module_writer("move-delete-scope", delete_scope={"serial__in": [*roots, child.serial]}))
    form = _previewed_move_form(client, device)
    assert (form[1]["conflict_module_id"], form[1]["module_id"]) == (str(holder.pk), str(installed.pk))
    # The scope now misses the child below the occupant.
    ObjectPermission.objects.filter(name="move-delete-scope-module-delete").update(constraints={"serial__in": roots})
    assert _move_forms(_preview_html(client, device)) == []
    before = written_state(device)

    response = post(client, *form)

    assert MOVE_REMOVAL_OUTSIDE_DELETE_SCOPE in messages_of(response)
    assert written_state(device) == before
    kept = {holder.pk: holder.module_bay_id, installed.pk: installed.module_bay_id, child.pk: child.module_bay_id}
    assert dict(Module.objects.filter(pk__in=kept).values_list("pk", "module_bay_id")) == kept


def test_move_refuses_an_occupant_tree_changed_after_its_preview(ui, c8300):
    """The preview showed the occupant that Move deletes; a child added below it since must not be deleted."""
    from dcim.models import Module, ModuleBay

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "holder")
    Module.objects.filter(pk=child.pk).delete()
    form = _previewed_move_form(ui, device)
    assert (form[1]["conflict_module_id"], form[1]["module_id"]) == (str(holder.pk), str(installed.pk))
    ModuleBay.objects.create(device=device, module=installed, name="Added child")
    added = install_in_bay(device, "Added child", "TREE-CHILD", serial="TREE-CHILD-2", parent_module=installed)
    before = written_state(device)

    response = post(ui, *form)

    assert MOVE_STALE in messages_of(response)
    assert written_state(device) == before
    kept = {holder.pk: holder.module_bay_id, installed.pk: installed.module_bay_id, added.pk: added.module_bay_id}
    assert dict(Module.objects.filter(pk__in=kept).values_list("pk", "module_bay_id")) == kept


def test_move_refuses_an_occupant_whose_child_changed_type_after_its_preview(ui, c8300):
    """The dialog named the types that Move deletes; a child that keeps its pk and serial but changes type refuses."""
    from dcim.models import Module

    from netbox_librenms_plugin.tests.conftest import make_module_type_with_bays
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, "installed")
    form = _previewed_move_form(ui, device)
    assert (form[1]["conflict_module_id"], form[1]["module_id"]) == (str(holder.pk), str(installed.pk))
    Module.objects.filter(pk=child.pk).update(module_type=make_module_type_with_bays("TREE-CHILD-OTHER"))
    before = written_state(device)

    response = post(ui, *form)

    assert MOVE_STALE in messages_of(response)
    assert written_state(device) == before
    kept = {holder.pk: holder.module_bay_id, installed.pk: installed.module_bay_id, child.pk: child.module_bay_id}
    assert dict(Module.objects.filter(pk__in=kept).values_list("pk", "module_bay_id")) == kept


@pytest.mark.parametrize("parent", ["holder", "installed"])
def test_replace_refuses_a_removal_tree_whose_child_changed_type_after_its_preview(ui, c8300, parent):
    """The dialog named the types that Replace deletes; a child that keeps its pk and serial but changes type refuses."""
    from dcim.models import Module

    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.tests.conftest import make_module_type_with_bays

    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, parent)
    form = _previewed_replace_form(ui, device)
    assert form[1]["conflict_module_id"] == str(holder.pk)
    Module.objects.filter(pk=child.pk).update(module_type=make_module_type_with_bays("TREE-CHILD-OTHER"))
    before = written_state(device)

    response = post(ui, *form)

    assert GrantRefusal.STALE.message in messages_of(response)
    assert written_state(device) == before
    kept = {holder.pk, installed.pk, child.pk}
    assert set(Module.objects.filter(pk__in=kept).values_list("pk", flat=True)) == kept


@pytest.mark.parametrize("parent", ["holder", "installed"])
def test_replace_refuses_a_removal_tree_with_a_module_outside_the_delete_scope(client, c8300, parent):
    """A scope that covers both trees offers Replace; one that misses a child offers none and refuses the POST."""
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
    from users.models import ObjectPermission

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.sync.modules import REMOVAL_OUTSIDE_DELETE_SCOPE

    device, entities = c8300
    holder, installed, child = _remote_holder_with_child(device, entities, parent)
    perms = [("view", Device), ("view", ModuleBay), ("view", ModuleType), ("view", Module)]
    perms += [("add", Module), ("change", Module)]
    perms += [("add", Interface), ("change", Interface), ("delete", Interface)]
    user = make_user_with_perms("replace-delete-scope", perms)
    roots = ["OLD", _nim(entities)[1]]
    user = grant(user, "delete", Module, constraints={"serial__in": [*roots, child.serial]}, name="scoped-delete")
    client.force_login(user)
    html = _preview_html(client, device)
    form = rendered_module_form(html, "replace-module", REAL_NIM)
    assert form[1]["conflict_module_id"] == str(holder.pk)
    # The conflict alert says that Replace also removes the holder only while the dialog offers Replace.
    assert "data-replace-also-removes" in html
    # The scope now misses the child below one of the removal roots.
    ObjectPermission.objects.filter(name="scoped-delete").update(constraints={"serial__in": roots})
    html = _preview_html(client, device)
    assert _replace_forms(html) == []
    assert "data-replace-also-removes" not in html
    before = written_state(device)

    response = post(client, *form)

    assert REMOVAL_OUTSIDE_DELETE_SCOPE in messages_of(response)
    assert written_state(device) == before
    kept = {holder.pk, installed.pk, child.pk}
    assert set(Module.objects.filter(pk__in=kept).values_list("pk", flat=True)) == kept


@pytest.mark.parametrize("surface", ["table", "dialog"])
def test_no_serial_update_is_offered_for_a_module_outside_the_change_scope(client, c8300, surface):
    """The writer reads the installed module in its change scope, so a module outside it gets no Update Serial."""
    from dcim.models import Device, Module, ModuleBay, ModuleType
    from users.models import ObjectPermission

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import MODULE_ACTION_NOT_PERMITTED

    device, entities = c8300
    install_module(device, _bay_name(entities, REAL_NIM), *_nim(entities, "OLD"))
    # The Move grants keep the dialog on the page when the serial update leaves the change scope.
    perms = [("view", Device), ("view", ModuleBay), ("view", ModuleType), ("view", Module), ("delete", Module)]
    user = make_user_with_perms("serial-change-scope", perms)
    client.force_login(grant(user, "change", Module, constraints={"serial": "OLD"}, name="scoped-change"))

    def rendered():
        return render(client, device) if surface == "table" else _preview_html(client, device)

    def serial_forms(html):
        return [form for form in module_tab_forms(html).forms if "update-module-serial" in form["action"]]

    assert len(serial_forms(rendered())) == 1
    ObjectPermission.objects.filter(name="scoped-change").update(constraints={"serial": "OTHER"})
    html = rendered()
    assert serial_forms(html) == []
    if surface == "dialog":
        # The serial alert gives the reason; the Replace alert can show the same text for its own permissions.
        alert = re.search(r"data-serial-refusal>(.*?)</div>\s*</div>", html, re.S)
        assert alert is not None
        assert MODULE_ACTION_NOT_PERMITTED in alert.group(1)


@pytest.mark.parametrize("mismatch", ["serial", "type"])
def test_the_serial_update_permission_alone_offers_the_dialog_only_with_a_serial_update(client, c8300, mismatch):
    """Without Replace and Move, the dialog has an action only for a row that the serial update writes."""
    from dcim.models import Device, Module, ModuleBay, ModuleType

    from netbox_librenms_plugin.tests.conftest import make_module_type_with_bays
    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    device, entities = c8300
    model, _serial = _nim(entities)
    if mismatch == "type":
        model = make_module_type_with_bays("SERIAL-ONLY-OTHER-TYPE").model
    install_module(device, _bay_name(entities, REAL_NIM), model, "OLD")
    perms = [("view", Device), ("view", ModuleBay), ("view", ModuleType), ("view", Module), ("change", Module)]
    client.force_login(make_user_with_perms(f"serial-only-{mismatch}", perms))

    controls = re.findall(r'data-action="replace"', render(client, device))

    assert len(controls) == (1 if mismatch == "serial" else 0)


def test_the_dialog_offers_no_replace_for_a_module_outside_the_change_scope(client, c8300):
    """The Replace POST reads the installed module in its change scope, so the dialog offers it only in that scope."""
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
    from users.models import ObjectPermission

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import MODULE_ACTION_NOT_PERMITTED

    device, entities = c8300
    holder, _installed, child = _remote_holder_with_child(device, entities, "holder")
    perms = [("view", Device), ("view", ModuleBay), ("view", ModuleType), ("view", Module)]
    perms += [("add", Module), ("delete", Module)]
    perms += [("add", Interface), ("change", Interface), ("delete", Interface)]
    user = make_user_with_perms("replace-change-scope", perms)
    others = [holder.serial, child.serial]
    client.force_login(grant(user, "change", Module, constraints={"serial__in": ["OLD", *others]}, name="scoped"))
    assert len(_replace_forms(_preview_html(client, device))) == 1
    ObjectPermission.objects.filter(name="scoped").update(constraints={"serial__in": others})

    html = _preview_html(client, device)

    assert _replace_forms(html) == []
    assert MODULE_ACTION_NOT_PERMITTED in html


@pytest.mark.parametrize("action", ["update-interface", "review-interface-types", "replace"])
def test_the_table_offers_a_module_action_only_for_a_module_in_the_view_scope(client, c8300, action):
    """The interface writers and the comparison dialog read the module in its view scope, not by a change grant."""
    from dcim.models import Interface, InterfaceTemplate, ModuleType
    from users.models import ObjectPermission

    device, entities = c8300
    model, serial = _nim(entities)
    if action == "update-interface":
        _adoptable_nim(device, entities)
    elif action == "replace":
        # A stored serial that differs from LibreNMS offers the comparison dialog.
        serial = "OLD"
        install_module(device, entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"], model, serial)
    else:
        InterfaceTemplate.objects.create(
            module_type=ModuleType.objects.get(model=model), name="grant-uplink", type="1000base-t"
        )
        module = install_module(
            device, entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"], model, serial
        )
        Interface.objects.filter(module=module, name="grant-uplink").update(type="10gbase-x-sfpp")
    name = f"{action}-view-scope"
    from netbox_librenms_plugin.tests.view_test_helpers import grant

    client.force_login(grant(_module_writer(name, view_scope={"serial__in": [serial]}), "view", Interface))

    def controls():
        return re.findall(rf'data-action="{action}"', render(client, device))

    assert len(controls()) == 1
    # The change grant keeps the module pk on the page, but the view grant now covers only other modules.
    scoped = ObjectPermission.objects.filter(name__regex=rf"^{name}-view-module-\d+$")
    assert scoped.update(constraints={"serial__in": ["OTHER"]}) == 1

    assert controls() == []


def test_the_table_offers_the_vc_report_only_for_a_module_in_the_view_scope(client, vc_grants):
    """The VC report reads the module in its view scope, so a change grant alone gives no Report VC issue."""
    from dcim.models import InterfaceTemplate, ModuleType
    from users.models import ObjectPermission

    page, _member = vc_grants()
    # A template name without a member position is what the VC naming report is for.
    InterfaceTemplate.objects.create(module_type=ModuleType.objects.get(model="GR-CARD"), name="mgmt", type="other")
    install_module(page, "Card Slot", "GR-CARD", "SN-CARD")
    name = "vc-report-view-scope"
    client.force_login(_module_writer(name, view_scope={"serial__in": ["SN-CARD"]}))

    def controls():
        return re.findall(r'data-action="report-vc-issue"', render(client, page))

    assert len(controls()) == 1
    # The change grant keeps the module pk on the page, but the view grant now covers only other modules.
    scoped = ObjectPermission.objects.filter(name__regex=rf"^{name}-view-module-\d+$")
    assert scoped.update(constraints={"serial__in": ["OTHER"]}) == 1

    assert controls() == []


def test_the_replace_grant_tokens_are_keyed_by_the_server_secret(client, settings, c8300):
    """The client can read a signed grant, so a token of module pks must not be computable from pks alone."""
    from django.core import signing

    from netbox_librenms_plugin.module_grants import _SALT
    from netbox_librenms_plugin.tests.conftest import make_superuser

    device, entities = c8300
    _remote_holder_with_child(device, entities, "holder")
    user = make_superuser("module-grants-keyed")
    targets = []
    for secret in ("first-test-secret-" * 4, "second-test-secret-" * 4):
        settings.SECRET_KEY = secret
        client.force_login(user)
        _action, fields = _previewed_replace_form(client, device)
        targets.append(signing.loads(fields["inventory_binding"], salt=_SALT)["action_target"])

    for name in ("serial_holder_token", "removal_trees_token"):
        assert targets[0][name] != targets[1][name], name


@pytest.mark.parametrize("depth", ["direct", "deep"])
def test_move_refuses_a_module_into_a_bay_of_its_own_subtree(ui, c8300, depth):
    """The holder owns the destination bay directly or through a child; the move refuses before any write."""
    from dcim.models import Module, ModuleBay
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
    from netbox_librenms_plugin.views.base.modules_view import MOVE_INTO_OWN_SUBTREE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder = _tagged_holder(device, entities, owns_destination=False)
    owner = holder
    if depth == "deep":
        ModuleBay.objects.create(device=device, module=holder, name="Mid bay")
        owner = install_in_bay(device, "Mid bay", "MID-CARD", serial="MID-1", parent_module=holder)
    _own_the_nim_bay(device, entities, owner)
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    before = written_state(device)

    response = post(
        ui,
        reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk]),
        {
            "server_key": SERVER_KEY,
            "selected_device_id": str(device.pk),
            "module_id": str(installed.pk),
            "conflict_module_id": str(holder.pk),
            "target_bay_id": str(installed.module_bay_id),
            **move_offer_fields(installed, holder, server_key=SERVER_KEY),
        },
    )

    assert MOVE_INTO_OWN_SUBTREE in messages_of(response)
    assert written_state(device) == before
    assert Module.objects.filter(pk=installed.pk).exists()


def test_the_table_offers_move_only_for_a_tree_without_duplicate_destination_identities(ui, c8300):
    """One holder's tree holds one identity twice, so its Move refuses; the other row keeps its Move offer."""
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    first = make_device_with_module_bays("duplicate-tree-holder", ["Slot 1"])
    duplicate = install_in_bay(first, "Slot 1", "DUP-CARD", serial=_nim(entities)[1], child_bays=["C1", "C2"])
    for bay in ("C1", "C2"):
        install_in_bay(first, bay, "DUP-CHILD", serial="DUP-CHILD-1", parent_module=duplicate)
    second = make_device_with_module_bays("valid-tree-holder", ["Slot 1"])
    valid = install_in_bay(second, "Slot 1", "VALID-CARD", serial=entities[SERVICE_MODULE]["entPhysicalSerialNum"])

    holders = [form["fields"].get("conflict_module_id") for form in _move_forms(render(ui, device))]

    assert holders == [str(valid.pk)]


@pytest.mark.parametrize(("sibling_serial", "offered"), [("S/N ABC123", False), ("OTHER123", True)])
@pytest.mark.parametrize("where", ["dialog", "table"])
def test_move_is_not_offered_beside_a_legacy_holder_on_the_destination(
    ui, settings, librenms_server, where, sibling_serial, offered
):
    """An earlier release stored "S/N S/N ABC123" as "S/N ABC123"; the Move POST refuses beside such a row."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import configure_librenms_servers
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )
    recording = _recording()
    entities = _entities(recording)
    entities[REAL_NIM]["entPhysicalSerialNum"] = "S/N S/N ABC123"
    librenms_server.load_recording(recording)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": librenms_server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    device = c8300_device("c8300-legacy-sibling", recording, SERVER_KEY)
    contrib_rule(MODEL_RULE)
    remote = make_device_with_module_bays("legacy-sibling-holder", ["Slot 1"])
    holder = install_in_bay(remote, "Slot 1", "LEGACY-CARD", serial="S/N S/N ABC123")
    service_model = entities[SERVICE_MODULE]["entPhysicalModelName"]
    install_module(device, _bay_name(entities, SERVICE_MODULE), service_model, sibling_serial)
    if where == "dialog":
        installed = install_module(device, _bay_name(entities, REAL_NIM), service_model, "OLD")
        html = _preview_html(ui, device)
    else:
        installed = None
        html = render(ui, device)

    holders = [form["fields"].get("conflict_module_id") for form in _move_forms(html)]

    assert holders == ([str(holder.pk)] if offered else [])
    if not offered:
        # The offer and the Move POST run one check, so a scripted Move refuses too.
        from django.urls import reverse

        from netbox_librenms_plugin.serial_identity import RELOCATION_HELD
        from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields

        fields = {"server_key": SERVER_KEY, "selected_device_id": str(device.pk), "conflict_module_id": str(holder.pk)}
        if installed is None:
            target_bay_id = ModuleBay.objects.get(device=device, name=_bay_name(entities, REAL_NIM)).pk
            fields.update(
                target_bay_id=str(target_bay_id),
                **move_offer_fields(None, holder, target_bay_id, incoming="S/N S/N ABC123", server_key=SERVER_KEY),
            )
        else:
            fields.update(
                target_bay_id=str(installed.module_bay_id),
                module_id=str(installed.pk),
                **move_offer_fields(installed, holder, incoming="S/N S/N ABC123", server_key=SERVER_KEY),
            )
        before = written_state(device)
        response = post(ui, reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk]), fields)
        assert messages_of(response) == [RELOCATION_HELD]
        assert written_state(device) == before


@pytest.mark.parametrize("module_view", [True, False], ids=["module-view", "no-module-view"])
def test_the_table_offers_the_comparison_dialog_only_to_a_user_who_may_open_it(client, c8300, module_view):
    """Update Serial Only needs no Module view, but the dialog that offers it does."""
    from dcim.models import Device, Module

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import module_serial_permissions

    device, entities = c8300
    install_module(device, _bay_name(entities, REAL_NIM), entities[REAL_NIM]["entPhysicalModelName"], "OLD12345")
    user = make_user_with_perms(f"comparison-view-{module_view}", [("view", Device)])
    for action, model in {*module_serial_permissions(), *([("view", Module)] if module_view else [])}:
        user = grant(user, action, model)
    client.force_login(user)

    html = render(client, device)

    links = [link for link in module_tab_forms(html).links if "module-mismatch-preview" in link.get("hx-get", "")]
    assert bool(links) is module_view
    for link in links:
        assert client.get(link["hx-get"], HTTP_HX_REQUEST="true").status_code == 200


def test_a_user_who_may_only_move_gets_the_dialog_and_its_move(client, c8300):
    """The comparison dialog is the only Move into an occupied bay, so the Move permissions alone open it."""
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import MODULE_ACTION_NOT_PERMITTED, move_permissions

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder = _tagged_holder(device, entities, owns_destination=False)
    install_module(device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD")
    client.force_login(_user_with_permissions("move-only-dialog", move_permissions()))

    html = _preview_html(client, device)

    assert [form["fields"].get("conflict_module_id") for form in _move_forms(html)] == [str(holder.pk)]
    assert _replace_forms(html) == []
    assert [form for form in module_tab_forms(html).forms if "update-module-serial" in form["action"]] == []
    assert MODULE_ACTION_NOT_PERMITTED in html


def test_an_open_move_form_refuses_when_the_destination_rules_no_longer_match_the_serial(ui, c8300):
    """The dialog compared the LibreNMS serial with "TAG <serial>" under a rule that is gone when the form posts."""
    from dcim.models import Module

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder = _tagged_holder(device, entities, owns_destination=False)
    holder_bay_id = holder.module_bay_id
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    (form,) = _move_forms(_preview_html(ui, device))
    NormalizationRule.objects.filter(match_pattern=r"^TAG (.+)$").delete()

    response = post(ui, form["action"], form["fields"])

    # The grant signs the policy that the dialog compared under, so the rule change refuses the open form.
    assert messages_of(response) == [GrantRefusal.POLICY.message]
    assert Module.objects.filter(pk=installed.pk).exists()
    holder.refresh_from_db()
    assert holder.module_bay_id == holder_bay_id


def test_an_open_move_form_refuses_with_the_rule_error_when_a_rule_breaks(ui, c8300):
    """A bay mapping that stops working after the dialog rendered names a rule to fix, not a change to refresh."""
    from dcim.models import Module

    from netbox_librenms_plugin.models import ModuleBayMapping
    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    holder = _tagged_holder(device, entities, owns_destination=False)
    holder_bay_id = holder.module_bay_id
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    (form,) = _move_forms(_preview_html(ui, device))
    # bulk_create skips clean(), so the stored regex does not compile, as old data or an import can leave it.
    ModuleBayMapping.objects.bulk_create(
        [ModuleBayMapping(librenms_name="(", librenms_class="", netbox_bay_name="Slot 9", is_regex=True)]
    )

    response = post(ui, form["action"], form["fields"])

    assert messages_of(response) == [GrantRefusal.RULE_ERROR.message]
    assert Module.objects.filter(pk=installed.pk).exists()
    holder.refresh_from_db()
    assert holder.module_bay_id == holder_bay_id


def test_an_open_move_form_refuses_when_another_device_installs_its_serial(ui, c8300):
    """The dialog found the one holder of the serial; a second holder installed later is no policy change."""
    from dcim.models import Module

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay, make_device_with_module_bays
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    serial = _nim(entities)[1]
    holder = install_module(
        device, _bay_name(entities, SERVICE_MODULE), entities[SERVICE_MODULE]["entPhysicalModelName"], serial
    )
    holder_bay_id = holder.module_bay_id
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    (form,) = _move_forms(_preview_html(ui, device))
    other = make_device_with_module_bays("move-later-holder", ["Slot 1"])
    install_in_bay(other, "Slot 1", "MOVE-LATER-HOLDER-CARD", serial=serial)

    response = post(ui, form["action"], form["fields"])

    assert MOVE_STALE in messages_of(response)
    assert Module.objects.filter(pk=installed.pk).exists()
    holder.refresh_from_db()
    assert holder.module_bay_id == holder_bay_id


def test_an_open_move_form_refuses_when_a_rule_gives_its_serial_a_second_holder(ui, c8300):
    """The dialog found the one holder of the serial; a rule added later makes a "TAG <serial>" module hold it too."""
    from dcim.models import Module

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay, make_device_with_module_bays
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device, entities = c8300
    serial = _nim(entities)[1]
    holder = install_module(
        device, _bay_name(entities, SERVICE_MODULE), entities[SERVICE_MODULE]["entPhysicalModelName"], serial
    )
    holder_bay_id = holder.module_bay_id
    installed = install_module(
        device, _bay_name(entities, REAL_NIM), entities[SERVICE_MODULE]["entPhysicalModelName"], "OLD"
    )
    other = make_device_with_module_bays("move-second-holder", ["Slot 1"])
    install_in_bay(other, "Slot 1", "MOVE-SECOND-HOLDER-CARD", serial=f"TAG {serial}")
    (form,) = _move_forms(_preview_html(ui, device))
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=device.device_type.manufacturer
    )

    response = post(ui, form["action"], form["fields"])

    assert messages_of(response) == [GrantRefusal.POLICY.message]
    assert Module.objects.filter(pk=installed.pk).exists()
    holder.refresh_from_db()
    assert holder.module_bay_id == holder_bay_id


@pytest.mark.parametrize("token", [True, False], ids=["offer-token", "no-token"])
def test_a_move_without_the_offer_token_moves_nothing(ui, token):
    """Only the token ties the Move to the LibreNMS serial that the offer compared, so a post without it is refused."""
    from dcim.models import ModuleBay
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay, make_device_with_module_bays
    from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.sync.modules import MOVE_STALE

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device = make_device_with_module_bays("move-without-token", ["Slot 1", "Slot 2"])
    module = install_in_bay(device, "Slot 1", "MOVE-WITHOUT-TOKEN-CARD", serial="CARD54321")
    source_bay_id = module.module_bay_id
    target_bay = ModuleBay.objects.get(device=device, name="Slot 2")
    fields = move_offer_fields(None, module, target_bay.pk)
    if not token:
        del fields["move_token"]

    response = post(
        ui,
        reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk]),
        {
            "selected_device_id": str(device.pk),
            "conflict_module_id": str(module.pk),
            "target_bay_id": str(target_bay.pk),
            **fields,
        },
    )

    module.refresh_from_db()
    assert module.module_bay_id == (source_bay_id if not token else target_bay.pk)
    assert (MOVE_STALE in messages_of(response)) is (not token)


@pytest.mark.parametrize(
    ("stored", "incoming", "refusal"),
    [("12", "12", "MOVE_NO_IDENTITY"), ("CARD12345", "OTHER67890", "MOVE_SERIAL_DIFFERS")],
    ids=["no-identity", "other-hardware"],
)
def test_a_move_names_why_its_signed_serial_does_not_admit_the_module(ui, stored, incoming, refusal):
    """A serial without an identity and a serial of other hardware are two refusals with two texts."""
    from dcim.models import ModuleBay
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay, make_device_with_module_bays
    from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base import modules_view

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device = make_device_with_module_bays(f"move-identity-{refusal}", ["Slot 1", "Slot 2"])
    module = install_in_bay(device, "Slot 1", f"MOVE-IDENTITY-{refusal}-CARD", serial=stored)
    target_bay = ModuleBay.objects.get(device=device, name="Slot 2")

    response = post(
        ui,
        reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk]),
        {
            "selected_device_id": str(device.pk),
            "conflict_module_id": str(module.pk),
            "target_bay_id": str(target_bay.pk),
            **move_offer_fields(None, module, target_bay.pk, incoming=incoming),
        },
    )

    module.refresh_from_db()
    assert module.module_bay.name == "Slot 1"
    assert messages_of(response) == [getattr(modules_view, refusal)]


@pytest.mark.parametrize("serial", ["12", "CARD12345"], ids=["short", "identity"])
def test_a_move_on_one_device_requires_a_serial_with_an_identity(ui, serial):
    """The one Move identity predicate decides a Move inside one device too, as the offers decide it."""
    from dcim.models import ModuleBay
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay, make_device_with_module_bays
    from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
    from netbox_librenms_plugin.views.base.modules_view import MOVE_NO_IDENTITY

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    device = make_device_with_module_bays(f"move-one-device-{serial}", ["Slot 1", "Slot 2"])
    module = install_in_bay(device, "Slot 1", "MOVE-ONE-DEVICE-CARD", serial=serial)
    target_bay = ModuleBay.objects.get(device=device, name="Slot 2")

    # The scripted Move signs the stored serial as the compared one.
    response = post(
        ui,
        reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk]),
        {
            "selected_device_id": str(device.pk),
            "conflict_module_id": str(module.pk),
            "target_bay_id": str(target_bay.pk),
            **move_offer_fields(None, module, target_bay.pk),
        },
    )

    module.refresh_from_db()
    assert (module.module_bay_id == target_bay.pk) is (serial == "CARD12345")
    assert (MOVE_NO_IDENTITY in messages_of(response)) is (serial == "12")


@pytest.mark.parametrize(("reported_serial", "admitted"), [("TAG 12", False), ("TAG CARD123", True)])
def test_move_requires_a_serial_the_destination_admits(ui, settings, librenms_server, reported_serial, admitted):
    from dcim.models import ModuleBay
    from django.urls import reverse

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import (
        configure_librenms_servers,
        install_module as install_in_bay,
        make_device_with_module_bays,
    )
    from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    recording = _recording()
    entities = _entities(recording)
    entities[REAL_NIM]["entPhysicalSerialNum"] = reported_serial
    librenms_server.load_recording(recording)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": librenms_server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    device = c8300_device("c8300-move-serial", recording, SERVER_KEY)
    contrib_rule(MODEL_RULE)
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=device.device_type.manufacturer
    )
    source = make_device_with_module_bays("move-serial-holder", ["Slot 1"])
    holder = install_in_bay(source, "Slot 1", "MOVE-CARD", serial=reported_serial, child_bays=["Child"])
    child = install_in_bay(source, "Child", "MOVE-CHILD", serial="CHILD123", parent_module=holder)
    source_bay_id = holder.module_bay_id
    bay_name = entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"]
    target_bay = ModuleBay.objects.get(device=device, name=bay_name)
    url = reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk])
    forms = [form["fields"] for form in module_tab_forms(render(ui, device)).forms if form["action"] == url]
    # A scripted Move carries the offer's token, which signs the LibreNMS serial that it compared.
    fields = {
        "server_key": SERVER_KEY,
        "selected_device_id": str(device.pk),
        "conflict_module_id": str(holder.pk),
        "target_bay_id": str(target_bay.pk),
        **move_offer_fields(None, holder, target_bay.pk, incoming=reported_serial, server_key=SERVER_KEY),
    }

    response = post(ui, url, forms[0] if admitted else fields)

    assert response.status_code == 302
    if not admitted:
        assert "The module serial has no identity at the destination." in messages_of(response)
    holder.refresh_from_db()
    child.refresh_from_db()
    expected = (True, device.pk, target_bay.pk, device.pk) if admitted else (False, source.pk, source_bay_id, source.pk)
    assert (bool(forms), holder.device_id, holder.module_bay_id, child.device_id) == expected


@pytest.mark.parametrize(("stored_serial", "offered"), [("TAG CARD123", False), ("CARD123", True)])
def test_the_table_offers_move_only_when_the_destination_rules_keep_the_identity(
    ui, settings, librenms_server, stored_serial, offered
):
    """The holder's own rules key "TAG CARD123" to the reported "CARD123"; the destination has no such rule."""
    from django.urls import reverse

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import (
        configure_librenms_servers,
        install_module as install_in_bay,
        make_device_with_module_bays,
    )
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    recording = _recording()
    entities = _entities(recording)
    entities[REAL_NIM]["entPhysicalSerialNum"] = "CARD123"
    librenms_server.load_recording(recording)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": librenms_server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    device = c8300_device("c8300-move-identity", recording, SERVER_KEY)
    contrib_rule(MODEL_RULE)
    source = make_device_with_module_bays("move-identity-holder", ["Slot 1"])
    holder = install_in_bay(source, "Slot 1", "MOVE-IDENTITY-CARD", serial=stored_serial)
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=source.device_type.manufacturer
    )
    url = reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk])

    response = ui.post(
        reverse("plugins:netbox_librenms_plugin:device_module_sync", args=[device.pk]),
        {"server_key": SERVER_KEY},
        HTTP_HX_REQUEST="true",
    )
    rows = list(response.context["module_sync"]["table"].data)
    forms = [form["fields"] for form in module_tab_forms(response.content.decode()).forms if form["action"] == url]

    assert [row["serial_conflict_module"] for row in rows if row.get("serial_conflict_module")] == [holder]
    assert [fields["conflict_module_id"] for fields in forms] == ([str(holder.pk)] if offered else [])


@pytest.mark.parametrize(
    ("stored_serial", "destination_rule", "admitted"),
    [("TAG CARD12", True, False), ("CARD12", True, True), ("TAG CARD12", False, False)],
    ids=["no-destination-identity", "same-identity", "other-destination-identity"],
)
@pytest.mark.parametrize("relocates", [True, False], ids=["relocating-netbox", "below-4.7"])
def test_mismatch_preview_offers_move_only_when_the_destination_admits_the_holder(
    ui, settings, librenms_server, monkeypatch, stored_serial, destination_rule, admitted, relocates
):
    from django.urls import reverse

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import (
        configure_librenms_servers,
        install_module as install_in_bay,
        make_device_with_module_bays,
    )

    recording = _recording()
    entities = _entities(recording)
    entities[REAL_NIM]["entPhysicalSerialNum"] = "CARD12"
    librenms_server.load_recording(recording)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": librenms_server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    device = c8300_device("c8300-preview-move", recording, SERVER_KEY)
    contrib_rule(MODEL_RULE)
    source = make_device_with_module_bays("preview-move-holder", ["Slot 1"])
    holder = install_in_bay(source, "Slot 1", "PREVIEW-MOVE-CARD", serial=stored_serial)
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=source.device_type.manufacturer
    )
    if destination_rule:
        NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^TAG CARD(\d+)$",
            replacement=r"\1",
            manufacturer=device.device_type.manufacturer,
        )
    bay_name = entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"]
    install_module(device, bay_name, *_nim(entities, "OLD"))
    # The preview only renders the offer, so each NetBox version checks the offer of both answers.
    monkeypatch.setattr("netbox_librenms_plugin.views.sync.modules.netbox_relocates_module_subtree", lambda: relocates)

    preview = ui.get(rendered_preview_url(render(ui, device), REAL_NIM), HTTP_HX_REQUEST="true")

    assert preview.status_code == 200
    html = preview.content.decode()
    _, replace_fields = rendered_module_form(html, "replace-module", REAL_NIM)
    assert replace_fields["conflict_module_id"] == str(holder.pk)
    move_url = reverse("plugins:netbox_librenms_plugin:move_module", args=[device.pk])
    move_holders = [
        form["fields"]["conflict_module_id"] for form in module_tab_forms(html).forms if form["action"] == move_url
    ]
    assert move_holders == ([str(holder.pk)] if admitted and relocates else [])


def _preview_serial_form(client, device, entities):
    install_module(
        device, entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"], *_nim(entities, "OLD")
    )
    preview = client.get(rendered_preview_url(render(client, device), REAL_NIM), HTTP_HX_REQUEST="true")
    assert preview.status_code == 200, preview.content
    return rendered_module_form(preview.content.decode(), "update-module-serial", REAL_NIM)


MODULE_WRITERS = {"serial": _serial_form, "interface": _interface_form, "preview-serial": _preview_serial_form}


@pytest.mark.parametrize("writer", list(MODULE_WRITERS))
def test_a_module_write_refuses_a_module_moved_to_another_bay_after_render(ui, c8300, writer):
    """The row matched the module in its bay, so the module in another bay is not the row's module."""
    from dcim.models import Module, ModuleBay

    from netbox_librenms_plugin.module_grants import GrantRefusal

    device, entities = c8300
    form = MODULE_WRITERS[writer](ui, device, entities)
    module = Module.objects.get(device=device, pk=form[1]["module_id"])
    free_bay = (
        ModuleBay.objects.filter(device=device, installed_module__isnull=True).exclude(pk=module.module_bay_id).first()
    )
    Module.objects.filter(pk=module.pk).update(module_bay=free_bay)
    before = written_state(device)

    response = post(ui, *form)

    assert GrantRefusal.STALE.message in messages_of(response)
    assert written_state(device) == before


def test_a_selected_install_naming_a_hidden_row_refuses_every_row(ui, c8300):
    device, entities = c8300
    action, fields = _selected_form(ui, device, entities)
    before = written_state(device)

    response = post(ui, action, {**fields, "select": [str(REAL_NIM), str(BUILT_IN_UNIT)]})

    assert any(
        text.startswith("Nothing was installed: the Modules table does not offer") for text in messages_of(response)
    )
    assert written_state(device) == before


def test_a_mismatch_preview_of_a_hidden_row_signs_nothing(ui, c8300):
    device, entities = c8300
    install_module(
        device, entities[entities[REAL_NIM]["entPhysicalContainedIn"]]["entPhysicalName"], *_nim(entities, "OLD")
    )
    url = rendered_preview_url(render(ui, device), REAL_NIM)
    query = parse_qs(urlsplit(url).query)
    query["ent_index"] = [str(BUILT_IN_UNIT)]

    response = ui.get(urlsplit(url).path, {key: values[0] for key, values in query.items()}, HTTP_HX_REQUEST="true")

    assert response.status_code == 400
    assert "inventory_binding" not in response.content.decode()


def test_an_invalid_destination_refuses_instead_of_using_the_page_device(ui, c8300):
    device, entities = c8300
    action, fields = _install_form(ui, device, entities)
    before = written_state(device)

    response = post(ui, action, {**fields, "selected_device_id": "not-a-device"})

    assert "Inventory destination changed. Refresh Modules and try again." in messages_of(response)
    assert written_state(device) == before


# --- Rules that do not work, and an ambiguous snapshot ---------------------------------------------


def _break_primary_regex():
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    rule = InventoryIgnoreRule.objects.create(
        name="Broken regex", match_type="regex", pattern="^nothing$", action="skip", require_serial_match_parent=False
    )
    InventoryIgnoreRule.objects.filter(pk=rule.pk).update(pattern="[")
    return rule, "pattern"


def _break_serial_replacement():
    from netbox_librenms_plugin.models import NormalizationRule

    rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N (\S+)$", replacement=r"\1")
    NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"\2")
    return rule, "replacement"


def _store_prefixed_serial_replacement():
    from netbox_librenms_plugin.models import NormalizationRule

    rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N (\S+)$", replacement=r"\1")
    # An earlier release stored a template with text around the group; clean() refuses it today.
    NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"MEMBER-\1")
    return rule, "replacement"


BREAKAGES = {
    "primary-regex": _break_primary_regex,
    "serial-replacement": _break_serial_replacement,
    "serial-prefixed-replacement": _store_prefixed_serial_replacement,
}


@pytest.mark.parametrize("breakage", list(BREAKAGES))
def test_a_rule_that_does_not_work_renders_no_table_and_no_grant(ui, c8300, breakage):
    device, _entities = c8300
    rule, field = BREAKAGES[breakage]()

    content = render(ui, device)

    assert 'id="module-inventory-rule-error"' in content
    assert rule.get_absolute_url() in content and f"<code>{field}</code>" in content
    assert "inventory_binding" not in content


def test_a_broken_optic_serial_rule_keeps_the_old_snapshot_and_names_the_rule(ui, c8300):
    """No serial context groups the new rows, so the refresh keeps the earlier snapshot and its ready state."""
    from django.core.cache import cache

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState

    device, _entities = c8300
    render(ui, device)
    earlier = cache.get(cache_key(device))
    assert earlier is not None
    state_key = SyncCacheConsistency(device).state_key(SyncTab.MODULES, SERVER_KEY)
    earlier_state = cache.get(state_key)
    assert earlier_state["state"] == SyncTabState.READY.value
    rule, field = _break_serial_replacement()

    content = render(ui, device)

    assert 'id="module-inventory-rule-error"' in content
    assert rule.get_absolute_url() in content and f"<code>{field}</code>" in content
    assert "inventory_binding" not in content
    assert "Inventory data refreshed successfully." not in content
    assert cache.get(cache_key(device)) == earlier
    # A new success mark would give the old rows a new revision, so the whole state record stays as it was.
    assert cache.get(state_key) == earlier_state


@pytest.mark.parametrize("breakage", list(BREAKAGES))
@pytest.mark.parametrize("writer", list(WRITERS))
def test_a_rule_broken_after_render_refuses_every_writer(ui, c8300, writer, breakage):
    from netbox_librenms_plugin.module_grants import GrantRefusal

    device, entities = c8300
    form = WRITERS[writer](ui, device, entities)
    BREAKAGES[breakage]()
    before = written_state(device)

    response = post(ui, *form)

    assert GrantRefusal.RULE_ERROR.message in messages_of(response)
    assert written_state(device) == before


@pytest.fixture
def ambiguous_c8300(settings, recording_server):
    """The C8300 recording with one sensor index reported twice."""
    from netbox_librenms_plugin.tests.conftest import configure_librenms_servers

    recording = _recording()
    inventory = recording["responses"][f"GET /api/v0/inventory/{recording['device_id']}/all"]["inventory"]
    inventory.append({**next(item for item in inventory if item["entPhysicalIndex"] == 4), "entPhysicalName": "twin"})
    server, _api = recording_server(recording, server_key=SERVER_KEY)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    device = c8300_device("c8300-ambiguous", recording, SERVER_KEY)
    contrib_rule(MODEL_RULE)
    return device


def test_a_duplicate_index_in_the_snapshot_issues_no_grant(ui, ambiguous_c8300):
    content = render(ui, ambiguous_c8300)
    parsed = module_tab_forms(content)

    assert 'id="module-inventory-index-ambiguous"' in content
    assert all(not form["fields"].get("inventory_binding") for form in parsed.forms)
    assert not any("module-mismatch-preview" in link.get("hx-get", "") for link in parsed.links)
    assert 'id="install-selected-btn" disabled' in content


def test_a_refresh_reads_the_rules_once_to_render_and_once_to_publish(ui, vc_grants):
    """The collector and the fingerprint share one policy load; the publication check reads the policy once more."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    page, _member = vc_grants()
    with CaptureQueriesContext(connection) as captured:
        render(ui, page)

    statements = [query["sql"] for query in captured.captured_queries]
    rule_reads = [sql for sql in statements if 'FROM "netbox_librenms_plugin_inventoryignorerule"' in sql]
    serial_reads = [
        sql for sql in statements if 'FROM "netbox_librenms_plugin_normalizationrule"' in sql and "'serial'" in sql
    ]
    # One read for the render and one for the publication check, which must see a rule edit made during the refresh.
    assert len(rule_reads) == 2, rule_reads
    assert len(serial_reads) == 2, serial_reads


# --- A Virtual Chassis: verify, selection overrides and the J1 shape -------------------------------

VC_LIBRENMS_ID = 4242
CARRIER, OPTIC_1, OPTIC_2, CARD = 10, 21, 23, 30


def _vc_rows(page_serial, member_serial, *, optic_1_serial="SN-O1X1", card=None):
    def module(index, parent, name, model, serial):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": parent,
            "entPhysicalClass": "module",
            "entPhysicalName": name,
            "entPhysicalDescr": name,
            "entPhysicalModelName": model,
            "entPhysicalSerialNum": serial,
        }

    def container(index, parent, name):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": parent,
            "entPhysicalClass": "container",
            "entPhysicalName": name,
            "entPhysicalSerialNum": "",
        }

    from netbox_librenms_plugin.tests.view_test_helpers import STACK_ROOT_INDEX, stack_root_row

    return [
        stack_root_row(),
        {
            "entPhysicalIndex": 1,
            "entPhysicalContainedIn": STACK_ROOT_INDEX,
            "entPhysicalClass": "chassis",
            "entPhysicalName": "Chassis A",
            "entPhysicalSerialNum": page_serial,
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 5,
            "entPhysicalContainedIn": STACK_ROOT_INDEX,
            "entPhysicalClass": "chassis",
            "entPhysicalName": "Chassis B",
            "entPhysicalSerialNum": member_serial,
            "entPhysicalParentRelPos": 2,
        },
        module(CARRIER, 1, "Carrier Slot", "GR-CARRIER", "SN-CARRIER"),
        container(20, CARRIER, "Cage 1"),
        module(OPTIC_1, 20, "Optic 1", "GR-OPTIC", optic_1_serial),
        container(22, CARRIER, "Cage 2"),
        module(OPTIC_2, 22, "Optic 2", "GR-OPTIC", "SN-O2X2"),
        {**module(CARD, 1, "Card Slot", "GR-CARD", "SN-CARD"), **(card or {})},
    ]


@pytest.fixture
def vc_grants(settings, recording_server):
    """Return a builder of a two-member Virtual Chassis of two vendors, refreshed from a recording server."""
    from dcim.models import Manufacturer

    from netbox_librenms_plugin.tests.conftest import (
        configure_librenms_servers,
        make_device_with_module_bays,
        make_module_type_with_bays,
        make_virtual_chassis,
        map_device_to_librenms,
    )

    def build(*, optic_1_on_member=False, card=None, extra_rows=(), rows=None, transceivers=(), ports=()):
        member_vendor = Manufacturer.objects.create(name="Grants Member Vendor", slug="grants-member-vendor")
        bays = ["Carrier Slot", "Cage 1", "Cage 2", "Card Slot"]
        page = make_device_with_module_bays("vc-grants-page", bays, serial="VCA-0001")
        member = make_device_with_module_bays("vc-grants-member", bays, manufacturer=member_vendor, serial="VCB-0001")
        make_virtual_chassis("vc-grants", page, member)
        make_module_type_with_bays("GR-CARRIER", bay_names=["Cage 1", "Cage 2"])
        make_module_type_with_bays("GR-OPTIC")
        make_module_type_with_bays("GR-CARD")
        if rows is None:
            rows = _vc_rows(
                page.serial, member.serial, optic_1_serial=member.serial if optic_1_on_member else "SN-O1X1", card=card
            ) + list(extra_rows)
        recording = {
            "device_id": VC_LIBRENMS_ID,
            "responses": {
                f"GET /api/v0/inventory/{VC_LIBRENMS_ID}/all": {"status": "ok", "inventory": rows},
                f"GET /api/v0/devices/{VC_LIBRENMS_ID}/ports": {"status": "ok", "ports": list(ports)},
                f"GET /api/v0/devices/{VC_LIBRENMS_ID}/transceivers": {
                    "status": "ok",
                    "transceivers": list(transceivers),
                },
            },
        }
        server, _api = recording_server(recording, server_key=SERVER_KEY)
        configure_librenms_servers(
            settings, {SERVER_KEY: {"librenms_url": server.url, "api_token": "grants-token", "verify_ssl": False}}
        )
        map_device_to_librenms(page, VC_LIBRENMS_ID, server_key=SERVER_KEY)
        return page, member

    return build


@pytest.mark.parametrize("rows", [[], None], ids=["empty", "default"])
def test_the_vc_fixture_serves_an_explicit_empty_inventory(ui, vc_grants, rows):
    """An empty *rows* is an inventory without rows; only None serves the default cards and optics."""
    page, _member = vc_grants(rows=rows)

    indexes = re.findall(r'<tr[^>]*data-ent-index="(\d+)"', render(ui, page))

    assert bool(indexes) is (rows is None)


def _rule(name, pattern, manufacturer):
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    return InventoryIgnoreRule.objects.create(
        name=name,
        match_type="contains",
        pattern=pattern,
        action="skip",
        manufacturer=manufacturer,
        require_serial_match_parent=False,
    )


def verify(client, content, page, member, index):
    """POST the verify request the member select of row *index* sends when the user picks *member*."""
    from django.urls import reverse

    (select,) = [attrs for attrs in module_tab_forms(content).selects if attrs.get("data-module") == str(index)]
    return client.post(
        reverse("plugins:netbox_librenms_plugin:verify_module"),
        data=json.dumps(
            {
                "device_id": member.pk,
                "page_device_id": page.pk,
                "ent_physical_index": index,
                "depth": 0,
                "server_key": SERVER_KEY,
                "verify_binding": select.get("data-verify-binding"),
            }
        ),
        content_type="application/json",
    )


def _row_forms(parsed, index):
    """Return the rendered forms that act on inventory row *index*, read from their own row index field."""
    return [
        form
        for form in parsed.forms
        if str(index) in (form["fields"].get("ent_index"), form["fields"].get("parent_index"))
    ]


def _installed(device):
    from dcim.models import Module

    return set(Module.objects.filter(device=device).values_list("module_bay__name", "module_type__model"))


def test_a_verified_branch_installs_only_rows_both_renders_show(ui, vc_grants):
    """The table pinned to the member shows Optic 2, which a page-vendor rule hides; the branch leaves it out."""
    page, member = vc_grants()
    _rule("Page vendor hides optic 2", "Optic 2", page.device_type.manufacturer)
    content = render(ui, page)

    response = verify(ui, content, page, member, CARRIER)

    assert response.status_code == 200, response.content
    actions = response.json()["formatted_row"]["actions"]
    assert f"Install Branch on {member.name}" in actions
    action, fields = rendered_module_form(actions, "install-branch", CARRIER)
    assert fields["selected_device_id"] == str(member.pk)
    post(ui, action, fields)
    assert _installed(member) == {("Carrier Slot", "GR-CARRIER"), ("Cage 1", "GR-OPTIC")}
    assert _installed(page) == set()


def test_verify_issues_no_grant_for_a_row_the_member_table_hides(ui, vc_grants):
    page, member = vc_grants()
    _rule("Member vendor hides the card", "Card Slot", member.device_type.manufacturer)
    content = render(ui, page)

    response = verify(ui, content, page, member, CARD)

    assert response.status_code == 404
    assert "inventory_binding" not in response.content.decode()


def test_verify_builds_one_table_per_request(ui, vc_grants, monkeypatch):
    """The page table signed the verify grant, so verify builds only the table pinned to the member."""
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    page, member = vc_grants()
    content = render(ui, page)
    build = BaseModuleTableView._build_context
    pinned_to = []

    def counted_build(self, *args, pin_to=None, **kwargs):
        pinned_to.append(getattr(pin_to, "pk", None))
        return build(self, *args, pin_to=pin_to, **kwargs)

    monkeypatch.setattr(BaseModuleTableView, "_build_context", counted_build)

    response = verify(ui, content, page, member, CARRIER)

    assert response.status_code == 200, response.content
    assert pinned_to == [member.pk]


def test_a_second_verify_keeps_the_rows_the_page_table_hides_out_of_the_branch(ui, vc_grants):
    """The verified row signs the page rows again, so a second member change still leaves Optic 2 out."""
    page, member = vc_grants()
    _rule("Page vendor hides optic 2", "Optic 2", page.device_type.manufacturer)
    first = verify(ui, render(ui, page), page, member, CARRIER).json()["formatted_row"]

    response = verify(ui, first["device_selection"], page, member, CARRIER)

    assert response.status_code == 200, response.content
    action, fields = rendered_module_form(response.json()["formatted_row"]["actions"], "install-branch", CARRIER)
    post(ui, action, fields)
    assert _installed(member) == {("Carrier Slot", "GR-CARRIER"), ("Cage 1", "GR-OPTIC")}


@pytest.mark.parametrize("optic_2_rule", [False, True], ids=["shown", "hidden"])
def test_a_verified_branch_offers_install_only_while_the_page_shows_an_installable_child(ui, vc_grants, optic_2_rule):
    """The member holds the carrier and Optic 1, so only Optic 2 installs; a page rule that hides it hides the offer."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay

    page, member = vc_grants()
    ModuleBay.objects.filter(device=member, module__isnull=True, name__in=["Cage 1", "Cage 2"]).delete()
    carrier = install_in_bay(member, "Carrier Slot", "GR-CARRIER", serial="SN-CARRIER")
    install_in_bay(member, "Cage 1", "GR-OPTIC", serial="SN-O1X1", parent_module=carrier)
    if optic_2_rule:
        _rule("Page vendor hides optic 2", "Optic 2", page.device_type.manufacturer)

    response = verify(ui, render(ui, page), page, member, CARRIER)

    assert response.status_code == 200, response.content
    forms = [
        form
        for form in _row_forms(module_tab_forms(response.json()["formatted_row"]["actions"]), CARRIER)
        if "install-branch" in form["action"]
    ]
    assert len(forms) == (not optic_2_rule)


def test_verify_refuses_a_grant_of_another_snapshot(ui, vc_grants):
    from netbox_librenms_plugin.module_grants import GrantRefusal

    page, member = vc_grants()
    content = render(ui, page)
    edit_cached_row(page, OPTIC_2, entPhysicalSerialNum="SN-O2-REPLACED")

    response = verify(ui, content, page, member, CARRIER)

    assert response.status_code == 409
    assert response.json()["message"] == GrantRefusal.SNAPSHOT.message


def test_a_verify_grant_checks_its_state_like_every_other_grant(ui, vc_grants):
    """A verify row carries an index and no target, so the state check must not read a target from it."""
    from django.core.cache import cache

    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.module_grants import ACTION_VERIFY_MODULE, read_module_grant

    page, _member = vc_grants()
    content = render(ui, page)
    (select,) = [attrs for attrs in module_tab_forms(content).selects if attrs.get("data-module") == str(CARRIER)]
    grant = read_module_grant(
        select["data-verify-binding"], action=ACTION_VERIFY_MODULE, page_device_id=page.pk, server_key=SERVER_KEY
    )
    assert grant.rows

    assert grant.check_state(cache.get(cache_key(page))["inventory"], load_inventory_policy(page.pk)) is grant


def test_a_selected_install_onto_another_member_needs_the_verified_override(ui, vc_grants):
    page, member = vc_grants()
    content = render(ui, page)
    action, fields = rendered_module_form(content, "install-selected")
    verified = verify(ui, content, page, member, CARD).json()["formatted_row"]
    grants = [
        link["value"] for link in module_tab_forms(verified["device_selection"]).links if "selection_grant" in link
    ]
    retarget = {**fields, "select": [str(CARD)], f"device_selection_{CARD}": str(member.pk)}

    refused = post(ui, action, retarget)
    assert any(text.startswith("Nothing was installed") for text in messages_of(refused))
    assert _installed(member) == set()
    forged = post(ui, action, {**retarget, f"selection_grant_{CARD}": fields["inventory_binding"]})
    assert any(text.startswith("Nothing was installed") for text in messages_of(forged))
    assert _installed(member) == set()

    assert grants and grants[0]
    post(ui, action, {**retarget, f"selection_grant_{CARD}": grants[0]})

    assert _installed(member) == {("Card Slot", "GR-CARD")}
    assert _installed(page) == set()


def test_a_selected_row_without_a_member_field_installs_onto_its_rendered_member(ui, vc_grants):
    page, member = vc_grants(optic_1_on_member=True)
    action, fields = rendered_module_form(render(ui, page), "install-selected")

    post(ui, action, {**fields, "select": [str(OPTIC_1)]})

    assert _installed(member) == {("Cage 1", "GR-OPTIC")}
    assert _installed(page) == set()


def test_a_selected_install_offers_no_type_that_only_a_change_grant_shows(client, vc_grants):
    """The writer reads the types through the view scope, so a type that only a change grant shows is not usable."""
    from dcim.models import ModuleType

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import install_permissions

    page, _member = vc_grants()
    card_type = ModuleType.objects.get(model="GR-CARD")
    specs = [spec for spec in install_permissions() if spec != ("view", ModuleType)]
    user = make_user_with_perms("change-only-type", specs)
    user = grant(user, "view", ModuleType, constraints=_all_but(ModuleType, card_type))
    client.force_login(grant(user, "change", ModuleType))
    content = render(client, page)
    action, fields = rendered_module_form(content, "install-selected")

    assert re.search(rf'name="select" value="{CARD}"[^>]* disabled', content)
    assert re.search(rf'name="select" value="{CARRIER}"', content)
    assert not re.search(rf'name="select" value="{CARRIER}"[^>]* disabled', content)
    response = post(client, action, {**fields, "select": [str(CARRIER), str(CARD)]})

    assert any(text.startswith("Nothing was installed") for text in messages_of(response))
    assert _installed(page) == set()


def test_a_selected_install_offers_no_bay_that_only_a_change_grant_shows(client, vc_grants):
    """The writer reads the bays through the view scope, so a bay that only a change grant shows is not found."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import install_permissions

    page, _member = vc_grants()
    card_bay = ModuleBay.objects.get(device=page, name="Card Slot")
    specs = [spec for spec in install_permissions() if spec != ("view", ModuleBay)]
    user = make_user_with_perms("change-only-bay", specs)
    user = grant(user, "view", ModuleBay, constraints=_all_but(ModuleBay, card_bay))
    client.force_login(grant(user, "change", ModuleBay))
    content = render(client, page)
    action, fields = rendered_module_form(content, "install-selected")

    assert re.search(rf'name="select" value="{CARD}"[^>]* disabled', content)
    assert re.search(rf'name="select" value="{CARRIER}"', content)
    assert not re.search(rf'name="select" value="{CARRIER}"[^>]* disabled', content)
    response = post(client, action, {**fields, "select": [str(CARRIER), str(CARD)]})

    assert any(text.startswith("Nothing was installed") for text in messages_of(response))
    assert _installed(page) == set()


@pytest.mark.parametrize("action", ["selected", "branch"])
def test_a_batch_install_writes_nothing_when_the_carrier_brings_a_child_bay_outside_the_view(client, vc_grants, action):
    """The carrier's install creates the optic's bay, which the user may not view, so the request installs nothing."""
    from dcim.models import Module, ModuleBay

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import install_permissions
    from netbox_librenms_plugin.views.sync.modules import CHILD_BAY_HIDDEN

    page, _member = vc_grants()
    ModuleBay.objects.filter(name__in=["Cage 1", "Cage 2"]).delete()
    specs = [spec for spec in install_permissions() if spec != ("view", ModuleBay)]
    user = make_user_with_perms(f"device-bays-only-{action}", specs)
    client.force_login(grant(user, "view", ModuleBay, constraints={"module__isnull": True}))
    content = render(client, page)

    if action == "selected":
        assert re.search(rf'name="select" value="{OPTIC_1}"', content)
        assert not re.search(rf'name="select" value="{OPTIC_1}"[^>]* disabled', content)
        url, fields = rendered_module_form(content, "install-selected")
        fields = {**fields, "select": [str(CARRIER), str(OPTIC_1)]}
    else:
        url, fields = rendered_module_form(content, "install-branch", CARRIER)
    response = post(client, url, fields)

    assert CHILD_BAY_HIDDEN.format(row="Optic 1") in messages_of(response)
    assert not Module.objects.exists()


@pytest.mark.parametrize("bay_view", ["covers", "misses"])
def test_an_installed_carrier_offers_install_branch_only_for_a_child_bay_in_the_view(client, vc_grants, bay_view):
    """The only child of the installed carrier matches an empty bay; outside the view scope it gives no branch."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import install_permissions

    rows = [row for row in _vc_rows("VCA-0001", "VCB-0001") if row["entPhysicalIndex"] not in (22, OPTIC_2, CARD)]
    page, _member = vc_grants(rows=rows)
    ModuleBay.objects.filter(device=page, module__isnull=True, name__in=["Cage 1", "Cage 2"]).delete()
    carrier = install_in_bay(page, "Carrier Slot", "GR-CARRIER", serial="SN-CARRIER")
    cage = ModuleBay.objects.get(module=carrier, name="Cage 1")
    hidden = [cage] if bay_view == "misses" else []
    specs = [spec for spec in install_permissions() if spec != ("view", ModuleBay)]
    user = make_user_with_perms(f"branch-child-bay-{bay_view}", specs)
    client.force_login(grant(user, "view", ModuleBay, constraints=_all_but(ModuleBay, *hidden)))

    forms = [
        form
        for form in _row_forms(module_tab_forms(render(client, page)), CARRIER)
        if "install-branch" in form["action"]
    ]

    assert len(forms) == (bay_view == "covers")


def test_a_child_attributed_to_another_member_installs_there_by_default(ui, vc_grants):
    """J1: the member-only rule names the parent, which the page device's rules judge."""
    page, member = vc_grants(optic_1_on_member=True)
    _rule("Member vendor hides carriers", "Carrier", member.device_type.manufacturer)
    content = render(ui, page)
    action, fields = rendered_module_form(content, "install-selected")

    # The browser posts the member the rendered select shows.
    post(ui, action, {**fields, "select": [str(OPTIC_1)], f"device_selection_{OPTIC_1}": str(member.pk)})

    assert _installed(member) == {("Cage 1", "GR-OPTIC")}
    assert _installed(page) == set()


def test_a_branch_names_a_member_row_bay_from_a_container_on_the_page(ui, vc_grants):
    """The page owns the Cage 1 container, but the member optic still takes its bay name from it, as the table does."""
    page, member = vc_grants(optic_1_on_member=True)
    action, fields = rendered_module_form(render(ui, page), "install-branch", CARRIER)

    post(ui, action, fields)

    assert ("Cage 1", "GR-OPTIC") in _installed(member)


def test_a_member_serial_change_after_render_refuses_the_member_row(ui, vc_grants):
    """The row belongs to the member by its serial, so a member serial edit changes the policy it was rendered under."""
    from dcim.models import Device

    page, member = vc_grants(optic_1_on_member=True)
    action, fields = rendered_module_form(render(ui, page), "install-selected")
    Device.objects.filter(pk=member.pk).update(serial="VC-B-REPLACED")

    response = post(ui, action, {**fields, "select": [str(OPTIC_1)], f"device_selection_{OPTIC_1}": str(member.pk)})

    assert "Inventory rules or device identity changed. Refresh Modules and try again." in messages_of(response)
    assert _installed(member) == set()


def _stack_rows(positions, serials=("AB-12", "CD-34")):
    """Return a stack root with chassis members 2, 3, ... that report *serials*; card CARD + n sits in member n + 2."""

    def row(index, parent, entity_class, name, serial, **fields):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": parent,
            "entPhysicalClass": entity_class,
            "entPhysicalName": name,
            "entPhysicalDescr": name,
            "entPhysicalSerialNum": serial,
            **fields,
        }

    pairs = list(enumerate(zip(serials, positions, strict=True)))
    members = [
        row(2 + n, 1, "chassis", f"Switch {2 + n}", serial, entPhysicalParentRelPos=position)
        for n, (serial, position) in pairs
    ]
    cards = [
        row(CARD + n, 2 + n, "module", "Card Slot", f"SN-CARD-{n + 1}", entPhysicalModelName="GR-CARD")
        for n, _member in pairs
    ]
    return [row(1, 0, "stack", "Stack", ""), *members, *cards]


@pytest.mark.parametrize("positions", [(-1, -1), (1, 2), (2, 1)], ids=["row-order", "reported", "reported-reversed"])
@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_a_position_attributes_no_stack_member_with_a_short_serial(ui, vc_grants, positions, reverse):
    """No position is an identity of "AB-12" or "CD-34", so neither card is offered on any member in either order."""
    rows = _stack_rows(positions)
    if reverse:
        rows[1:3] = rows[2:0:-1]
    page, _member = vc_grants(rows=rows)
    content = render(ui, page)

    for index in (CARD, CARD + 1):
        assert_unattributed_module_row(content, index)


@pytest.mark.parametrize("index_twice", [False, True], ids=["indexes-unique", "index-twice"])
def test_an_unattributed_row_asks_for_a_member_only_when_the_member_check_can_run(ui, vc_grants, index_twice):
    """An index that two rows report refuses the stack table; otherwise an unattributed row asks for a member."""
    from django.utils.html import escape

    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED
    from netbox_librenms_plugin.tables.modules import UNATTRIBUTED_ROW_INDEX_AMBIGUOUS, UNATTRIBUTED_ROW_REASON

    rows = _stack_rows((-1, -1))
    if index_twice:
        fan = {"entPhysicalIndex": 99, "entPhysicalContainedIn": 1, "entPhysicalClass": "fan"}
        rows += [{**fan, "entPhysicalName": "Fan 1"}, {**fan, "entPhysicalName": "Fan 2"}]
    page, _member = vc_grants(rows=rows)
    content = render(ui, page)
    if index_twice:
        _assert_numbering_refused(content, VC_NUMBERING_UNRECOGNIZED)
        return

    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)

    assert escape(UNATTRIBUTED_ROW_REASON) in row
    assert escape(UNATTRIBUTED_ROW_INDEX_AMBIGUOUS) not in row


def _assert_numbering_refused(content, message):
    """Assert that the tab shows the numbering refusal *message* in place of the table, so no row offers a control."""
    from django.utils.html import escape

    assert escape(message) in content
    assert "data-ent-index" not in content


@pytest.mark.parametrize("offer", ["table", "dialog"])
def test_an_open_move_form_refuses_after_a_refresh_that_no_longer_recognizes_the_stack(ui, vc_grants, offer):
    """The Move was offered onto a stack member; a refresh without stack positions establishes no member for the row."""
    from dcim.models import Module

    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED
    from netbox_librenms_plugin.module_grants import GrantRefusal
    from netbox_librenms_plugin.tests.conftest import install_module as install_in_bay
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type_with_bays
    from netbox_librenms_plugin.tests.view_test_helpers import STACK_ROOT_INDEX
    from netbox_librenms_plugin.utils import netbox_relocates_module_subtree

    if not netbox_relocates_module_subtree():
        pytest.skip("NetBox moves a module from 4.7.")
    rows = _vc_rows("VCA-0001", "VCB-0001")
    page, member = vc_grants(rows=rows)
    remote = make_device_with_module_bays("stack-move-holder", ["Slot 1"])
    holder = install_in_bay(remote, "Slot 1", "STACK-MOVE-CARD", serial="SN-CARD")
    occupant = None
    if offer == "dialog":
        make_module_type_with_bays("GR-OTHER")
        occupant = install_module(page, "Card Slot", "GR-OTHER", "OLD")
    content = render(ui, page)
    if offer == "dialog":
        content = ui.get(rendered_preview_url(content, CARD), HTTP_HX_REQUEST="true").content.decode()
    (form,) = _move_forms(content)
    # The next refresh reports the same parts with no stack root and no member positions.
    rows[:] = [
        {
            **{key: value for key, value in row.items() if key != "entPhysicalParentRelPos"},
            **({"entPhysicalContainedIn": 0} if row["entPhysicalContainedIn"] == STACK_ROOT_INDEX else {}),
        }
        for row in rows
        if row["entPhysicalClass"] != "stack"
    ]
    _assert_numbering_refused(render(ui, page), VC_NUMBERING_UNRECOGNIZED)
    places = _module_places(holder)

    response = post(ui, form["action"], form["fields"])

    assert messages_of(response) == [GrantRefusal.SNAPSHOT.message]
    assert _module_places(holder) == places
    if occupant is not None:
        assert Module.objects.filter(pk=occupant.pk).exists()


@pytest.mark.parametrize("second_serial", ["NEW123", ""], ids=["unowned-serial", "blank"])
@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_a_row_order_position_attributes_no_stack_member_with_a_serial_no_member_owns(
    ui, vc_grants, second_serial, reverse
):
    """Switch 2 reports the member's serial; row order names no member for Switch 3, unowned or blank.

    In order, Switch 2's serial disagrees with its row order position, so the tab refuses.
    """
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_MISMATCH

    rows = _stack_rows((-1, -1), serials=("VCB-0001", second_serial))
    if reverse:
        rows[1:3] = rows[2:0:-1]
    page, member = vc_grants(rows=rows)
    content = render(ui, page)
    parsed = module_tab_forms(content)
    if not reverse:
        # In order, row order gives Switch 2 position 1, but its serial names the member at position 2.
        _assert_numbering_refused(content, VC_NUMBERING_MISMATCH)
        return

    (owned,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
    assert "data-member-unattributed" not in owned
    assert f'<option value="{member.pk}" selected>' in owned
    assert _row_forms(parsed, CARD)
    assert_unattributed_module_row(content, CARD + 1)


@pytest.mark.parametrize(("fpc_serial", "withheld"), [("12", True), ("VCB-0001", False)], ids=["short", "identity"])
def test_a_card_below_a_junos_fpc_with_a_short_serial_is_offered_on_no_member(ui, vc_grants, fpc_serial, withheld):
    """FPC 2 reports "12", which turns off the stack shape, so the tab refuses and the card takes no member."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    def row(index, parent, entity_class, descr, serial, **fields):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": parent,
            "entPhysicalClass": entity_class,
            "entPhysicalName": descr,
            "entPhysicalDescr": descr,
            "entPhysicalSerialNum": serial,
            **fields,
        }

    rows = [
        row(1, 0, "chassis", "Juniper Virtual Chassis Switch", "VCA-0001"),
        row(120, 1, "container", "FPC: EX4400-24X @ 1/*/*", "VCA-0001", entPhysicalParentRelPos=1),
        row(121, 1, "container", "FPC: EX4400-24X @ 2/*/*", fpc_serial, entPhysicalParentRelPos=2),
        row(CARD, 121, "module", "Card Slot", "SN-CARD-1", entPhysicalModelName="GR-CARD"),
    ]
    page, member = vc_grants(rows=rows)
    content = render(ui, page)
    parsed = module_tab_forms(content)
    if withheld:
        _assert_numbering_refused(content, VC_NUMBERING_UNRECOGNIZED)
        return

    (card,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
    assert ("data-member-unattributed" in card) is withheld
    assert (f'<option value="{member.pk}" selected>' in card) is (not withheld)
    assert f'<option value="{page.pk}" selected>' not in card
    assert bool(_row_forms(parsed, CARD)) is (not withheld)


@pytest.mark.parametrize(("optic_serials", "branch"), [(("12", "34"), False), (("SN-O1X1", "SN-O2X2"), True)])
def test_a_carrier_whose_typed_children_no_member_reported_offers_no_install_branch(
    ui, vc_grants, optic_serials, branch
):
    """The carrier sits directly under the stack root and its optics report "12" and "34"; it offers its own Install."""
    from netbox_librenms_plugin.tests.view_test_helpers import STACK_ROOT_INDEX

    rows = _vc_rows("VCA-0001", "VCB-0001", optic_1_serial=optic_serials[0])
    changes = {
        OPTIC_2: {"entPhysicalSerialNum": optic_serials[1]},
        CARRIER: {"entPhysicalContainedIn": STACK_ROOT_INDEX},
    }
    rows = [{**row, **changes.get(row["entPhysicalIndex"], {})} for row in rows]
    page, _member = vc_grants(rows=rows)
    content = render(ui, page)
    parsed = module_tab_forms(content)

    (carrier,) = re.findall(rf'<tr[^>]*data-ent-index="{CARRIER}".*?</tr>', content, flags=re.S)
    for optic in (OPTIC_1, OPTIC_2):
        (row,) = re.findall(rf'<tr[^>]*data-ent-index="{optic}".*?</tr>', content, flags=re.S)
        assert ("data-member-unattributed" in row) is (not branch)
    assert 'data-action="install"' in carrier
    assert ('data-action="install-branch"' in carrier) is branch
    assert bool([form for form in _row_forms(parsed, CARRIER) if "install-branch" in form["action"]]) is branch


@pytest.mark.parametrize("third_fpc", ["12", None], ids=["short-fpc-3", "no-fpc-3"])
def test_a_junos_row_follows_its_named_fpc_when_another_fpc_has_a_short_serial(ui, vc_grants, third_fpc):
    """The card that names FPC 2 follows FPC 2's member; FPC 3's "12" turns off the stack shape, so the tab refuses."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    def row(index, entity_class, descr, serial, **fields):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": 1,
            "entPhysicalClass": entity_class,
            "entPhysicalName": descr,
            "entPhysicalDescr": descr,
            "entPhysicalSerialNum": serial,
            **fields,
        }

    rows = [
        {**row(1, "chassis", "Juniper Virtual Chassis Switch", "VCA-0001"), "entPhysicalContainedIn": 0},
        row(120, "container", "FPC: EX4400-24X @ 1/*/*", "VCA-0001", entPhysicalParentRelPos=1),
        row(121, "container", "FPC: EX4400-24X @ 2/*/*", "VCB-0001", entPhysicalParentRelPos=2),
        {
            **row(CARD, "module", "FPC 2 Card 0", "SN-CARD-1", entPhysicalModelName="GR-CARD"),
            "entPhysicalName": "Card Slot",
        },
    ]
    if third_fpc is not None:
        rows.append(row(122, "container", "FPC: EX4400-24X @ 3/*/*", third_fpc, entPhysicalParentRelPos=3))
    page, member = vc_grants(rows=rows)
    content = render(ui, page)
    parsed = module_tab_forms(content)
    if third_fpc is not None:
        _assert_numbering_refused(content, VC_NUMBERING_UNRECOGNIZED)
        return

    (card,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
    assert "data-member-unattributed" not in card
    assert f'<option value="{member.pk}" selected>' in card
    assert f'<option value="{page.pk}" selected>' not in card
    assert _row_forms(parsed, CARD)


@pytest.mark.parametrize(("fpc_serial", "withheld"), [("12", True), ("VCB-0001", False)], ids=["short", "identity"])
def test_a_junos_row_that_names_an_fpc_with_a_short_serial_is_offered_on_no_member(ui, vc_grants, fpc_serial, withheld):
    """The card names FPC 2; its "12" turns off the stack shape, so the card never takes the root's serial."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    def row(index, entity_class, descr, serial, **fields):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": 1,
            "entPhysicalClass": entity_class,
            "entPhysicalName": descr,
            "entPhysicalDescr": descr,
            "entPhysicalSerialNum": serial,
            **fields,
        }

    rows = [
        {**row(1, "chassis", "Juniper Virtual Chassis Switch", "VCA-0001"), "entPhysicalContainedIn": 0},
        row(120, "container", "FPC: EX4400-24X @ 1/*/*", "VCA-0001", entPhysicalParentRelPos=1),
        row(121, "container", "FPC: EX4400-24X @ 2/*/*", fpc_serial, entPhysicalParentRelPos=2),
        {
            **row(CARD, "module", "FPC 2 Card 0", "SN-CARD-1", entPhysicalModelName="GR-CARD"),
            "entPhysicalName": "Card Slot",
        },
    ]
    page, member = vc_grants(rows=rows)
    content = render(ui, page)
    parsed = module_tab_forms(content)
    if withheld:
        _assert_numbering_refused(content, VC_NUMBERING_UNRECOGNIZED)
        return

    (card,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
    assert ("data-member-unattributed" in card) is withheld
    assert (f'<option value="{member.pk}" selected>' in card) is (not withheld)
    assert f'<option value="{page.pk}" selected>' not in card
    assert bool(_row_forms(parsed, CARD)) is (not withheld)


@pytest.mark.parametrize("first_serial", ["VCB-0001", "VCA-0001"], ids=["taken", "free"])
def test_a_reported_position_gives_no_member_that_another_switch_owns_by_serial(ui, vc_grants, first_serial):
    """Switch 2 reports the member's serial at position 1, so the tab refuses; Switch 3 at 2 never takes a member."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_MISMATCH

    page, _member = vc_grants(rows=_stack_rows((1, 2), serials=(first_serial, "12")))
    content = render(ui, page)
    if first_serial == "VCB-0001":
        _assert_numbering_refused(content, VC_NUMBERING_MISMATCH)
        return

    _action, fields = rendered_module_form(content, "install-module", CARD)
    assert fields["selected_device_id"] == str(page.pk)
    assert_unattributed_module_row(content, CARD + 1)


@pytest.mark.parametrize("third_serial", ["NEW123", "", "VCB-0001"], ids=["new", "blank", "owned"])
def test_a_stack_member_that_netbox_does_not_hold_takes_its_cards_off_every_member(ui, vc_grants, third_serial):
    """Switch 4 reports position 3, which no NetBox member holds, so its card goes to no member.

    The member's serial at position 3 names the member at 2, so the tab refuses.
    """
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_MISMATCH

    rows = _stack_rows((1, 2, 3), serials=("VCA-0001", "CD-34", third_serial))
    page, _member = vc_grants(rows=rows)
    content = render(ui, page)
    if third_serial == "VCB-0001":
        _assert_numbering_refused(content, VC_NUMBERING_MISMATCH)
        return

    _action, fields = rendered_module_form(content, "install-module", CARD)
    assert fields["selected_device_id"] == str(page.pk)
    for index in (CARD + 1, CARD + 2):
        assert_unattributed_module_row(content, index)


def _one_based_rule():
    from netbox_librenms_plugin.models import VCMemberNumberingRule

    return VCMemberNumberingRule.objects.create(device_type_pattern="", numbering_mode="one_based")


@pytest.mark.parametrize("serials", [("", ""), ("VCA-0001", "")], ids=["blank", "serial"])
def test_a_stack_without_member_0_gives_a_member_only_by_serial_under_number_from_1(ui, vc_grants, serials):
    """NetBox has no member 3, as when import skipped it, so reported 1 and 2 can be the members at 2 and 3.

    Only a member row serial names a member: a serial-less member row offers its card on no member.
    """
    _one_based_rule()
    page, _member = vc_grants(rows=_stack_rows((1, 2), serials=serials))
    content = render(ui, page)

    if serials[0]:
        _action, fields = rendered_module_form(content, "install-module", CARD)
        assert fields["selected_device_id"] == str(page.pk)
    else:
        assert_unattributed_module_row(content, CARD)
    assert_unattributed_module_row(content, CARD + 1)


def test_a_numbering_rule_deletion_refuses_the_rows_rendered_under_the_rule(ui, vc_grants):
    """The rule numbered members 0 and 1 as 1 and 2; the rendered form must not write under the numbers without it."""
    from netbox_librenms_plugin.module_grants import GrantRefusal

    rule = _one_based_rule()
    page, member = vc_grants(rows=_stack_rows((0, 1), serials=("VCA-0001", "VCB-0001")))
    action, fields = rendered_module_form(render(ui, page), "install-module", CARD + 1)
    assert fields["selected_device_id"] == str(member.pk)
    rule.delete()

    response = post(ui, action, fields)

    assert GrantRefusal.POLICY.message in messages_of(response)
    assert (_installed(page), _installed(member)) == (set(), set())


@pytest.mark.parametrize(
    ("positions", "serials", "one_based", "on_member"),
    [
        ((1, 2), ("VCA-0001", "VCB-0001"), False, CARD + 1),
        ((2, 1), ("VCB-0001", "VCA-0001"), False, CARD),
        ((-1, -1), ("VCA-0001", "VCB-0001"), False, CARD + 1),
        ((0, 1), ("VCA-0001", "VCB-0001"), True, CARD + 1),
    ],
    ids=["reported", "reported-swapped", "row-order", "number-from-1"],
)
def test_a_member_row_serial_gives_its_card_to_its_member_at_any_position(
    ui, vc_grants, positions, serials, one_based, on_member
):
    """Each member row names its member by its serial, so the Install of the member's card writes to that member."""
    if one_based:
        _one_based_rule()
    page, member = vc_grants(rows=_stack_rows(positions, serials=serials))
    content = render(ui, page)
    _action, fields = rendered_module_form(content, "install-module", CARD + CARD + 1 - on_member)
    assert fields["selected_device_id"] == str(page.pk)
    action, fields = rendered_module_form(content, "install-module", on_member)
    assert fields["selected_device_id"] == str(member.pk)

    post(ui, action, fields)

    assert (_installed(page), _installed(member)) == (set(), {("Card Slot", "GR-CARD")})


@pytest.mark.parametrize("zero", ["member-row", "module-row"])
def test_a_row_at_entity_index_0_gives_no_member_to_a_root_level_row(ui, vc_grants, zero):
    """A parent index of 0 means no parent, so any row at index 0 makes the parents unknown and the tab refuses."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    rows = _stack_rows((1, 2), serials=("", ""))
    card = next(row for row in rows if row["entPhysicalIndex"] == CARD + 1)
    loose = {**card, "entPhysicalIndex": CARD + 5, "entPhysicalContainedIn": 0, "entPhysicalSerialNum": ""}
    if zero == "member-row":
        # Switch 3 and its card move to index 0.
        rows = [{**row, "entPhysicalIndex": 0} if row["entPhysicalIndex"] == 3 else row for row in rows]
        rows = [{**row, "entPhysicalContainedIn": 0} if row["entPhysicalContainedIn"] == 3 else row for row in rows]
    else:
        rows.append({**card, "entPhysicalIndex": 0, "entPhysicalModelName": "GR-OTHER", "entPhysicalSerialNum": ""})
    page, _member = vc_grants(rows=[*rows, loose])

    _assert_numbering_refused(render(ui, page), VC_NUMBERING_UNRECOGNIZED)


@pytest.mark.parametrize(
    "walk",
    [
        "missing-switch",
        "synthetic-optic-at-the-missing-index",
        "outside-the-stack",
        "no-containment",
        "null-containment",
    ],
)
def test_a_card_whose_walk_misses_the_stack_root_is_offered_on_no_member(ui, vc_grants, walk):
    """Only a walk up to the stack root gives the page device; index 4 can be a switch that the inventory leaves out."""
    lost = {
        "entPhysicalIndex": CARD + 5,
        "entPhysicalContainedIn": 0 if walk == "outside-the-stack" else 4,
        "entPhysicalClass": "module",
        "entPhysicalName": "Card Slot",
        "entPhysicalDescr": "Card Slot",
        "entPhysicalSerialNum": "SN-CARD-LOST",
        "entPhysicalModelName": "GR-CARD",
    }
    if walk == "no-containment":
        del lost["entPhysicalContainedIn"]
    elif walk == "null-containment":
        lost["entPhysicalContainedIn"] = None
    # The transceiver API reports an optic at index 4, which the merge adds at the top level.
    optic = {"entity_physical_index": 4, "model": "GR-OPTIC", "serial": "SN-SYNTH-4", "port_id": 9}
    transceivers = [optic] if walk == "synthetic-optic-at-the-missing-index" else []
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), lost], transceivers=transceivers
    )
    content = render(ui, page)

    assert_unattributed_module_row(content, CARD + 5)
    if transceivers:
        assert_unattributed_module_row(content, 4)


def test_a_card_whose_missing_parent_index_a_nested_optic_takes_is_offered_on_no_member(ui, vc_grants):
    """The transceiver API names port 1/1/c1 at index 4; the merge nests the optic under member B's MDA 1/1.

    The card names index 4 as its parent, but an ENTITY-MIB row never sits below a transceiver API row.
    """
    mda = {
        "entPhysicalIndex": 40,
        "entPhysicalContainedIn": 3,
        "entPhysicalClass": "module",
        "entPhysicalName": "MDA 1/1",
        "entPhysicalDescr": "MDA 1/1",
        "entPhysicalSerialNum": "SN-MDA-B",
        "entPhysicalModelName": "GR-MDA",
    }
    lost = {
        "entPhysicalIndex": CARD + 5,
        "entPhysicalContainedIn": 4,
        "entPhysicalClass": "module",
        "entPhysicalName": "Card Slot",
        "entPhysicalDescr": "Card Slot",
        "entPhysicalSerialNum": "SN-CARD-LOST",
        "entPhysicalModelName": "GR-CARD",
    }
    page, member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), mda, lost],
        transceivers=[{"entity_physical_index": 4, "model": "GR-OPTIC", "serial": "SN-SYNTH-4", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "1/1/c1", "ifDescr": "1/1/c1", "ifIndex": 4}],
    )
    content = render(ui, page)

    # The optic follows the MDA to member B, so the merge did nest it.
    (optic,) = re.findall(r'<tr[^>]*data-ent-index="4".*?</tr>', content, flags=re.S)
    assert f'<option value="{member.pk}" selected>' in optic
    assert_unattributed_module_row(content, CARD + 5)


def _mda(index, parent):
    return {
        "entPhysicalIndex": index,
        "entPhysicalContainedIn": parent,
        "entPhysicalClass": "module",
        "entPhysicalName": "MDA 1/1",
        "entPhysicalDescr": "MDA 1/1",
        "entPhysicalSerialNum": f"SN-MDA-{index}",
        "entPhysicalModelName": "GR-MDA",
    }


@pytest.mark.parametrize(
    "second_mda", [None, 41, 0], ids=["one-mda", "an-mda-on-each-member", "a-second-mda-without-an-index"]
)
def test_a_transceiver_named_after_an_mda_that_two_members_report_is_nested_nowhere(ui, vc_grants, second_mda):
    """Two switches of one model both report "MDA 1/1", so the name "1/1/c1" names no parent of the optic.

    A second MDA at index 0 makes the parents of the inventory unknown, so the tab refuses.
    """
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    mdas = [_mda(40, 3)] + ([_mda(second_mda, 2)] if second_mda is not None else [])
    page, member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), *mdas],
        transceivers=[{"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-SYNTH-60", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "1/1/c1", "ifDescr": "1/1/c1", "ifIndex": 60}],
    )
    content = render(ui, page)

    if second_mda == 0:
        _assert_numbering_refused(content, VC_NUMBERING_UNRECOGNIZED)
        return
    if second_mda is not None:
        assert_unattributed_module_row(content, 60)
        return
    (optic,) = re.findall(r'<tr[^>]*data-ent-index="60".*?</tr>', content, flags=re.S)
    assert f'<option value="{member.pk}" selected>' in optic


@pytest.mark.parametrize(
    ("port_id", "if_index", "linked"),
    [(9, 509, True), (9.5, 509, False), (True, 509, False), (9, 0, False)],
    ids=["port-id", "fractional-port-id", "bool-port-id", "ifindex-0"],
)
def test_a_transceiver_links_to_a_port_row_only_by_a_valid_port_id_and_ifindex(
    ui, vc_grants, port_id, if_index, linked
):
    """The optic's index names no row, so only its port's ifIndex can link it to member B's empty port row."""
    port = {
        "entPhysicalIndex": 40,
        "entPhysicalContainedIn": 3,
        "entPhysicalClass": "port",
        "entPhysicalName": "Port 9",
        "entPhysicalDescr": "Port 9",
        "entPhysicalSerialNum": "",
        "entPhysicalModelName": "",
        "ifIndex": if_index,
    }
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), port],
        transceivers=[{"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-9", "port_id": port_id}],
        # int(True) is 1, so the bool case serves port 1.
        ports=[{"port_id": 1 if port_id is True else 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": if_index}],
    )
    content = render(ui, page)

    # An empty port row is a holder, so it shows as a row only when the optic's serial reached it.
    rows = re.findall(r'<tr[^>]*data-ent-index="40".*?</tr>', content, flags=re.S)
    assert any("SN-OPTIC-9" in row for row in rows) is linked


def _empty_port(index, parent, if_index, name):
    return {
        "entPhysicalIndex": index,
        "entPhysicalContainedIn": parent,
        "entPhysicalClass": "port",
        "entPhysicalName": name,
        "entPhysicalDescr": name,
        "entPhysicalSerialNum": "",
        "entPhysicalModelName": "",
        "ifIndex": if_index,
    }


def _rows_with_serial(content, index, serial):
    # An empty port row is a holder, so it shows as a row only when the optic's serial reached it.
    return [
        row for row in re.findall(rf'<tr[^>]*data-ent-index="{index}".*?</tr>', content, flags=re.S) if serial in row
    ]


_ABSENT = object()


@pytest.mark.parametrize(
    ("row_a_if_index", "with_b", "expected"),
    [
        (0, True, (False, False)),
        (509, True, (False, False)),
        (None, True, (False, False)),
        (None, False, (True, False)),
        (_ABSENT, True, (False, True)),
        (777, True, (False, True)),
    ],
    ids=[
        "ifindex-0",
        "same-ifindex",
        "no-ifindex-and-b-claims-it",
        "no-ifindex-and-no-claim",
        "no-row-at-the-index",
        "another-valid-ifindex",
    ],
)
def test_an_optic_links_only_to_the_one_row_that_its_evidence_names(ui, vc_grants, row_a_if_index, with_b, expected):
    """Junos reports the port ifIndex 509 as the optic's index; member A's row 509 and member B's ifIndex 509 differ.

    Two rows that can be the optic link nothing, and an ifIndex that two rows report is no evidence. A row without an ifIndex, as an optic row of most vendors is, links
    by its index only when no row claims the port ifIndex.
    """
    rows = list(_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")))
    if row_a_if_index is not _ABSENT:
        row_a = _empty_port(509, 2, row_a_if_index, "Port A")
        if row_a_if_index is None:
            del row_a["ifIndex"]
        rows.append(row_a)
    if with_b:
        rows.append(_empty_port(600, 3, 509, "Port B"))
    page, _member = vc_grants(
        rows=rows,
        transceivers=[{"entity_physical_index": 509, "model": "GR-OPTIC", "serial": "SN-OPTIC-509", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    content = render(ui, page)

    on_a = bool(_rows_with_serial(content, 509, "SN-OPTIC-509"))
    on_b = bool(_rows_with_serial(content, 600, "SN-OPTIC-509"))
    assert (on_a, on_b) == expected


def test_an_optic_serial_that_a_row_carries_is_copied_onto_no_other_row(ui, vc_grants):
    """Row 509 alone reports ifIndex 509, but row 600 already carries the optic's serial, so row 509 gets nothing."""
    holder = {**_empty_port(600, 3, 777, "Port B"), "entPhysicalSerialNum": "SN-OPTIC-509"}
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(509, 2, 509, "Port A"), holder],
        transceivers=[{"entity_physical_index": 509, "model": "GR-OPTIC", "serial": "SN-OPTIC-509", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    content = render(ui, page)

    assert not _rows_with_serial(content, 509, "SN-OPTIC-509")
    assert _rows_with_serial(content, 600, "SN-OPTIC-509")


@pytest.mark.parametrize(
    ("records", "linked_rows"),
    [((509, 601), set()), ((601, 509), set()), ((509, 509), {700})],
    ids=["509-first", "601-first", "same-record"],
)
def test_two_records_of_one_port_id_that_disagree_name_no_port(ui, vc_grants, records, linked_rows):
    """Port 9 comes twice, with ifIndex 509 and 601 on two members; the order of the records decides nothing."""
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(700, 2, 509, "Port A"),
            _empty_port(800, 3, 601, "Port B"),
        ],
        transceivers=[{"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-9", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": if_index} for if_index in records],
    )
    content = render(ui, page)

    assert {index for index in (700, 800) if _rows_with_serial(content, index, "SN-OPTIC-9")} == linked_rows


@pytest.mark.parametrize("names", [("EthA", "EthB"), ("EthB", "EthA")], ids=["a-first", "b-first"])
def test_an_optic_whose_port_records_disagree_links_no_row(ui, vc_grants, names):
    """Both records of port 9 say ifIndex 601 but name two interfaces; the optic must not fall back to row 509."""
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(509, 2, 777, "Port A")],
        transceivers=[{"entity_physical_index": 509, "model": "GR-OPTIC", "serial": "SN-OPTIC-509", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": name, "ifDescr": name, "ifIndex": 601} for name in names],
    )

    assert not _rows_with_serial(render(ui, page), 509, "SN-OPTIC-509")


@pytest.mark.parametrize("reverse", [False, True], ids=["a-first", "b-first"])
def test_a_serial_that_two_transceiver_records_report_links_no_row(ui, vc_grants, reverse):
    """Two records report SN-SAME for empty ports of two members, so neither port takes it, in either order."""
    optics = [{"entity_physical_index": index, "model": "GR-OPTIC", "serial": "SN-SAME"} for index in (700, 800)]
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(700, 2, None, "Port A"),
            _empty_port(800, 3, None, "Port B"),
        ],
        transceivers=optics[::-1] if reverse else optics,
    )
    content = render(ui, page)

    assert not [index for index in (700, 800) if _rows_with_serial(content, index, "SN-SAME")]


def test_two_parent_rows_at_one_large_index_refuse_the_tab(ui, vc_grants):
    """Two cards under two members report index 2**63; the duplicate check reads indexes by the same rule as the map."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    def card(parent):
        return {
            "entPhysicalIndex": 2**63,
            "entPhysicalContainedIn": parent,
            "entPhysicalClass": "module",
            "entPhysicalName": "Card Slot",
            "entPhysicalDescr": "Card Slot",
            "entPhysicalSerialNum": f"SN-BIG-{parent}",
            "entPhysicalModelName": "GR-CARD",
        }

    page, _member = vc_grants(rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), card(2), card(3)])

    _assert_numbering_refused(render(ui, page), VC_NUMBERING_UNRECOGNIZED)


@pytest.mark.parametrize("reverse", [False, True], ids=["a-first", "b-first"])
def test_two_transceiver_records_that_name_one_row_link_neither(ui, vc_grants, reverse):
    """Two optics with their own serials both report index 50; the order of the records must not pick one."""
    optics = [
        {"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-A"},
        {"entity_physical_index": 50, "model": "GR-OTHER", "serial": "SN-OPTIC-B"},
    ]
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(50, 2, None, "Port A")],
        transceivers=optics[::-1] if reverse else optics,
    )
    content = render(ui, page)

    assert not _rows_with_serial(content, 50, "SN-OPTIC-A")
    assert not _rows_with_serial(content, 50, "SN-OPTIC-B")


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_a_record_with_a_contested_serial_still_claims_its_row(ui, vc_grants, reverse):
    """SN-AAA comes twice, and one SN-AAA record names row 50 with SN-BBB; row 50 must not take SN-BBB."""
    optics = [
        {"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-AAA"},
        {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-AAA"},
        {"entity_physical_index": 50, "model": "GR-OTHER", "serial": "SN-BBB"},
    ]
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(50, 2, None, "Port A")],
        transceivers=optics[::-1] if reverse else optics,
    )
    content = render(ui, page)

    assert "SN-AAA" not in content
    assert "SN-BBB" not in content


def test_an_optic_on_a_shared_ifindex_makes_no_new_row(ui, vc_grants):
    """Two members' ports report ifIndex 509, so the optic links nothing, and no new row nests it under an MDA."""
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _mda(40, 3),
            _empty_port(700, 2, 509, "Port A"),
            _empty_port(800, 3, 509, "Port B"),
        ],
        transceivers=[{"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-77", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "1/1/c1", "ifDescr": "1/1/c1", "ifIndex": 509}],
    )

    assert "SN-OPTIC-77" not in render(ui, page)


def test_a_port_without_a_label_still_gives_its_ifindex_to_the_link_check(ui, vc_grants):
    """Port 9 has no ifName or ifDescr; its ifIndex 509 still disagrees with the ifIndex 777 of the row at 509."""
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(509, 2, 777, "Port A")],
        transceivers=[{"entity_physical_index": 509, "model": "GR-OPTIC", "serial": "SN-OPTIC-509", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "", "ifDescr": "", "ifIndex": 509}],
    )

    assert not _rows_with_serial(render(ui, page), 509, "SN-OPTIC-509")


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_a_record_with_two_candidate_rows_claims_both(ui, vc_grants, reverse):
    """The optic at 50 names row 50 by index and row 60 by ifIndex 509, so row 60 takes neither serial."""
    optics = [
        {"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9},
        {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-B", "port_id": 9},
    ]
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(50, 2, None, "Port A"),
            _empty_port(60, 2, 509, "Port B"),
        ],
        transceivers=optics[::-1] if reverse else optics,
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    content = render(ui, page)

    assert not [serial for serial in ("SN-OPTIC-A", "SN-OPTIC-B") if _rows_with_serial(content, 60, serial)]
    assert not _rows_with_serial(content, 50, "SN-OPTIC-A")


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_a_port_container_record_claims_no_row(ui, vc_grants, reverse):
    """A Port Container record on port 9 has no model or serial, so the optic at 60 keeps row 60."""
    optics = [
        {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-60", "port_id": 9},
        {"entity_physical_index": 70, "type": "Port Container", "model": "", "serial": "", "port_id": 9},
    ]
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(60, 2, 509, "Port A")],
        transceivers=optics[::-1] if reverse else optics,
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )

    assert _rows_with_serial(render(ui, page), 60, "SN-OPTIC-60")


@pytest.mark.parametrize("reverse", [False, True], ids=["port-9-first", "port-10-first"])
def test_an_ifindex_that_two_port_ids_report_links_no_row(ui, vc_grants, reverse):
    """Ports 9 and 10 both report ifIndex 509; the row of ifIndex 509 must not take the optic of port 9."""
    ports = [{"port_id": port_id, "ifName": f"Eth{port_id}", "ifDescr": "", "ifIndex": 509} for port_id in (9, 10)]
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(700, 2, 509, "Port B")],
        transceivers=[{"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-9", "port_id": 9}],
        ports=ports[::-1] if reverse else ports,
    )

    assert not _rows_with_serial(render(ui, page), 700, "SN-OPTIC-9")


def test_a_port_whose_ifindex_another_port_reports_links_no_contradicting_row(ui, vc_grants):
    """Ports 9 and 10 both report ifIndex 509; the row at 509 reports ifIndex 777 and must not take the optic."""
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(509, 2, 777, "Port A")],
        transceivers=[{"entity_physical_index": 509, "model": "GR-OPTIC", "serial": "SN-OPTIC-509", "port_id": 9}],
        ports=[{"port_id": port_id, "ifName": f"Eth{port_id}", "ifDescr": "", "ifIndex": 509} for port_id in (9, 10)],
    )

    assert not _rows_with_serial(render(ui, page), 509, "SN-OPTIC-509")


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_a_shared_row_ifindex_keeps_the_direct_claim_of_an_optic(ui, vc_grants, reverse):
    """Cages 60 and 70 share ifIndex 509; the optic at 50 on port 9 still claims cage 50 from the optic at 50."""
    optics = [
        {"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9},
        {"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-B"},
    ]
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(50, 2, None, "Port A"),
            _empty_port(60, 2, 509, "Port B"),
            _empty_port(70, 3, 509, "Port C"),
        ],
        transceivers=optics[::-1] if reverse else optics,
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    content = render(ui, page)

    assert not [serial for serial in ("SN-OPTIC-A", "SN-OPTIC-B") if _rows_with_serial(content, 50, serial)]


_AMBIGUOUS_NOTE = 'id="module-transceivers-ambiguous"'


def _cached_modules_page(client, device):
    """Render the Modules tab from the cached snapshot, as the page loads it."""
    from django.urls import reverse

    response = client.get(
        reverse(
            "plugins:netbox_librenms_plugin:sync_cache_fragment",
            kwargs={"object_type": "device", "pk": device.pk, "tab": "modules"},
        ),
        {"server_key": SERVER_KEY},
    )
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_an_inventory_ifindex_that_two_rows_report_merges_no_transceiver(ui, vc_grants, reverse):
    """Cages 60 and 70 share ifIndex 509; the optic of port 9 can be either, so the optic at 60 links nothing."""
    optics = [
        {"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9},
        {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-B"},
    ]
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(60, 2, 509, "Port A"),
            _empty_port(70, 3, 509, "Port B"),
        ],
        transceivers=optics[::-1] if reverse else optics,
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    content = render(ui, page)

    assert "SN-OPTIC-A" not in content
    assert "SN-OPTIC-B" not in content
    assert _AMBIGUOUS_NOTE in content
    assert _AMBIGUOUS_NOTE in _cached_modules_page(ui, page)


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_port_records_that_disagree_on_a_label_merge_no_transceiver(ui, vc_grants, reverse):
    """Both records of port 9 say ifIndex 509 but name two labels; the optic at 60 must not take cage 60 alone."""
    optics = [
        {"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9},
        {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-B"},
    ]
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(60, 2, 509, "Port A")],
        transceivers=optics[::-1] if reverse else optics,
        ports=[{"port_id": 9, "ifName": name, "ifDescr": name, "ifIndex": 509} for name in ("Eth9", "Eth9b")],
    )
    content = render(ui, page)

    assert "SN-OPTIC-A" not in content
    assert "SN-OPTIC-B" not in content
    assert _AMBIGUOUS_NOTE in content


@pytest.mark.parametrize("names", [("Eth9", "Eth9b"), ("Eth9b", "Eth9")], ids=["eth9-first", "eth9b-first"])
def test_an_optic_on_a_port_whose_labels_disagree_links_no_row(ui, vc_grants, names):
    """The two records of port 9 agree on ifIndex 509 but not on the label, so the optic does not take cage 60."""
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(60, 2, 509, "Port A")],
        transceivers=[{"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": name, "ifDescr": name, "ifIndex": 509} for name in names],
    )
    content = render(ui, page)

    assert "SN-OPTIC-A" not in content
    assert _AMBIGUOUS_NOTE in content


def test_a_clean_transceiver_inventory_links_every_optic(ui, vc_grants):
    """Each optic has its own index, port, ifIndex and serial, so each one links or gets a new row."""
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(50, 2, 501, "Port A"),
            _empty_port(60, 3, 502, "Port B"),
        ],
        transceivers=[
            {"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-1", "port_id": 1},
            {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-2", "port_id": 2},
            {"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-3", "port_id": 3},
            {"entity_physical_index": 78, "type": "Port Container", "model": "", "serial": "", "port_id": 3},
        ],
        ports=[
            {"port_id": port_id, "ifName": f"Eth{port_id}", "ifDescr": f"Eth{port_id}", "ifIndex": 500 + port_id}
            for port_id in (1, 2, 3)
        ],
    )
    content = render(ui, page)

    assert _rows_with_serial(content, 50, "SN-OPTIC-1")
    assert _rows_with_serial(content, 60, "SN-OPTIC-2")
    assert _rows_with_serial(content, 77, "SN-OPTIC-3")
    assert _AMBIGUOUS_NOTE not in content
    assert _AMBIGUOUS_NOTE not in _cached_modules_page(ui, page)


def test_a_row_that_carries_the_optic_serial_is_its_one_candidate(ui, c8300):
    """The C8300 optic row 1131 carries SN-878715, and its port row 1132 reports ifIndex 5; the optic links row 1131."""
    from django.core.cache import cache

    device, _entities = c8300
    content = render(ui, device)
    payload = cache.get(cache_key(device))
    rows = {row["entPhysicalIndex"]: row for row in payload["inventory"]}

    assert payload["transceivers_ambiguous"] is False
    assert _AMBIGUOUS_NOTE not in content
    assert (rows[1131].get("_librenms_port_id"), rows[1141].get("_librenms_port_id")) == (396431270, 1984565403)
    assert "_librenms_port_id" not in rows[1132]


def test_a_shared_transceiver_serial_blocks_only_its_own_records(ui, vc_grants):
    """Optics at 700 and 800 report SN-SAME and link nothing; the optic at 60 still links its row."""
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(60, 2, None, "Port A"),
            _empty_port(700, 2, None, "Port B"),
            _empty_port(800, 3, None, "Port C"),
        ],
        transceivers=[
            {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-60"},
            {"entity_physical_index": 700, "model": "GR-OPTIC", "serial": "SN-SAME"},
            {"entity_physical_index": 800, "model": "GR-OPTIC", "serial": "SN-SAME"},
        ],
    )
    content = render(ui, page)

    assert _rows_with_serial(content, 60, "SN-OPTIC-60")
    assert "SN-SAME" not in content
    assert _AMBIGUOUS_NOTE not in content


def _snapshot_rows(device):
    from django.core.cache import cache

    payload = cache.get(cache_key(device))
    return payload["transceivers_ambiguous"], {row["entPhysicalIndex"]: row for row in payload["inventory"]}


def _holder(index, parent, if_index, name="Port A"):
    """Return a port row that carries SN-OPTIC-A."""
    return {
        **_empty_port(index, parent, if_index, name),
        "entPhysicalSerialNum": "SN-OPTIC-A",
        "entPhysicalModelName": "GR-OPTIC",
    }


@pytest.mark.parametrize("name", ["Port A", "Eth9"])
def test_a_serial_holder_that_reports_another_ifindex_links_no_port(ui, vc_grants, name):
    """Row 50 carries SN-OPTIC-A with ifIndex 600, but port 9 of the optic reports ifIndex 509; also not by label."""
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _holder(50, 2, 600, name)],
        transceivers=[{"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    content = render(ui, page)
    ambiguous, rows = _snapshot_rows(page)

    assert ambiguous is True
    assert {key for key in ("_librenms_port_id", "_librenms_ifname", "_librenms_ifdescr") if rows[50].get(key)} == set()
    assert _AMBIGUOUS_NOTE in content


def test_a_serial_holder_and_a_port_row_of_another_member_link_no_port(ui, vc_grants):
    """Row 50 of member A carries SN-OPTIC-A; row 700 of member B reports the ifIndex 509 of port 9."""
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _holder(50, 2, None),
            _empty_port(700, 3, 509, "Port B"),
        ],
        transceivers=[{"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    render(ui, page)
    ambiguous, rows = _snapshot_rows(page)

    assert ambiguous is True
    assert [index for index in (50, 700) if "_librenms_port_id" in rows[index]] == []


@pytest.mark.parametrize(
    ("holder_ifindex", "ambiguous"), [(600, True), (None, False)], ids=["ifindex-600", "no-ifindex"]
)
def test_a_serial_holder_that_the_record_does_not_name(ui, vc_grants, holder_ifindex, ambiguous):
    """The optic at 77 on port 9 (ifIndex 509) has its serial on row 50; another ifIndex on row 50 contradicts it."""
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _holder(50, 2, holder_ifindex),
            _empty_port(60, 3, 505, "Port E"),
        ],
        transceivers=[
            {"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9},
            {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-5", "port_id": 5},
        ],
        ports=[
            {"port_id": 9, "ifName": "Eth9", "ifDescr": "", "ifIndex": 509},
            {"port_id": 5, "ifName": "Eth5", "ifDescr": "", "ifIndex": 505},
        ],
    )
    content = render(ui, page)
    verdict, rows = _snapshot_rows(page)

    assert verdict is ambiguous
    assert "_librenms_port_id" not in rows[50]
    assert bool(_rows_with_serial(content, 60, "SN-OPTIC-5")) is (not ambiguous)


def test_two_records_that_agree_on_serial_port_and_index_are_one_optic(ui, vc_grants):
    """Two records report SN-DUP on port 9 at index 77; they are one optic, and the optic on port 5 still links."""
    duplicate = {"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-DUP", "port_id": 9}
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(60, 2, 505, "Port E")],
        transceivers=[
            duplicate,
            dict(duplicate),
            {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-5", "port_id": 5},
        ],
        ports=[
            {"port_id": 9, "ifName": "Eth9", "ifDescr": "", "ifIndex": 509},
            {"port_id": 5, "ifName": "Eth5", "ifDescr": "", "ifIndex": 505},
        ],
    )
    content = render(ui, page)
    ambiguous, _rows = _snapshot_rows(page)

    assert ambiguous is False
    assert _rows_with_serial(content, 60, "SN-OPTIC-5")
    assert len(_rows_with_serial(content, 77, "SN-DUP")) == 1


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_two_optics_with_two_serials_on_one_port_link_no_row(ui, vc_grants, reverse):
    """Optics at 50 and 60 report port 9 with two serials; one port holds one optic, so neither row takes port 9."""
    optics = [
        {"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-A", "port_id": 9},
        {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-B", "port_id": 9},
    ]
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(50, 2, None, "Port A"),
            _empty_port(60, 3, None, "Port B"),
        ],
        transceivers=optics[::-1] if reverse else optics,
        ports=[{"port_id": 9, "ifName": "Eth9", "ifDescr": "Eth9", "ifIndex": 509}],
    )
    content = render(ui, page)
    ambiguous, rows = _snapshot_rows(page)

    assert ambiguous is True
    assert [index for index in (50, 60) if "_librenms_port_id" in rows[index]] == []
    assert "SN-OPTIC-A" not in content
    assert "SN-OPTIC-B" not in content


def test_two_records_of_one_serial_on_one_port_are_one_optic(ui, vc_grants):
    """Two records report SN-SAME on port 9; one optic is no conflict on its port, so the other optic still links."""
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(60, 2, 505, "Port E")],
        transceivers=[
            {"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-SAME", "port_id": 9},
            {"entity_physical_index": 78, "model": "GR-OPTIC", "serial": "SN-SAME", "port_id": 9},
            {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-5", "port_id": 5},
        ],
        ports=[
            {"port_id": 9, "ifName": "Eth9", "ifDescr": "", "ifIndex": 509},
            {"port_id": 5, "ifName": "Eth5", "ifDescr": "", "ifIndex": 505},
        ],
    )
    content = render(ui, page)
    ambiguous, _rows = _snapshot_rows(page)

    assert ambiguous is False
    assert _rows_with_serial(content, 60, "SN-OPTIC-5")
    assert "SN-SAME" not in content


def test_a_breakout_optic_on_four_ports_leaves_the_other_optics_merged(ui, vc_grants):
    """One optic reports SN-BRK on channel ports 1 to 4, and row 90 holds it with the ifIndex of channel 1.

    The channels link nothing, as in the Junos recordings, and the optic on port 5 links row 60.
    """
    channels = [
        {"entity_physical_index": 70 + port_id, "model": "GR-OPTIC", "serial": "SN-BRK", "port_id": port_id}
        for port_id in (1, 2, 3, 4)
    ]
    page, _member = vc_grants(
        rows=[
            *_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")),
            _empty_port(60, 2, 505, "Port E"),
            {**_empty_port(90, 3, 501, "Cage 0"), "entPhysicalSerialNum": "SN-BRK", "entPhysicalModelName": "GR-OPTIC"},
        ],
        transceivers=[
            *channels,
            {"entity_physical_index": 60, "model": "GR-OPTIC", "serial": "SN-OPTIC-5", "port_id": 5},
        ],
        ports=[
            {"port_id": port_id, "ifName": f"xe-0/0/0:{port_id}", "ifDescr": "", "ifIndex": 500 + port_id}
            for port_id in (1, 2, 3, 4, 5)
        ],
    )
    content = render(ui, page)
    ambiguous, rows = _snapshot_rows(page)

    assert ambiguous is False
    assert rows[60]["_librenms_port_id"] == 5
    assert _rows_with_serial(content, 60, "SN-OPTIC-5")
    assert [index for index in (71, 72, 73, 74) if index in rows] == []


def _standalone(settings, recording_server, bays, rows, transceivers=(), ports=()):
    """Map a standalone device with *bays* to a recording server that reports *rows* under a chassis at index 1."""
    from netbox_librenms_plugin.tests.conftest import (
        configure_librenms_servers,
        make_device_with_module_bays,
        make_module_type_with_bays,
        map_device_to_librenms,
    )

    device = make_device_with_module_bays("standalone-grants", bays, serial="SA-0001")
    make_module_type_with_bays("GR-OPTIC")
    chassis = {
        "entPhysicalIndex": 1,
        "entPhysicalContainedIn": 0,
        "entPhysicalClass": "chassis",
        "entPhysicalName": "Chassis",
        "entPhysicalDescr": "Chassis",
        "entPhysicalSerialNum": "SA-0001",
        "entPhysicalModelName": "",
    }
    recording = {
        "device_id": VC_LIBRENMS_ID,
        "responses": {
            f"GET /api/v0/inventory/{VC_LIBRENMS_ID}/all": {"status": "ok", "inventory": [chassis, *rows]},
            f"GET /api/v0/devices/{VC_LIBRENMS_ID}/ports": {"status": "ok", "ports": list(ports)},
            f"GET /api/v0/devices/{VC_LIBRENMS_ID}/transceivers": {"status": "ok", "transceivers": list(transceivers)},
        },
    }
    server, _api = recording_server(recording, server_key=SERVER_KEY)
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": server.url, "api_token": "grants-token", "verify_ssl": False}}
    )
    map_device_to_librenms(device, VC_LIBRENMS_ID, server_key=SERVER_KEY)
    return device


@pytest.mark.parametrize("reverse", [False, True], ids=["cage-a-first", "cage-b-first"])
def test_an_entity_index_that_two_rows_report_names_no_row_on_a_standalone_device(
    ui, settings, recording_server, reverse
):
    """Cages A and B both report index 50, so the optic at 50 enriches neither, and no row offers Move."""
    cages = [_empty_port(50, 1, None, "Cage A"), _empty_port(50, 1, None, "Cage B")]
    device = _standalone(
        settings,
        recording_server,
        ["Cage A", "Cage B"],
        cages[::-1] if reverse else cages,
        transceivers=[{"entity_physical_index": 50, "model": "GR-OPTIC", "serial": "SN-OPTIC-50"}],
    )
    install_module(device, "Cage A", "GR-OPTIC", "SN-OPTIC-50")
    content = render(ui, device)

    assert not _rows_with_serial(content, 50, "SN-OPTIC-50")
    assert [form for form in module_tab_forms(content).forms if "move-module" in form["action"]] == []


@pytest.mark.parametrize("reverse", [False, True], ids=["mda-1-1-first", "mda-1-2-first"])
def test_a_parent_index_that_two_rows_report_holds_no_new_optic_row(ui, settings, recording_server, reverse):
    """MDA 1/1 and MDA 1/2 both report index 40, so the new row of optic 1/1/c1 gets no parent in either order."""
    from django.core.cache import cache

    def mda(name):
        return {
            "entPhysicalIndex": 40,
            "entPhysicalContainedIn": 1,
            "entPhysicalClass": "module",
            "entPhysicalName": name,
            "entPhysicalDescr": name,
            "entPhysicalSerialNum": f"SN-{name}",
            "entPhysicalModelName": "GR-MDA",
        }

    mdas = [mda("MDA 1/1"), mda("MDA 1/2")]
    device = _standalone(
        settings,
        recording_server,
        [],
        mdas[::-1] if reverse else mdas,
        transceivers=[{"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-77", "port_id": 9}],
        ports=[{"port_id": 9, "ifName": "1/1/c1", "ifDescr": "1/1/c1", "ifIndex": 509}],
    )
    content = render(ui, device)

    (optic,) = [row for row in cache.get(cache_key(device))["inventory"] if row.get("entPhysicalIndex") == 77]
    assert optic["entPhysicalContainedIn"] == 0
    assert re.search(r'<tr data-ent-index="77"[^>]*data-depth="0"', content)


@pytest.mark.parametrize("order", ["bool-first", "int-first"])
def test_a_bool_port_id_drops_no_valid_port_id_of_another_optic(ui, vc_grants, order):
    """A set of raw ids keeps True and drops the 1 it equals; port 1 must still name its port."""
    optics = [
        {"entity_physical_index": 77, "model": "GR-OPTIC", "serial": "SN-OPTIC-BOOL", "port_id": True},
        {"entity_physical_index": 78, "model": "GR-OPTIC", "serial": "SN-OPTIC-ONE", "port_id": 1},
    ]
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), _empty_port(40, 3, 501, "Port 1")],
        transceivers=optics if order == "bool-first" else optics[::-1],
        ports=[{"port_id": 1, "ifName": "Eth1", "ifDescr": "Eth1", "ifIndex": 501}],
    )

    assert _rows_with_serial(render(ui, page), 40, "SN-OPTIC-ONE")


def _verify_body(content, page, member, index, ent_physical_index):
    from django.urls import reverse

    (select,) = [attrs for attrs in module_tab_forms(content).selects if attrs.get("data-module") == str(index)]
    return reverse("plugins:netbox_librenms_plugin:verify_module"), json.dumps(
        {
            "device_id": member.pk,
            "page_device_id": page.pk,
            "ent_physical_index": ent_physical_index,
            "depth": 0,
            "server_key": SERVER_KEY,
            "verify_binding": select.get("data-verify-binding"),
        }
    )


@pytest.mark.parametrize("ent_physical_index", [30.5, True, 0, -1], ids=["fraction", "bool", "zero", "negative"])
def test_verify_refuses_an_index_that_is_no_entity_index(ui, vc_grants, ent_physical_index):
    """int() made 30.5 row 30 and true row 1; neither is an ENTITY index."""
    page, member = vc_grants()
    url, body = _verify_body(render(ui, page), page, member, CARD, ent_physical_index)

    response = ui.post(url, data=body, content_type="application/json")

    assert (response.status_code, response.json()["message"]) == (400, "Invalid entPhysicalIndex")


def test_verify_returns_the_numbering_refusal_of_a_snapshot_with_a_repeated_index(ui, vc_grants):
    """The snapshot exists, but a refresh cached two rows at one index; Verify names that refusal, not a cache miss."""
    from django.core.cache import cache

    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    page, member = vc_grants()
    content = render(ui, page)
    payload = cache.get(cache_key(page))
    card = next(row for row in payload["inventory"] if row["entPhysicalIndex"] == CARD)
    payload["inventory"].append({**card, "entPhysicalName": "Repeated card"})
    cache.set(cache_key(page), payload, 300)
    url, body = _verify_body(content, page, member, CARD, CARD)

    response = ui.post(url, data=body, content_type="application/json")

    assert (response.status_code, response.json()["message"]) == (409, VC_NUMBERING_UNRECOGNIZED)


@pytest.mark.parametrize("reported_index", [40.5, 40], ids=["fractional", "exact"])
def test_a_fractional_transceiver_index_names_no_inventory_row(ui, vc_grants, reported_index):
    """The optic reports index 40.5; int() made it port 40 of member B, which then took the optic's serial."""
    port = {
        "entPhysicalIndex": 40,
        "entPhysicalContainedIn": 3,
        "entPhysicalClass": "port",
        "entPhysicalName": "Port 40",
        "entPhysicalDescr": "Port 40",
        "entPhysicalSerialNum": "",
        "entPhysicalModelName": "",
    }
    page, _member = vc_grants(
        rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), port],
        transceivers=[{"entity_physical_index": reported_index, "model": "GR-OPTIC", "serial": "SN-OPTIC-40"}],
    )
    content = render(ui, page)

    assert ("SN-OPTIC-40" in content) is (reported_index == 40)


def test_two_rows_at_entity_index_0_refuse_the_stack_table(ui, vc_grants):
    """Index 0 is no ENTITY index, so two cards at index 0 make the parents unknown and the tab refuses."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    def card(name, parent):
        return {
            "entPhysicalIndex": 0,
            "entPhysicalContainedIn": parent,
            "entPhysicalClass": "module",
            "entPhysicalName": name,
            "entPhysicalDescr": name,
            "entPhysicalSerialNum": f"SN-{name.upper().replace(' ', '-')}",
            "entPhysicalModelName": "GR-CARD",
        }

    # Loose B sits below Switch 3, member B; Loose A sits at the top level beside the stack.
    rows = [*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), card("Loose A", 0), card("Loose B", 3)]
    page, _member = vc_grants(rows=rows)

    _assert_numbering_refused(render(ui, page), VC_NUMBERING_UNRECOGNIZED)


def test_a_card_directly_under_the_stack_root_is_offered_on_the_page_device(ui, vc_grants):
    """The walk reaches the stack root without a member row, so the card belongs to the open page device."""
    card = {
        "entPhysicalIndex": CARD + 5,
        "entPhysicalContainedIn": 1,
        "entPhysicalClass": "module",
        "entPhysicalName": "Card Slot",
        "entPhysicalDescr": "Card Slot",
        "entPhysicalSerialNum": "SN-CARD-ROOT",
        "entPhysicalModelName": "GR-CARD",
    }
    page, member = vc_grants(rows=[*_stack_rows((1, 2), serials=("VCA-0001", "VCB-0001")), card])
    action, fields = rendered_module_form(render(ui, page), "install-module", CARD + 5)
    assert fields["selected_device_id"] == str(page.pk)

    post(ui, action, fields)

    assert ("Card Slot", "GR-CARD") in _installed(page)
    assert _installed(member) == set()


def test_a_fractional_fpc_slot_names_no_fpc(ui, vc_grants):
    """FPC 0 reports slot 1.5, which is no slot, so "FPC 1 Card 0" names no FPC and gets no member."""

    def row(index, entity_class, descr, serial, **fields):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": 1,
            "entPhysicalClass": entity_class,
            "entPhysicalName": descr,
            "entPhysicalDescr": descr,
            "entPhysicalSerialNum": serial,
            **fields,
        }

    rows = [
        {**row(1, "chassis", "Juniper Virtual Chassis Switch", "VCA-0001"), "entPhysicalContainedIn": 0},
        row(120, "container", "FPC: EX4400-24X @ 1/*/*", "VCA-0001", entPhysicalParentRelPos=1.5),
        row(121, "container", "FPC: EX4400-24X @ 2/*/*", "VCB-0001", entPhysicalParentRelPos=2),
        {
            **row(CARD, "module", "FPC 1 Card 0", "SN-CARD-1", entPhysicalModelName="GR-CARD"),
            "entPhysicalName": "Card Slot",
        },
    ]
    page, _member = vc_grants(rows=rows)

    assert_unattributed_module_row(render(ui, page), CARD)


def test_a_junos_stack_root_at_entity_index_0_refuses_the_tab(ui, vc_grants):
    """A parent index of 0 means no parent, so a root at index 0 holds no row, and "FPC 2 Card 0" must not stay."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    def row(index, entity_class, descr, serial, **fields):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": 0,
            "entPhysicalClass": entity_class,
            "entPhysicalName": descr,
            "entPhysicalDescr": descr,
            "entPhysicalSerialNum": serial,
            **fields,
        }

    rows = [
        row(0, "chassis", "Juniper Virtual Chassis Switch", "VCA-0001"),
        row(120, "container", "FPC: EX4400-24X @ 1/*/*", "VCA-0001", entPhysicalParentRelPos=1),
        row(121, "container", "FPC: EX4400-24X @ 2/*/*", "VCB-0001", entPhysicalParentRelPos=2),
        {
            **row(CARD, "module", "FPC 2 Card 0", "SN-CARD-1", entPhysicalModelName="GR-CARD"),
            "entPhysicalName": "Card Slot",
        },
    ]
    page, _member = vc_grants(rows=rows)

    _assert_numbering_refused(render(ui, page), VC_NUMBERING_UNRECOGNIZED)


@pytest.mark.parametrize("shared", ["member-rows", "cards"])
def test_an_entity_index_that_two_rows_report_refuses_the_tab(ui, vc_grants, shared):
    """Switch 2 reports the member's serial at 1 and shares index 2 with the correct Switch 3; no lookup sees both."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    rows = _stack_rows((1, 2), serials=("VCB-0001", "VCB-0001"))
    if shared == "member-rows":
        rows = [{**row, "entPhysicalIndex": 2} if row["entPhysicalIndex"] == 3 else row for row in rows]
        rows = [{**row, "entPhysicalContainedIn": 2} if row["entPhysicalContainedIn"] == 3 else row for row in rows]
    else:
        rows = _stack_rows((1, 2), serials=("VCA-0001", "VCB-0001"))
        rows = [{**row, "entPhysicalIndex": CARD} if row["entPhysicalIndex"] == CARD + 1 else row for row in rows]
    page, _member = vc_grants(rows=rows)

    _assert_numbering_refused(render(ui, page), VC_NUMBERING_UNRECOGNIZED)


def test_a_broken_numbering_rule_keeps_the_rows_of_a_device_outside_a_virtual_chassis(ui, c8300):
    """Only a virtual chassis numbers members, so the rule cannot hide the table of a standalone device."""
    from netbox_librenms_plugin.models import VCMemberNumberingRule

    device, _entities = c8300
    # bulk_create skips clean(), so the stored regex does not compile, as old data or an import can leave it.
    VCMemberNumberingRule.objects.bulk_create([VCMemberNumberingRule(device_type_pattern="(")])

    content = render(ui, device)

    assert "data-ent-index" in content
    assert rendered_module_form(content, "install-module", REAL_NIM)


@pytest.mark.parametrize("occupant", [None, "GR-OTHER", "GR-CARD"], ids=["empty-bay", "other-type", "same-type"])
@pytest.mark.parametrize(
    ("card", "withheld"),
    [
        ({"entPhysicalContainedIn": STACK_ROOT_INDEX, "entPhysicalSerialNum": "12"}, True),
        ({"entPhysicalContainedIn": 0, "entPhysicalSerialNum": ""}, True),
        ({"entPhysicalContainedIn": STACK_ROOT_INDEX, "entPhysicalSerialNum": ""}, False),
        ({"entPhysicalSerialNum": ""}, False),
    ],
    ids=[
        "unattributed-short-serial",
        "unattributed-outside-the-stack",
        "page-device-under-the-stack-root",
        "attributed-by-the-page-serial",
    ],
)
def test_a_stack_row_that_no_member_reported_offers_no_write(ui, vc_grants, card, withheld, occupant):
    """The card reports "12", or sits outside the stack root, so no rule names its member and the page must not take it.

    With a module in the bay, the row keeps the read-only Report VC issue control and loses Replace and the
    interface type review.
    """
    from dcim.models import Interface, InterfaceTemplate, ModuleType

    from netbox_librenms_plugin.tests.conftest import make_module_type_with_bays

    page, member = vc_grants(card=card)
    if occupant:
        occupant_type = (
            make_module_type_with_bays("GR-OTHER") if occupant == "GR-OTHER" else ModuleType.objects.get(model=occupant)
        )
        # A template name without a member position is what the VC naming report is for.
        InterfaceTemplate.objects.create(module_type=occupant_type, name="mgmt", type="1000base-t")
        module = install_module(page, "Card Slot", occupant, "OLD")
        # The interface differs from its template, so the row offers the interface type review.
        Interface.objects.filter(module=module, name="mgmt").update(type="10gbase-x-sfpp")
    before = _installed(page)
    content = render(ui, page)
    parsed = module_tab_forms(content)
    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
    (checkbox,) = re.findall(rf'<input type="checkbox" name="select" value="{CARD}"[^>]*>', row)
    action, fields = rendered_module_form(content, "install-selected")

    assert bool(_row_forms(parsed, CARD)) is (not withheld and not occupant)
    assert ("data-member-unattributed" in row) is withheld
    # The occupant stores "OLD" and the row reports no serial, so the occupant is not the row's own module.
    assert (" disabled" in checkbox) is (withheld or bool(occupant))
    if occupant:
        assert 'data-action="report-vc-issue"' in row
    if occupant == "GR-OTHER":
        assert ('data-action="replace"' in row) is (not withheld)
    if occupant == "GR-CARD":
        assert "Installed" in row
        assert ('data-action="review-interface-types"' in row) is (not withheld)
    post(ui, action, {**fields, "select": [str(CARD)]})
    assert _installed(page) == (before if withheld or occupant else {("Card Slot", "GR-CARD")})
    assert _installed(member) == set()


@pytest.mark.parametrize(
    ("card", "withheld"),
    [({"entPhysicalContainedIn": STACK_ROOT_INDEX, "entPhysicalSerialNum": "12"}, True), ({}, False)],
    ids=["unattributed-short-serial", "attributed-by-the-page-serial"],
)
def test_a_stack_row_that_no_member_reported_offers_no_module_type_fix(ui, vc_grants, card, withheld):
    """The Fix Model modal adds a bay template to the occupant's type, which can hold another member's part."""
    child = {
        "entPhysicalIndex": CARD + 1,
        "entPhysicalContainedIn": CARD,
        "entPhysicalClass": "module",
        "entPhysicalName": "Daughter Card",
        "entPhysicalDescr": "Daughter Card",
        "entPhysicalModelName": "GR-DAUGHTER",
        "entPhysicalSerialNum": "SN-DAUGHTER",
    }
    page, _member = vc_grants(card=card, extra_rows=[child])
    install_module(page, "Card Slot", "GR-CARD", "SN-CARD")
    content = render(ui, page)
    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)

    assert "Installed" in row
    assert ("data-member-unattributed" in row) is withheld
    assert ("Fix Model" in row) is (not withheld)
    # The daughter reports its own serial, but its parent's "12" names no member, so it is unattributed too.
    (child_row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD + 1}".*?</tr>', content, flags=re.S)
    (child_checkbox,) = re.findall(rf'<input type="checkbox" name="select" value="{CARD + 1}"[^>]*>', child_row)
    assert ("data-member-unattributed" in child_row) is withheld
    # The card's type has no bay for the daughter, so no install places it on either member.
    assert " disabled" in child_checkbox
    assert (f'<option value="{page.pk}" selected>' in child_row) is (not withheld)


@pytest.mark.parametrize(("daughter_serial", "fix"), [("12", False), ("SN-DAUGHTER", True)], ids=["short", "identity"])
def test_an_attributed_card_takes_no_bay_suggestion_from_a_daughter_no_member_reported(
    ui, vc_grants, daughter_serial, fix
):
    """The card belongs to the page device, but its only daughter reports "12", so Fix Model has no bay to suggest."""
    child = {
        "entPhysicalIndex": CARD + 1,
        "entPhysicalContainedIn": CARD,
        "entPhysicalClass": "module",
        "entPhysicalName": "Daughter Card",
        "entPhysicalDescr": "Daughter Card",
        "entPhysicalModelName": "GR-DAUGHTER",
        "entPhysicalSerialNum": daughter_serial,
    }
    # The card sits directly under the stack root, so it is the page device's and its daughter inherits no member row.
    page, _member = vc_grants(card={"entPhysicalContainedIn": STACK_ROOT_INDEX}, extra_rows=[child])
    install_module(page, "Card Slot", "GR-CARD", "SN-CARD")
    content = render(ui, page)
    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
    (child_row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD + 1}".*?</tr>', content, flags=re.S)

    assert "data-member-unattributed" not in row
    assert ("data-member-unattributed" in child_row) is (not fix)
    assert ("Fix Model" in row) is fix


@pytest.mark.parametrize(
    ("card", "withheld"),
    [({"entPhysicalContainedIn": STACK_ROOT_INDEX}, True), ({"entPhysicalSerialNum": ""}, False)],
    ids=["unattributed-short-serial", "attributed-by-the-page-serial"],
)
def test_a_stack_row_that_no_member_reported_offers_no_device_type_fix_or_bay_mapping(ui, vc_grants, card, withheld):
    """The Fix Device Type and Map Existing Bay dialogs read the page device, which can be the wrong member."""
    page, _member = vc_grants(
        card={"entPhysicalName": "Fan Tray 9", "entPhysicalDescr": "Fan Tray 9", "entPhysicalSerialNum": "12", **card}
    )
    content = render(ui, page)
    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)

    assert "No Bay" in row
    assert ("data-member-unattributed" in row) is withheld
    assert ("Fix Device Type" in row) is (not withheld)
    # The Map Existing Bay dialog lists the page device's bays, which the reporting member can lack.
    assert ('data-action="map-existing-bay"' in row) is (not withheld)


@pytest.mark.parametrize("device_type_grant", ["none", "view", "change"])
def test_the_device_type_fix_names_and_posts_a_device_type_only_with_view_or_change_on_it(
    client, vc_grants, device_type_grant
):
    """The Fix Device Type badge names the device type and posts its pk, so a hidden device type has no badge."""
    from dcim.models import DeviceType, ModuleBayTemplate

    from netbox_librenms_plugin.tests.view_test_helpers import grant

    page, _member = vc_grants(
        card={"entPhysicalName": "Fan Tray 9", "entPhysicalDescr": "Fan Tray 9", "entPhysicalSerialNum": ""}
    )
    user = grant(_module_writer(f"fix-device-type-{device_type_grant}"), "add", ModuleBayTemplate)
    if device_type_grant != "none":
        user = grant(user, device_type_grant, DeviceType)
    client.force_login(user)

    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', render(client, page), flags=re.S)

    shown = device_type_grant != "none"
    assert "No Bay" in row
    assert ('data-action="fix-device-type"' in row) is shown
    assert (page.device_type.model in row) is shown
    assert (f"target_pk={page.device_type.pk}&" in row.replace("&amp;", "&")) is shown


@pytest.mark.parametrize(
    ("card", "withheld"),
    [({"entPhysicalContainedIn": STACK_ROOT_INDEX}, True), ({"entPhysicalSerialNum": ""}, False)],
    ids=["unattributed-short-serial", "attributed-by-the-page-serial"],
)
def test_a_stack_row_that_no_member_reported_offers_no_bay_mapping_suggestion(ui, vc_grants, card, withheld):
    """The suggestion maps "0/1" to the page device's "Cage 1", a bay that the reporting member can lack."""
    page, _member = vc_grants(
        card={"entPhysicalName": "0/1", "entPhysicalDescr": "0/1", "entPhysicalSerialNum": "12", **card}
    )
    content = render(ui, page)
    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)

    assert "No Bay" in row
    assert ("data-member-unattributed" in row) is withheld
    assert ('data-action="add-bay-mapping"' in row) is (not withheld)


@pytest.mark.parametrize(
    ("card", "withheld"),
    [({"entPhysicalContainedIn": STACK_ROOT_INDEX}, True), ({"entPhysicalSerialNum": ""}, False)],
    ids=["unattributed-short-serial", "attributed-by-the-page-serial"],
)
def test_a_stack_row_that_no_member_reported_names_no_bay_in_its_type_mapping(ui, vc_grants, card, withheld):
    """The card matches the page device's "Card Slot", which the reporting member can lack, so no bay is named."""
    page, _member = vc_grants(
        card={
            "entPhysicalModelName": "GR-UNKNOWN",
            "entPhysicalDescr": "Line card",
            "entPhysicalSerialNum": "12",
            **card,
        }
    )
    content = render(ui, page)
    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
    (href,) = re.findall(r'href="([^"]*module-type-mappings[^"]*)"', row)
    description = parse_qs(urlsplit(href.replace("&amp;", "&")).query)["description"][0]

    assert "No Type" in row
    assert ("data-member-unattributed" in row) is withheld
    assert "GR-UNKNOWN" in description
    assert ("Card Slot" in description) is (not withheld)


def _type_fix_manufacturers(actions):
    """Return the manufacturer prefills of the Add Type Mapping and Add Module Type links in *actions*."""
    queries = [
        parse_qs(urlsplit(href.replace("&amp;", "&")).query)
        for pattern in (r'href="([^"]*module-type-mappings/add[^"]*)"', r'href="([^"]*module-types/add[^"]*)"')
        for href in re.findall(pattern, actions)
    ]
    assert len(queries) == 2, actions
    return [query.get("manufacturer", []) for query in queries]


@pytest.mark.parametrize("attribution", ["unattributed", "attributed", "pinned"])
def test_a_stack_row_that_no_member_reported_prefills_no_manufacturer_in_its_type_fixes(ui, vc_grants, attribution):
    """The row can belong to a member of another vendor, so only a confirmed member gives the manufacturer."""
    serial = "" if attribution == "attributed" else "12"
    page, member = vc_grants(
        card={
            "entPhysicalModelName": "GR-UNKNOWN",
            "entPhysicalContainedIn": STACK_ROOT_INDEX,
            "entPhysicalSerialNum": serial,
        }
    )
    content = render(ui, page)
    if attribution == "pinned":
        response = verify(ui, content, page, member, CARD)
        assert response.status_code == 200, response.content
        actions = response.json()["formatted_row"]["actions"]
    else:
        (actions,) = re.findall(rf'<tr[^>]*data-ent-index="{CARD}".*?</tr>', content, flags=re.S)
        assert ("data-member-unattributed" in actions) is (attribution == "unattributed")

    expected = {
        "unattributed": [],
        "attributed": [str(page.device_type.manufacturer_id)],
        "pinned": [str(member.device_type.manufacturer_id)],
    }[attribution]
    assert _type_fix_manufacturers(actions) == [expected, expected]


@pytest.mark.parametrize("pick_page", [False, True], ids=["other-member", "page-device"])
def test_a_member_pick_offers_the_install_of_a_stack_row_that_no_member_reported(ui, vc_grants, pick_page):
    """The user names the member, so the table pinned to it offers the install there.

    The select shows no member, so a pick of the page device is a change that runs the verify too.
    """
    page, member = vc_grants(card={"entPhysicalContainedIn": STACK_ROOT_INDEX, "entPhysicalSerialNum": "12"})
    picked, other = (page, member) if pick_page else (member, page)
    content = render(ui, page)
    (select,) = re.findall(rf'<select[^>]*data-module="{CARD}".*?</select>', content, flags=re.S)

    assert '<option value="" selected>' in select
    assert f'<option value="{page.pk}">' in select
    response = verify(ui, content, page, picked, CARD)

    assert response.status_code == 200, response.content
    action, fields = rendered_module_form(response.json()["formatted_row"]["actions"], "install-module", CARD)
    post(ui, action, fields)
    assert _installed(picked) == {("Card Slot", "GR-CARD")}
    assert _installed(other) == set()


def test_the_member_select_names_only_the_members_the_user_may_view(client, vc_grants):
    """Optic 1 belongs to the hidden member by its serial, so its select names no member."""
    from dcim.models import Device, ModuleBay, ModuleType

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    page, member = vc_grants(optic_1_on_member=True)
    user = make_user_with_perms("module-grants-page-only", [("view", Device)], constraints={"pk": page.pk})
    for model in (ModuleBay, ModuleType):
        user = grant(user, "view", model)
    client.force_login(user)

    content = render(client, page)

    def options(index):
        (select,) = re.findall(rf'<select name="device_selection_{index}".*?</select>', content, flags=re.S)
        return re.findall(r'<option value="([^"]*)"( selected)?', select)

    assert member.name not in content
    assert options(OPTIC_1) == [("", " selected"), (str(page.pk), "")]
    assert options(CARD) == [(str(page.pk), " selected")]


@pytest.mark.parametrize("module_serial", ["other", "row"])
def test_a_row_on_a_hidden_member_shows_no_bay_module_or_action_of_that_member(client, vc_grants, module_serial):
    """Optic 1 belongs to the hidden member by its serial: the table withholds that member's bays and module.

    With the row's serial, the member's module is also a serial conflict of the row, which must not name it either.
    """
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    page, member = vc_grants(optic_1_on_member=True)
    member_bay = ModuleBay.objects.get(device=member, name="Cage 1")
    member_module = Module.objects.create(
        device=member,
        module_bay=member_bay,
        module_type=ModuleType.objects.get(model="GR-OPTIC"),
        serial=member.serial if module_serial == "row" else "OLD",
    )
    user = make_user_with_perms("module-grants-hidden-bays", [("view", Device)], constraints={"pk": page.pk})
    for action, model in (("view", ModuleBay), ("view", ModuleType), ("view", Module), ("add", Module)):
        user = grant(user, action, model)
    for action in ("change", "delete"):
        user = grant(user, action, Module)
    # The install writers also change the module's interfaces, so the table offers an install only with these.
    for action in ("add", "change", "delete"):
        user = grant(user, action, Interface)
    client.force_login(user)

    content = render(client, page)
    parsed = module_tab_forms(content)

    assert member.name not in content
    assert member_bay.get_absolute_url() not in content
    assert member_module.get_absolute_url() not in content
    assert not _row_forms(parsed, OPTIC_1)
    assert not [form for form in parsed.forms if form["fields"].get("conflict_module_id") == str(member_module.pk)]
    assert not any(f"ent_index={OPTIC_1}" in link.get("hx-get", "") for link in parsed.links)
    (checkbox,) = re.findall(rf'<input type="checkbox" name="select" value="{OPTIC_1}"[^>]*>', content)
    assert " disabled" in checkbox
    # The grants are readable base64 JSON, so they sign no pk of the hidden member.
    from netbox_librenms_plugin.module_grants import ACTION_INSTALL_SELECTED, ACTION_VERIFY_MODULE, read_module_grant

    scope = {"page_device_id": page.pk, "server_key": SERVER_KEY}
    _action, fields = rendered_module_form(content, "install-selected")
    manifest = read_module_grant(fields["inventory_binding"], action=ACTION_INSTALL_SELECTED, **scope)
    (select,) = [attrs for attrs in parsed.selects if attrs.get("data-module") == str(OPTIC_1)]
    verify_grant = read_module_grant(select["data-verify-binding"], action=ACTION_VERIFY_MODULE, **scope)
    assert member.pk not in {row[1] for row in manifest.rows}
    assert verify_grant.device_id == page.pk
    # The page member keeps its rows: Card Slot still offers its install.
    assert rendered_module_form(content, "install-module", CARD)


def test_a_serial_conflict_on_a_device_the_user_cannot_view_names_nothing_and_offers_no_move(client, vc_grants):
    """The card serial sits on a module of a device outside the user's view: the row neither names nor moves it."""
    from dcim.models import Device, Module, ModuleBay, ModuleType
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    page, _member = vc_grants()
    other = make_device_with_module_bays("module-grants-hidden-other", ["Card Slot"])
    other_module = Module.objects.create(
        device=other,
        module_bay=ModuleBay.objects.get(device=other, name="Card Slot"),
        module_type=ModuleType.objects.get(model="GR-CARD"),
        serial="SN-CARD",
    )
    user = make_user_with_perms("module-grants-hidden-other", [("view", Device)], constraints={"pk": page.pk})
    for action, model in (("view", ModuleBay), ("view", ModuleType), ("view", Module)):
        user = grant(user, action, model)
    for action in ("add", "change", "delete"):
        user = grant(user, action, Module)
    client.force_login(user)

    content = render(client, page)

    assert other.name not in content
    assert other_module.get_absolute_url() not in content
    assert not [
        form
        for form in module_tab_forms(content).forms
        if form["fields"].get("conflict_module_id") == str(other_module.pk)
    ]

    # A scripted Move of that module is refused too, and the module stays where it is.
    response = post(
        client,
        reverse("plugins:netbox_librenms_plugin:move_module", args=[page.pk]),
        {
            "server_key": SERVER_KEY,
            "selected_device_id": str(page.pk),
            "conflict_module_id": str(other_module.pk),
            "target_bay_id": str(ModuleBay.objects.get(device=page, name="Card Slot").pk),
        },
    )
    assert other.name not in " ".join(messages_of(response))
    assert Module.objects.filter(pk=other_module.pk, device=other).exists()


def test_a_grant_does_not_outlive_the_permission_it_was_rendered_for(client, c8300):
    """The grant authorizes the rendered row, never the writer: a revoked permission still refuses."""
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
    from users.models import ObjectPermission

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    device, entities = c8300
    perms = [
        ("view", Device),
        ("view", ModuleBay),
        ("view", ModuleType),
        ("add", Module),
        ("add", Interface),
        ("change", Interface),
        ("delete", Interface),
    ]
    client.force_login(make_user_with_perms("module-grants-revoked", perms))
    action, fields = _install_form(client, device, entities)
    ObjectPermission.objects.filter(name__startswith="module-grants-revoked-add-module").delete()
    before = written_state(device)

    response = post(client, action, fields)

    assert "Missing permissions: dcim.add_module" in messages_of(response)
    assert written_state(device) == before


@pytest.mark.parametrize(
    "fields",
    [
        {"page_device_id": None},
        {"device_id": None},
        {"device_id": "not-a-pk"},
        {"action_target": {"module_id": None}},
        {"action": "install_branch", "ent_index": 30, "rows": [[30, None]]},
    ],
    ids=["page-device", "device", "device-text", "action-target", "row-target"],
)
def test_a_grant_never_signs_a_missing_netbox_id(fields):
    from netbox_librenms_plugin.module_grants import sign_module_grant

    grant = {
        "page_device_id": 1,
        "device_id": 2,
        "server_key": SERVER_KEY,
        "action": "replace_module",
        "inventory_digest": "digest",
        "policy_fingerprint": "fingerprint",
        "render_mode": "attributed",
        "ent_index": 30,
        "action_target": {"module_id": 5},
    }

    with pytest.raises(ValueError, match="invalid module grant payload"):
        sign_module_grant(**{**grant, **fields})


def test_the_tab_parser_reads_a_form_the_way_a_browser_submits_it():
    html = """
    <form action="/install/">
      <input type="hidden" name="ent_index" value="7">
      <input type="checkbox" name="unchecked" value="1">
      <input type="checkbox" name="checked" checked>
      <input type="radio" name="kind" value="a">
      <input type="radio" name="kind" value="b" checked>
      <select name="first"><option value="x">X</option><option value="y">Y</option></select>
      <select name="picked"><option value="x">X</option><option value="y" selected>Y</option></select>
      <select name="text"><option selected> Bay 1 </option></select>
    </form>
    """

    (form,) = module_tab_forms(html).forms

    assert form["fields"] == {
        "ent_index": "7",
        "checked": "on",
        "kind": "b",
        "first": "x",
        "picked": "y",
        "text": "Bay 1",
    }


# --- One rule withholds the write controls of a flagged row ----------------------------------------

# The controls that write the row's modules or interfaces, or an inventory rule for the row.
WRITE_ACTIONS = frozenset(
    {
        "install",
        "install-branch",
        "install-carrier",
        "update-serial",
        "update-interface",
        "review-interface-types",
        "replace",
        "move",
        "mark-built-in",
    }
)
# The controls that write a bay template or a bay mapping from the page device's bays or types.
PAGE_DEVICE_ACTIONS = frozenset(
    {"add-bay-mapping", "map-existing-bay", "add-carrier-rule", "fix-model", "fix-device-type"}
)
# The controls that no write flag withholds: rules and types keyed by LibreNMS text, and the VC report.
UNGATED_ACTIONS = frozenset({"add-type-mapping", "add-module-type", "report-vc-issue"})
FLAG_WITHHOLDS = {
    "member_unattributed": WRITE_ACTIONS | PAGE_DEVICE_ACTIONS,
    "unlinked_optic": WRITE_ACTIONS,
    "module_outside_view": frozenset({"update-interface", "review-interface-types", "replace", "report-vc-issue"}),
}


def _flag_guard_records():
    """Return a VC member page device and rows that together offer every write control and the VC report."""
    from dcim.models import InterfaceTemplate

    from netbox_librenms_plugin.tests.conftest import (
        install_module,
        make_device_with_module_bays,
        make_module_bay,
        make_module_type_with_bays,
        make_virtual_chassis_members,
    )

    source = make_device_with_module_bays("flag-guard-move-source", ["Slot 1"])
    conflict = install_module(source, "Slot 1", "FLAG-GUARD-TYPE", serial="FLAG-GUARD-SERIAL")
    _chassis, (page, _member) = make_virtual_chassis_members("flag-guard-page")
    make_module_bay(page, "VC Slot")
    # A template name without a member position gives the VC naming diagnostic.
    InterfaceTemplate.objects.create(module_type=make_module_type_with_bays("FLAG-GUARD-VC"), name="mgmt", type="other")
    vc_module = install_module(page, "VC Slot", "FLAG-GUARD-VC")
    return page, [
        {
            "can_install": True,
            "module_bay_id": 5,
            "module_type_id": 10,
            "has_installable_children": True,
            "ent_physical_index": 42,
            "branch_rows": [[42, 1, 7, None, None]],
        },
        {
            "status": "Installed",
            "can_update_serial": True,
            "can_update_interface_binding": True,
            "interface_type_mismatch_count": 2,
            "can_replace": True,
            "installed_module_id": 42,
            "module_bay_id": 7,
            "ent_physical_index": 77,
            "model_incomplete": True,
            "model_incomplete_target_pk": 3,
        },
        {
            "can_move_from": True,
            "serial_conflict_module": conflict,
            "serial_conflict_visible": True,
            "serial_conflict_bay_name": conflict.module_bay.name,
            "module_bay_id": 7,
            "ent_physical_index": 78,
        },
        {
            "status": "No Bay",
            "carrier_install_options": [
                {"bay_id": 12, "module_type_id": 34, "module_type_name": "CARRIER-A", "bay_name": "Slot 0"}
            ],
            "model_suggestion": {"librenms_name": "RE0", "netbox_bay_name": "RE0"},
        },
        {
            "status": "No Bay",
            "holder_hint_present": True,
            "carrier_rule_manufacturer": 4,
            "device_empty_bay_names": ["RE0"],
            "mappable_bay_names": ["RE0"],
            "mapping_source_name": "Routing Engine 0",
            "device_type_incomplete": True,
            "device_type_incomplete_target_pk": 4,
        },
        {
            "status": "No Type",
            "type_suggestion": {"librenms_model": "MODEL-A"},
            "module_type_create": {"model": "MODEL-A"},
        },
        {
            "ent_physical_index": 50,
            "built_in": {"records_part_number": False, "part_number": "", "rule_id": None, "device_type_id": 1},
        },
        {"status": "Installed", "installed_module_id": vc_module.pk, "module_bay_id": vc_module.module_bay_id},
    ]


def _rendered_actions(page, records, **flags):
    """Return each data-action that the actions and status cells of *records* render on *page* with *flags* set."""
    from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

    table = LibreNMSModuleTable(
        records,
        device=page,
        server_key=SERVER_KEY,
        **{
            name: True
            for name in (
                "has_write_permission",
                "can_install_module",
                "can_change_interface",
                "can_review_interface_types",
                "can_open_comparison",
                "can_replace_module",
                "can_move_module",
                "can_update_module_serial",
                "can_add_module_bay_template",
                "can_add_module_type",
                "can_add_carrier_rule",
                "can_add_module_bay_mapping",
                "can_map_existing_bay",
                "can_add_module_type_mapping",
                "can_change_device_type",
                "can_add_inventory_rule",
                "can_change_inventory_rule",
            )
        },
    )
    table.csrf_token = "flag-guard-csrf"
    table.inventory_snapshot_digest = "flag-guard-digest"
    table.policy_fingerprint = "flag-guard-fingerprint"
    rendered = ""
    for record in records:
        flagged = {**record, **flags}
        rendered += str(table.render_actions(None, flagged)) + str(table.render_status(flagged.get("status"), flagged))
    return set(re.findall(r'data-action="([^"]+)"', rendered))


def test_every_control_of_the_module_table_has_a_write_class():
    """A new control fails here until it names its class; a data-action built at run time is out of reach."""
    import inspect

    from netbox_librenms_plugin.tables import modules

    source = inspect.getsource(modules)
    names = set(re.findall(r'module_action_control\(\s*"\w+",\s*"([a-z-]+)"', source))
    names |= set(re.findall(r'\baction="([a-z-]+)"', source))

    assert names == WRITE_ACTIONS | PAGE_DEVICE_ACTIONS | UNGATED_ACTIONS
    assert not (WRITE_ACTIONS & PAGE_DEVICE_ACTIONS or (WRITE_ACTIONS | PAGE_DEVICE_ACTIONS) & UNGATED_ACTIONS)


@pytest.mark.parametrize("flag", sorted(FLAG_WITHHOLDS))
def test_a_flagged_row_renders_none_of_the_write_controls_its_flag_withholds(flag):
    """The rows offer every control without a flag; the flag withholds its class and keeps the others."""
    page, records = _flag_guard_records()
    offered = _rendered_actions(page, records)
    flagged = _rendered_actions(page, records, **{flag: True})

    # The records set can_move_from, so the table offers Move on every NetBox version.
    assert offered == WRITE_ACTIONS | PAGE_DEVICE_ACTIONS | UNGATED_ACTIONS
    assert not flagged & FLAG_WITHHOLDS[flag]
    assert flagged == offered - FLAG_WITHHOLDS[flag]
