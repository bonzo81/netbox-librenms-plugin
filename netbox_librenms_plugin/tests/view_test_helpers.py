"""
Shared drivers for tests that call a view's ``get``/``post`` directly.

Production always reaches a view through ``dispatch()``, which runs ``View.setup()`` and binds
``self.request``. The object-scoped lookups read it, so a test that calls ``view.post(request, ...)``
straight would hit an unset attribute. These drivers bind the request the same way.

The builders below give a view a REAL request, a REAL user and REAL permission grants, so the
permission gate, ``restrict()`` and the messages framework all run as they do in production. A
view test that instead patches ``Device``/``Interface`` and stubs ``objects.get`` re-asserts its
own assumptions: a ``MagicMock`` answers any attribute, so such a test stays green while the real
query path is broken. Reserve mocks for the LibreNMS HTTP boundary and for errors a local DB
cannot produce (a lock ``DatabaseError``, a ``save()`` that raises).
"""

import re
from contextlib import contextmanager
from html.parser import HTMLParser
from uuid import uuid4

from netbox_librenms_plugin.constants import PERM_CHANGE_PLUGIN, PERM_VIEW_PLUGIN
from netbox_librenms_plugin.tests.conftest import make_superuser
from netbox_librenms_plugin.tests.lock_conflict_helpers import locks_table


def bind_and_call(view, request, method, **kwargs):
    """Call ``view.<method>(request, **kwargs)`` with the request bound as ``setup()`` binds it."""
    view.setup(request, **kwargs)
    return getattr(view, method)(request, **kwargs)


def post(view, request, **kwargs):
    """
    POST into *view* with the request bound (see :func:`bind_and_call`).

    A request to an import action gets the digest of an import dialog that was opened now, unless it has one.
    """
    from netbox_librenms_plugin.views.imports.actions import DeviceImportHelperMixin, DeviceImportPlanUpdateView

    if isinstance(view, DeviceImportHelperMixin) and not isinstance(view, DeviceImportPlanUpdateView):
        open_dialog(request, kwargs["device_id"])
    return bind_and_call(view, request, "post", **kwargs)


def open_dialog(request, device_id):
    """Give the POST *request* the digest of an import dialog that its user opens now, unless it has one."""
    from netbox_librenms_plugin.views.imports.shown import SHOWN_FIELD

    if SHOWN_FIELD not in request.POST:
        request.POST = request.POST.copy()
        request.POST.update(shown_values(request.user, device_id, request.POST.dict()))


def shown_values(user, device_id, data):
    """Return the digest field of the import dialog that *user* opens now with the row controls in *data*."""
    from netbox_librenms_plugin.import_plan import InvalidImportIntent
    from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView
    from netbox_librenms_plugin.views.imports.shown import SHOWN_FIELD, shown_digest

    request = make_request("get", data, user=user)
    view = DeviceValidationDetailsView()
    view.setup(request, device_id=device_id)
    if view.rebind_api_for_server(data.get("server_key")) is None:
        return {}
    row, refusal = view.read_live_row(device_id)
    if refusal is not None:
        return {}
    try:
        validation, _intent = view.validate_and_apply_selections(device_id, request, row)
    except InvalidImportIntent:
        return {}
    return {SHOWN_FIELD: shown_digest(request, row, validation, view.librenms_api.server_key)}


def with_shown(client, device_id, data):
    """Return *data* with the digest of the import dialog that the user of *client* opens now, unless it has one."""
    from django.contrib.auth import get_user

    from netbox_librenms_plugin.views.imports.shown import SHOWN_FIELD

    return data if SHOWN_FIELD in data else shown_values(get_user(client), device_id, data) | data


def get(view, request, **kwargs):
    """GET into *view* with the request bound (see :func:`bind_and_call`)."""
    return bind_and_call(view, request, "get", **kwargs)


# =============================================================================
# Real users and real permission grants
# =============================================================================
#
# NetBox enforces permissions only through ObjectPermissionBackend, which ignores Django's
# ``user_permissions`` m2m. A grant therefore has to be a real ``ObjectPermission`` row, and the
# user must be re-read afterwards to drop the per-instance permission cache.
# ``make_superuser`` (re-exported from conftest) covers the unconstrained case.


def grant(user, action, model, *, constraints=None, name=None):
    """Grant a real object permission, optionally constrained, and return the user with a fresh permission cache."""
    from core.models import ObjectType
    from django.contrib.auth import get_user_model
    from users.models import ObjectPermission

    op = ObjectPermission.objects.create(
        name=name or f"{user.username}-{action}-{model._meta.model_name}-{ObjectPermission.objects.count()}",
        actions=[action],
        constraints=constraints,
    )
    op.object_types.set([ObjectType.objects.get_for_model(model)])
    op.users.set([user])
    return get_user_model().objects.get(pk=user.pk)


def make_user_with_perms(username, perm_specs, *, constraints=None, plugin_write=True):
    """Create a real non-superuser with exact, optionally constrained grants and optional plugin write access."""
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_user(username=username, password="x")
    if plugin_write:
        from netbox_librenms_plugin.models import LibreNMSSettings

        for action in ("view", "change"):
            user = grant(user, action, LibreNMSSettings, name=f"{username}-plugin-{action}")
    for action, model in perm_specs:
        user = grant(user, action, model, constraints=constraints)
    return user


def plugin_perms():
    """The two plugin permission strings every write view checks."""
    return (PERM_VIEW_PLUGIN, PERM_CHANGE_PLUGIN)


# =============================================================================
# Real requests
# =============================================================================


def make_request(method="post", data=None, *, user=None, path="/", **factory_kwargs):
    """Build a real Django request with a user, session, message storage and django-htmx's ``request.htmx``."""
    from django.contrib.messages.storage.fallback import FallbackStorage
    from django.contrib.sessions.backends.db import SessionStore
    from django.test import RequestFactory
    from django_htmx.middleware import HtmxDetails

    request = getattr(RequestFactory(), method)(path, data if data is not None else {}, **factory_kwargs)
    request.user = user if user is not None else make_superuser()
    request.session = SessionStore()
    request._messages = FallbackStorage(request)
    request.htmx = HtmxDetails(request)
    return request


@contextmanager
def queued_events(user):
    """Open NetBox's request event queue as its request processor does, without the flush; yield its reader."""
    from netbox.context import current_request, events_queue

    request = make_request(user=user)
    request.id = uuid4()
    request_token, queue_token = current_request.set(request), events_queue.set({})

    def read():
        """Return the ``(model name, pk)`` of each queued event."""
        return {(event["object_type"].model, event["object_id"]) for event in events_queue.get().values()}

    try:
        yield read
    finally:
        current_request.reset(request_token)
        events_queue.reset(queue_token)


def queued_request(user):
    """Return the ``copy_safe_request()`` copy that the import view queues with a background job."""
    from uuid import uuid4

    from utilities.request import copy_safe_request

    request = make_request(user=user)
    request.id = uuid4()
    return copy_safe_request(request)


def render_module_tab(device, *, user=None, server_key="default"):
    """Render the Modules tab fragment from its cached snapshot, as a module action re-renders it; return the HTML."""
    from django.urls import reverse

    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    request = make_request(
        "get",
        {"tab": "modules", "server_key": server_key},
        user=user,
        path=reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": device.pk}),
    )
    view = DeviceModuleTableView()
    view.setup(request, pk=device.pk)
    view.cache_only = True
    context = view.get_context_data(request, device, server_key=server_key)
    return view.render_sync_partial(request, device, context["server_key"], {"module_sync": context}).content.decode()


class _SyncTabParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.containers = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div" and attrs.get("id") == "librenms-sync-tabs":
            self.containers.append(attrs)


def sync_tab_attributes(html):
    """Return the attributes of the one rendered sync container."""
    parser = _SyncTabParser()
    parser.feed(str(html))
    parser.close()
    assert len(parser.containers) == 1
    return parser.containers[0]


class _TitledIconParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.icons = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "i" and "title" in attrs:
            self.icons.append(attrs)


def titled_icons(html):
    """Return the attributes of each ``<i>`` with a title, after one HTML unescape."""
    parser = _TitledIconParser()
    parser.feed(str(html))
    parser.close()
    return parser.icons


def assert_titled_icons_are_named(html):
    """Assert each titled icon is an image named by its title, or hidden beside text; return the icons."""
    icons = titled_icons(html)
    assert icons, "the markup has no titled icon"
    for attrs in icons:
        if attrs.get("aria-hidden") == "true":
            continue
        assert attrs.get("role") == "img", attrs
        assert attrs.get("aria-label") == attrs["title"], attrs
    return icons


class _ModuleTabParser(HTMLParser):
    """Collect the forms, the hx-get controls and the member selects of a rendered Modules tab."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.forms, self.links, self.selects, self.submit_buttons = [], [], [], []
        self.manifest = None
        self.table_attrs = {}
        self._open_forms = []
        # The named form <select> that is open, and the open <option> without a value attribute.
        self._select = self._text_option = None
        # A disabled <optgroup> disables each of its options.
        self._group_disabled = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._open_forms.append(
                {"action": attrs.get("action", ""), "id": attrs.get("id"), "fields": {}, "selects": {}}
            )
            self.forms.append(self._open_forms[-1])
        elif tag == "button" and attrs.get("type", "submit") == "submit":
            # A submit button belongs to the form that its form attribute names, else to the form that contains it.
            owner = attrs.get("form") or (self._open_forms[-1]["id"] if self._open_forms else None)
            self.submit_buttons.append({"form": owner, "enabled": "disabled" not in attrs})
        elif tag == "table" and attrs.get("id") == "librenms-module-table":
            self.table_attrs = attrs
        elif tag == "input" and attrs.get("name"):
            self._input(attrs)
        elif tag == "select":
            self._open_select(attrs)
        elif tag == "optgroup" and self._select is not None:
            self._group_disabled = "disabled" in attrs
        elif tag == "option" and self._select is not None:
            self._option(attrs)
        if attrs.get("hx-get"):
            self.links.append({"hx-get": attrs["hx-get"], "action": attrs.get("data-action", "")})

    handle_startendtag = handle_starttag

    def handle_data(self, data):
        if self._text_option is not None:
            self._text_option["text"] += data

    def handle_endtag(self, tag):
        if tag == "form" and self._open_forms:
            self._open_forms.pop()
        elif tag == "option":
            self._text_option = None
        elif tag == "optgroup":
            self._group_disabled = False
        elif tag == "select":
            if self._select is not None:
                # Keyed by the submitted value: an option without a value attribute submits its text.
                options = self._select["options"]
                for option in options:
                    if "text" in option:
                        # A browser strips and collapses ASCII whitespace, not every Unicode space.
                        option["value"] = re.sub(r"[\t\n\f\r ]+", " ", option.pop("text")).strip(" ")
                self._select["shown"]["options"] = {option["value"]: not option["disabled"] for option in options}
                self._submit_select(self._select)
            self._select = self._text_option = None
            self._group_disabled = False

    def _input(self, attrs):
        # A browser submits a checkbox or radio only when it is checked, and "on" without a value.
        toggle = attrs.get("type") in ("checkbox", "radio")
        if self._open_forms and (not toggle or "checked" in attrs):
            self._open_forms[-1]["fields"][attrs["name"]] = attrs.get("value", "on" if toggle else "")
        if attrs.get("type") == "hidden" and attrs["name"].startswith("selection_grant_"):
            self.links.append({"selection_grant": attrs["name"], "value": attrs.get("value", "")})

    def _open_select(self, attrs):
        if attrs.get("data-module") is not None:
            self.selects.append(attrs)
        if self._open_forms and attrs.get("name"):
            self._select = {"fields": self._open_forms[-1]["fields"], "name": attrs["name"], "options": []}
            # Each named select records whether it is enabled and which option values it enables.
            self._select["shown"] = self._open_forms[-1]["selects"][attrs["name"]] = {
                "enabled": "disabled" not in attrs,
                "options": {},
            }

    def _option(self, attrs):
        disabled = "disabled" in attrs or self._group_disabled
        option = {"value": attrs.get("value", ""), "selected": "selected" in attrs, "disabled": disabled}
        self._select["options"].append(option)
        if "value" not in attrs:
            option["text"] = ""
        self._text_option = None if "value" in attrs else option

    @staticmethod
    def _submit_select(select):
        # A browser omits a disabled select; else it submits the last selected option, or the first enabled one.
        if not select["shown"]["enabled"]:
            return
        chosen = next((option for option in reversed(select["options"]) if option["selected"]), None)
        if chosen is None:
            chosen = next((option for option in select["options"] if not option["disabled"]), None)
        if chosen is not None and not chosen["disabled"]:
            select["fields"][select["name"]] = chosen["value"]


def module_tab_forms(html):
    """Return the parsed forms, hx-get controls, member selects and table attributes of a rendered Modules tab."""
    return _ModuleTabParser(html)


def rendered_module_form(html, path_part, ent_index=None):
    """Return ``(action URL, fields)`` of the one rendered form whose URL holds *path_part* for *ent_index*."""
    matches = [
        form
        for form in module_tab_forms(html).forms
        if path_part in form["action"]
        and (
            ent_index is None or str(ent_index) in (form["fields"].get("ent_index"), form["fields"].get("parent_index"))
        )
    ]
    assert len(matches) == 1, f"expected one {path_part} form for {ent_index}, found {len(matches)}"
    return matches[0]["action"], dict(matches[0]["fields"])


def assert_unattributed_module_row(html, ent_index):
    """Assert that each row of *ent_index* renders as unattributed, with no form and no Replace or Move control."""
    rows = re.findall(rf'<tr[^>]*data-ent-index="{ent_index}".*?</tr>', html, flags=re.S)
    parsed = module_tab_forms(html)
    assert rows
    for row in rows:
        assert "data-member-unattributed" in row
        # A Move form names no inventory index, so the row must hold no form and no POST control at all.
        assert module_tab_forms(row).forms == []
        assert "hx-post" not in row
    assert not [
        form
        for form in parsed.forms
        if str(ent_index) in (form["fields"].get("ent_index"), form["fields"].get("parent_index"))
    ]
    assert not [link for link in parsed.links if f"ent_index={ent_index}&" in f"{link.get('hx-get', '')}&"]


def rendered_preview_url(html, ent_index):
    """Return the mismatch preview URL the rendered Replace button of row *ent_index* opens."""
    from urllib.parse import parse_qs, urlsplit

    for link in module_tab_forms(html).links:
        url = link.get("hx-get", "")
        if "module-mismatch-preview" in url and parse_qs(urlsplit(url).query).get("ent_index") == [str(ent_index)]:
            return url
    raise AssertionError(f"row {ent_index} renders no Replace button")


def rendered_preview_query(device, ent_index, *, user=None, server_key="default"):
    """Return the query that the rendered Replace button of row *ent_index* opens the mismatch preview with."""
    from urllib.parse import parse_qsl, urlsplit

    url = rendered_preview_url(render_module_tab(device, user=user, server_key=server_key), ent_index)
    return dict(parse_qsl(urlsplit(url).query))


def move_offer_fields(occupant, source, target_bay_id=None, *, incoming=None, page=None, server_key="default"):
    """
    Return the fields of a Move offer: its token, and the grant of a cached row that reports the compared serial.

    The token signs the *source* module, the target bay, the *occupant* tree and the serial. *incoming* is the LibreNMS
    serial that the offer compared; None takes the source's stored serial. *page* is the device whose Modules page
    offers the Move; None takes the device of the target bay. A cached row of that serial signs the grant; without
    one, the row is added to the page's snapshot.
    """
    from dcim.models import ModuleBay
    from django.core.cache import cache

    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.module_grants import (
        ACTION_MOVE_MODULE,
        RENDER_ATTRIBUTED,
        module_inventory_snapshot_digest,
        sign_module_grant,
    )
    from netbox_librenms_plugin.serial_identity import display, module_subtree_serials
    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.sync_cache import cached_module_inventory
    from netbox_librenms_plugin.utils import coerce_positive_int
    from netbox_librenms_plugin.views.base.modules_view import move_offer_token
    from netbox_librenms_plugin.views.mixins import CacheMixin
    from netbox_librenms_plugin.views.sync.modules import (
        _get_cached_module_snapshot,
        _get_sync_device_for_inventory,
        _never_installable_reason,
    )

    tree = module_subtree_serials(occupant.pk) if occupant is not None else ()
    bay = ModuleBay.objects.get(pk=target_bay_id if occupant is None else occupant.module_bay_id)
    serial = source.serial if incoming is None else incoming
    page = page if page is not None else bay.device
    sync_device = _get_sync_device_for_inventory(page, server_key)
    get_cache_key = CacheMixin().get_cache_key
    snapshot = _get_cached_module_snapshot(sync_device, server_key, get_cache_key)
    inventory = cached_module_inventory(snapshot) if snapshot is not None else []
    # A grant signs only a positive index of an installable row, as the table does; the token signs the serial text.
    # The Move writer looks up the raw index, so only an int index can be the signed row.
    index = next(
        (
            row_index
            for item in inventory
            if display(item.get("entPhysicalSerialNum")) == display(serial)
            and _never_installable_reason(item) is None
            and type(row_index := item.get("entPhysicalIndex")) is int
            and coerce_positive_int(row_index) == row_index
        ),
        None,
    )
    if index is None:
        index = max((coerce_positive_int(item.get("entPhysicalIndex")) or 0 for item in inventory), default=0) + 1
        row = {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": 0,
            "entPhysicalClass": "module",
            "entPhysicalName": "Moved module",
            "entPhysicalModelName": "MOVED-MODULE",
            "entPhysicalSerialNum": serial,
        }
        mapping = read_mapping(sync_device)
        librenms_id = mapping.own_id(server_key) or 1
        inventory = [*inventory, row]
        # The Move check compares the OOB controller of the snapshot, so the extended snapshot keeps it.
        payload = trusted_module_inventory_payload(
            sync_device,
            inventory,
            server_key=server_key,
            librenms_id=librenms_id,
            oob_librenms_id=snapshot.get("oob_librenms_id") if snapshot is not None else mapping.oob_id(server_key),
        )
        cache.set(get_cache_key(sync_device, "inventory", server_key=server_key), payload, timeout=300)
    fingerprint = load_inventory_policy(page.pk).fingerprint
    binding = sign_module_grant(
        page_device_id=page.pk,
        device_id=bay.device_id,
        server_key=server_key,
        action=ACTION_MOVE_MODULE,
        ent_index=index,
        action_target={"module_bay_id": bay.pk},
        inventory_digest=module_inventory_snapshot_digest(inventory),
        policy_fingerprint=fingerprint,
        render_mode=RENDER_ATTRIBUTED,
    )
    return {
        "move_token": str(move_offer_token(source, bay.pk, tree, serial, fingerprint)),
        "inventory_binding": binding,
        "ent_index": str(index),
        "server_key": server_key,
    }


def rendered_modal_form(device, ent_index, path_part, *, user=None, server_key="default"):
    """Return ``(action URL, fields)`` of a form in the modal that the rendered Replace button of row *ent_index* opens."""
    from types import SimpleNamespace

    from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

    query = rendered_preview_query(device, ent_index, user=user, server_key=server_key)
    request = make_request("get", query, user=user)
    view = make_view(ModuleMismatchPreviewView, request, librenms_api=SimpleNamespace(server_key=server_key))
    response = get(view, request, pk=device.pk)
    assert response.status_code == 200, response.content
    return rendered_module_form(response.content.decode(), path_part, ent_index)


def _message_level(name):
    """Map a message name to its level constant because NetBox remaps error tags to ``danger``."""
    from django.contrib import messages

    levels = {
        "debug": messages.DEBUG,
        "info": messages.INFO,
        "success": messages.SUCCESS,
        "warning": messages.WARNING,
        "error": messages.ERROR,
    }
    try:
        return levels[name.lower()]
    except (AttributeError, KeyError):
        raise ValueError(f"unknown message level {name!r}") from None


def messages_on(request):
    """Return the messages recorded on *request* as ``[(level_name, text), ...]``."""
    from django.contrib.messages import constants, get_messages

    names = {level: name.lower() for name, level in constants.DEFAULT_LEVELS.items()}
    return [(names.get(m.level, str(m.level)), str(m.message)) for m in get_messages(request)]


def message_texts(request, level=None):
    """Return the recorded message texts, optionally only those at *level* (e.g. ``"error"``)."""
    from django.contrib.messages import get_messages

    wanted = None if level is None else _message_level(level)
    return [str(m.message) for m in get_messages(request) if wanted is None or m.level == wanted]


@contextmanager
def change_logging(request):
    """Run the block as NetBox runs *request*: each save in it records a change record."""
    from netbox.context_managers import event_tracking

    request.id = uuid4()
    with event_tracking(request):
        yield


def update_change(obj):
    """Return the one change-log record of an update of *obj*."""
    from core.models import ObjectChange
    from django.contrib.contenttypes.models import ContentType

    return ObjectChange.objects.get(
        changed_object_type=ContentType.objects.get_for_model(obj), changed_object_id=obj.pk, action="update"
    )


def assert_update_logged(obj, field, before, after):
    """Assert the one change-log record of the update of *obj* holds *field* (a dotted path) before and after."""
    change = update_change(obj)
    assert change.prechange_data is not None, "the update has no before-state"
    logged = []
    for data in (change.prechange_data, change.postchange_data):
        for key in field.split("."):
            data = data[key]
        logged.append(data)
    assert logged == [before, after]


def missing_pk(model, offset=1000):
    """Return a primary key that is above every current row for *model*."""
    highest_pk = model.objects.order_by("-pk").values_list("pk", flat=True).first()
    return (highest_pk or 0) + offset


def trusted_module_inventory_payload(device, inventory, *, server_key="default", librenms_id=1, oob_librenms_id=None):
    """Build a module inventory payload bound to the device's verified current LibreNMS mapping and OOB controller."""
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.sync_cache import module_inventory_cache_payload, module_snapshot_serial_context
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

    seed_mapping(device, server_key, own=librenms_id)
    # cf is a cached_property over the applicable custom fields: drop it so the next read sees the write.
    device.__dict__.pop("cf", None)
    # Read the chassis from the database, as the production writer does, not from cached relations.
    serial_context = module_snapshot_serial_context(load_inventory_policy(device.pk), device)
    return module_inventory_cache_payload(inventory, librenms_id, oob_librenms_id, serial_context=serial_context)


# The root of a stack inventory: module sync gives a row a member only below a member row of a stack.
STACK_ROOT_INDEX = 9000


def stack_root_row():
    """Return the ``stack`` root row that holds the member chassis rows of a stack inventory."""
    return {
        "entPhysicalIndex": STACK_ROOT_INDEX,
        "entPhysicalContainedIn": 0,
        "entPhysicalClass": "stack",
        "entPhysicalName": "Stack",
        "entPhysicalSerialNum": "",
    }


def stack_inventory(rows, members, *, on_member=None):
    """
    Return *rows* as the stack inventory of the Virtual Chassis *members*.

    Each root ``chassis`` row moves under a stack root at the position of the member whose serial
    it carries, else of the next member without a row. Each member without a row gets a chassis
    row with the member's serial, so the stack names every member, as only a member row serial
    names a member. *on_member* maps a row index to a member position: that row moves under the
    member's chassis row.
    """
    from netbox_librenms_plugin.utils import coerce_positive_int

    rows = [dict(row) for row in rows]
    free = list(members)
    chassis = [
        row for row in rows if row.get("entPhysicalContainedIn") == 0 and row.get("entPhysicalClass") == "chassis"
    ]
    owners = {}
    # A row that carries a member's serial takes that member first, so a serial-less row cannot take it.
    for row in chassis:
        owner = next(
            (member for member in free if member.serial and member.serial == row.get("entPhysicalSerialNum")), None
        )
        if owner is not None:
            free.remove(owner)
            owners[id(row)] = owner
    for row in chassis:
        if id(row) not in owners:
            assert free, "stack_inventory needs a member for each root chassis row"
            owners[id(row)] = free.pop(0)
        row.update(entPhysicalContainedIn=STACK_ROOT_INDEX, entPhysicalParentRelPos=owners[id(row)].vc_position)
    # The page reads each index as a positive int, so "9000" and 9000 are the same index; it skips any other value.
    used = {index for row in rows if (index := coerce_positive_int(row.get("entPhysicalIndex"))) is not None}
    assert STACK_ROOT_INDEX not in used, "stack_inventory needs a free index for the stack root"
    extra = []
    for member in free:
        index = STACK_ROOT_INDEX + 1 + member.vc_position
        assert index not in used, f"stack_inventory needs a free index for member {member.vc_position}"
        extra.append(
            {
                "entPhysicalIndex": index,
                "entPhysicalContainedIn": STACK_ROOT_INDEX,
                "entPhysicalClass": "chassis",
                "entPhysicalName": f"Member {member.vc_position}",
                "entPhysicalSerialNum": member.serial,
                "entPhysicalParentRelPos": member.vc_position,
            }
        )
    # Only a member chassis row names a member; another row under the root stays in the inventory.
    member_rows = {
        row["entPhysicalParentRelPos"]: row["entPhysicalIndex"]
        for row in [*chassis, *extra]
        if coerce_positive_int(row.get("entPhysicalIndex")) is not None
    }
    placements = {coerce_positive_int(index): position for index, position in (on_member or {}).items()}
    assert None not in placements, "stack_inventory: each on_member key must be a positive index"
    assert len(placements) == len(on_member or {}), "stack_inventory: two on_member keys name one index"
    indices = {coerce_positive_int(row.get("entPhysicalIndex")) for row in rows}
    assert placements.keys() <= indices, "stack_inventory: an on_member key names no row"
    for row in rows:
        if (index := coerce_positive_int(row.get("entPhysicalIndex"))) in placements:
            position = placements[index]
            assert position in member_rows, f"stack_inventory: member {position} has no chassis row with an index"
            row["entPhysicalContainedIn"] = member_rows[position]
    return [stack_root_row(), *rows, *extra]


def assert_locked_before_update(captured, table):
    """Verify that exactly one ``SELECT ... FOR UPDATE`` locks *table* before its update."""
    statements = [q["sql"] for q in captured.captured_queries]
    quoted_table = f'"{table.lower()}"'
    locks = [i for i, sql in enumerate(statements) if quoted_table in sql.lower() and "for update" in sql.lower()]
    updates = [i for i, sql in enumerate(statements) if sql.lower().lstrip().startswith(f"update {quoted_table}")]
    assert locks, f"{table} was never locked with SELECT ... FOR UPDATE"
    assert updates, f"{table} was never updated, so the lock ordering is untested"
    assert len(locks) == len(updates) == 1, (
        f"{table} must have exactly one lock/update pair: locks={locks} updates={updates}"
    )
    assert locks[0] < updates[0], f"{table} was updated before it was locked: locks={locks} updates={updates}"


def first_serial_lock(statements, model, serial):
    """Return the index of the first captured statement that takes a serial identity lock of *serial* on *model*."""
    from django.db import connection, transaction
    from django.test.utils import CaptureQueriesContext

    from netbox_librenms_plugin.serial_identity import SerialRules, assignment_lock

    # The lock statements of the serial itself; a lock of another identity does not count.
    with transaction.atomic(), CaptureQueriesContext(connection) as own:
        assignment_lock([serial], model=model, rules=SerialRules.load())
    locks = {query["sql"] for query in own.captured_queries if "pg_advisory_xact_lock" in query["sql"]}
    assert locks, f"{serial!r} has no serial identity lock"
    return next(i for i, sql in enumerate(statements) if sql in locks)


def first_table_lock(statements, model):
    """Return the index of the first captured statement that locks rows of the *model* table, by any predicate."""
    return next(i for i, sql in enumerate(statements) if locks_table(sql, model))


def retype_shape(target, shape, new_maker):
    """Give *target* two serials that only the rule of *new_maker* keys to one value: on chassis members or on modules."""
    from dcim.models import VirtualChassis

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import install_module, make_device, make_module_bay, make_virtual_chassis

    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=new_maker
    )
    if shape == "chassis-members":
        target.serial = "XABC"
        target.save()
        member = make_device(f"{target.name}-member", serial="ABC")
        chassis = make_virtual_chassis(f"{target.name}-chassis", target, member)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=target)
    else:
        for number, serial in ((1, "XABC"), (2, "ABC")):
            make_module_bay(target, f"Slot {number}", position=str(number))
            install_module(target, f"Slot {number}", f"{target.name}-card-{number}".upper(), serial=serial)
    target.refresh_from_db()


# =============================================================================
# Real views
# =============================================================================


def make_view(view_class, request=None, *, librenms_api=None, **attrs):
    """Instantiate and bind a real view with the configured LibreNMS client."""
    from netbox_librenms_plugin.librenms_api import LibreNMSAPI

    view = view_class()
    if librenms_api is not False:
        if librenms_api is None:
            librenms_api = LibreNMSAPI()
        view._librenms_api = librenms_api
    view.setup(request if request is not None else make_request())
    for name, value in attrs.items():
        setattr(view, name, value)
    return view
