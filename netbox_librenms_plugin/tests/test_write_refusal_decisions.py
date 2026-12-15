"""
Each write action has one refusal decision that its writers and its page call, and a writer refusal has no own text.

Limits: the scanner reads only the functions that ``ACTIONS`` and ``SCANNED_HELPERS`` name. It cannot prove that a
page renders the text that it gets, and it does not see drift in the facts that the two sides read. It does not
follow a refusal that a callee raises. It accepts any re-report of a caught exception, of a parameter and of a field
of another result, and it reads the bindings of a local name only in the same function. The ``STALE_REFUSALS`` and
``TRANSPORT_REFUSALS`` lists need a review whenever a name is added. Templates are not scanned.
It does not see a binding later in a loop body that reaches a use in the next iteration.
It reads a name in a subscript or attribute target, such as ``row[reason] = True``, as a binding of that name.
It does not see that a walrus in an ``if`` test runs before its body, so an earlier binding still counts there.
"""

import ast
import inspect
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
DEVICE_FIELDS = "views/sync/device_fields.py"
SYNC_PAGE = "views/base/librenms_sync_view.py"
STACK = "import_utils/virtual_chassis.py"
DEVICE_IMPORT = "import_utils/device_operations.py"
BULK_IMPORT = "import_utils/bulk_import.py"
IMPORT_VIEWS = "views/imports/actions.py"


@dataclass(frozen=True)
class Action:
    """One write action: its decision, the functions that write it and the functions that offer it."""

    decision: str
    writers: tuple
    pages: tuple
    # Functions that read the facts of both sides and call the decision; a call to one counts as a call to it.
    readers: tuple = field(default=())


ACTIONS = {
    "sync device name": Action(
        "device_name_refusal",
        writers=((DEVICE_FIELDS, "UpdateDeviceNameView.post"),),
        pages=((SYNC_PAGE, "BaseLibreNMSSyncView.get_librenms_device_info"),),
        readers=((DEVICE_FIELDS, "device_name_sync"),),
    ),
    "sync device type": Action(
        "device_type_refusal",
        writers=((DEVICE_FIELDS, "UpdateDeviceTypeView.post"),),
        pages=((SYNC_PAGE, "BaseLibreNMSSyncView.get_librenms_device_info"),),
    ),
    "sync device serial": Action(
        "device_serial_refusal",
        writers=(
            (DEVICE_FIELDS, "UpdateDeviceSerialView.post"),
            (DEVICE_FIELDS, "_write_device_serial"),
            (DEVICE_FIELDS, "AssignVCSerialView._assign_member_serial"),
        ),
        pages=((SYNC_PAGE, "BaseLibreNMSSyncView.get_librenms_device_info"),),
        readers=((DEVICE_FIELDS, "device_serial_sync"),),
    ),
    "sync a field of a chassis member": Action(
        "chassis_member_refusal",
        writers=(
            (DEVICE_FIELDS, "UpdateDeviceNameView.post"),
            (DEVICE_FIELDS, "UpdateDeviceTypeView.post"),
            (DEVICE_FIELDS, "UpdateDeviceSerialView.post"),
        ),
        pages=((SYNC_PAGE, "BaseLibreNMSSyncView.get_context_data"),),
    ),
    "assign VC serials": Action(
        "vc_serials_refusal",
        writers=((DEVICE_FIELDS, "AssignVCSerialView.post"),),
        pages=((SYNC_PAGE, "BaseLibreNMSSyncView._get_vc_inventory_serials"),),
    ),
    "import a stack": Action(
        "stack_refusal",
        writers=((STACK, "create_virtual_chassis_with_members"),),
        pages=((DEVICE_IMPORT, "_stack_import"),),
    ),
    "import a device": Action(
        "import_refusal",
        writers=((DEVICE_IMPORT, "import_single_device"), (BULK_IMPORT, "bulk_import_devices_shared")),
        pages=((IMPORT_VIEWS, "BulkImportConfirmView.post"),),
    ),
    "import a batch": Action(
        "import_permission_refusal",
        writers=((IMPORT_VIEWS, "BulkImportDevicesView.post"),),
        pages=((IMPORT_VIEWS, "BulkImportConfirmView.post"),),
        readers=((DEVICE_IMPORT, "import_refusal"),),
    ),
}

# Writer helpers whose refusal sites rule 1 reads too.
SCANNED_HELPERS = (
    (DEVICE_FIELDS, "_write_device_field"),
    (DEVICE_FIELDS, "AssignVCSerialView._write_serials"),
    (STACK, "_create_member_devices"),
    (STACK, "members_to_create"),
)

# "It changed, refresh": the checks that only the writer can make, under its locks.
STALE_REFUSALS = frozenset(
    {
        "DEVICE_GONE",
        "DEVICE_TYPE_GONE",
        "STACK_MASTER_CHANGED",
        "VC_MEMBER_LEFT",
        "VC_SYNC_DEVICE_GONE",
        "VC_SERIALS_DIALOG_STALE",
        "VC_MEMBER_SERIAL_CHANGED",
        "IDENTITY_BUSY_MESSAGE",
        "_serial_taken_message",
        "librenms_id_owned_message",
        "LIBRENMS_ID_OWNED_MESSAGE",
    }
)
# A post that no page offers, or a LibreNMS read that failed.
TRANSPORT_REFUSALS = frozenset(
    {
        "LIBRENMS_SERVER_UNCONFIGURED",
        "LIBRENMS_DEVICE_UNREADABLE",
        "scoped_lookup_message",
        "RACK_UNAVAILABLE",
        "ROLE_UNAVAILABLE",
        "VC_MEMBER_NOT_FOUND",
        "VC_SERIALS_MEMBER_TWICE",
        "NO_DEVICES_SELECTED",
        "NO_DEVICES_SELECTED_MESSAGE",
        "INVALID_DEVICE_IDENTIFIER",
        "INVALID_DEVICE_IDENTIFIER_MESSAGE",
        "INVALID_IMPORT_SELECTION",
        "IMPORT_FAILED",
        "BULK_IMPORT_FAILED",
    }
)
ALLOWED_NAMES = STALE_REFUSALS | TRANSPORT_REFUSALS
# The position and the keyword name of the message parameter of each refusal exception; StackRefused has no keyword.
REFUSAL_EXCEPTIONS = {"_WriteRefused": (0, "message"), "StackRefused": (0, None), "_SerialsRefused": (0, "errors")}
# Callables that show a refusal: the index of the argument that carries the text.
# The position and the keyword name of the message parameter of each reporter.
REPORTERS = {
    "error": (1, "message"),
    "warning": (1, "message"),
    "add_message": (2, "message"),
    "_report_refusal": (1, "refusal"),
    "_htmx_error_response": (0, "message"),
}


def _callee(node):
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _function(tree, qualname):
    """Return the function *qualname* (``Class.method`` or ``function``) of *tree*."""
    scope = tree.body
    *classes, name = qualname.split(".")
    for class_name in classes:
        scope = next(node for node in scope if isinstance(node, ast.ClassDef) and node.name == class_name).body
    return next(
        node for node in scope if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


# The binding of a parameter, a name that unpacks a result or a loop target: a field of another result.
_PROPAGATED = object()


def _position(node):
    return (node.lineno, node.col_offset)


class _Scope:
    """The bindings and except handlers of one function, nested functions included, in source order."""

    def __init__(self, function):
        self.handlers = {}
        self.bindings = {}
        self.parents = {id(child): node for node in ast.walk(function) for child in ast.iter_child_nodes(node)}
        self._walk(function, ())

    def _bind(self, name, position, value, handlers, region=()):
        # The binding runs before each use under a node of *region*, so no earlier binding reaches that use.
        self.bindings.setdefault(name, []).append((position, value, handlers, region))

    def _bind_names(self, target, position, handlers, region=()):
        for name in ast.walk(target):
            if isinstance(name, ast.Name):
                self._bind(name.id, position, _PROPAGATED, handlers, region)

    def _later_statements(self, statement):
        """Return the statements after *statement* in its block."""
        for block in vars(self.parents[id(statement)]).values():
            if isinstance(block, list) and any(node is statement for node in block):
                return block[[id(node) for node in block].index(id(statement)) + 1 :]
        return []

    def _under(self, use, region):
        node = use
        while (node := self.parents.get(id(node))) is not None:
            if any(node is root for root in region):
                return True
        return False

    def reaching(self, name, use):
        """Return the ``(value, handlers)`` of each binding of *name* that can reach *use*: a branch can skip one."""
        reached = []
        for position, value, handlers, region in sorted(
            self.bindings.get(name, ()), key=lambda binding: binding[0], reverse=True
        ):
            if position >= _position(use):
                continue
            reached.append((value, handlers))
            if self._under(use, region):
                break
        return reached

    def _walk(self, node, handlers):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            arguments = node.args
            for arg in [
                *arguments.posonlyargs,
                *arguments.args,
                *arguments.kwonlyargs,
                arguments.vararg,
                arguments.kwarg,
            ]:
                if arg is not None:
                    self._bind(arg.arg, _position(node), _PROPAGATED, handlers, [node])
        if isinstance(node, ast.ExceptHandler) and node.name:
            handlers = (*handlers, node.name)
        self.handlers[id(node)] = handlers
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            # A walrus can sit in an operand that does not run, so it rebinds no later use.
            region = () if isinstance(node, ast.NamedExpr) else self._later_statements(node)
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    self._bind(target.id, _position(node), node.value, handlers, region)
                else:
                    self._bind_names(target, _position(node), handlers, region)
        if isinstance(node, ast.For):
            self._bind_names(node.target, _position(node.iter), handlers, node.body)
        if isinstance(node, ast.comprehension):
            self._bind_names(node.target, _position(node.iter), handlers, [self.parents[id(node)]])
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    self._bind_names(item.optional_vars, _position(item.context_expr), handlers, node.body)
        for child in ast.iter_child_nodes(node):
            self._walk(child, handlers)


def _own_text(expr, scope, handlers, seen=frozenset()):
    """Return the own text in the refusal message *expr*, or None when it carries none."""
    if expr is None or (isinstance(expr, ast.Constant) and expr.value is None):
        return None
    if any(isinstance(node, ast.Name) and node.id in handlers for node in ast.walk(expr)):
        # A re-report of the caught exception.
        return None
    if isinstance(expr, ast.Call):
        callee = _callee(expr)
        if callee.endswith("_refusal") or callee in ALLOWED_NAMES:
            return None
        if callee == "format" and isinstance(expr.func, ast.Attribute) and isinstance(expr.func.value, ast.Name):
            return None if expr.func.value.id in ALLOWED_NAMES else ast.unparse(expr)
        return ast.unparse(expr)
    if isinstance(expr, ast.Name):
        if expr.id in ALLOWED_NAMES or expr.id in seen:
            return None
        bindings = scope.reaching(expr.id, expr)
        if not bindings:
            return expr.id
        texts = (
            _own_text(value, scope, binding_handlers, seen | {expr.id})
            for value, binding_handlers in bindings
            if value is not _PROPAGATED
        )
        return next((text for text in texts if text is not None), None)
    if isinstance(expr, (ast.Subscript, ast.Attribute, ast.Starred)):
        # A field of another result: the callee decided its text.
        return None
    if isinstance(expr, ast.IfExp):
        return _own_text(expr.body, scope, handlers, seen) or _own_text(expr.orelse, scope, handlers, seen)
    if isinstance(expr, (ast.List, ast.Tuple)):
        return next((text for item in expr.elts if (text := _own_text(item, scope, handlers, seen))), None)
    return ast.unparse(expr)


def _reported_message(node, reporter):
    """Return the message argument of the reporter call *node*, or None when the call passes none."""
    index, name = reporter
    if len(node.args) > index:
        return node.args[index]
    return next((keyword.value for keyword in node.keywords if name is not None and keyword.arg == name), None)


def _refusal_messages(function):
    """Yield ``(line, message)`` for each refusal site of *function*."""
    for node in ast.walk(function):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and _callee(node.exc) in REFUSAL_EXCEPTIONS:
            yield node.lineno, _reported_message(node.exc, REFUSAL_EXCEPTIONS[_callee(node.exc)])
        elif isinstance(node, ast.Call):
            callee = _callee(node)
            reporter = REPORTERS.get(callee)
            if callee in ("error", "warning", "add_message") and not (
                isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value) == "messages"
            ):
                reporter = None
            if reporter is not None and (message := _reported_message(node, reporter)) is not None:
                yield node.lineno, message
            elif callee == "HttpResponse" and node.args:
                status = next((kw.value for kw in node.keywords if kw.arg == "status"), None)
                if isinstance(status, ast.Constant) and status.value >= 400:
                    yield node.lineno, node.args[0]
            elif (
                callee == "append" and isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value) == "errors"
            ):
                yield node.lineno, node.args[0]
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value in ("error", "reason"):
                    yield node.lineno, value


def own_texts(function):
    """Return ``(line, text)`` for each refusal site of *function* that carries own text."""
    scope = _Scope(function)
    found = []
    for line, message in _refusal_messages(function):
        if (text := _own_text(message, scope, scope.handlers.get(id(message), ()))) is not None:
            found.append((line, text))
    return found


def _executed_nodes(function):
    """Return the nodes that *function* runs; a nested function or named lambda counts only when running code names it."""
    executed, pending, defined, queued = [], [function], {}, {id(function)}
    while pending:
        stack, used = list(ast.iter_child_nodes(pending.pop())), set()
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defined[node.name] = node
                continue
            # A lambda bound to a name, also with an annotation, is a nested function; a lambda argument is a use.
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Lambda):
                targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
                if [type(target) for target in targets] == [ast.Name]:
                    defined[targets[0].id] = node.value
                    continue
            executed.append(node)
            if isinstance(node, ast.Call):
                # Only a call or a callback argument uses a nested function; another read of its name does not.
                values = [node.func, *node.args, *(keyword.value for keyword in node.keywords)]
                used.update(value.id for value in values if isinstance(value, ast.Name))
            stack.extend(ast.iter_child_nodes(node))
        for nested in (defined[name] for name in used if name in defined):
            if id(nested) not in queued:
                queued.add(id(nested))
                pending.append(nested)
    return executed


def calls(function, names):
    """Return whether *function* calls one of *names* in the code that it runs."""
    return any(isinstance(node, ast.Call) and _callee(node) in names for node in _executed_nodes(function))


def literal_permissions(tree, qualname):
    """Return the methods of the writer class of *qualname* whose ``required_object_permissions`` is a literal."""
    if "." not in qualname:
        return []
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == qualname.split(".")[0])
    found = []
    for node in cls.body:
        # A declaration with an annotation is an AnnAssign with one target.
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "required_object_permissions" for t in targets):
            if not isinstance(node.value, ast.Dict):
                found.append(ast.unparse(node.value))
                continue
            found += [ast.unparse(value) for value in node.value.values if not isinstance(value, ast.Call)]
    return found


def _tree(path):
    return ast.parse((PACKAGE / path).read_text())


def _decision_names(action):
    """Return the names whose call counts as a call to the decision of *action*."""
    return {action.decision, *(qualname.rsplit(".", 1)[-1] for _path, qualname in action.readers)}


@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_each_writer_and_page_calls_the_decision_of_its_action(name):
    action = ACTIONS[name]
    deciders = _decision_names(action)
    # A writer can hand the row to another writer of the same action, which decides.
    writers = {qualname.rsplit(".", 1)[-1] for _path, qualname in action.writers}
    missing = []
    for path, qualname in action.writers:
        if not calls(_function(_tree(path), qualname), deciders | writers - {qualname.rsplit(".", 1)[-1]}):
            missing.append(f"writer {path}:{qualname}")
    for path, qualname in (*action.pages, *action.readers):
        if not calls(_function(_tree(path), qualname), deciders - {qualname.rsplit(".", 1)[-1]} or {action.decision}):
            missing.append(f"page {path}:{qualname}")
    assert missing == [], f"{name}: these functions do not call {sorted(deciders)}"


@pytest.mark.parametrize(
    "path, qualname",
    sorted(
        {(path, qualname) for action in ACTIONS.values() for path, qualname in action.writers} | set(SCANNED_HELPERS)
    ),
)
def test_a_writer_refusal_carries_no_own_text(path, qualname):
    assert own_texts(_function(_tree(path), qualname)) == []


@pytest.mark.parametrize(
    "path, qualname",
    sorted({(path, qualname) for action in ACTIONS.values() for path, qualname in action.writers if "." in qualname}),
)
def test_a_writer_reads_its_permissions_from_a_call(path, qualname):
    assert literal_permissions(_tree(path), qualname) == []


def test_every_registered_function_exists():
    """A renamed writer or page must fail the registry, not drop out of the scan."""
    for action in ACTIONS.values():
        for path, qualname in (*action.writers, *action.pages, *action.readers):
            _function(_tree(path), qualname)
    for path, qualname in SCANNED_HELPERS:
        _function(_tree(path), qualname)


def _parse(source):
    return ast.parse(textwrap.dedent(source)).body[0]


# Bad cases from the history of the serial identity work, and the valid shapes next to them.
OWN_TEXT_CASES = {
    "stack master literal": (
        """
        def create(members, master):
            if identify(members) is not master:
                raise StackRefused("The stack master does not match under the current device type; no chassis was created.")
        """,
        True,
    ),
    "unnamed members joined in the writer": (
        """
        def create(members, pattern):
            if unnamed := unnamed_members(members, pattern):
                refusals = [unnamed_member_refusal(position, member, pattern) for member, position in unnamed]
                raise StackRefused(" ".join([*refusals, "No chassis was created."]))
        """,
        True,
    ),
    "serial writer with its own texts": (
        """
        def write(request, incoming):
            def apply(row):
                assignment = device_assignment(row, incoming)
                if assignment.conflict is not None:
                    raise _WriteRefused(serial_conflict_text(assignment.conflict, incoming, request.user))
                if assignment.absent:
                    raise _WriteRefused("No serial number available in LibreNMS", messages.WARNING)
        """,
        True,
    ),
    "a local name that holds an f-string": (
        """
        def bulk(device_id, vc_data, failed_list):
            if vc_data.get("detection_failed"):
                error_msg = f"Cannot import device {device_id}: virtual chassis detection failed"
                failed_list.append({"device_id": device_id, "error": error_msg})
        """,
        True,
    ),
    "a decision text that the writer overwrites": (
        """
        def write(row):
            refusal, assignment = device_serial_sync(row)
            refusal = "different message"
            raise _WriteRefused(refusal)
        """,
        True,
    ),
    "a decision text that a branch can skip": (
        """
        def write(row, locked):
            refusal = "writer text"
            if locked:
                refusal = device_serial_refusal(row=row)
            raise _WriteRefused(refusal)
        """,
        True,
    ),
    "a decision text that replaces a literal on every path": (
        """
        def write(row, locked):
            refusal = "writer text"
            refusal = device_serial_refusal(row=row)
            if refusal:
                raise _WriteRefused(refusal)
        """,
        False,
    ),
    "a loop target that rebinds an earlier name": (
        """
        def write(request, errors):
            if error := require_all_permissions(request):
                return error
            for error in errors:
                messages.error(request, error)
        """,
        False,
    ),
    "a decision result": (
        """
        def write(row, incoming):
            if refusal := device_serial_refusal(incoming=incoming):
                raise _WriteRefused(refusal)
        """,
        False,
    ),
    "a staleness constant, a format and a field of a result": (
        """
        def bulk(request, device_id, result, failed_list):
            messages.error(request, DEVICE_GONE)
            failed_list.append({"device_id": device_id, "error": LIBRENMS_DEVICE_UNREADABLE.format(device_id=device_id)})
            failed_list.append({"device_id": device_id, "error": result["error"]})
        """,
        False,
    ),
    "a literal passed by keyword to the refusal reporter": (
        """
        def post(request, device):
            _report_refusal(request, refusal="Serial sync is unavailable.")
        """,
        True,
    ),
    "a literal passed by keyword to a message": (
        """
        def post(request, device):
            messages.error(request, message="Serial sync is unavailable.")
        """,
        True,
    ),
    "a literal passed by keyword to an htmx error": (
        """
        def post(request, device):
            return _htmx_error_response(message="Serial sync is unavailable.")
        """,
        True,
    ),
    "a literal passed by keyword to a refusal exception": (
        """
        def write(row):
            raise _WriteRefused(message="Serial sync is unavailable.")
        """,
        True,
    ),
    "a decision text passed by keyword to a refusal exception": (
        """
        def write(row, incoming):
            if refusal := device_serial_refusal(incoming=incoming):
                raise _WriteRefused(message=refusal)
        """,
        False,
    ),
    "a decision text passed by keyword": (
        """
        def post(request, device):
            if refusal := device_serial_refusal(row=device):
                _report_refusal(request, refusal=refusal)
                return _htmx_error_response(message=refusal)
        """,
        False,
    ),
    "a re-report of the caught exception": (
        """
        def bulk(device_id, failed_list):
            try:
                create()
            except Exception as vc_error:
                error_msg = f"Cannot import stack device {device_id}: {exception_text_for(vc_error)}"
                failed_list.append({"device_id": device_id, "error": error_msg})
        """,
        False,
    ),
}


@pytest.mark.parametrize("case", sorted(OWN_TEXT_CASES))
def test_the_own_text_scan_on_its_controls(case):
    source, bad = OWN_TEXT_CASES[case]
    assert bool(own_texts(_parse(source))) is bad


DECISION_CASES = {
    "bulk form that decides by its own condition": (
        """
        def post(self, request):
            if validation["write_refusals"]:
                errors.append("Device ID cannot be imported")
        """,
        "import_refusal",
        False,
    ),
    "VC Serials dialog that decides its own permission texts": (
        """
        def serials(self, obj):
            if not self.has_write_permission():
                assign_refusal = VC_SERIALS_WRITE_REFUSAL
            elif obj.pk not in changeable:
                assign_refusal = VC_SERIALS_PAGE_REFUSAL
        """,
        "vc_serials_refusal",
        False,
    ),
    "a page that calls the decision only in a nested function that it never uses": (
        """
        def serials(self, obj):
            def unused():
                return vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)

            assign_refusal = VC_SERIALS_PAGE_REFUSAL
        """,
        "vc_serials_refusal",
        False,
    ),
    "a page that only reads the name of a nested function that it never calls": (
        """
        def serials(self, obj):
            def unused():
                return vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)

            _ = unused
            assign_refusal = VC_SERIALS_PAGE_REFUSAL
        """,
        "vc_serials_refusal",
        False,
    ),
    "a page that calls the nested function that decides": (
        """
        def serials(self, obj):
            def decide():
                return vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)

            assign_refusal = decide()
        """,
        "vc_serials_refusal",
        True,
    ),
    "a writer that passes the nested function that decides to another function": (
        """
        def post(self, request, pk):
            def convert(locked):
                if refusal := device_serial_refusal(row=locked):
                    raise _WriteRefused(refusal)

            update_existing_row(queryset, convert)
        """,
        "device_serial_refusal",
        True,
    ),
    "a page that calls the decision only in a lambda that it never uses": (
        """
        def serials(self, obj):
            unused = lambda: vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)
            return True
        """,
        "vc_serials_refusal",
        False,
    ),
    "a page that calls the lambda that decides": (
        """
        def serials(self, obj):
            decide = lambda: vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)
            assign_refusal = decide()
        """,
        "vc_serials_refusal",
        True,
    ),
    "a page that calls the decision only in an annotated lambda that it never uses": (
        """
        def serials(self, obj):
            unused: Callable = lambda: vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)
            return True
        """,
        "vc_serials_refusal",
        False,
    ),
    "a page that calls the annotated lambda that decides": (
        """
        def serials(self, obj):
            decide: Callable = lambda: vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)
            assign_refusal = decide()
        """,
        "vc_serials_refusal",
        True,
    ),
    "a writer that passes a lambda that decides to another function": (
        """
        def post(self, request, pk):
            update_existing_row(queryset, lambda locked: device_serial_refusal(row=locked))
        """,
        "device_serial_refusal",
        True,
    ),
    "a page that calls the decision": (
        """
        def serials(self, obj):
            assign_refusal = vc_serials_refusal(can_write=True, can_change=True, in_chassis=True)
        """,
        "vc_serials_refusal",
        True,
    ),
}


@pytest.mark.parametrize("case", sorted(DECISION_CASES))
def test_the_decision_scan_on_its_controls(case):
    source, decision, calls_it = DECISION_CASES[case]
    assert calls(_parse(source), {decision}) is calls_it


def test_the_permission_scan_on_its_controls():
    literal = ast.parse('class View:\n    required_object_permissions = {"POST": [("change", Device)]}\n')
    called = ast.parse('class View:\n    required_object_permissions = {"POST": device_field_permissions()}\n')
    annotated_literal = ast.parse(
        'class View:\n    required_object_permissions: dict = {"POST": [("change", Device)]}\n'
    )
    annotated_called = ast.parse(
        'class View:\n    required_object_permissions: dict = {"POST": device_field_permissions()}\n'
    )

    assert literal_permissions(literal, "View.post") == ["[('change', Device)]"]
    assert literal_permissions(called, "View.post") == []
    assert literal_permissions(annotated_literal, "View.post") == ["[('change', Device)]"]
    assert literal_permissions(annotated_called, "View.post") == []


def test_the_registry_reads_the_installed_sources():
    """The scanner reads the files of this package, the ones that the tests import."""
    from netbox_librenms_plugin.views.sync import device_fields

    assert Path(inspect.getsourcefile(device_fields)).resolve() == (PACKAGE / DEVICE_FIELDS).resolve()
