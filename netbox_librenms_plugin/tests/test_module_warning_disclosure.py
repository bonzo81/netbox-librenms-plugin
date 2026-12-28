"""
The No Type and No Bay warnings and fix links of the Modules tab name only the objects that the user may see.

The type ambiguity and the bay mapping suggestion read every object, so a hidden object still decides the row.
Each test renders the real Modules tab over HTTP for a user whose view grant leaves out one object.
"""

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse

from netbox_librenms_plugin.tests.test_fixed_platform_built_in_units import SLOT_A, ixr_device
from netbox_librenms_plugin.tests.test_inventory_rule_filters import REAL_NIM
from netbox_librenms_plugin.tests.test_module_write_grants import _all_but, _bay_name, _module_writer, _nim, render
from netbox_librenms_plugin.tests.test_module_write_grants import c8300  # noqa: F401

pytestmark = pytest.mark.django_db

# Distinct words that nothing else on the page carries.
TWIN_TYPE = "Quokka Twin Card"
TWIN_MAKER = "Quokka Works"
HIDDEN_BAY_WORD = "Zebra"


@pytest.mark.parametrize("maker_grant", [None, "view", "change", "view-others"])
@pytest.mark.parametrize("scope", ["covers", "misses"])
def test_the_no_type_warning_names_a_candidate_type_only_with_view_on_it(client, c8300, scope, maker_grant):  # noqa: F811
    """Two types share the NIM model; the warning names the hidden one only as a restricted module type."""
    from dcim.models import Manufacturer, ModuleType

    from netbox_librenms_plugin.tests.view_test_helpers import grant
    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_TYPE_LABEL

    device, entities = c8300
    model = _nim(entities)[0]
    maker = Manufacturer.objects.create(name=TWIN_MAKER, slug="quokka-works")
    twin = ModuleType.objects.create(manufacturer=maker, model=TWIN_TYPE, part_number=model)
    type_scope = None if scope == "covers" else _all_but(ModuleType, twin)
    user = _module_writer(f"type-ambiguity-{scope}-{maker_grant}", type_scope=type_scope)
    if maker_grant == "view-others":
        user = grant(user, "view", Manufacturer, constraints=_all_but(Manufacturer, maker))
    elif maker_grant:
        user = grant(user, maker_grant, Manufacturer)
    client.force_login(user)

    html = render(client, device)

    assert model in html
    assert (TWIN_TYPE in html) is (scope == "covers")
    # The warning names the manufacturer of a shown type only when the user may also see that manufacturer.
    assert (TWIN_MAKER in html) is (scope == "covers" and maker_grant in {"view", "change"})
    assert (RESTRICTED_TYPE_LABEL in html) is (scope == "misses")


@pytest.mark.parametrize("scope", ["covers", "misses"])
def test_the_no_bay_suggestion_names_a_bay_only_with_view_on_it(client, c8300, scope):  # noqa: F811
    """The only bay that fits the NIM row has another name; a hidden bay gives no mapping suggestion."""
    from dcim.models import ModuleBay

    device, entities = c8300
    ModuleBay.objects.filter(device=device, name=_bay_name(entities, REAL_NIM)).delete()
    hidden = ModuleBay.objects.create(device=device, name=f"{HIDDEN_BAY_WORD} entity 1")
    bay_scope = None if scope == "covers" else _all_but(ModuleBay, hidden)
    client.force_login(_module_writer(f"bay-suggestion-{scope}", bay_scope=bay_scope))

    html = render(client, device)

    assert (HIDDEN_BAY_WORD in html) is (scope == "covers")


def _maker_user(name, device, maker_grant, **scopes):
    """Return a module writer who may add type and bay fixes, with *maker_grant* on the device manufacturer."""
    from dcim.models import Manufacturer, ModuleType

    from netbox_librenms_plugin.models import ModuleBayMapping, ModuleTypeMapping
    from netbox_librenms_plugin.tests.view_test_helpers import grant

    user = _module_writer(f"{name}-{maker_grant}", **scopes)
    for model in (ModuleType, ModuleTypeMapping, ModuleBayMapping):
        user = grant(user, "add", model)
    maker = device.device_type.manufacturer
    if maker_grant == "view-others":
        Manufacturer.objects.create(name="Other Works", slug="other-works")
        return grant(user, "view", Manufacturer, constraints=_all_but(Manufacturer, maker))
    return grant(user, maker_grant, Manufacturer) if maker_grant else user


def _fix_link_manufacturers(html, index, *paths):
    """Return the manufacturer prefill of each fix link of row *index* whose href holds one of *paths*."""
    (row,) = re.findall(rf'<tr[^>]*data-ent-index="{index}".*?</tr>', html, flags=re.S)
    queries = [
        parse_qs(urlsplit(href.replace("&amp;", "&")).query)
        for path in paths
        for href in re.findall(rf'href="([^"]*{path}[^"]*)"', row)
    ]
    assert len(queries) == len(paths), row
    return [query.get("manufacturer", []) for query in queries]


@pytest.mark.parametrize("maker_grant", [None, "view", "change", "view-others"])
def test_the_no_type_links_carry_the_device_manufacturer_only_with_view_or_change_on_it(client, c8300, maker_grant):  # noqa: F811
    """No type matches the NIM; Add Type Mapping and Add Module Type carry the maker pk only when the user sees it."""
    from dcim.models import ModuleType

    device, entities = c8300
    ModuleType.objects.filter(model=_nim(entities)[0]).update(model=TWIN_TYPE, part_number="")
    client.force_login(_maker_user("type-fix-maker", device, maker_grant))

    html = render(client, device)

    expected = [str(device.device_type.manufacturer_id)] if maker_grant in {"view", "change"} else []
    assert _fix_link_manufacturers(html, REAL_NIM, "module-type-mappings/add", "module-types/add") == [
        expected,
        expected,
    ]


@pytest.mark.parametrize("maker_grant", [None, "view", "change", "view-others"])
def test_the_no_bay_link_carries_the_device_manufacturer_only_with_view_or_change_on_it(client, c8300, maker_grant):  # noqa: F811
    """The NIM bay has another name; Add Bay Mapping carries the maker pk only when the user sees it."""
    from dcim.models import ModuleBay

    device, entities = c8300
    ModuleBay.objects.filter(device=device, name=_bay_name(entities, REAL_NIM)).delete()
    ModuleBay.objects.create(device=device, name=f"{HIDDEN_BAY_WORD} entity 1")
    client.force_login(_maker_user("bay-fix-maker", device, maker_grant))

    html = render(client, device)

    expected = [str(device.device_type.manufacturer_id)] if maker_grant in {"view", "change"} else []
    assert _fix_link_manufacturers(html, REAL_NIM, "module-bay-mappings/add") == [expected]


@pytest.mark.parametrize("maker_grant", [None, "view", "change", "view-others"])
def test_the_rule_links_carry_the_device_manufacturer_only_with_view_or_change_on_it(maker_grant):
    """Add Carrier Rule omits a hidden maker; Mark Built-in needs it, because it limits the rule that hides units."""
    from dcim.models import Interface, ModuleBay

    from netbox_librenms_plugin.models import CarrierAutoInstallRule, InventoryIgnoreRule
    from netbox_librenms_plugin.tests.view_test_helpers import grant, render_module_tab

    device = ixr_device("rule-link-maker", part_number="3HE00000AAAA01")
    user = _maker_user("rule-link-maker", device, maker_grant)
    for action, model in [("view", Interface), ("view", ModuleBay)]:
        user = grant(user, action, model)
    for model in (CarrierAutoInstallRule, InventoryIgnoreRule):
        user = grant(user, "add", model)

    html = render_module_tab(device, user=user)

    maker = str(device.device_type.manufacturer_id)
    seen = maker_grant in {"view", "change"}
    assert _fix_link_manufacturers(html, SLOT_A, "carrier-auto-install-rules/add") == [[maker] if seen else []]
    assert (reverse("plugins:netbox_librenms_plugin:inventoryignorerule_add") in html) is seen
    assert f"manufacturer={maker}" in html if seen else "manufacturer=" not in html
