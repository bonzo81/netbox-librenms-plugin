"""
The No Type and No Bay warnings of the Modules tab name only the bays and module types that the user may see.

The type ambiguity and the bay mapping suggestion read every object, so a hidden object still decides the row.
Each test renders the real Modules tab over HTTP for a user whose view grant leaves out one object.
"""

import pytest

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
