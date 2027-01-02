"""Ratchet: no test may create a temp dir it never removes (each leak is one
$TMPDIR entry per run; hooks/tmp-reaper.py clears a backlog, this keeps new
leaks out).

The check is static and per call site. A Python `tempfile.mkdtemp()`,
`tempfile.mktemp()` or `tempfile.mkstemp()` (aliased imports included) whose
path is bound to a target passes only when a removal of that SAME target is
visible in the scope that owns it:

  * `self.x = mkdtemp()`   -> anywhere in the class or a same-module base class
  * `x = mkdtemp()`        -> inside the enclosing function
  * module-level `X = ...` -> anywhere in the module

where "removal" is rmtree / rmdir / remove / unlink called on the target, or
addCleanup / addClassCleanup / atexit.register / ExitStack.callback handed one
of those plus the target. A call that is returned or passed straight into
another call has no owner and fails; so does `dir=` a constant or $TMPDIR
(only `dir=<a variable>` -- a parent the caller owns -- is exempt). A shell
`VAR=$(mktemp -d ...)` (any flag spelling: -d, -dt, -t x -d, --directory)
passes only when the file also runs `rm -rf` on `$VAR` itself, not a subpath.
The escape hatch, for a path that must outlive the test, is a
`# tmp-leak-ok: <reason>` comment on the call's line.

Known blind spot, accepted: a target assigned twice with one removal passes.

KNOWN_LEAKS lists files that leaked when this ratchet landed; their fixes
belong to the work that owns those suites. Nothing may be added to it.
"""
import ast
import os
import re
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRAGMA = "tmp-leak-ok:"
CREATORS = {"mkdtemp", "mktemp", "mkstemp"}
DEFERRED = {"addCleanup", "addClassCleanup", "register", "callback"}
KNOWN_LEAKS = {"tests/test_babysit_lock.py", "tests/test_bulldozer_reconcile.py"}


def is_test_path(path):
    parts = path.split("/")
    name = parts[-1]
    if name.endswith(".test.sh"):
        return True
    if not (name.endswith(".py") or name.endswith(".sh")):
        return False
    return "tests" in parts[:-1] or name.startswith("test_")


def _terminal_name(func):
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _is_fs_remover(func):
    """shutil.rmtree / rmtree, or os.remove/unlink/rmdir -- not list.remove()."""
    name = _terminal_name(func)
    if name == "rmtree":
        return True
    if name not in ("remove", "unlink", "rmdir"):
        return False
    return isinstance(func, ast.Name) or (
        isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
        and func.value.id == "os")


def _removed_targets(scope_nodes):
    """Source text of every path these nodes remove, now or at cleanup time."""
    seen = set()
    for root in scope_nodes:
        for node in ast.walk(root):
            if not isinstance(node, ast.Call):
                continue
            name = _terminal_name(node.func)
            if _is_fs_remover(node.func):
                seen |= {ast.unparse(a) for a in node.args[:1]}
                seen |= {ast.unparse(k.value) for k in node.keywords if k.arg == "path"}
            elif (name in DEFERRED and len(node.args) >= 2
                  and _is_fs_remover(node.args[0])):
                seen.add(ast.unparse(node.args[1]))
    return seen


def _is_tmp_root(expr, assigned):
    """True when `expr` is $TMPDIR (or /tmp) itself rather than a parent the
    test owns: a constant, gettempdir(), an environ lookup, or a name bound
    to one of those (`root = tempfile.gettempdir()`)."""
    if isinstance(expr, (ast.Constant, ast.Subscript)):
        return True
    if isinstance(expr, ast.Call):
        return _terminal_name(expr.func) in ("gettempdir", "get", "getenv")
    if isinstance(expr, (ast.BoolOp, ast.IfExp)):  # os.getenv("TMPDIR") or gettempdir()
        parts = expr.values if isinstance(expr, ast.BoolOp) else [expr.body, expr.orelse]
        return any(_is_tmp_root(p, assigned) for p in parts)
    if isinstance(expr, (ast.Name, ast.Attribute)):
        name = ast.unparse(expr)
        rest = {k: v for k, v in assigned.items() if k != name}  # so `a = b; b = a` ends
        return any(_is_tmp_root(v, rest) for v in assigned.get(name, ()))
    return False


def _nested_in_owned_dir(call, assigned):
    """mkdtemp(dir=parent): the path lives under a parent the caller already
    owns, so it is not a new $TMPDIR entry -- unless that parent is the temp
    root itself."""
    dirs = [k.value for k in call.keywords if k.arg == "dir"] + call.args[2:3]
    return bool(dirs) and not _is_tmp_root(dirs[0], assigned)


def _creator_names(tree):
    """({local name: tempfile function}, {names bound to the tempfile module})
    so `from tempfile import mkdtemp as mk` and `import tempfile as tf` count."""
    names, modules = {}, {"tempfile"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == "tempfile" and a.asname}
        elif isinstance(node, ast.ImportFrom) and node.module == "tempfile":
            for a in node.names:
                if a.name in CREATORS:
                    names[a.asname or a.name] = a.name
    return names, modules


def _creator(call, local, modules):
    """The tempfile function `call` invokes, or None. Only tempfile's own --
    pytest's tmp_path_factory.mktemp() is managed by pytest and is not one."""
    f = call.func
    if isinstance(f, ast.Attribute) and f.attr in CREATORS and \
            isinstance(f.value, ast.Name) and f.value.id in modules:
        return f.attr
    if isinstance(f, ast.Name) and f.id in local:
        return local[f.id]
    return None


def python_leaks(src):
    """[(lineno, reason)] for every temp path in `src` with no visible removal."""
    tree = ast.parse(src)
    local, modules = _creator_names(tree)
    assigned = {}  # target text -> every value assigned to it, file-wide
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                assigned.setdefault(ast.unparse(t), []).append(node.value)
    lines = src.splitlines()
    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}

    def class_family(cls):
        fam, todo = [], [cls]
        while todo:
            c = todo.pop()
            if c in fam:
                continue
            fam.append(c)
            todo += [classes[b.id] for b in c.bases
                     if isinstance(b, ast.Name) and b.id in classes]
        return fam

    def enclosing(node, kinds):
        while node in parent:
            node = parent[node]
            if isinstance(node, kinds):
                return node
        return None

    def outermost_class(node):
        found = None
        while node in parent:
            node = parent[node]
            if isinstance(node, ast.ClassDef):
                found = node
        return found

    leaks = []
    for call in ast.walk(tree):
        kind = isinstance(call, ast.Call) and _creator(call, local, modules)
        if not kind:
            continue
        span = lines[call.lineno - 1:call.end_lineno]
        if any(PRAGMA in ln for ln in span) or _nested_in_owned_dir(call, assigned):
            continue
        # Climb through wrapping calls (realpath(mkdtemp()), Path(mkdtemp())).
        node = call
        while isinstance(parent.get(node), ast.Call) and node in parent[node].args:
            node = parent[node]
        owner = parent.get(node)
        if isinstance(owner, (ast.Assign, ast.AnnAssign)) and owner.value is node:
            targets = owner.targets if isinstance(owner, ast.Assign) else [owner.target]
        else:
            leaks.append((call.lineno, f"{kind} result is not bound to a name, so nothing can remove it"))
            continue
        if kind == "mkstemp":  # (fd, path): the path is what must go
            targets = [t.elts[1] if isinstance(t, ast.Tuple) and len(t.elts) == 2 else t
                       for t in targets]
        for target in targets:
            text = ast.unparse(target)
            if isinstance(target, ast.Attribute):
                cls = outermost_class(call)
                scope = class_family(cls) if cls else [tree]
            else:
                func = enclosing(call, (ast.FunctionDef, ast.AsyncFunctionDef))
                scope = [func] if func else [tree]
            if text not in _removed_targets(scope):
                leaks.append((call.lineno, f"{kind}: `{text}` is never removed (rmtree/remove/unlink, "
                                           "directly or via addCleanup/atexit)"))
    return leaks


SH_BARE = re.compile(r"\bmktemp\b(?=[^\n;|&)]*?\s(?:-[a-zA-Z]*d[a-zA-Z]*|--directory)\b)")
SH_ASSIGN = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)=\"?\$\(")
SH_CLOSED = re.compile(r"\([^()]*\)")


def _shell_owner(before):
    """The variable whose `VAR=$(` is still open at the end of `before`, the
    code left of a mktemp call, or None."""
    n = 1
    while n:
        before, n = SH_CLOSED.subn("", before)
    open_assigns = SH_ASSIGN.findall(before)
    return open_assigns[-1] if open_assigns else None


def shell_leaks(src):
    leaks = []
    codes = [ln.split("#", 1)[0] for ln in src.splitlines()]  # comments, inline ones too, are not code
    code_only = "\n".join(codes)
    for i, (line, code) in enumerate(zip(src.splitlines(), codes), 1):
        if PRAGMA in line:
            continue
        for call in SH_BARE.finditer(code):
            var = _shell_owner(code[:call.start()])
            if not var:
                leaks.append((i, "mktemp -d result is not assigned, so nothing can remove it"))
                continue
            rm = re.compile(r"rm\s+-[a-zA-Z]*r[a-zA-Z]*\b[^\n]*\$\{?" + var + r"\}?\"?(?=[\s;)'&|]|$)",
                            re.M)
            if not rm.search(code_only):
                leaks.append((i, f"${var} is never passed to rm -rf"))
    return leaks


def scan():
    out = []
    tracked = subprocess.run(["git", "-C", REPO, "ls-files"], capture_output=True,
                             text=True, check=True).stdout.splitlines()
    for rel in filter(is_test_path, tracked):
        full = os.path.join(REPO, rel)
        try:
            with open(full, encoding="utf-8") as fh:
                src = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        if rel.endswith(".py"):
            if not any(c in src for c in CREATORS):
                continue
            found = python_leaks(src)
        else:
            found = shell_leaks(src)
        out += [f"{rel}:{ln}: {why}" for ln, why in found]
    return out


class TmpLeakRatchet(unittest.TestCase):
    def test_no_test_leaks_a_temp_dir(self):
        leaks = [x for x in scan() if x.split(":", 1)[0] not in KNOWN_LEAKS]
        self.assertEqual(leaks, [], "temp dirs created without cleanup -- "
                         "add self.addCleanup(shutil.rmtree, d, ignore_errors=True) right "
                         "after mkdtemp, or use tempfile.TemporaryDirectory():\n  "
                         + "\n  ".join(leaks))


class CheckerSelfTest(unittest.TestCase):
    """The checker must catch the leak shapes that filled the disk, and pass the fixes."""

    def test_setup_mkdtemp_without_cleanup_is_caught(self):
        src = ("import tempfile\nclass T:\n    def setUp(self):\n"
               "        self.tmp = tempfile.mkdtemp(prefix='babysit-test-')\n")
        self.assertEqual(len(python_leaks(src)), 1)

    def test_addcleanup_after_mkdtemp_passes(self):
        src = ("import tempfile, shutil\nclass T:\n    def setUp(self):\n"
               "        self.tmp = tempfile.mkdtemp()\n"
               "        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)\n")
        self.assertEqual(python_leaks(src), [])

    def test_teardown_cleaning_one_dir_does_not_cover_another(self):
        src = ("import tempfile, shutil\nclass T:\n    def setUp(self):\n"
               "        self.a = tempfile.mkdtemp()\n        self.b = tempfile.mkdtemp()\n"
               "    def tearDown(self):\n        shutil.rmtree(self.a)\n")
        self.assertEqual([ln for ln, _ in python_leaks(src)], [5])

    def test_base_class_teardown_covers_subclass(self):
        src = ("import tempfile, shutil\nclass B:\n    def tearDown(self):\n"
               "        shutil.rmtree(self.tmp)\nclass T(B):\n    def setUp(self):\n"
               "        self.tmp = tempfile.mkdtemp()\n")
        self.assertEqual(python_leaks(src), [])

    def test_local_name_cleanup_in_another_method_does_not_count(self):
        src = ("import tempfile, shutil\nclass T:\n    def a(self):\n        d = tempfile.mkdtemp()\n"
               "    def b(self):\n        d = tempfile.mkdtemp()\n        shutil.rmtree(d)\n")
        self.assertEqual([ln for ln, _ in python_leaks(src)], [4])

    def test_returned_or_wrapped_unbound_mkdtemp_is_caught(self):
        src = "import tempfile\ndef mk():\n    return tempfile.mkdtemp()\n"
        self.assertEqual(len(python_leaks(src)), 1)

    def test_wrapped_and_bound_is_judged_by_its_target(self):
        src = ("import tempfile, os, shutil\ndef t():\n    d = os.path.realpath(tempfile.mkdtemp())\n"
               "    try:\n        pass\n    finally:\n        shutil.rmtree(d)\n")
        self.assertEqual(python_leaks(src), [])

    def test_dir_under_an_owned_parent_is_not_a_tmpdir_entry(self):
        self.assertEqual(python_leaks("import tempfile\ndef f(t):\n    r = tempfile.mkdtemp(dir=t)\n"), [])
        self.assertEqual(len(python_leaks("import tempfile\ndef f():\n"
                                        "    r = tempfile.mkdtemp(dir=tempfile.gettempdir())\n")), 1)
        self.assertEqual(len(python_leaks("import tempfile\ndef f():\n    root = tempfile.gettempdir()\n"
                                        "    r = tempfile.mkdtemp(dir=root)\n")), 1)
        self.assertEqual(len(python_leaks("import tempfile, os\ndef f():\n"
                                        "    root = os.getenv('TMPDIR') or tempfile.gettempdir()\n"
                                        "    r = tempfile.mkdtemp(dir=root)\n")), 1)
        # an alias of an alias, and a cycle, which must end rather than recurse
        self.assertEqual(len(python_leaks("import tempfile\ndef f():\n    base = tempfile.gettempdir()\n"
                                        "    root = base\n    r = tempfile.mkdtemp(dir=root)\n")), 1)
        self.assertEqual(python_leaks("import tempfile\ndef f(a):\n    b = a\n    a = b\n"
                                    "    r = tempfile.mkdtemp(dir=a)\n"), [])

    def test_aliased_imports_are_still_tempfile(self):
        self.assertEqual(len(python_leaks("from tempfile import mkdtemp as mk\ndef t():\n    d = mk()\n")), 1)
        self.assertEqual(len(python_leaks("import tempfile as tf\ndef t():\n    d = tf.mkdtemp()\n")), 1)

    def test_pytest_tmp_path_factory_is_not_tempfile(self):
        self.assertEqual(python_leaks("def t(tmp_path_factory):\n    d = tmp_path_factory.mktemp('x')\n"), [])

    def test_temp_files_need_removal_too(self):
        # a capture file made with mktemp() outlives the test just the same
        self.assertEqual(len(python_leaks("import tempfile\ndef t():\n    p = tempfile.mktemp()\n")), 1)
        self.assertEqual(len(python_leaks("import tempfile\ndef t():\n    fd, p = tempfile.mkstemp()\n")), 1)
        self.assertEqual(python_leaks("import tempfile, os\nclass T:\n    def a(self):\n"
                                    "        fd, p = tempfile.mkstemp()\n"
                                    "        self.addCleanup(os.unlink, p)\n"), [])

    def test_list_remove_is_not_a_filesystem_removal(self):
        src = "import tempfile\ndef t(items):\n    d = tempfile.mkdtemp()\n    items.remove(d)\n"
        self.assertEqual(len(python_leaks(src)), 1)

    def test_a_cleanup_must_actually_remove(self):
        src = ("import tempfile, os\nclass T:\n    def setUp(self):\n"
               "        self.tmp = tempfile.mkdtemp()\n        self.addCleanup(os.chdir, self.tmp)\n")
        self.assertEqual(len(python_leaks(src)), 1)

    def test_pragma_exempts_a_line(self):
        src = "import tempfile\nX = tempfile.mkdtemp()  # tmp-leak-ok: kept for inspection\n"
        self.assertEqual(python_leaks(src), [])

    def test_shell_mktemp_needs_rm(self):
        self.assertEqual(len(shell_leaks('T=$(mktemp -d)\necho "$T"\n')), 1)
        self.assertEqual(shell_leaks('T=$(mktemp -d)\ntrap \'rm -rf "$T"\' EXIT\n'), [])
        self.assertEqual(shell_leaks('T="$(mktemp -d -t x.XXXX)"\nrm -rf "${T}"\n'), [])
        self.assertEqual(shell_leaks('T=$(cd "$(mktemp -d)" && pwd -P); trap \'rm -rf "$T"\' EXIT\n'), [])
        self.assertEqual(len(shell_leaks('cd "$(mktemp -d)"\n')), 1)
        for spelling in ("-dt foo", "-t foo -d", "--directory"):
            self.assertEqual(len(shell_leaks(f'T=$(mktemp {spelling})\necho "$T"\n')), 1, spelling)
        self.assertEqual(len(shell_leaks('T=$(mktemp -d)\nrm -rf "$T/sub"\n')), 1)
        self.assertEqual(len(shell_leaks('T=$(mktemp -d)\n# rm -rf "$T"\n')), 1)
        self.assertEqual(len(shell_leaks('T=$(mktemp -d)  # rm -rf "$T"\n')), 1)
        self.assertEqual(shell_leaks('T=$(mktemp "$D/x.XXXX")\n'), [])  # a file, not a dir

    def test_each_shell_mktemp_is_judged_by_its_own_assignment(self):
        self.assertEqual(len(shell_leaks('A=$(mktemp -d); B=$(mktemp -d)\nrm -rf "$A"\n')), 1)
        self.assertEqual(shell_leaks('A=$(mktemp -d); B=$(mktemp -d)\nrm -rf "$A"\nrm -rf "$B"\n'), [])
        self.assertEqual(len(shell_leaks('A=$(mktemp -d); cd "$(mktemp -d)"\nrm -rf "$A"\n')), 1)
        self.assertEqual(shell_leaks('N=$(date); T=$(mktemp -d)\nrm -rf "$T"\n'), [])

    def test_scope_covers_test_files_only(self):
        self.assertTrue(is_test_path("tests/test_babysit_classify.py"))
        self.assertTrue(is_test_path("hooks/stash-guard.test.sh"))
        self.assertTrue(is_test_path("skills/x/test_y.py"))
        self.assertFalse(is_test_path("hooks/tmp-reaper.py"))


if __name__ == "__main__":
    unittest.main()
