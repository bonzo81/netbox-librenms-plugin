"""
The No Type warning of the Modules tab names only the module types that the user may see.

The type ambiguity reads every module type, so a hidden type still decides the row.
Each test renders the real Modules tab over HTTP for a user whose view grant leaves out one object.
"""

import pytest

from netbox_librenms_plugin.tests.test_module_write_grants import _all_but, _module_writer, _nim, render
from netbox_librenms_plugin.tests.test_module_write_grants import c8300  # noqa: F401

pytestmark = pytest.mark.django_db

# Distinct words that nothing else on the page carries.
TWIN_TYPE = "Quokka Twin Card"
TWIN_MAKER = "Quokka Works"


@pytest.mark.parametrize("scope", ["covers", "misses"])
def test_the_no_type_warning_names_a_candidate_type_only_with_view_on_it(client, c8300, scope):  # noqa: F811
    """Two types share the NIM model; the warning names the hidden one only as a restricted module type."""
    from dcim.models import Manufacturer, ModuleType

    from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_TYPE_LABEL

    device, entities = c8300
    model = _nim(entities)[0]
    maker = Manufacturer.objects.create(name=TWIN_MAKER, slug="quokka-works")
    twin = ModuleType.objects.create(manufacturer=maker, model=TWIN_TYPE, part_number=model)
    type_scope = None if scope == "covers" else _all_but(ModuleType, twin)
    client.force_login(_module_writer(f"type-ambiguity-{scope}", type_scope=type_scope))

    html = render(client, device)

    assert model in html
    assert (TWIN_TYPE in html) is (scope == "covers")
    assert (TWIN_MAKER in html) is (scope == "covers")
    assert (RESTRICTED_TYPE_LABEL in html) is (scope == "misses")
