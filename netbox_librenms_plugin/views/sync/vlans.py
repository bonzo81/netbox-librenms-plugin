from dataclasses import dataclass, field

from dcim.models import Device
from django.contrib import messages
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View
from ipam.models import VLAN, VLANGroup
from utilities.exceptions import PermissionsViolation

from netbox_librenms_plugin.sync_cache import (
    SyncTab,
    apply_request_cache_transition,
    schedule_request_cache_mutation,
)
from netbox_librenms_plugin.sync_query import page_query_url
from netbox_librenms_plugin.transactions import saved_in_scope
from netbox_librenms_plugin.utils import (
    acquire_advisory_transaction_lock,
    index_vlan_source_rows,
    normalize_vlan_vid,
    vlan_source_namer,
)
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    groupless_vlan_q,
    preferred_groupless_vlans,
)

_VID_PREVIEW_LIMIT = 32
VLAN_CONFLICT_SIGNING_SALT = "netbox_librenms_plugin.vlan_conflict"


@dataclass
class _SelectedVLANVIDs:
    """Hold canonical selected VIDs and every rejected request value."""

    vids: list[str]
    errors: list[str]

    def __iter__(self):
        return iter(self.vids)


@dataclass
class _VLANSyncOutcome:
    """Collect the observable outcomes of one VLAN synchronization request."""

    created_count: int = 0
    updated_count: int = 0
    skipped_count: int = 0
    group_missing_count: int = 0
    permission_skipped_count: int = 0
    ambiguous_count: int = 0
    duplicate_source_count: int = 0
    source_missing_count: int = 0
    concurrent_change_count: int = 0
    invalid_vid_count: int = 0
    invalid_name_count: int = 0
    name_taken_count: int = 0
    stale_name_count: int = 0
    add_permission_skipped_count: int = 0
    change_permission_skipped_count: int = 0
    confirmation_error_count: int = 0
    conflicts: list[dict] = field(default_factory=list)

    def success_parts(self):
        """Return summary fragments for successful synchronization outcomes."""
        parts = []
        if self.created_count:
            parts.append(f"{self.created_count} created")
        if self.updated_count:
            parts.append(f"{self.updated_count} updated")
        if self.skipped_count:
            parts.append(f"{self.skipped_count} unchanged")
        return parts

    def skip_reasons(self):
        """Return summary fragments for rejected synchronization outcomes."""
        reasons = []
        if self.group_missing_count:
            reasons.append(f"{self.group_missing_count} skipped (VLAN group missing)")
        if self.permission_skipped_count:
            reasons.append(f"{self.permission_skipped_count} skipped (change permission missing)")
        if self.add_permission_skipped_count:
            reasons.append(f"{self.add_permission_skipped_count} skipped (add permission constraints)")
        if self.change_permission_skipped_count:
            reasons.append(f"{self.change_permission_skipped_count} skipped (change permission constraints)")
        if self.ambiguous_count:
            reasons.append(f"{self.ambiguous_count} skipped (VLAN match ambiguous)")
        if self.duplicate_source_count:
            reasons.append(f"{self.duplicate_source_count} skipped (duplicate source VID)")
        if self.source_missing_count:
            reasons.append(f"{self.source_missing_count} skipped (source row missing)")
        if self.concurrent_change_count:
            reasons.append(f"{self.concurrent_change_count} skipped (concurrent VLAN change)")
        if self.invalid_vid_count:
            reasons.append(f"{self.invalid_vid_count} skipped (invalid VLAN VID)")
        if self.invalid_name_count:
            reasons.append(f"{self.invalid_name_count} skipped (invalid VLAN name)")
        if self.name_taken_count:
            reasons.append(f"{self.name_taken_count} skipped (VLAN name already in the group)")
        if self.stale_name_count:
            reasons.append(f"{self.stale_name_count} skipped (VLAN name changed after display)")
        if self.confirmation_error_count:
            reasons.append(f"{self.confirmation_error_count} skipped (confirmation no longer current)")
        return reasons


def _vid_preview(value):
    """Return a bounded, printable form of one rejected VID for a user-facing message."""
    text = str(value) if value not in (None, "") else "empty"
    return text if len(text) <= _VID_PREVIEW_LIMIT else f"{text[:_VID_PREVIEW_LIMIT]}..."


def _acquire_global_vlan_locks(vids):
    """Lock global VLAN VIDs in stable order for the current transaction."""
    for vid in sorted(set(vids)):
        acquire_advisory_transaction_lock(f"netbox-librenms-plugin:global-vlan:{vid}")


class SyncVLANsView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View):
    """Create or update NetBox VLANs from a LibreNMS source snapshot."""

    required_object_permissions = {
        "POST": [
            # The owner device is resolved through a restricted queryset (see get_object), so
            # state that read here: a missing grant is an explicit 403, not a 404 at the lookup.
            ("view", Device),
            ("add", VLAN),
            ("change", VLAN),
        ],
    }

    def _required_post_permissions(self, request):
        """Require VLANGroup access when a selected row or a signed intent names a group."""
        permissions = list(type(self).required_object_permissions["POST"])
        if self._post_names_a_vlan_group(request):
            permissions.append(("view", VLANGroup))
        return permissions

    @classmethod
    def _post_names_a_vlan_group(cls, request):
        """Report whether this POST targets a VLAN group through a row field or a signed intent."""
        for vid_str in cls._selected_vlan_vids(request):
            if request.POST.get(f"vlan_group_{vid_str}"):
                return True
        # A confirmation carries its target group in the signed payload, with no companion field.
        for token in request.POST.getlist("conflict_intent"):
            try:
                _vid, payload = cls._load_conflict_intent(token)
            except (KeyError, TypeError, ValueError, signing.BadSignature, signing.SignatureExpired):
                continue
            if payload.get("target_group_id"):
                return True
        return False

    def post(self, request, object_type: str, object_id: int):
        """
        Process sync request.

        Expected POST data:
        - action: 'create_vlans'
        - select: List of VLAN IDs to create
        - vlan_group_{vid}: Per-row VLAN group selection

        Args:
            request (HttpRequest): The request that contains the VLAN synchronization data.
            object_type (str): The type of the target object.
            object_id (int): The target object's ID.

        Returns:
            HttpResponse: A permission error, confirmation disclosure, or synchronization redirect.

        Raises:
            Http404: If the object type is invalid or no permitted device matches the object ID.

        """
        self.required_object_permissions = {"POST": self._required_post_permissions(request)}

        # Check both plugin write and NetBox object permissions
        if error := self.require_all_permissions("POST"):
            return error

        obj = self.get_object(object_type, object_id)
        # Use the exact server the user was viewing; an unknown, malformed or repeated key writes nothing.
        self._post_server_key = self.rebind_api_for_posted_server(request.POST)
        if self._post_server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self._redirect(object_type, object_id)
        action = request.POST.get("action", "")

        if action == "create_vlans":
            return self._handle_create_vlans(request, obj, object_type, object_id)
        else:
            messages.error(request, "Invalid action specified.")
            return self._redirect(object_type, object_id)

    def get_object(self, object_type: str, object_id: int):
        """Get the target object (Device or VM)."""
        if object_type == "device":
            return self.restrict_object_or_404(Device, pk=object_id)
        raise Http404("Invalid object type.")

    def _redirect(self, object_type: str, object_id: int):
        """Redirect back to sync page with VLAN tab active."""
        url = self.get_vlan_tab_url(object_type, object_id)
        if self.request.htmx:
            return HttpResponse("", headers={"HX-Redirect": url})
        return redirect(url)

    def get_vlan_tab_url(self, object_type: str, object_id: int) -> str:
        """Return the URL for the VLAN synchronization tab, with the page query the request carries."""
        url_name = (
            "dcim:device_librenms_sync"
            if object_type == "device"
            else "plugins:netbox_librenms_plugin:vm_librenms_sync"
        )
        server_key = getattr(self, "_post_server_key", None) or self.librenms_api.server_key
        # The action URL carries the page query, so the tab comes back with every tab's filters and page.
        return page_query_url(
            self.request, reverse(url_name, kwargs={"pk": object_id}), {"tab": "vlans", "server_key": server_key}
        )

    @staticmethod
    def _vlan_state(vlan: VLAN) -> dict:
        """Return the mutable VLAN state protected by a confirmation intent."""
        return {
            "vid": vlan.vid,
            "group_id": vlan.group_id,
            "site_id": vlan.site_id,
            "name": vlan.name,
        }

    def _build_conflict(self, *, vlan, proposed_name, obj, object_type, server_key):
        """Return one VLAN rename disclosure with its signed confirmation intent."""
        payload = {
            "vid": vlan.vid,
            "object_type": object_type,
            "object_pk": str(obj.pk),
            "server_key": server_key,
            "target_group_id": vlan.group_id,
            "vlan_pk": str(vlan.pk),
            "vlan_state": self._vlan_state(vlan),
            "proposed_name": proposed_name,
        }
        return {
            "vid": vlan.vid,
            "group": str(vlan.group or vlan.site or "Global"),
            "group_id": vlan.group_id,
            "current_name": vlan.name,
            "proposed_name": proposed_name,
            "intent": signing.dumps(payload, salt=VLAN_CONFLICT_SIGNING_SALT, compress=True),
        }

    def _render_conflicts(self, request, conflicts, obj, object_type, object_id):
        """Render VLAN rename disclosures for an HTMX or native form submission."""
        context = {
            "conflicts": conflicts,
            "object_type": object_type,
            "object": obj,
            "server_key": self._post_server_key,
            "cancel_url": self.get_vlan_tab_url(object_type, object_id),
        }
        if request.htmx:
            template_name = "netbox_librenms_plugin/htmx/vlan_conflicts.html"
        else:
            context["full_page"] = True
            template_name = "netbox_librenms_plugin/vlan_conflicts_page.html"
        return render(request, template_name, context)

    @staticmethod
    def _load_conflict_intent(token):
        """Verify one signed conflict intent and return its canonical VID and payload."""
        payload = signing.loads(token, salt=VLAN_CONFLICT_SIGNING_SALT, max_age=3600)
        if not isinstance(payload, dict) or (vid := normalize_vlan_vid(payload.get("vid"))) is None:
            raise signing.BadSignature("Invalid VLAN conflict intent.")
        return str(vid), payload

    def _load_force_intents(self, request, obj, object_type, server_key):
        """Validate submitted conflict intents and return them by canonical VID."""
        intents = {}
        errors = []
        for token in request.POST.getlist("conflict_intent"):
            try:
                vid, payload = self._load_conflict_intent(token)
                if (
                    payload.get("object_type") != object_type
                    or str(payload.get("object_pk")) != str(obj.pk)
                    or payload.get("server_key") != server_key
                ):
                    raise signing.BadSignature("Conflict intent belongs to another sync context.")
                if vid in intents:
                    raise signing.BadSignature("Duplicate conflict intent.")
                intents[vid] = payload
            except (KeyError, TypeError, ValueError, signing.BadSignature, signing.SignatureExpired):
                errors.append("VLAN confirmation is invalid or has expired. Refresh the VLAN data and try again.")
        return intents, errors

    def _apply_confirmed_vlan_change(
        self,
        *,
        payload,
        proposed_name,
        row_vlan_group,
        targets,
        changeable_vlans,
        user,
    ):
        """Recheck and apply one signed VLAN rename while the target row is locked."""
        target_group_id = row_vlan_group.pk if row_vlan_group is not None else None
        if payload.get("target_group_id") != target_group_id or payload.get("proposed_name") != proposed_name:
            raise ValueError("The VLAN target changed after confirmation. Refresh the VLAN data and try again.")

        vlan = changeable_vlans.select_for_update(of=("self",)).filter(pk=payload.get("vlan_pk")).first()
        if vlan is None:
            raise ValueError("The existing VLAN is no longer available in your change scope.")
        if not targets.filter(pk=vlan.pk).exists() or payload.get("vlan_state") != self._vlan_state(vlan):
            raise ValueError("The existing VLAN changed after confirmation. Refresh the VLAN data and try again.")
        if targets.exclude(pk=vlan.pk).exists():
            raise ValueError("The VLAN scope is now ambiguous. Refresh the VLAN data and try again.")

        vlan.snapshot()
        vlan.name = proposed_name
        try:
            with transaction.atomic():
                vlan.save(update_fields=["name", "last_updated"])
                if not saved_in_scope(vlan, user, "change"):
                    raise PermissionsViolation()
        except IntegrityError as exc:
            raise ValueError(
                "The proposed VLAN name already exists in the selected group. Refresh the VLAN data and try again."
            ) from exc
        return vlan

    @classmethod
    def _selected_vlan_vids(cls, request, force_intents=None):
        """
        Return the VLAN VIDs this POST selects.

        Pass the validated ``force_intents`` map to get the exact work list. Pass None, before the
        intents can be validated, to get every VID the POST names: a superset, so the permission gate
        can never be narrower than the work the request goes on to do.
        """

        def canonicalize(values):
            vids = []
            errors = []
            for value in values:
                vid = normalize_vlan_vid(value)
                if vid is None:
                    errors.append(f"VLAN {_vid_preview(value)}: the LibreNMS VID is invalid; skipped.")
                    continue
                canonical = str(vid)
                if canonical not in vids:
                    vids.append(canonical)
            return _SelectedVLANVIDs(vids, list(dict.fromkeys(errors)))

        if force_intents is None:
            named_vids = request.POST.getlist("select")
            if "sync_one" in request.POST:
                named_vids.append(request.POST.get("sync_one"))
            named_vids.extend(request.POST.getlist("force_conflict"))
            for token in request.POST.getlist("conflict_intent"):
                try:
                    vid, _payload = cls._load_conflict_intent(token)
                    named_vids.append(vid)
                except (KeyError, TypeError, ValueError, signing.BadSignature, signing.SignatureExpired):
                    continue
            return canonicalize(named_vids)

        if request.POST.get("force_all"):
            return canonicalize(force_intents)
        if request.POST.get("confirm_conflicts"):
            confirmed = canonicalize(request.POST.getlist("force_conflict"))
            return _SelectedVLANVIDs(
                [vid for vid in force_intents if vid in set(confirmed.vids)],
                confirmed.errors,
            )
        if "sync_one" in request.POST:
            return canonicalize([request.POST.get("sync_one")])
        return canonicalize(request.POST.getlist("select"))

    @staticmethod
    def _selected_global_vids(request, selected_vlans, librenms_vlans, force_intents):
        """Return selected global VIDs that require advisory transaction locks."""
        global_vids = []
        for vid_str in selected_vlans:
            vid = normalize_vlan_vid(vid_str)
            if vid is None:
                continue
            force_payload = force_intents.get(str(vid))
            if force_payload is not None:
                target_group_id = force_payload.get("target_group_id")
            else:
                group_field = f"vlan_group_{vid}"
                if group_field not in request.POST:
                    continue
                target_group_id = request.POST.get(group_field)
            if vid in librenms_vlans and not target_group_id:
                global_vids.append(vid)
        return global_vids

    def _resolve_row_vlan_group(self, request, vid, force_payload, outcome):
        """Resolve one selected VLAN group without falling back to global scope."""
        if force_payload is not None:
            group_id = force_payload.get("target_group_id")
        else:
            group_field = f"vlan_group_{vid}"
            if group_field not in request.POST:
                messages.error(
                    request,
                    f"VLAN {vid}: the VLAN group selection is missing. Refresh the VLAN data and try again.",
                )
                outcome.group_missing_count += 1
                return None, False
            group_id = request.POST.get(group_field)
        if group_id is None or group_id == "":
            return None, True

        try:
            return self.restricted_queryset(VLANGroup).get(pk=int(group_id)), True
        except (ValueError, VLANGroup.DoesNotExist):
            if force_payload is not None:
                messages.error(
                    request,
                    f"VLAN {vid}: the confirmed VLAN group is no longer available. "
                    "Refresh the VLAN data and try again.",
                )
                outcome.confirmation_error_count += 1
            else:
                messages.error(
                    request,
                    f"VLAN {vid}: the selected VLAN group no longer exists; skipped to avoid "
                    "creating it in the wrong scope.",
                )
                outcome.group_missing_count += 1
            return None, False

    @staticmethod
    def _validated_vlan_name(request, vid, vlan_data, outcome, source_name):
        """Validate one proposed VLAN name at the NetBox model boundary."""
        name = source_name(vlan_data, vid)
        try:
            VLAN._meta.get_field("name").clean(name, None)
        except ValidationError:
            messages.error(request, f"VLAN {vid}: the LibreNMS name is invalid; skipped.")
            outcome.invalid_name_count += 1
            return None
        return name

    @staticmethod
    def _name_is_the_displayed_name(request, vid, name, outcome):
        """Return whether the page showed *name* for this VID, so a rule change never writes an unseen name."""
        if request.POST.get(f"expected_vlan_name_{vid}") == name:
            return True
        messages.error(
            request,
            f"VLAN {vid}: the proposed VLAN name changed after the page was shown. "
            "Refresh the VLAN data and try again.",
        )
        outcome.stale_name_count += 1
        return False

    def _apply_force_payload(
        self,
        request,
        *,
        vid,
        force_payload,
        proposed_name,
        row_vlan_group,
        targets,
        changeable_vlans,
        outcome,
    ):
        """Apply a confirmed rename and report whether this row was consumed."""
        if force_payload is None:
            return False
        try:
            self._apply_confirmed_vlan_change(
                payload=force_payload,
                proposed_name=proposed_name,
                row_vlan_group=row_vlan_group,
                targets=targets,
                changeable_vlans=changeable_vlans,
                user=request.user,
            )
        except PermissionsViolation:
            messages.error(
                request,
                f"VLAN {vid}: the renamed VLAN is outside your change permission constraints; skipped.",
            )
            outcome.change_permission_skipped_count += 1
        except ValueError as exc:
            messages.error(request, f"VLAN {vid}: {exc}")
            outcome.confirmation_error_count += 1
        else:
            outcome.updated_count += 1
        return True

    @staticmethod
    def _target_vlans(vid, row_vlan_group, device):
        """Return the VLANs that a row may write for *device*, whatever the caller may view."""
        if row_vlan_group is not None:
            return VLAN.objects.filter(vid=vid, group=row_vlan_group)
        return preferred_groupless_vlans(VLAN.objects.filter(groupless_vlan_q([device]), vid=vid))

    @staticmethod
    def _create_vlan(request, *, targets, group, vid, name, outcome):
        """Create one VLAN or resolve the row created by a concurrent request."""
        try:
            with transaction.atomic():
                vlan = VLAN.objects.create(vid=vid, group=group, name=name, status="active")
                if not saved_in_scope(vlan, request.user, "add"):
                    raise PermissionsViolation()
            return vlan, True
        except PermissionsViolation:
            messages.error(
                request,
                f"VLAN {vid}: the new VLAN is outside your add permission constraints; skipped.",
            )
            outcome.add_permission_skipped_count += 1
            return None, False
        except IntegrityError:
            try:
                return targets.get(), False
            except VLAN.MultipleObjectsReturned:
                messages.error(
                    request,
                    f"VLAN {vid}: several VLANs match this VID and scope; skipped to avoid renaming the wrong one.",
                )
                outcome.ambiguous_count += 1
            except VLAN.DoesNotExist:
                # NetBox keeps VLAN names unique in a group, and a VLAN name rule can make two VIDs share a name.
                if VLAN.objects.filter(group=group, name=name).exists():
                    messages.error(request, f'VLAN {vid}: the VLAN group already has a VLAN named "{name}"; skipped.')
                    outcome.name_taken_count += 1
                else:
                    messages.error(
                        request,
                        f"VLAN {vid}: the VLAN could not be resolved after a concurrent change; skipped.",
                    )
                    outcome.concurrent_change_count += 1
            return None, False

    def _find_or_create_vlan(self, request, *, vid, row_vlan_group, targets, name, outcome):
        """Resolve one scoped VLAN or create it under the caller's constraints."""
        try:
            return targets.get(), False
        except VLAN.MultipleObjectsReturned:
            messages.error(
                request,
                f"VLAN {vid}: several VLANs match this VID and scope; skipped to avoid renaming the wrong one.",
            )
            outcome.ambiguous_count += 1
            return None, False
        except VLAN.DoesNotExist:
            return self._create_vlan(
                request,
                targets=targets,
                group=row_vlan_group,
                vid=vid,
                name=name,
                outcome=outcome,
            )

    def _lock_changeable_vlan(self, request, *, vlan, vid, created, targets, changeable_vlans, outcome):
        """Authorize and lock an existing VLAN before comparing its mutable state."""
        if created:
            return vlan
        try:
            changeable_vlans.get(pk=vlan.pk)
        except VLAN.DoesNotExist:
            messages.error(
                request,
                f"VLAN {vid}: an existing VLAN in this scope is outside your change permission; skipped.",
            )
            outcome.permission_skipped_count += 1
            return None

        vlan = self.relock_scoped_row(VLAN, pk=vlan.pk)
        # The VLAN can leave the scope of the row before the lock.
        if vlan is None or not targets.filter(pk=vlan.pk).exists():
            messages.error(
                request,
                f"VLAN {vid}: the VLAN could not be resolved after a concurrent change; skipped.",
            )
            outcome.concurrent_change_count += 1
            return None
        return vlan

    def _sync_selected_vlan(
        self,
        request,
        *,
        vid_str,
        librenms_vlans,
        source_name,
        duplicate_source_vids,
        force_intents,
        changeable_vlans,
        obj,
        object_type,
        outcome,
    ):
        """Process one selected LibreNMS VLAN inside the batch transaction."""
        vid = normalize_vlan_vid(vid_str)
        if vid is None:
            return
        if vid in duplicate_source_vids:
            messages.error(request, f"VLAN {vid}: duplicate source rows use this VID; skipped.")
            outcome.duplicate_source_count += 1
            return
        vlan_data = librenms_vlans.get(vid)
        if not vlan_data:
            messages.error(request, f"VLAN {vid}: no source row matches this VID; skipped.")
            outcome.source_missing_count += 1
            return

        force_payload = force_intents.get(str(vid))
        row_vlan_group, group_is_valid = self._resolve_row_vlan_group(request, vid, force_payload, outcome)
        if not group_is_valid:
            return
        targets = self._target_vlans(vid, row_vlan_group, obj)
        name = self._validated_vlan_name(request, vid, vlan_data, outcome, source_name)
        if name is None:
            return
        # A confirmation carries its own signed name, which _apply_confirmed_vlan_change checks.
        if force_payload is None and not self._name_is_the_displayed_name(request, vid, name, outcome):
            return
        if self._apply_force_payload(
            request,
            vid=vid,
            force_payload=force_payload,
            proposed_name=name,
            row_vlan_group=row_vlan_group,
            targets=targets,
            changeable_vlans=changeable_vlans,
            outcome=outcome,
        ):
            return

        vlan, created = self._find_or_create_vlan(
            request,
            vid=vid,
            row_vlan_group=row_vlan_group,
            targets=targets,
            name=name,
            outcome=outcome,
        )
        if vlan is None:
            return
        vlan = self._lock_changeable_vlan(
            request,
            vlan=vlan,
            vid=vid,
            created=created,
            targets=targets,
            changeable_vlans=changeable_vlans,
            outcome=outcome,
        )
        if vlan is None:
            return

        if created:
            outcome.created_count += 1
        elif vlan.name != name:
            outcome.conflicts.append(
                self._build_conflict(
                    vlan=vlan,
                    proposed_name=name,
                    obj=obj,
                    object_type=object_type,
                    server_key=self._post_server_key,
                )
            )
        else:
            outcome.skipped_count += 1

    @staticmethod
    def _report_outcome(request, outcome):
        """Add one batch summary message without claiming rejected rows as successes."""
        parts = outcome.success_parts()
        skip_reasons = outcome.skip_reasons()
        if parts:
            messages.success(request, f"VLANs synced: {', '.join(parts + skip_reasons)}.")
        elif skip_reasons:
            messages.warning(request, f"No VLANs synced: {', '.join(skip_reasons)}.")
        elif not outcome.conflicts:
            messages.warning(request, "No VLANs were created or updated.")

    def _handle_create_vlans(self, request, obj, object_type, object_id):
        """
        Create selected VLANs and disclose name changes that require confirmation.

        Reads per-row VLAN group selections from form fields named 'vlan_group_{vid}'.

        Args:
            request (HttpRequest): The request that contains the selected VLAN data.
            obj (Device): The device that owns the synchronization request.
            object_type (str): The type of the target object.
            object_id (int): The target object's ID.

        Returns:
            HttpResponse: A confirmation disclosure or redirect to the VLAN synchronization page.

        """
        force_intents, intent_errors = self._load_force_intents(
            request,
            obj,
            object_type,
            self._post_server_key,
        )
        selection = self._selected_vlan_vids(request, force_intents)
        selected_vlans = selection.vids
        outcome = _VLANSyncOutcome()
        # Count rejections before the empty-selection exit, so an all-invalid request keeps its summary.
        for error in dict.fromkeys(selection.errors):
            messages.error(request, error)
            outcome.invalid_vid_count += 1

        if not selected_vlans:
            for error in dict.fromkeys(intent_errors):
                messages.error(request, error)
            if selection.errors:
                self._report_outcome(request, outcome)
            elif not intent_errors:
                messages.error(request, "No VLAN changes selected.")
            return self._redirect(object_type, object_id)

        # Another object can claim the ID of the snapshot after the refresh.
        if (refusal := self.snapshot_subject_refusal(obj)) is not None:
            messages.error(request, refusal)
            return self._redirect(object_type, object_id)
        cached_vlans = cache.get(self.get_cache_key(obj, "vlans", self._post_server_key))
        if not cached_vlans:
            messages.error(request, "No cached VLAN data. Please refresh VLANs first.")
            return self._redirect(object_type, object_id)

        librenms_vlans, invalid_rows = index_vlan_source_rows(cached_vlans)
        duplicate_source_vids = {
            vid for row in invalid_rows if (vid := normalize_vlan_vid(row.get("vlan_vlan"))) is not None
        }
        changeable_vlans = self.restricted_queryset(VLAN, "change")
        source_name = vlan_source_namer(obj)

        with transaction.atomic():
            global_vids = self._selected_global_vids(request, selected_vlans, librenms_vlans, force_intents)
            _acquire_global_vlan_locks(global_vids)
            for vid_str in selected_vlans:
                self._sync_selected_vlan(
                    request,
                    vid_str=vid_str,
                    librenms_vlans=librenms_vlans,
                    source_name=source_name,
                    duplicate_source_vids=duplicate_source_vids,
                    force_intents=force_intents,
                    changeable_vlans=changeable_vlans,
                    obj=obj,
                    object_type=object_type,
                    outcome=outcome,
                )

        self._report_outcome(request, outcome)

        for error in dict.fromkeys(intent_errors):
            messages.error(request, error)

        if outcome.created_count or outcome.updated_count:
            schedule_request_cache_mutation(
                request,
                obj,
                SyncTab.VLANS,
                self._post_server_key,
                source_fragment_required=bool(outcome.conflicts),
            )
        if outcome.conflicts:
            return apply_request_cache_transition(
                request, self._render_conflicts(request, outcome.conflicts, obj, object_type, object_id)
            )
        return apply_request_cache_transition(request, self._redirect(object_type, object_id))
