"""The transaction runner and the lock-conflict classifier, driven by real PostgreSQL lock conflicts."""

from contextlib import contextmanager
from uuid import uuid4

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, OperationalError, connection, transaction
from django.db.transaction import TransactionManagementError
from utilities.exceptions import AbortRequest

from netbox_librenms_plugin.tests.conftest import make_superuser, transactional_db_with_all_apps
from netbox_librenms_plugin.tests.mapping_fixtures import (
    mapping_from_change_record,
    own_id_change,
    seed_stored_mapping_row,
)
from netbox_librenms_plugin.tests.lock_conflict_helpers import (
    commit_row_change,
    failing_statement,
    hold_port_claim,
    lock_row,
    lock_row_nowait,
    lock_timeout,
    raised_sqlstates,
    second_connection,
    wrapped_database_error,
)
from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms
from netbox_librenms_plugin.transactions import (
    TRY_AGAIN_MESSAGE,
    CommittedFollowUpError,
    ConcurrentRowChange,
    TransactionConflict,
    _refreshes_payload,
    classify_conflict,
    database_error_sqlstate,
    run_transaction,
    saved_in_scope,
    update_existing_row,
)
from netbox_librenms_plugin.server_mappings import (
    LibreNMSPortBindingBusy,
    LibreNMSPortBindingConflict,
    claim_librenms_port_binding,
)
from netbox_librenms_plugin.utils import DATABASE_ERROR_MESSAGE, exception_text_for

# Long enough for a blocked statement to be a real lock wait, short enough for two attempts.
LOCK_TIMEOUT_MS = 200


def _lazy_payloads_are_refreshed():
    from extras import events

    event_context = getattr(events, "EventContext", None)
    return event_context is None or _refreshes_payload(event_context)


# NetBox 4.5.2 to 4.5.6 do not refresh a lazy payload after a later save, so the plugin does not freeze it there.
needs_payload_refresh = pytest.mark.skipif(
    not _lazy_payloads_are_refreshed(), reason="NetBox does not refresh a lazy event payload in this version"
)


def _payloads_are_frozen():
    from extras import events

    return _refreshes_payload(getattr(events, "EventContext", None))


# The plugin freezes a payload only where NetBox serializes it lazily and refreshes it after a later save.
needs_payload_freeze = pytest.mark.skipif(
    not _payloads_are_frozen(), reason="The plugin freezes no event payload in this NetBox version"
)


def test_the_payload_refresh_check_matches_the_installed_netbox_release():
    """The check gates the freeze and skips its tests, so it must follow the release that has the refresh."""
    import re

    from django.conf import settings
    from extras import events

    release = tuple(int(part) for part in re.match(r"(\d+)\.(\d+)\.(\d+)", settings.RELEASE.version).groups())
    event_context = getattr(events, "EventContext", None)

    # NetBox 4.5.2 added the lazy EventContext, and NetBox 4.5.7 added its refresh after a later save.
    assert (event_context is not None) is (release >= (4, 5, 2))
    assert _lazy_payloads_are_refreshed() is (release >= (4, 5, 7) or release < (4, 5, 2))
    if event_context is not None:
        assert _refreshes_payload(event_context) is (release >= (4, 5, 7))


def _context_sqlstates(exc):
    """Return every SQLSTATE in the implicit ``__context__`` chain of *exc*."""
    found = set()
    while exc is not None:
        found.add(getattr(exc, "sqlstate", None))
        exc = exc.__context__
    return found


def _site(name):
    from dcim.models import Site

    return Site.objects.create(name=name, slug=name)


def _committed_row_pk():
    """Return a row that migrations committed, so a second connection can lock it in a non-transactional test."""
    return ContentType.objects.get_for_model(ContentType).pk


@contextmanager
def _netbox_request_context():
    """Set NetBox's request and event queue context as its request processor does, without the flush."""
    from netbox.context import current_request, events_queue

    request = make_request("post", user=make_superuser("transactions-events-user"))
    request.id = uuid4()
    request_token = current_request.set(request)
    queue_token = events_queue.set({})
    try:
        yield
    finally:
        current_request.reset(request_token)
        events_queue.reset(queue_token)


def _queued_events():
    from netbox.context import events_queue

    return events_queue.get()


# ---------------------------------------------------------------------------
# classify_conflict
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sqlstate", ["40P01", "55P03", "40001"])
def test_a_deadlock_a_lock_timeout_or_a_serialization_failure_is_a_conflict(sqlstate):
    error = wrapped_database_error(sqlstate)

    assert isinstance(error, OperationalError)
    assert classify_conflict(error) is True


@pytest.mark.parametrize("sqlstate", ["23505", "23503", "57014"])
def test_another_database_error_is_not_a_conflict(sqlstate):
    assert classify_conflict(wrapped_database_error(sqlstate)) is False


@pytest.mark.django_db
def test_a_unique_violation_raised_while_handling_a_lock_conflict_is_not_a_conflict():
    """A database error decides by its own SQLSTATE, not by a conflict it was raised while handling."""
    locked_pk = _committed_row_pk()
    with second_connection() as other:
        lock_row(other, ContentType, locked_pk)
        with pytest.raises(IntegrityError) as caught:
            try:
                with transaction.atomic():
                    lock_row_nowait(ContentType, locked_pk)
            except OperationalError:
                with transaction.atomic():
                    _site("classify-duplicate")
                    _site("classify-duplicate")

    assert database_error_sqlstate(caught.value) == "23505"
    assert "55P03" in _context_sqlstates(caught.value), "precondition: the lock conflict is in the context"
    assert classify_conflict(caught.value) is False


def test_a_validation_error_raised_from_none_keeps_its_deadlock_in_the_context():
    """NetBox's ltree save raises its deadlock ValidationError ``from None``; only __context__ keeps the cause."""
    deadlock = wrapped_database_error("40P01")
    try:
        try:
            raise deadlock
        except OperationalError:
            raise ValidationError("Another operation changed the tree.") from None
    except ValidationError as exc:
        error = exc

    assert error.__cause__ is None and error.__context__ is deadlock
    assert classify_conflict(error) is True


def test_an_abort_request_raised_from_a_deadlock_is_a_conflict():
    """NetBox's module save turns its own 40P01 into AbortRequest."""
    try:
        raise AbortRequest("The module could not be saved.") from wrapped_database_error("40P01")
    except AbortRequest as exc:
        error = exc

    assert classify_conflict(error) is True


@pytest.mark.parametrize(
    "error_class, cause",
    [
        (AbortRequest, "23505"),
        (ValidationError, "23503"),
        (AbortRequest, None),
        (ValidationError, None),
        (ValueError, "40P01"),
        (ValueError, None),
    ],
)
def test_an_error_whose_nearest_database_error_is_no_conflict_is_not_a_conflict(error_class, cause):
    """Only the nearest database error of an AbortRequest or a ValidationError counts; any other error never does."""
    try:
        if cause is None:
            raise error_class("not a lock conflict")
        raise error_class("not a lock conflict") from wrapped_database_error(cause)
    except (error_class, DatabaseError) as exc:
        error = exc

    assert classify_conflict(error) is False


def test_the_runner_s_own_conflict_types_are_conflicts():
    assert classify_conflict(TransactionConflict("retry exhausted")) is True
    assert classify_conflict(ConcurrentRowChange("row changed")) is True


def test_a_busy_port_claim_is_a_conflict_and_a_port_owned_by_another_interface_is_not():
    assert isinstance(LibreNMSPortBindingBusy(), TransactionConflict)
    assert classify_conflict(LibreNMSPortBindingBusy()) is True
    assert classify_conflict(LibreNMSPortBindingConflict("The LibreNMS port ID is already assigned.")) is False


@pytest.mark.django_db
@pytest.mark.parametrize("superuser", [False, True], ids=["user", "superuser"])
def test_the_text_of_a_caught_conflict_is_the_try_again_answer(superuser):
    """No viewer reads PostgreSQL's deadlock text, or NetBox's refusal of a tree save that met a deadlock."""
    from dcim.models import Interface

    user = make_superuser("conflict-text-su") if superuser else make_user_with_perms("conflict-text-user", [])
    deadlock = wrapped_database_error("40P01")
    try:
        try:
            raise deadlock
        except OperationalError:
            raise ValidationError("Another operation changed the tree.") from None
    except ValidationError as exc:
        tree_refusal = exc

    assert exception_text_for(deadlock, Interface, user) == TRY_AGAIN_MESSAGE
    assert exception_text_for(tree_refusal, Interface, user) == TRY_AGAIN_MESSAGE
    assert exception_text_for(LibreNMSPortBindingBusy(), Interface, user) == TRY_AGAIN_MESSAGE


@pytest.mark.django_db
@pytest.mark.parametrize("superuser", [False, True], ids=["user", "superuser"])
def test_the_text_of_a_caught_database_error_is_the_generic_answer(superuser):
    """PostgreSQL's text can name rows and values; NetBox's AbortRequest can carry it as its own text."""
    from dcim.models import Interface

    user = make_superuser("db-error-text-su") if superuser else make_user_with_perms("db-error-text-user", [])
    data_error = wrapped_database_error("22001")
    try:
        raise AbortRequest(str(data_error)) from data_error
    except AbortRequest as exc:
        wrapped = exc

    assert exception_text_for(data_error, Interface, user) == DATABASE_ERROR_MESSAGE
    assert exception_text_for(wrapped, Interface, user) == DATABASE_ERROR_MESSAGE
    assert exception_text_for(AbortRequest("NetBox refuses the move."), Interface, user) == "NetBox refuses the move."


@pytest.mark.django_db
def test_the_text_of_a_driver_error_is_the_generic_answer():
    """A psycopg error that no Django wrapper translated holds the same PostgreSQL text."""
    import psycopg.errors
    from dcim.models import Interface

    raw = psycopg.errors.UniqueViolation('duplicate key value violates unique constraint "name"')

    assert exception_text_for(raw, Interface, make_user_with_perms("driver-error-text-user", [])) == (
        DATABASE_ERROR_MESSAGE
    )


def test_a_failure_after_a_commit_is_never_a_conflict():
    """A committed attempt must not be retried, whatever failed after it."""
    try:
        raise CommittedFollowUpError("follow-up failed") from wrapped_database_error("40P01")
    except CommittedFollowUpError as exc:
        error = exc

    assert classify_conflict(error) is False


# ---------------------------------------------------------------------------
# update_existing_row
# ---------------------------------------------------------------------------


def _site_changes(site):
    from core.models import ObjectChange
    from dcim.models import Site

    return list(
        ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Site), changed_object_id=site.pk, action="update"
        ).order_by("pk")
    )


def _set_description(value):
    def apply(row):
        row.description = value

    return apply


@pytest.mark.django_db
def test_a_saved_row_is_in_scope_only_while_its_saved_state_meets_the_grant_constraint():
    from dcim.models import Site

    user = make_user_with_perms(
        f"scope-{uuid4().hex[:8]}", [("add", Site), ("change", Site)], constraints={"description": "in"}
    )
    site = Site(name="saved-in-scope", slug="saved-in-scope", description="in")
    site.save()
    assert saved_in_scope(site, user, "add")
    assert saved_in_scope(site, user, "change")

    site.description = "out"
    site.save()
    assert not saved_in_scope(site, user, "add")
    assert not saved_in_scope(site, user, "change")


@pytest.mark.django_db
def test_a_row_savepoint_keeps_the_events_of_a_block_that_succeeds_and_drops_those_of_one_that_fails():
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import row_savepoint

    class _Refused(Exception):
        pass

    with _netbox_request_context():
        with row_savepoint():
            kept = _site("row-savepoint-kept")
        with pytest.raises(_Refused), row_savepoint():
            _site("row-savepoint-dropped")
            raise _Refused()

        assert [event["object_id"] for event in _queued_events().values()] == [kept.pk]
    assert list(Site.objects.filter(slug__startswith="row-savepoint-").values_list("slug", flat=True)) == [
        "row-savepoint-kept"
    ]


@pytest.mark.django_db
def test_an_atomic_block_marked_for_rollback_drops_its_events():
    """A caught error leaves the block marked for rollback: Django rolls it back with no exception."""
    from dcim.models import Site
    from django.db import transaction

    from netbox_librenms_plugin.transactions import atomic_with_events

    with _netbox_request_context():
        with atomic_with_events():
            _site("rollback-only-dropped")
            transaction.set_rollback(True)

        assert _queued_events() == {}
    assert not Site.objects.filter(slug="rollback-only-dropped").exists()


@transactional_db_with_all_apps()
def test_an_outermost_atomic_block_keeps_its_events_when_a_commit_callback_fails():
    """The block committed, so its events stay; the failure of the callback still propagates."""
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    class _CallbackFailed(Exception):
        pass

    def fail():
        raise _CallbackFailed()

    with _netbox_request_context():
        with pytest.raises(_CallbackFailed), atomic_with_events():
            site = _site("commit-callback-failed")
            transaction.on_commit(fail)

        assert [event["object_id"] for event in _queued_events().values()] == [site.pk]
    assert Site.objects.filter(pk=site.pk).exists()


def _write_site(site, description):
    site.snapshot()
    site.description = description
    site.save()


def _the_one_event(site):
    """Return the one queued event; NetBox queues one event per object in a request."""
    events = list(_queued_events().values())
    assert [(event["object_type"].model, event["object_id"]) for event in events] == [("site", site.pk)]
    return events[0]


@pytest.mark.django_db
def test_an_object_that_two_blocks_change_sends_one_event_with_the_first_prechange_and_the_last_postchange():
    from core.events import OBJECT_UPDATED

    from netbox_librenms_plugin.transactions import atomic_with_events

    site = _site("coalesced-update")
    with _netbox_request_context():
        with atomic_with_events():
            _write_site(site, "first")
            with atomic_with_events():
                _write_site(site, "second")

        event = _the_one_event(site)
    assert event["event_type"] == OBJECT_UPDATED
    assert event["snapshots"]["prechange"]["description"] == ""
    assert event["snapshots"]["postchange"]["description"] == "second"


@pytest.mark.django_db
def test_an_object_that_one_block_creates_and_the_next_changes_sends_one_created_event():
    from core.events import OBJECT_CREATED

    from netbox_librenms_plugin.transactions import atomic_with_events

    with _netbox_request_context():
        with atomic_with_events():
            site = _site("coalesced-create")
        with atomic_with_events():
            _write_site(site, "changed after the create")

        event = _the_one_event(site)
    assert event["event_type"] == OBJECT_CREATED
    assert event["snapshots"]["prechange"] is None
    assert event["snapshots"]["postchange"]["description"] == "changed after the create"


@pytest.mark.django_db
def test_an_object_that_one_block_changes_and_the_next_deletes_sends_one_deleted_event():
    from core.events import OBJECT_DELETED

    from netbox_librenms_plugin.transactions import atomic_with_events

    site = _site("coalesced-delete")
    site_pk = site.pk
    with _netbox_request_context():
        with atomic_with_events():
            _write_site(site, "changed before the delete")
        with atomic_with_events():
            site.delete()
        site.pk = site_pk

        event = _the_one_event(site)
    assert event["event_type"] == OBJECT_DELETED
    assert event["snapshots"]["prechange"]["description"] == ""
    assert event["snapshots"]["postchange"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("change_ids", "second_fails", "expected"),
    [
        (([101], [102]), False, [101, 102]),
        (([101, 102], [102, 103]), False, [101, 102, 103]),
        (([101], [102]), True, [101]),
        ((None, None), False, None),
    ],
    ids=["merged", "no-duplicates", "rolled-back", "no-key"],
)
def test_two_row_savepoints_of_one_object_keep_the_change_ids_of_each_kept_block(change_ids, second_fails, expected):
    """NetBox 4.7.5 lists each ObjectChange of a coalesced event in object_change_ids; NetBox 4.7.0 has no such key."""
    from contextlib import nullcontext

    from netbox.context import events_queue

    from netbox_librenms_plugin.transactions import atomic_with_events, row_savepoint

    class _Refused(Exception):
        pass

    site = _site(f"change-ids-{len(change_ids[0] or [])}-{int(second_fails)}-{int(expected is None)}")

    def write(description, ids):
        _write_site(site, description)
        (event,) = events_queue.get().values()
        # NetBox 4.7.5 queues the key itself, so the no-key case removes it.
        if ids is None:
            event.pop("object_change_ids", None)
        else:
            event["object_change_ids"] = list(ids)

    with _netbox_request_context():
        with atomic_with_events():
            with row_savepoint():
                write("first", change_ids[0])
            with pytest.raises(_Refused) if second_fails else nullcontext(), row_savepoint():
                write("second", change_ids[1])
                if second_fails:
                    raise _Refused()

        event = _the_one_event(site)
        assert event.get("object_change_ids") == expected
        assert ("object_change_ids" in event) is (expected is not None)


def _run_site_steps(name, steps, *, in_blocks, separate=False):
    """Run *steps* on one Site in one request, each in its own block or all in NetBox's queue; return its one event."""
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    state = {}
    if steps[0] != "create":
        state["site"] = _site(name)

    written = []

    def run(step, number):
        if step == "create":
            state["site"] = Site.objects.create(pk=state.get("pk"), name=name, slug=name, description=f"step {number}")
        else:
            if separate:
                state["site"] = Site.objects.get(pk=state["site"].pk)
            if step == "update":
                _write_site(state["site"], f"step {number}")
            else:
                state["pk"] = state["site"].pk
                state["site"].delete()
        written.append(state["site"])

    with _netbox_request_context():
        for number, step in enumerate(steps):
            if in_blocks:
                with atomic_with_events():
                    run(step, number)
            else:
                run(step, number)
        events = list(_queued_events().values())
        assert len(events) == 1
        event = events[0]
        payload = event["data"]
    prechange, postchange = event["snapshots"]["prechange"], event["snapshots"]["postchange"]
    # NetBox 4.4 queues plain dicts without the public object; the production code reads it by the same gate.
    carries_object = hasattr(event, "refresh_serialization_source") or "object" in event
    return (
        event["event_type"],
        prechange and prechange["description"],
        postchange and postchange["description"],
        payload["description"],
        [index for index, site in enumerate(written) if site is event["object"]] if carries_object else None,
    )


@needs_payload_refresh
@pytest.mark.django_db
@pytest.mark.parametrize(
    "steps",
    [("create", "update"), ("create", "delete"), ("update", "update"), ("update", "delete"), ("delete", "create")],
)
@pytest.mark.parametrize("separate", [False, True], ids=["one-instance", "separate-instances"])
def test_two_blocks_that_write_one_object_coalesce_its_events_as_netbox_does_in_one_queue(steps, separate):
    name = f"{'-'.join(steps)}-{int(separate)}"
    netbox = _run_site_steps(f"netbox-{name}", steps, in_blocks=False, separate=separate)

    assert _run_site_steps(f"blocks-{name}", steps, in_blocks=True, separate=separate) == netbox


@needs_payload_refresh
@pytest.mark.django_db
@pytest.mark.parametrize("nested", [False, True], ids=["next-block", "inside-a-committed-block"])
def test_a_dropped_block_leaves_the_earlier_event_of_its_object_unchanged(nested):
    from contextlib import nullcontext

    from core.events import OBJECT_UPDATED
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    class _Refused(Exception):
        pass

    site = _site("coalesced-dropped")
    with _netbox_request_context():
        with atomic_with_events():
            _write_site(site, "kept")
        with atomic_with_events() if nested else nullcontext():
            with pytest.raises(_Refused), atomic_with_events():
                _write_site(site, "rolled back")
                raise _Refused()

        event = _the_one_event(site)
        # NetBox reads the payload from the saved instance when a consumer first reads it.
        payload = event["data"]
    assert event["event_type"] == OBJECT_UPDATED
    assert event["snapshots"]["prechange"]["description"] == ""
    assert event["snapshots"]["postchange"]["description"] == "kept"
    assert (Site.objects.get(pk=site.pk).description, payload["description"]) == ("kept", "kept")


@needs_payload_refresh
@transactional_db_with_all_apps()
@pytest.mark.parametrize("entry", ["event-block", "runner"])
def test_a_dropped_block_leaves_the_event_of_an_earlier_direct_save_unchanged(entry):
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    class _Refused(Exception):
        pass

    def write_and_refuse():
        _write_site(site, "rolled back")
        raise _Refused()

    site = _site("direct-save-then-block")
    with _netbox_request_context():
        _write_site(site, "kept")
        with pytest.raises(_Refused):
            if entry == "runner":
                run_transaction(write_and_refuse)
            else:
                with atomic_with_events():
                    write_and_refuse()

        payload = _the_one_event(site)["data"]
    assert (Site.objects.get(pk=site.pk).description, payload["description"]) == ("kept", "kept")


@needs_payload_refresh
@transactional_db_with_all_apps()
@pytest.mark.parametrize("entry", ["event-block", "runner", "inside-a-block"])
def test_an_unsaved_change_before_a_dropped_block_stays_out_of_the_event_of_an_earlier_save(entry):
    """The caller changes a saved instance without a save, a block drops, the caller reloads it, a later block drops."""
    from contextlib import nullcontext

    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    class _Refused(Exception):
        pass

    def refuse():
        raise _Refused()

    def write_and_refuse():
        _write_site(site, "rolled back")
        raise _Refused()

    def dropped(work):
        with pytest.raises(_Refused):
            if entry == "runner":
                run_transaction(work)
            else:
                with atomic_with_events():
                    work()

    site = _site("save-then-unsaved-change")
    with _netbox_request_context():
        with atomic_with_events() if entry == "inside-a-block" else nullcontext():
            _write_site(site, "kept")
            site.description = "unsaved"
            dropped(refuse)
            site.refresh_from_db()
            dropped(write_and_refuse)

        payload = _the_one_event(site)["data"]
    assert (Site.objects.get(pk=site.pk).description, payload["description"]) == ("kept", "kept")


@needs_payload_refresh
@transactional_db_with_all_apps()
@pytest.mark.parametrize("entry", ["event-block", "runner", "inside-a-block"])
@pytest.mark.parametrize("outcome", ["dropped", "committed"])
def test_an_unsaved_change_keeps_the_saved_payload_when_the_same_instance_is_written_in_a_later_block(entry, outcome):
    """The caller changes a saved instance without a save, then a later block writes that instance."""
    from contextlib import nullcontext

    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    class _Refused(Exception):
        pass

    def write():
        _write_site(site, "later")
        if outcome == "dropped":
            raise _Refused()

    site = _site("save-then-dirty-write")
    with _netbox_request_context():
        with atomic_with_events() if entry == "inside-a-block" else nullcontext():
            _write_site(site, "kept")
            site.description = "unsaved"
            with pytest.raises(_Refused) if outcome == "dropped" else nullcontext():
                if entry == "runner":
                    run_transaction(write)
                else:
                    with atomic_with_events():
                        write()

        payload = _the_one_event(site)["data"]
    expected = "kept" if outcome == "dropped" else "later"
    assert (Site.objects.get(pk=site.pk).description, payload["description"]) == (expected, expected)


@needs_payload_refresh
@transactional_db_with_all_apps()
@pytest.mark.parametrize("instance", ["same", "separate"])
def test_a_dropped_block_keeps_another_sessions_later_values_out_of_a_committed_event(instance):
    """The first block commits; another session changes the row; a later block writes it and rolls back."""
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    class _Refused(Exception):
        pass

    site = _site("committed-then-changed")
    with _netbox_request_context():
        with atomic_with_events():
            _write_site(site, "kept")
        with second_connection() as other:
            commit_row_change(other, Site, site.pk, {"description": "other session"})
        written = site if instance == "same" else Site.objects.get(pk=site.pk)
        with pytest.raises(_Refused), atomic_with_events():
            _write_site(written, "rolled back")
            raise _Refused()

        payload = _the_one_event(site)["data"]
    # The committed event describes the first request's write, not the other session's values.
    assert payload["description"] == "kept"


@needs_payload_freeze
@transactional_db_with_all_apps()
@pytest.mark.parametrize("entry", ["event-block", "runner"])
def test_a_payload_read_after_a_save_stays_when_neither_the_instance_nor_the_row_holds_that_save(entry):
    """A consumer reads the payload, the instance changes without a save, another session changes the row."""
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    site = _site(f"payload-read-{entry}")
    with _netbox_request_context():
        _write_site(site, "saved")
        assert _the_one_event(site)["data"]["description"] == "saved"
        site.description = "unsaved"
        with second_connection() as other:
            commit_row_change(other, Site, site.pk, {"description": "other session"})
        if entry == "runner":
            run_transaction(lambda: None)
        else:
            with atomic_with_events():
                pass

        payload = _the_one_event(site)["data"]
    assert payload["description"] == "saved"


@needs_payload_refresh
@pytest.mark.django_db
def test_a_block_that_drops_inside_the_open_writer_keeps_the_writers_payload():
    from netbox_librenms_plugin.transactions import atomic_with_events

    class _Refused(Exception):
        pass

    site = _site("open-writer-reload")
    with _netbox_request_context():
        with atomic_with_events():
            _write_site(site, "kept")
            with pytest.raises(_Refused), atomic_with_events():
                _write_site(site, "rolled back")
                raise _Refused()

        payload = _the_one_event(site)["data"]
    assert payload["description"] == "kept"


@needs_payload_refresh
@pytest.mark.django_db
@pytest.mark.parametrize("later_save", [False, True], ids=["outer-save", "successful-inner-save"])
def test_a_failed_savepoint_without_events_keeps_the_last_saved_payload(later_save):
    from django.core.exceptions import ValidationError

    from netbox_librenms_plugin.transactions import atomic_with_events

    site = _site("failed-savepoint-no-events")
    with _netbox_request_context():
        with atomic_with_events():
            _write_site(site, "kept")
            expected = "kept"
            if later_save:
                with atomic_with_events():
                    _write_site(site, "superseded")
                expected = "superseded"
            with pytest.raises(ValidationError), atomic_with_events():
                site.description = "rejected"
                site.name = ""
                site.full_clean()

        event = _the_one_event(site)
        assert event["snapshots"]["prechange"]["description"] == ""
        assert event["snapshots"]["postchange"]["description"] == expected
        assert event["data"]["description"] == expected
    site.refresh_from_db()
    assert site.description == expected


@pytest.mark.django_db
def test_row_savepoints_do_not_recheck_earlier_frozen_batch_events():
    from sys import getprofile, setprofile

    from extras import events as netbox_events

    from netbox_librenms_plugin.transactions import atomic_with_events, row_savepoint

    event_context = getattr(netbox_events, "EventContext", None)
    if event_context is None:
        pytest.skip("NetBox eagerly serializes plain-dict events in this version")

    sites = [_site(f"batch-site-{index}") for index in range(12)]
    payload_checks = 0

    def count_payload_checks(frame, event, _arg):
        nonlocal payload_checks
        if event == "call" and frame.f_code is event_context.__contains__.__code__ and frame.f_locals["key"] == "data":
            payload_checks += 1

    with _netbox_request_context():
        with atomic_with_events():
            previous_profile = getprofile()
            setprofile(count_payload_checks)
            try:
                for site in sites:
                    with row_savepoint():
                        _write_site(site, "installed")
            finally:
                setprofile(previous_profile)

        events = _queued_events().values()
        assert {event["object_id"] for event in events} == {site.pk for site in sites}
        assert {event["data"]["description"] for event in events} == {"installed"}
        assert payload_checks <= 2 * len(sites)


@pytest.mark.django_db
def test_a_direct_save_refreshes_an_already_frozen_event_in_the_same_queue():
    from netbox_librenms_plugin.transactions import atomic_with_events, row_savepoint

    site = _site("updated-frozen-event")
    with _netbox_request_context():
        with atomic_with_events():
            _write_site(site, "first")
            with row_savepoint():
                pass
            # The savepoint froze the first payload, so the second save must refresh a frozen payload.
            assert ("data" in _the_one_event(site)) is _lazy_payloads_are_refreshed()
            _write_site(site, "second")

        event = _the_one_event(site)
        # The plugin freezes a payload only where NetBox refreshes it after a later save.
        assert ("data" in event) is _lazy_payloads_are_refreshed()
        assert event["data"]["description"] == "second"


@pytest.mark.django_db
def test_a_saved_row_is_out_of_scope_for_an_action_the_user_lacks():
    from dcim.models import Site

    user = make_user_with_perms(f"scope-{uuid4().hex[:8]}", [("change", Site)])
    site = _site("saved-without-add")

    assert saved_in_scope(site, user, "change")
    assert not saved_in_scope(site, user, "add")


@pytest.mark.django_db
def test_an_existing_row_write_records_the_row_before_and_after():
    from dcim.models import Site

    site = _site("existing-row-write")

    with _netbox_request_context():
        written = update_existing_row(Site.objects.filter(pk=site.pk), _set_description("after"))

    assert Site.objects.get(pk=site.pk).description == written.description == "after"
    [change] = _site_changes(site)
    assert change.prechange_data["description"] == ""
    assert change.postchange_data["description"] == "after"


@pytest.mark.django_db
def test_a_second_write_of_the_same_row_records_the_first_write_as_its_before_state():
    from dcim.models import Site

    site = _site("existing-row-second-write")

    with _netbox_request_context():
        update_existing_row(Site.objects.filter(pk=site.pk), _set_description("first"))
        update_existing_row(Site.objects.filter(pk=site.pk), _set_description("second"))

    first, second = _site_changes(site)
    assert (first.prechange_data["description"], first.postchange_data["description"]) == ("", "first")
    assert (second.prechange_data["description"], second.postchange_data["description"]) == ("first", "second")


@pytest.mark.django_db
def test_a_write_that_fails_validation_leaves_the_row_and_the_change_log_unchanged():
    from dcim.models import Site

    site = _site("existing-row-invalid")

    def apply(row):
        row.description = "not saved"
        row.slug = "not a slug"

    with _netbox_request_context(), pytest.raises(ValidationError):
        update_existing_row(Site.objects.filter(pk=site.pk), apply)

    assert Site.objects.filter(pk=site.pk, slug=site.slug, description="").exists()
    assert _site_changes(site) == []


@pytest.mark.django_db
def test_a_write_that_fails_validation_drops_the_event_of_a_row_that_apply_created():
    from dcim.models import Site

    site = _site("existing-row-related")

    def apply(row):
        _site("existing-row-related-new")
        row.slug = "not a slug"

    with _netbox_request_context():
        with pytest.raises(ValidationError):
            update_existing_row(Site.objects.filter(pk=site.pk), apply)

        assert _queued_events() == {}
    assert not Site.objects.filter(slug="existing-row-related-new").exists()


@pytest.mark.django_db
def test_a_row_that_already_holds_the_values_is_neither_validated_nor_saved():
    from dcim.models import Site

    site = _site("existing-row-unchanged")
    Site.objects.filter(pk=site.pk).update(slug="not a slug")
    stored = Site.objects.values_list("last_updated", flat=True).get(pk=site.pk)

    with _netbox_request_context():
        update_existing_row(Site.objects.filter(pk=site.pk), lambda row: False)

    assert Site.objects.values_list("last_updated", flat=True).get(pk=site.pk) == stored
    assert _site_changes(site) == []


def _device_updates(device):
    from core.models import ObjectChange

    return list(
        ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(device), changed_object_id=device.pk, action="update"
        )
    )


@pytest.mark.django_db
def test_a_mapping_change_saves_with_the_other_fields_in_one_validated_save():
    from dcim.models import Device

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import make_device

    device = make_device("existing-row-mapping")

    def apply(row):
        row.description = "linked"
        return own_id_change(row, "default", 7401)

    with _netbox_request_context():
        update_existing_row(Device.objects.filter(pk=device.pk), apply)

    stored = Device.objects.get(pk=device.pk)
    assert (stored.description, read_mapping(stored).own_id("default")) == ("linked", 7401)
    [change] = _device_updates(device)
    assert change.prechange_data["description"] == ""
    assert mapping_from_change_record(change, before=False) == {"default": 7401}


@pytest.mark.django_db
def test_a_mapping_change_on_an_invalid_row_saves_nothing():
    from dcim.models import Device

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import make_device

    device = make_device("existing-row-mapping-invalid")

    def apply(row):
        row.status = "not-a-status"
        return own_id_change(row, "default", 7402)

    with _netbox_request_context(), pytest.raises(ValidationError):
        update_existing_row(Device.objects.filter(pk=device.pk), apply)

    assert read_mapping(Device.objects.get(pk=device.pk)).own_id("default") is None
    assert _device_updates(device) == []


@pytest.mark.django_db
def test_an_apply_result_that_is_neither_false_nor_a_change_is_refused():
    from dcim.models import Site

    site = _site("existing-row-truthy-result")

    with pytest.raises(TypeError, match="MappingChange"):
        update_existing_row(Site.objects.filter(pk=site.pk), lambda row: True)

    assert _site_changes(site) == []


@pytest.mark.django_db
def test_a_missing_row_raises_does_not_exist_without_applying_the_change():
    from dcim.models import Site

    applied = []

    with pytest.raises(Site.DoesNotExist):
        update_existing_row(Site.objects.filter(name="existing-row-absent"), applied.append)

    assert applied == []


@transactional_db_with_all_apps()
def test_an_existing_row_write_waits_for_the_row_lock_before_it_applies_the_change():
    from dcim.models import Site

    site = _site("existing-row-locked")
    applied = []

    with second_connection() as other:
        lock_row(other, Site, site.pk)
        with lock_timeout(200), raised_sqlstates() as sqlstates, pytest.raises(OperationalError):
            update_existing_row(Site.objects.filter(pk=site.pk), applied.append)

    assert sqlstates == ["55P03"]
    assert applied == []


# ---------------------------------------------------------------------------
# run_transaction inside the test transaction (savepoint attempts)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_conflict_that_escapes_the_first_attempt_is_retried_once_and_its_rows_are_gone():
    from dcim.models import Site

    locked_pk = _committed_row_pk()
    calls = []

    def work():
        calls.append(len(calls) + 1)
        _site(f"runner-attempt-{len(calls)}")
        if len(calls) == 1:
            lock_row_nowait(ContentType, locked_pk)
        return len(calls)

    with second_connection() as other:
        lock_row(other, ContentType, locked_pk)
        result = run_transaction(work)

    assert result == 2
    assert calls == [1, 2]
    assert not Site.objects.filter(name="runner-attempt-1").exists()
    assert Site.objects.filter(name="runner-attempt-2").exists()


@pytest.mark.django_db
def test_a_serialization_failure_on_the_first_attempt_is_retried():
    """PostgreSQL asks the client to retry a 40001, so the runner runs the work once more."""
    from dcim.models import Site

    calls = []

    def work():
        calls.append(len(calls) + 1)
        return _site(f"runner-serialization-{len(calls)}").pk

    with failing_statement(lambda sql, params: sql.startswith('INSERT INTO "dcim_site"'), "40001") as failed:
        committed_pk = run_transaction(work)

    assert failed, "precondition: the first attempt met the serialization failure"
    assert calls == [1, 2]
    assert Site.objects.get(pk=committed_pk).name == "runner-serialization-2"


@pytest.mark.django_db
def test_a_conflict_on_both_attempts_raises_transaction_conflict():
    locked_pk = _committed_row_pk()
    calls = []

    def work():
        calls.append(len(calls) + 1)
        lock_row_nowait(ContentType, locked_pk)

    with second_connection() as other:
        lock_row(other, ContentType, locked_pk)
        with pytest.raises(TransactionConflict) as caught:
            run_transaction(work)

    assert calls == [1, 2]
    assert database_error_sqlstate(caught.value.__cause__) == "55P03"


@pytest.mark.django_db
def test_a_conflict_that_work_swallowed_is_still_retried():
    """A broad handler in a savepoint can turn a lock conflict into a normal return; the attempt still retries."""
    locked_pk = _committed_row_pk()
    calls = []

    def work():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            try:
                with transaction.atomic():
                    lock_row_nowait(ContentType, locked_pk)
            except OperationalError:
                return "swallowed"
        return "clean"

    with second_connection() as other:
        lock_row(other, ContentType, locked_pk)
        result = run_transaction(work)

    assert (result, calls) == ("clean", [1, 2])


@pytest.mark.django_db
def test_an_error_that_escapes_after_a_swallowed_conflict_propagates_unchanged():
    """The escaping error decides alone: a swallowed 55P03 must not turn a later 23505 into a retry."""
    locked_pk = _committed_row_pk()
    calls = []

    def work():
        calls.append(len(calls) + 1)
        try:
            with transaction.atomic():
                lock_row_nowait(ContentType, locked_pk)
        except OperationalError:
            pass
        _site("runner-mixed-duplicate")
        _site("runner-mixed-duplicate")

    with second_connection() as other:
        lock_row(other, ContentType, locked_pk)
        with pytest.raises(IntegrityError) as caught:
            run_transaction(work)

    assert calls == [1]
    assert database_error_sqlstate(caught.value) == "23505"


@pytest.mark.django_db
def test_a_conflict_caught_without_a_savepoint_is_retried_even_when_a_query_follows():
    """The caught conflict broke the attempt; the next query's TransactionManagementError is its consequence."""
    from dcim.models import Site

    locked_pk = _committed_row_pk()
    calls = []

    def work():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            try:
                ContentType.objects.get(pk=locked_pk).save()
            except OperationalError:
                pass
        return _site(f"runner-broken-conflict-{len(calls)}").pk

    with second_connection() as other:
        lock_row(other, ContentType, locked_pk)
        with lock_timeout(LOCK_TIMEOUT_MS):
            committed_pk = run_transaction(work)

    assert calls == [1, 2]
    assert Site.objects.get(pk=committed_pk).name == "runner-broken-conflict-2"
    assert not Site.objects.filter(name="runner-broken-conflict-1").exists()


@pytest.mark.django_db
def test_a_plain_query_conflict_caught_without_a_savepoint_is_retried_when_postgresql_aborts_the_next_query():
    """A plain query does not mark the attempt for rollback, so the next query fails with 25P02 instead."""
    from dcim.models import Site

    locked_pk = _committed_row_pk()
    calls = []

    def work():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            try:
                lock_row_nowait(ContentType, locked_pk)
            except OperationalError:
                pass
        return _site(f"runner-aborted-conflict-{len(calls)}").pk

    with second_connection() as other:
        lock_row(other, ContentType, locked_pk)
        committed_pk = run_transaction(work)

    assert calls == [1, 2]
    assert Site.objects.get(pk=committed_pk).name == "runner-aborted-conflict-2"
    assert not Site.objects.filter(name="runner-aborted-conflict-1").exists()


@pytest.mark.django_db
def test_work_that_caught_a_database_error_without_a_savepoint_never_reports_success():
    """The caught error left the attempt only a rollback, so the runner raises instead of returning."""
    from dcim.models import Site

    calls = []

    def work():
        calls.append(len(calls) + 1)
        _site("runner-broken-first")
        try:
            _site("runner-broken-duplicate")
            _site("runner-broken-duplicate")
        except IntegrityError:
            pass
        return "reported success"

    with pytest.raises(TransactionManagementError, match="without a savepoint") as caught:
        run_transaction(work)

    assert calls == [1]
    assert classify_conflict(caught.value) is False
    assert not Site.objects.filter(name__startswith="runner-broken").exists()


@pytest.mark.django_db
def test_a_busy_port_claim_that_work_swallowed_is_still_retried():
    """A claim that another transaction holds records itself, so a broad handler cannot turn it into success."""
    calls = []

    with second_connection() as other:
        hold_port_claim(other, 9401, "default")

        def work():
            calls.append(len(calls) + 1)
            if len(calls) == 2:
                other.rollback()
            try:
                claim_librenms_port_binding(9401, "default")
            except Exception:
                return "swallowed"
            return "claimed"

        result = run_transaction(work)

    assert (result, calls) == ("claimed", [1, 2])


@pytest.mark.django_db
def test_a_busy_device_identity_claim_that_work_swallowed_is_still_retried():
    """A held device identity claim records itself, so a broad handler cannot commit the attempt."""
    from dcim.models import Device

    from netbox_librenms_plugin.server_mappings import persist_mapping
    from netbox_librenms_plugin.tests.claim_race_helpers import device_claim_key
    from netbox_librenms_plugin.tests.conftest import make_device

    device = make_device(f"runner-identity-{uuid4().hex[:8]}")
    calls = []

    def write(row, fields):
        row.save()
        return row

    with second_connection() as other:
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [device_claim_key("default", 9402)])

        def work():
            calls.append(len(calls) + 1)
            if len(calls) == 2:
                other.rollback()
            row = Device.objects.select_for_update().get(pk=device.pk)
            try:
                persist_mapping(row, own_id_change(row, "default", 9402), write=write)
            except Exception:
                return "swallowed"
            return "claimed"

        result = run_transaction(work)

    assert (result, calls) == ("claimed", [1, 2])


@pytest.mark.django_db
def test_a_stale_mapping_that_work_swallowed_is_still_retried():
    """A mapping that changed after the read records its conflict, so a broad handler cannot commit the attempt."""
    from dcim.models import Device

    from netbox_librenms_plugin.server_mappings import persist_mapping, read_mapping
    from netbox_librenms_plugin.tests.conftest import make_device

    device = make_device(f"runner-stale-{uuid4().hex[:8]}")
    calls = []

    def write(row, fields):
        row.save()
        return row

    def work():
        calls.append(len(calls) + 1)
        change = own_id_change(Device.objects.get(pk=device.pk), "default", 9403)
        if len(calls) == 1:
            seed_stored_mapping_row(device, {"default": 9404})
        row = Device.objects.select_for_update().get(pk=device.pk)
        try:
            persist_mapping(row, change, write=write)
        except Exception:
            return "swallowed"
        return "assigned"

    result = run_transaction(work)

    assert (result, calls) == ("assigned", [1, 2])
    device.refresh_from_db()
    assert read_mapping(device).own_id("default") == 9403


@pytest.mark.django_db
def test_a_stale_merge_side_that_work_swallowed_is_still_retried():
    """A merge side that changed after the build records its conflict, so a broad handler cannot commit the attempt."""
    from dcim.models import Device

    from netbox_librenms_plugin.server_mappings import persist_mapping, persist_merge, read_mapping
    from netbox_librenms_plugin.tests.mapping_fixtures import merge_change
    from netbox_librenms_plugin.tests.conftest import make_device

    suffix = uuid4().hex[:8]
    winner = make_device(f"runner-merge-winner-{suffix}", librenms_cf={"default": {"id": 9405}})
    donor = make_device(f"runner-merge-donor-{suffix}", librenms_cf={"default": {"id": 9406}})
    calls = []

    def work():
        calls.append(len(calls) + 1)
        rows = [Device.objects.get(pk=winner.pk), Device.objects.get(pk=donor.pk)]
        merge = merge_change(*rows, "default")
        if len(calls) == 1:
            seed_stored_mapping_row(donor, {"default": {"id": 9407}})

        def save_both():
            for row in rows:
                persist_mapping(row, merge.change_for(row), write=lambda locked, fields: locked.save())

        try:
            persist_merge(merge, write=save_both)
        except Exception:
            return "swallowed"
        return "merged"

    result = run_transaction(work)

    assert (result, calls) == ("merged", [1, 2])
    winner.refresh_from_db()
    assert read_mapping(winner).oob_id("default") == 9406


@pytest.mark.django_db
def test_an_error_that_is_not_a_conflict_is_not_retried():
    calls = []

    def work():
        calls.append(len(calls) + 1)
        raise ValueError("not a lock conflict")

    with pytest.raises(ValueError, match="not a lock conflict"):
        run_transaction(work)

    assert calls == [1]


@pytest.mark.django_db
def test_a_deferred_foreign_key_violation_surfaces_inside_the_attempt():
    """The runner's last step checks deferred constraints, so a dangling key fails before the attempt ends."""
    from dcim.models import Manufacturer, Platform

    missing_pk = (Manufacturer.objects.order_by("-pk").values_list("pk", flat=True).first() or 0) + 1000
    calls = []

    def work():
        calls.append(len(calls) + 1)
        Platform.objects.create(name="runner-dangling", slug="runner-dangling", manufacturer_id=missing_pk)

    with pytest.raises(IntegrityError) as caught:
        run_transaction(work)

    assert calls == [1]
    assert database_error_sqlstate(caught.value) == "23503"
    assert not Platform.objects.filter(slug="runner-dangling").exists()


@pytest.mark.django_db
def test_the_runner_refuses_an_enclosing_transaction():
    calls = []

    with transaction.atomic():
        with pytest.raises(RuntimeError, match="durable"):
            run_transaction(lambda: calls.append(1))

    assert calls == []


# ---------------------------------------------------------------------------
# run_transaction with real commits
# ---------------------------------------------------------------------------


@transactional_db_with_all_apps()
def test_the_runner_refuses_manual_transaction_management():
    calls = []
    transaction.set_autocommit(False)
    try:
        with pytest.raises(TransactionManagementError):
            run_transaction(lambda: calls.append(1))
    finally:
        connection.rollback()
        transaction.set_autocommit(True)

    assert calls == []


@transactional_db_with_all_apps()
def test_the_event_block_refuses_manual_transaction_management():
    """Without autocommit, the block cannot tell when its writes commit, so it would drop their events."""
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    transaction.set_autocommit(False)
    try:
        with pytest.raises(TransactionManagementError), atomic_with_events():
            _site("manual-transaction-refused")
    finally:
        connection.rollback()
        transaction.set_autocommit(True)

    assert not Site.objects.filter(slug="manual-transaction-refused").exists()


@transactional_db_with_all_apps()
def test_the_runner_retries_and_commits_without_a_request():
    """A job has no request and no messages; the runner needs neither."""
    from dcim.models import Site
    from netbox.context import current_request

    locked = _site("runner-no-request-locked")
    calls = []

    def work():
        calls.append(len(calls) + 1)
        site = _site(f"runner-no-request-{len(calls)}")
        if len(calls) == 1:
            lock_row_nowait(Site, locked.pk)
        return site.pk

    assert current_request.get() is None, "precondition: no request is bound"
    with second_connection() as other:
        lock_row(other, Site, locked.pk)
        committed_pk = run_transaction(work)
        # The second connection sees only committed rows.
        with other.cursor() as cursor:
            cursor.execute('SELECT name FROM "dcim_site" WHERE id = %s', [committed_pk])
            assert cursor.fetchone() == ("runner-no-request-2",)

    assert calls == [1, 2]
    assert not Site.objects.filter(name="runner-no-request-1").exists()


@transactional_db_with_all_apps()
def test_a_failed_attempt_leaves_no_queued_events():
    from core.models import ObjectChange
    from dcim.models import Site

    locked = _site("runner-events-locked")
    created = []

    def work():
        site = _site(f"runner-events-{len(created) + 1}")
        created.append(site.pk)
        if len(created) == 1:
            lock_row_nowait(Site, locked.pk)
        return site.pk

    with _netbox_request_context(), second_connection() as other:
        lock_row(other, Site, locked.pk)
        committed_pk = run_transaction(work)
        queued = set(_queued_events())

    failed_pk = created[0]
    assert queued == {f"dcim.site:{committed_pk}"}, "only the committed attempt may queue events"
    assert not ObjectChange.objects.filter(changed_object_id=failed_pk, changed_object_type__model="site").exists()
    assert not Site.objects.filter(pk=failed_pk).exists()


@transactional_db_with_all_apps()
def test_a_failing_commit_callback_is_not_retried_and_keeps_the_committed_events():
    from dcim.models import Site

    calls = []

    def fail_after_commit():
        raise RuntimeError("follow-up failed")

    def work():
        calls.append(len(calls) + 1)
        site = _site("runner-follow-up")
        transaction.on_commit(fail_after_commit)
        return site.pk

    with _netbox_request_context():
        with pytest.raises(CommittedFollowUpError) as caught:
            run_transaction(work)
        queued = set(_queued_events())

    site = Site.objects.get(name="runner-follow-up")
    assert calls == [1]
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert queued == {f"dcim.site:{site.pk}"}, "a committed attempt keeps its events"


@needs_payload_refresh
@transactional_db_with_all_apps()
def test_a_committed_attempt_keeps_its_payload_when_the_instance_changes_after_the_commit():
    """An unsaved change after run_transaction returns must not reach the payload of the committed event."""
    with _netbox_request_context():
        site = _site("runner-frozen-payload")
        run_transaction(lambda: _write_site(site, "committed"))
        site.description = "not saved"

        payload = _the_one_event(site)["data"]
    assert payload["description"] == "committed"


@needs_payload_refresh
@transactional_db_with_all_apps()
@pytest.mark.parametrize("entry", ["event-block", "runner"])
@pytest.mark.parametrize("callback", ["returns", "raises"])
def test_a_save_in_a_commit_callback_keeps_its_payload_when_the_instance_changes_later(entry, callback):
    """A commit callback saves the instance after the commit; a later unsaved change must not reach its payload."""
    from contextlib import nullcontext

    from netbox_librenms_plugin.transactions import atomic_with_events

    class _CallbackFailed(Exception):
        pass

    def save_after_commit():
        _write_site(site, "callback")
        if callback == "raises":
            raise _CallbackFailed()

    def work():
        _write_site(site, "block")
        transaction.on_commit(save_after_commit)

    site = _site(f"callback-save-{entry}-{callback}")
    failure = CommittedFollowUpError if entry == "runner" else _CallbackFailed
    with _netbox_request_context():
        with pytest.raises(failure) if callback == "raises" else nullcontext():
            if entry == "runner":
                run_transaction(work)
            else:
                with atomic_with_events():
                    work()
        site.description = "not saved"

        payload = _the_one_event(site)["data"]
    assert payload["description"] == "callback"


@transactional_db_with_all_apps()
@pytest.mark.parametrize("entry", ["runner", "event-block"])
def test_a_failed_freeze_after_the_commit_keeps_the_events_and_never_runs_the_work_again(monkeypatch, entry):
    """A lock conflict while the committed events are read is a follow-up failure, not a conflict to retry."""
    from dcim.models import Site

    from netbox_librenms_plugin import transactions
    from netbox_librenms_plugin.transactions import atomic_with_events

    freeze = transactions._EventQueue.freeze

    def fail_after_the_commit(queue):
        if not connection.in_atomic_block:
            raise wrapped_database_error("55P03")
        freeze(queue)

    monkeypatch.setattr(transactions._EventQueue, "freeze", fail_after_the_commit)
    calls = []

    def work():
        calls.append(len(calls) + 1)
        _site(f"freeze-failed-{entry}")

    with _netbox_request_context():
        with pytest.raises(CommittedFollowUpError) as caught:
            if entry == "runner":
                run_transaction(work)
            else:
                with atomic_with_events():
                    work()
        queued = set(_queued_events())

    site = Site.objects.get(name=f"freeze-failed-{entry}")
    assert database_error_sqlstate(caught.value.__cause__) == "55P03"
    assert calls == [1]
    assert queued == {f"dcim.site:{site.pk}"}


@needs_payload_freeze
@transactional_db_with_all_apps()
@pytest.mark.parametrize("entry", ["event-block", "runner"])
def test_a_callback_event_that_neither_the_instance_nor_the_row_holds_is_a_follow_up_failure(entry):
    """A commit callback saves, then the instance and the row change; the last freeze cannot read the saved payload."""
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    def save_after_commit():
        _write_site(site, "callback")
        site.description = "not saved"
        # Another session changes the row after the save of the callback.
        Site.objects.filter(pk=site.pk).update(description="another session")

    def work():
        _write_site(site, "block")
        transaction.on_commit(save_after_commit)

    site = _site(f"callback-unfrozen-{entry}")
    with _netbox_request_context():
        with pytest.raises(CommittedFollowUpError):
            if entry == "runner":
                run_transaction(work)
            else:
                with atomic_with_events():
                    work()
        event = _the_one_event(site)

    assert event["snapshots"]["postchange"]["description"] == "callback"


@needs_payload_freeze
@pytest.mark.django_db
def test_a_block_released_into_an_untracked_block_refuses_an_event_that_neither_the_instance_nor_the_row_holds():
    """The test's own atomic block is plain, so the release is the last freeze; an unreadable payload rolls back."""
    from dcim.models import Site

    from netbox_librenms_plugin.transactions import atomic_with_events

    site = _site("released-unfrozen")
    with _netbox_request_context():
        with pytest.raises(RuntimeError), atomic_with_events():
            _write_site(site, "saved")
            site.description = "unsaved"
            Site.objects.filter(pk=site.pk).update(description="other")

        assert _queued_events() == {}
    assert Site.objects.get(pk=site.pk).description == ""


@needs_payload_freeze
@transactional_db_with_all_apps()
def test_a_count_that_the_instance_takes_from_the_row_after_the_save_keeps_the_event_frozen():
    """NetBox counts the bays in the row only; an import copies the count to the instance after its save."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import _sync_module_bay_counter
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    found = {}

    def work():
        device = make_device_with_module_bays("counted-bays", ["Slot 1", "Slot 2"])
        device.snapshot()
        device.description = "saved"
        device.save(update_fields=["description", "last_updated"])
        _sync_module_bay_counter(device)
        found["device"] = device

    with _netbox_request_context():
        run_transaction(work)
        payload = _queued_events()[f"dcim.device:{found['device'].pk}"]["data"]

    assert (found["device"].module_bay_count, payload["description"]) == (2, "saved")


def _queued_device_payload(device):
    return _queued_events()[f"dcim.device:{device.pk}"]["data"]


@needs_payload_freeze
@pytest.mark.django_db
@pytest.mark.parametrize("read_in_block", [False, True], ids=["lazy", "read-in-the-block"])
@pytest.mark.parametrize("shape", [dict, tuple, list], ids=["dict", "dict-in-a-tuple", "dict-in-a-list"])
@pytest.mark.parametrize("change_in_block", [False, True], ids=["change-after-the-block", "change-in-the-block"])
def test_a_frozen_payload_keeps_a_mutable_value_that_the_instance_changes_in_place(
    read_in_block, shape, change_in_block
):
    """The serializer returns the instance's own JSON value, so the frozen payload must not share it."""
    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.transactions import atomic_with_events

    def change_without_a_save():
        held = device.local_context_data["x"]
        (held if shape is dict else held[0])["state"] = "not saved"

    device = make_device(f"frozen-context-{read_in_block}-{shape.__name__}-{change_in_block}")
    with _netbox_request_context():
        with atomic_with_events():
            device.snapshot()
            state = {"state": "kept"}
            device.local_context_data = {"x": state if shape is dict else shape([state])}
            device.save()
            if read_in_block:
                _queued_device_payload(device)
            if change_in_block:
                change_without_a_save()
        if not change_in_block:
            change_without_a_save()

        payload = _queued_device_payload(device)
    frozen = payload["local_context_data"]["x"]
    assert (frozen if shape is dict else frozen[0]) == {"state": "kept"}


@needs_payload_freeze
@pytest.mark.django_db
@pytest.mark.parametrize("later", ["direct", "event-block"])
def test_a_later_save_still_replaces_a_frozen_payload(later):
    from contextlib import nullcontext

    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.transactions import atomic_with_events

    device = make_device(f"refrozen-context-{later}")
    with _netbox_request_context():
        with atomic_with_events():
            device.snapshot()
            device.local_context_data = {"x": "kept"}
            device.save()
        with atomic_with_events() if later == "event-block" else nullcontext():
            device.snapshot()
            device.local_context_data["x"] = "later"
            device.save()

        payload = _queued_device_payload(device)
    assert payload["local_context_data"] == {"x": "later"}


@transactional_db_with_all_apps()
def test_a_committed_attempt_coalesces_its_event_with_the_event_that_the_request_already_queued():
    """The object was created before the runner and changed in it: the request sends one created event."""
    from core.events import OBJECT_CREATED

    with _netbox_request_context():
        site = _site("runner-two-transactions")
        run_transaction(lambda: _write_site(site, "changed in the runner"))

        event = _the_one_event(site)
    assert event["event_type"] == OBJECT_CREATED
    assert event["snapshots"]["postchange"]["description"] == "changed in the runner"
