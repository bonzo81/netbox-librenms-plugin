"""Content that the plugin adds to the pages of NetBox."""

from netbox.plugins import PluginTemplateExtension

from netbox_librenms_plugin.constants import PERM_VIEW_PLUGIN


class IdentityBannerExtension(PluginTemplateExtension):
    """Load the banner of a refused LibreNMS link on each page of a Device or a VM."""

    models = ["dcim.device", "virtualization.virtualmachine"]

    def alerts(self):
        """Return the element that loads the banner, or nothing for an object without a stored link."""
        from netbox_librenms_plugin.views.base.librenms_sync_view import BaseLibreNMSSyncView
        from netbox_librenms_plugin.views.object_sync.identity_banner import stored_links

        obj, request = self.context["object"], self.context["request"]
        # A request that no URL resolved has no match.
        view_class = getattr(getattr(request.resolver_match, "func", None), "view_class", object)
        # The Sync page shows the banner of its own server.
        if issubclass(view_class, BaseLibreNMSSyncView) or not request.user.has_perm(PERM_VIEW_PLUGIN):
            return ""
        if next(stored_links(obj), None) is None:
            return ""
        return self.render(
            "netbox_librenms_plugin/inc/_identity_banner_placeholder.html", {"object_type": obj._meta.model_name}
        )


template_extensions = [IdentityBannerExtension]
