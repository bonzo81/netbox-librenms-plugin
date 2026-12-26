"""
Run a unit of work as one outermost transaction, and run it once more after a lock conflict.

PostgreSQL aborts a transaction with SQLSTATE ``40P01`` (deadlock detected), ``55P03`` (lock not
available) or ``40001`` (serialization failure). The plugin cannot prevent these: NetBox takes its
own locks in orders the plugin does not control, and PostgreSQL tells the client to retry a
``40001``. ``run_transaction`` rolls the whole attempt back and runs it once more. A second
conflict raises ``TransactionConflict``, which the HTTP adapter (``middleware.py``) shows as a
"try again" answer. The runner needs no request, so a background job can use it too.

A write of a row that another operation changed after the read is a conflict of the same kind.
``save_at_version`` saves a row only when its PostgreSQL row version (``xmin``) is still the one
that the read returned. It locks the row in ``pre_save``, at the point and in the mode of the
``UPDATE`` that follows, so the check adds no lock wait that the ``UPDATE`` does not have.

``update_existing_row`` writes one existing row under its row lock, and records the row's state
before the write, so NetBox's change log has the before-state of the row. A mapping change that
the row's ``apply`` returns is saved in the same save.

NetBox object permissions constrain the state of an object after a write. ``saved_in_scope`` reads
a row that the transaction just wrote through the user's scope, so the caller can refuse the write
and roll it back.
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

from core.events import OBJECT_DELETED
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connections, transaction
from django.db.models import UniqueConstraint
from django.db.models.expressions import RawSQL
from django.db.transaction import TransactionManagementError
from netbox.context import events_queue
from utilities.exceptions import AbortRequest

logger = logging.getLogger(__name__)

CONFLICT_SQLSTATES = frozenset({"40P01", "55P03", "40001"})
# The one text that a lock conflict shows: the middleware's answer and exception_text_for's text.
TRY_AGAIN_MESSAGE = "Another operation was changing the same NetBox objects. Refresh the page and try again."
FOLLOW_UP_FAILED_MESSAGE = "Changes were saved, but follow-up work failed. Refresh and check the result."
_ATTEMPTS = 2
# The recorder of the attempt that runs now, so a row-version check can record a conflict that the work swallows.
_active_recorder = ContextVar("librenms_conflict_recorder", default=None)
# The instance attribute that tells the pre_save check which row version and lock mode a save expects.
_VERSIONED_SAVE = "_librenms_versioned_save"
# The annotation that carries the row version of a read.
_ROW_VERSION = "_librenms_row_version"
# The own event queues of the event-aware blocks that are open now, outermost first.
_open_queues = ContextVar("librenms_open_event_queues", default=())
# The event attribute that holds the payload copy of the last freeze, so a freeze copies each payload once.
_DETACHED_PAYLOAD = "_librenms_detached_payload"


class TransactionConflict(Exception):
    """
    A lock conflict that a new attempt of the transaction can resolve.

    The runner raises this class when both attempts met a conflict. A subclass is a conflict that
    the work finds itself, for example a claim that another open transaction holds.
    """


class ConcurrentRowChange(Exception):
    """Another operation changed a row between the read of the row and the write of the row."""


class CommittedFollowUpError(Exception):
    """The attempt committed, then a commit callback or the read of its events failed; ``__cause__`` is a raised failure."""


class _SwallowedConflict(Exception):
    """The work caught a lock conflict or a recorded conflict, and did not raise it."""


# This is the SQLSTATE reader that caught-error-text trusts.
# nosemgrep: caught-error-text-shadow  # noqa: ERA001
def database_error_sqlstate(exc):
    """Return the SQLSTATE that PostgreSQL gave for a Django database error, or None."""
    # Django raises its own error from the driver's error, which carries the SQLSTATE.
    # Only the SQLSTATE code of the chained error leaves this function.
    # nosemgrep: caught-error-text  # noqa: ERA001
    return getattr(exc.__cause__, "sqlstate", None)


def nearest_database_error(exc):
    """Return the nearest database error in the chain of *exc*: ``__cause__``, else ``__context__``."""
    seen = set()
    link = exc
    # The walk keeps each chained error as an object for a SQLSTATE check; it reads no text.
    # nosemgrep: caught-error-text  # noqa: ERA001
    while link is not None and id(link) not in seen:
        # nosemgrep: caught-error-text  # noqa: ERA001
        seen.add(id(link))
        # nosemgrep: caught-error-text  # noqa: ERA001
        link = link.__cause__ if link.__cause__ is not None else link.__context__
        if isinstance(link, DatabaseError):
            # nosemgrep: caught-error-text  # noqa: ERA001
            return link
    return None


# This is the conflict check that caught-error-text trusts.
# nosemgrep: caught-error-text-shadow  # noqa: ERA001
def classify_conflict(exc):
    """
    Return True when *exc* is a lock conflict that a new attempt of the transaction can resolve.

    A database error decides by its own SQLSTATE, never by an error it was raised while handling.
    NetBox raises ``AbortRequest`` from its own ``40P01``, and a ``ValidationError`` ``from None``
    that keeps the ``40P01`` only in ``__context__``, so those two decide by their nearest database
    error. A failure after a commit is never a conflict: a retry would repeat committed work.

    Args:
        exc (BaseException): The exception that escaped a transaction.

    Returns:
        bool: True for a lock conflict, otherwise False.

    """
    if isinstance(exc, CommittedFollowUpError):
        return False
    if isinstance(exc, (TransactionConflict, ConcurrentRowChange)):
        return True
    if isinstance(exc, DatabaseError):
        return database_error_sqlstate(exc) in CONFLICT_SQLSTATES
    if isinstance(exc, (AbortRequest, ValidationError)):
        # The nearest database error is used only for its SQLSTATE.
        # nosemgrep: caught-error-text  # noqa: ERA001
        nearest = nearest_database_error(exc)
        return nearest is not None and database_error_sqlstate(nearest) in CONFLICT_SQLSTATES
    return False


class _ConflictRecorder:
    """Record every lock conflict and stale row of an attempt, also one that the work catches later."""

    def __init__(self):
        self.conflicts = []

    def __call__(self, execute, sql, params, many, context):
        try:
            return execute(sql, params, many, context)
        except DatabaseError as exc:
            if (sqlstate := database_error_sqlstate(exc)) in CONFLICT_SQLSTATES:
                self.conflicts.append(sqlstate)
            raise


def run_transaction(work):
    """
    Run ``work()`` in one outermost transaction, and once more when the first attempt meets a lock conflict.

    Each attempt decides in this order:

    1. ``work`` raised: that exception decides alone (``classify_conflict``). A conflict starts the
       next attempt; any other exception propagates unchanged. Rule 2 is the one exception.
    2. ``work`` left the attempt marked for rollback: it caught a database error without a
       savepoint of its own (or called ``set_rollback(True)``). The next statement then raises
       ``TransactionManagementError``. When the caught error came from a plain query, Django does
       not mark the attempt, and PostgreSQL fails the next statement with SQLSTATE ``25P02``
       (transaction aborted) instead. When the attempt recorded a conflict, either error starts
       the next attempt; otherwise the error propagates, and an attempt marked for rollback raises
       ``TransactionManagementError`` also when ``work`` returned normally.
    3. ``work`` returned, but it caught a lock conflict of a statement or a recorded conflict
       (``recorded_conflict``), or the deferred constraint check met a lock conflict: the attempt
       rolls back and the next attempt starts.
    4. ``work`` returned with no conflict: the attempt commits, and its return value is returned.

    ``work`` must build its own state on each call and must not publish anything (messages,
    counters) before the runner returns. NetBox events that an attempt queues are kept only when
    that attempt commits. A failure in a commit callback is never retried.

    Args:
        work (Callable[[], T]): The unit of work. It takes no arguments.

    Returns:
        T: The value that ``work`` returned in the committed attempt.

    Raises:
        TransactionConflict: Both attempts met a lock conflict.
        CommittedFollowUpError: The attempt committed, and then a commit callback failed.
        RuntimeError: The runner was called inside an atomic block (Django's durable check).
        TransactionManagementError: The connection is in manual transaction management, or
            ``work`` left the attempt marked for rollback with no recorded conflict (rule 2).

    """
    connection = transaction.get_connection()
    if not connection.in_atomic_block and not connection.get_autocommit():
        raise TransactionManagementError("run_transaction() needs autocommit: it owns the outermost transaction.")
    attempt = 1
    while True:
        try:
            return _run_attempt(work, connection)
        except Exception as exc:
            if not (isinstance(exc, _SwallowedConflict) or classify_conflict(exc)):
                raise
            if attempt == _ATTEMPTS:
                raise TransactionConflict("The transaction met a lock conflict on every attempt.") from exc
            logger.warning("Transaction attempt %d met a lock conflict; running it once more: %s", attempt, exc)
            attempt += 1


class _EventQueue(dict):
    """Track queued events whose payloads may need to be frozen."""

    def __init__(self):
        super().__init__()
        self._pending = set()

    def __setitem__(self, key, event):
        super().__setitem__(key, event)
        self._pending.add(key)

    def __getitem__(self, key):
        event = super().__getitem__(key)
        # NetBox retrieves an existing event before updating it in place.
        self._pending.add(key)
        return event

    def freeze(self):
        """Serialize the pending payloads; return False when an event stays lazy because no source holds its last save."""
        for key in tuple(self._pending):
            if (event := self.get(key)) is None or _freeze_payload(event):
                self._pending.discard(key)
        return not self._pending


def _refreshes_payload(event):
    """Return True when NetBox serializes *event* lazily and serializes it again after a later save (NetBox 4.5.7+)."""
    return hasattr(event, "refresh_serialization_source")


def _holds_saved_state(event, source):
    """Return True when *source* matches the postchange snapshot of the last save of *event*'s object."""
    # A module-level import loads ContentType, so importing this module before the app registry is ready fails.
    from utilities.fields import CounterCacheField
    from utilities.serialization import serialize_object

    current = source.serialize_object() if hasattr(source, "serialize_object") else serialize_object(source)
    # NetBox counts related rows in the row only, so an instance and its snapshot can hold an older count.
    counters = {field.name for field in source._meta.concrete_fields if isinstance(field, CounterCacheField)}
    postchange = event["snapshots"]["postchange"].items()
    return all(current.get(name) == value for name, value in postchange if name not in counters)


def _detached_copy(value):
    """Return *value* with each dict, list and tuple copied; a serializer gives only immutable values apart from those."""
    if isinstance(value, dict):
        return {key: _detached_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_detached_copy(item) for item in value]
    return value


def _freeze_payload(event):
    """
    Serialize the pending payload of *event* now, as a copy, so a later rollback or change of the instance cannot change it.

    When the instance holds a change that was not saved, the payload comes from a new read of the row.
    The payload stays lazy, as NetBox queues it, when that row does not match the last save either.
    Return False only in that case, so a later freeze checks the event again.
    """
    if not _refreshes_payload(event):
        return True
    # The UserDict backing dict: this read does not serialize the payload.
    cached = event.data.get("data")
    if (
        cached is not None
        and event._serialization_source is not None
        and getattr(event, _DETACHED_PAYLOAD, None) is not cached
    ):
        # A payload read in the block can share a value that the instance changed later without a save.
        del event.data["data"]
        cached = None
    if cached is None:
        # EventContext reads this source for the payload; the public "object" can be an older instance.
        source = event._serialization_source or event["object"]
        if not _holds_saved_state(event, source):
            saved = type(source)._default_manager.filter(pk=source.pk).first()
            if saved is None or not _holds_saved_state(event, saved):
                return False
            event.refresh_serialization_source(saved)
    data = event["data"]
    if getattr(event, _DETACHED_PAYLOAD, None) is not data:
        # The serializer returns mutable values of the instance itself, for example the dict of a JSON field.
        detached = _detached_copy(data)
        event["data"] = detached
        setattr(event, _DETACHED_PAYLOAD, detached)
    return True


def _freeze_enclosing_events(open_queues, enclosing):
    """Serialize the pending payloads of the open blocks and of the *enclosing* queue before nested work."""
    for queue in open_queues:
        queue.freeze()
    if not isinstance(enclosing, _EventQueue):
        # NetBox's own queue does not record which events are pending.
        for event in enclosing.values():
            _freeze_payload(event)


def _run_attempt(work, connection):
    """Run one attempt in a durable atomic block, with its own NetBox event queue."""
    committed = False

    def mark_committed():
        nonlocal committed
        committed = True

    recorder = _ConflictRecorder()
    recorder_token = _active_recorder.set(recorder)
    open_queues, enclosing = _open_queues.get(), events_queue.get()
    attempt_queue = _EventQueue()
    open_token = _open_queues.set((*open_queues, attempt_queue))
    queue_token = events_queue.set(attempt_queue)
    try:
        # durable: Django refuses an enclosing atomic block, except a test case's own block.
        with transaction.atomic(durable=True):
            transaction.on_commit(mark_committed)
            with connection.execute_wrapper(recorder):
                _freeze_enclosing_events(open_queues, enclosing)
                try:
                    result = work()
                except TransactionManagementError:
                    # The work caught an error without a savepoint; a recorded conflict decides.
                    if connection.needs_rollback and recorder.conflicts:
                        raise _SwallowedConflict("; ".join(recorder.conflicts)) from None
                    raise
                except DatabaseError as exc:
                    # A caught plain-query conflict leaves no needs_rollback; PostgreSQL aborts the next query.
                    if database_error_sqlstate(exc) == "25P02" and recorder.conflicts:
                        raise _SwallowedConflict("; ".join(recorder.conflicts)) from None
                    raise
                if recorder.conflicts:
                    raise _SwallowedConflict("; ".join(recorder.conflicts))
                if connection.needs_rollback:
                    raise TransactionManagementError(
                        "The work caught a database error without a savepoint of its own, or marked the "
                        "attempt for rollback; nothing was committed."
                    )
                # Checks deferred foreign keys now, so their lock conflicts pass the recorder too.
                connection.check_constraints()
                attempt_queue.freeze()
        return result
    except Exception as exc:
        if committed:
            raise CommittedFollowUpError("The transaction committed, but a commit callback failed.") from exc
        raise
    finally:
        _active_recorder.reset(recorder_token)
        attempt_events = events_queue.get()
        events_queue.reset(queue_token)
        _open_queues.reset(open_token)
        if committed:
            _keep_committed_events(attempt_events)


@contextmanager
def atomic_with_events():
    """
    Run the block in ``transaction.atomic()``, and keep its NetBox events only when its writes stay.

    A save queues its event in a Python dict, which a rollback does not undo. The block collects its
    events in a queue of its own. They join the enclosing queue when the block commits (outermost) or
    releases its savepoint. They are dropped on any exception, a failed commit included, and when a
    caught error left the block marked for rollback. A commit callback that fails after the commit
    does not drop them, as in ``run_transaction``. A plain ``transaction.atomic()`` around the block drops
    nothing: when it rolls back after the block released its savepoint, the events stay. Pending payloads, also those of the enclosing queue
    and of a commit callback, are serialized before nested work and before they leave the open blocks
    (NetBox 4.5.7 and later), while their instances hold the saved state.

    Raises:
        TransactionManagementError: The connection is in manual transaction management.

    """
    connection = transaction.get_connection()
    outermost = not connection.in_atomic_block
    if outermost and not connection.get_autocommit():
        # Django releases a savepoint here and keeps the commit callback, so the block cannot see its commit.
        raise TransactionManagementError("atomic_with_events() needs autocommit or an enclosing atomic block.")
    committed = released = False

    def mark_committed():
        nonlocal committed
        committed = True

    open_queues = _open_queues.get()
    if not connection.needs_rollback:
        _freeze_enclosing_events(open_queues, events_queue.get())
    leaves_open_blocks = not any(queue is events_queue.get() for queue in open_queues)
    block_queue = _EventQueue()
    tokens = events_queue.set(block_queue), _open_queues.set((*open_queues, block_queue))
    try:
        with transaction.atomic():
            if outermost:
                # Registered first, so it runs before any callback that the block registers.
                transaction.on_commit(mark_committed)
            yield
            released = not outermost and not transaction.get_rollback()
            if leaves_open_blocks and not transaction.get_rollback() and not block_queue.freeze() and released:
                # No event-aware block reads the payload again; a commit freezes it once more after its callbacks.
                raise RuntimeError("A row changed after its save before its NetBox event was read; nothing was saved.")
    except BaseException:
        _close_event_queue(tokens, committed=committed)
        raise
    _close_event_queue(tokens, committed=committed, released=released)


def _close_event_queue(tokens, *, committed, released=False):
    queue_token, open_token = tokens
    block_events = events_queue.get()
    events_queue.reset(queue_token)
    _open_queues.reset(open_token)
    if committed:
        _keep_committed_events(block_events)
    elif released:
        _keep_events(block_events)


@contextmanager
def row_savepoint():
    """Run one row's writes in a savepoint whose NetBox events are kept only when the block succeeds."""
    with atomic_with_events():
        yield


def _keep_committed_events(block_events):
    """Keep the events of a committed block; a commit callback can save after the freeze before the commit."""
    try:
        frozen = block_events.freeze()
    except Exception as exc:
        # The writes committed, so a failed freeze is a follow-up failure, never a conflict to retry.
        raise CommittedFollowUpError("The transaction committed, but its events could not be read.") from exc
    finally:
        _keep_events(block_events)
    if not frozen:
        raise CommittedFollowUpError("The transaction committed, but a row changed before its event was read.")


def _keep_events(block_events):
    """
    Add the events of a block that committed to the enclosing queue, one event per object as NetBox queues them.

    For an object that the enclosing queue already holds, the newer event replaces the older one. It keeps the
    prechange snapshot of the older event, and the older event type unless it is a delete. When both events list
    their ObjectChange ids (NetBox 4.7.5 and later), it keeps the older ids, then the newer ids in save order.
    When NetBox serializes the payload from a separate source (EventContext), it keeps the older public object.
    """
    if not block_events:
        return
    queue = events_queue.get()
    for key, event in block_events.items():
        if (older := queue.get(key)) is not None:
            event["snapshots"]["prechange"] = older["snapshots"]["prechange"]
            if event["event_type"] != OBJECT_DELETED:
                event["event_type"] = older["event_type"]
            if "object_change_ids" in older and "object_change_ids" in event:
                kept = list(older["object_change_ids"])
                event["object_change_ids"] = kept + [i for i in event["object_change_ids"] if i not in kept]
            if _refreshes_payload(older):
                # The newer event keeps its own payload source; NetBox keeps the older public object.
                event["object"] = older["object"]
        queue[key] = event


def _row_version_sql(table):
    """Return the SQL expression of the row version of *table* (a quoted name): PostgreSQL's ``xmin``."""
    return f"{table}.xmin::text"


def lock_and_snapshot(queryset):
    """
    Lock the one row of *queryset* ``FOR UPDATE`` and record its before-state for NetBox's change log.

    The two writers of an existing Device or VM row share it: ``update_existing_row`` and the
    partial save of the import actions.

    Raises:
        Model.DoesNotExist: *queryset* has no row.

    """
    # of=("self",): a permission-restricted queryset joins other tables that must not be locked.
    row = queryset.select_for_update(of=("self",)).get()
    row.snapshot()
    return row


def _validate_and_save(row, _mapping_fields=frozenset()):
    row.full_clean()
    row.save()
    return row


def update_existing_row(queryset, apply):
    """
    Lock the one row of *queryset*, record its before-state, change it, validate it, and save it.

    This is the one place that locks the row: the caller passes its scope, not a row it locked.
    The row is read ``FOR UPDATE`` in a savepoint. ``snapshot()`` records the before-state for
    NetBox's change log. Then ``apply(row)`` sets the new values; it can also check the locked row
    and raise to stop the write. When ``apply`` returns False, the row already holds the values,
    and it is not validated or saved. When it returns a mapping change that it built on the row,
    ``persist_mapping`` puts the change on the row before the one validation and save. An
    exception from ``apply``, the persistence, ``full_clean()`` or ``save()`` rolls the savepoint
    back and propagates.

    Args:
        queryset (QuerySet): The rows that the caller may change, filtered to one row.
        apply (Callable[[Model], bool | MappingChange | None]): Sets the new values on the locked
            row. It returns False when the row needs no write, or the row's mapping change.

    Returns:
        Model: The saved row.

    Raises:
        Model.DoesNotExist: *queryset* has no row.
        ValidationError: The changed row is not valid.

    """
    with atomic_with_events():
        row = lock_and_snapshot(queryset)
        result = apply(row)
        if result is False:
            return row
        if result is None:
            return _validate_and_save(row)
        # A local import: server_mappings imports this module for TransactionConflict.
        from netbox_librenms_plugin.server_mappings import persist_mapping

        return persist_mapping(row, result, write=_validate_and_save)


def saved_in_scope(obj, user, action):
    """
    Return whether *obj*, as this transaction saved it, is in the objects that *user* may *action*.

    Call it after the write and inside the transaction of the write. On False the caller refuses
    the write and rolls the transaction back, as NetBox's own edit views do. Do not use it for a
    check before a write: that check is a lookup of an existing object, not a read-back.

    Args:
        obj (Model): The row that the transaction created or changed.
        user (User): The user whose object permissions apply.
        action (str): The permission action of the write (``add`` or ``change``).

    Returns:
        bool: True when the saved row is in the user's scope for *action*.

    """
    return type(obj).objects.restrict(user, action).filter(pk=obj.pk).exists()


def first_at_version(queryset):
    """
    Return the first row of *queryset* and the row version that the read returned.

    Returns:
        tuple: ``(instance, version)``, or ``(None, None)`` when *queryset* has no row.

    """
    table = connections[queryset.db].ops.quote_name(queryset.model._meta.db_table)
    row = queryset.annotate(**{_ROW_VERSION: RawSQL(_row_version_sql(table), ())}).first()
    if row is None:
        return None, None
    return row, row.__dict__.pop(_ROW_VERSION)


def row_changed(name):
    """
    Return the conflict for interface *name*, changed by another operation after the read.

    The conflict is also recorded for the attempt that runs now (``recorded_conflict``).

    Args:
        name (str): The interface name that the caller read. Never a name read after the caller's
            permission check: another operation can change it.

    Returns:
        ConcurrentRowChange: The exception for the caller to raise.

    """
    return recorded_conflict(
        ConcurrentRowChange(f"NetBox interface {name} was changed by another operation. Refresh and try again.")
    )


def recorded_conflict(conflict):
    """
    Record *conflict* for the attempt that runs now, and return it for the caller to raise.

    The runner then retries the attempt even when a broad handler in the work catches the
    exception. Outside the runner nothing is recorded. Use it for each conflict that the plugin
    finds in Python and not in a statement error, which the runner records by itself.

    Args:
        conflict (TransactionConflict | ConcurrentRowChange): The conflict to raise.

    Returns:
        TransactionConflict | ConcurrentRowChange: *conflict*.

    """
    if (recorder := _active_recorder.get()) is not None:
        recorder.conflicts.append(str(conflict))
    return conflict


@cache
def key_columns(model):
    """
    Return the columns of *model* that PostgreSQL treats as key columns in its row locks.

    A key column is in a unique index that a foreign key can reference: a unique field (a
    ``OneToOneField`` too), a ``unique_together`` set, or a ``UniqueConstraint`` of plain fields
    with no condition. An ``UPDATE`` that changes a key column locks the row ``FOR UPDATE``; any
    other ``UPDATE`` locks it ``FOR NO KEY UPDATE``.

    Args:
        model (type[Model]): The model.

    Returns:
        frozenset[str]: The database column names.

    """
    meta = model._meta
    field_sets = [(field.name,) for field in meta.concrete_fields if field.unique]
    field_sets += [tuple(fields) for fields in meta.unique_together]
    field_sets += [
        constraint.fields
        for constraint in meta.constraints
        if isinstance(constraint, UniqueConstraint)
        and constraint.fields
        and constraint.condition is None
        and not constraint.expressions
    ]
    return frozenset(meta.get_field(name).column for fields in field_sets for name in fields)


def save_at_version(instance, *, version, changed_columns, name):
    """
    Save *instance* with a full ``save()``, but only when its row still has row *version*.

    The ``pre_save`` receiver ``lock_row_at_version`` locks the row and compares the version. It
    locks ``FOR UPDATE`` when a key column changes, else ``FOR NO KEY UPDATE``: the mode of the
    ``UPDATE`` that follows. A row with another version raises ``ConcurrentRowChange``. Then the
    caller must discard *instance*.

    Args:
        instance (Interface | VMInterface): The instance that ``first_at_version`` read, with its new values.
        version (str): The row version that the read returned.
        changed_columns (set[str]): The columns whose values the save changes.
        name (str): The interface name that the caller read, for the conflict message.

    Raises:
        ConcurrentRowChange: Another operation changed or deleted the row after the read.
        RuntimeError: No ``pre_save`` receiver checked the version, so the save was not checked.

    """
    lock_mode = "UPDATE" if changed_columns & key_columns(type(instance)) else "NO KEY UPDATE"
    instance.__dict__[_VERSIONED_SAVE] = (version, lock_mode, name)
    try:
        instance.save()
    finally:
        unchecked = instance.__dict__.pop(_VERSIONED_SAVE, None)
    if unchecked is not None:
        raise RuntimeError(f"No row-version check is connected for {type(instance).__name__}.")


def lock_row_at_version(sender, instance, using, **kwargs):
    """``pre_save`` receiver: lock the row of a ``save_at_version`` save and refuse a changed row."""
    # pop: the check is for one save only, so a later save of the instance is not checked again.
    expected = instance.__dict__.pop(_VERSIONED_SAVE, None)
    if expected is None:
        return
    version, lock_mode, name = expected
    database = connections[using]
    table = database.ops.quote_name(sender._meta.db_table)
    with database.cursor() as cursor:
        cursor.execute(
            f"SELECT {_row_version_sql(table)} FROM {table} "
            f"WHERE {database.ops.quote_name(sender._meta.pk.column)} = %s FOR {lock_mode}",
            [instance.pk],
        )
        current = cursor.fetchone()
    if current is None or current[0] != version:
        raise row_changed(name)
