"""The banner on the Device page and the VM page for a stored LibreNMS link that the identity rule refuses."""

from collections.abc import Iterator

from dcim.models import Device
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import urlencode
from django.views import View
from utilities.views import get_viewname
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.identity_rule import CheckedRow, Discovery, checked_host_row, checked_oob_row
from netbox_librenms_plugin.librenms_api import LibreNMSAPI, build_librenms_api
from netbox_librenms_plugin.server_mappings import mapped_device_servers, read_mapping
from netbox_librenms_plugin.server_selection import (
    ServerSelectionState,
    get_librenms_sync_device,
    installation_default_server_key,
    resolve_object_server,
)

from ..mixins import LibreNMSAPIMixin, LibreNMSPermissionMixin, NetBoxObjectPermissionMixin

_MODELS = {"device": Device, "virtualmachine": VirtualMachine}


def stored_links(obj) -> Iterator[tuple[str, object]]:
    """Yield each configured server on which *obj*, or its chassis, stores a LibreNMS ID, with the object that holds it."""
    available = LibreNMSAPI.get_available_servers()
    for server_key in mapped_device_servers(obj, active_server=installation_default_server_key()):
        if server_key not in available:
            continue
        holder = get_librenms_sync_device(obj, server_key) or obj
        mapping = read_mapping(holder)
        # A Device that was merged into another one has only the marker of the merge.
        if mapping.own_id(server_key) is not None or mapping.oob_id(server_key) is not None:
            yield server_key, holder


class IdentityBannerView(LibreNMSPermissionMixin, LibreNMSAPIMixin, NetBoxObjectPermissionMixin, View):
    """Return one banner for each stored link of an object that the identity rule refuses; the object page loads it."""

    def get(self, request, object_type, pk):
        """Check the stored links of the object, and render their banners."""
        if object_type not in _MODELS:
            raise Http404("Unsupported object type.")
        obj = self.restrict_object_or_404(_MODELS[object_type], pk=pk)
        banners = [banner for link in stored_links(obj) for banner in self._banners(obj, *link)]
        return render(request, "netbox_librenms_plugin/htmx/identity_banners.html", {"banners": banners})

    def _banners(self, obj, server_key, holder) -> Iterator[dict]:
        self._librenms_api = build_librenms_api(server_key)
        sync_page = reverse(get_viewname(obj, "librenms_sync"), args=[obj.pk])
        # The Sync page of a chassis can refuse the server of a link that another member holds.
        accepted = resolve_object_server(obj, server_key).state is ServerSelectionState.RESOLVED
        for banner in self.identity_banners(holder, lambda: self._rows(holder)):
            yield {
                **banner,
                "server_name": LibreNMSAPI.get_available_servers()[server_key],
                "sync_url": f"{sync_page}?{urlencode({'server_key': server_key})}" if accepted else None,
            }

    def _rows(self, holder) -> Iterator[CheckedRow]:
        """Read and check the rows of the links that *holder* stores."""
        if read_mapping(holder).own_id(self.librenms_api.server_key) is not None:
            yield checked_host_row(self.librenms_api, holder, live=False, discovery=Discovery.NONE)
        yield checked_oob_row(self.librenms_api, holder, live=False)
