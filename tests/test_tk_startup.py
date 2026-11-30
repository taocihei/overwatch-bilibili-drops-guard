from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class TkStartupRegressionTest(unittest.TestCase):
    def test_retry_does_not_leave_a_blank_tk_window(self) -> None:
        self._run_startup_probe(1)

    def test_failure_inside_native_tk_load_cleans_up_before_retry(self) -> None:
        self._run_startup_probe(1, error="couldn't read file ttk/fonts.tcl", native=True)

    def test_retry_exhaustion_cleans_up_all_partial_roots(self) -> None:
        self._run_startup_probe(3)

    def test_non_retryable_tcl_error_also_cleans_up_the_root(self) -> None:
        self._run_startup_probe(1, error="non-retryable initialization error")

    def test_app_variables_use_their_own_interpreter(self) -> None:
        probe = r'''
import tkinter as tk
from bili_drop_guard.gui import App

first_root = tk.Tk(useTk=False)
first_root.loadtk()
first_root.withdraw()
app = App(preview_mode=True)
try:
    variables = [value for value in vars(app).values() if isinstance(value, tk.Variable)]
    variables.append(app.watch_status_card.summary_var)
    assert variables and all(var._tk is app.tk for var in variables)
    assert tk._default_root is first_root
    first_root.destroy()
    app.room_var.set("1498471")
    assert app.getvar(str(app.room_var)) == "1498471"
    app.update_idletasks()
finally:
    app.destroy()
'''
        result = subprocess.run(
            [sys.executable, '-c', probe], cwd=ROOT, capture_output=True,
            text=True, encoding='utf-8', errors='replace', timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_repeated_process_restarts_leave_no_root_or_process(self) -> None:
        for launch in range(12):
            with self.subTest(launch=launch):
                self._run_startup_probe(launch % 3)

    def _run_startup_probe(
        self, failures: int, *, error: str = "couldn't read file ttk.tcl", native: bool = False,
    ) -> None:
        # Separate process: multiple Tcl interpreters must not affect other GUI tests.
        probe = r'''
import _tkinter
import sys
import tkinter as tk
from unittest.mock import patch
from bili_drop_guard import gui

original_loadtk = tk.Tk._loadtk
original_create = _tkinter.create
interpreters = []
app = None
failures = int(sys.argv[1])
error = sys.argv[2]
native = sys.argv[3] == "native"
expect_error = failures >= 3 or not error.startswith("couldn't read file")

def interrupted_loadtk(self):
    original_loadtk(self)
    interpreters.append(self.tk)
    self.tk.call('wm', 'withdraw', '.')
    if len(interpreters) <= failures:
        raise tk.TclError(error)

class NativeLoadProbe:
    def __init__(self, interpreter, fail):
        self.interpreter = interpreter
        self.fail = fail

    def __getattr__(self, name):
        return getattr(self.interpreter, name)

    def loadtk(self):
        self.interpreter.loadtk()
        if self.fail:
            raise tk.TclError(error)

def interrupted_create(*args):
    interpreter = original_create(*args)
    interpreters.append(interpreter)
    fail = len(interpreters) <= failures
    if args[5] and fail:
        raise tk.TclError(error)
    return NativeLoadProbe(interpreter, fail)

def exists(interpreter):
    try:
        return bool(int(interpreter.call('winfo', 'exists', '.')))
    except tk.TclError:
        return False

try:
    hook = patch.object(_tkinter, 'create', interrupted_create) if native else patch.object(tk.Tk, '_loadtk', interrupted_loadtk)
    with hook:
        try:
            app = gui.App(preview_mode=True)
        except tk.TclError as exc:
            assert expect_error and str(exc) == error, str(exc)
        else:
            assert not expect_error, 'startup should have failed'
    if app is not None:
        app.update_idletasks()
        assert not app.winfo_viewable(), 'preview displayed without an explicit request'
        assert app.room_var._tk is app.tk, 'variables use an old default root'
        assert tk._default_root is app, 'default root points at an old window'
    candidates = interpreters if app is None else interpreters[:-1]
    leftovers = [i for i in candidates if exists(i)]
    titles = [str(i.call('wm', 'title', '.')) for i in leftovers]
    assert not leftovers, f'orphan root windows after retry: {titles}'
finally:
    try:
        if app is not None:
            interpreter = app.tk
            timer = app.after(60000, lambda: None)
            assert timer in interpreter.splitlist(interpreter.call('after', 'info'))
            app.destroy()
            assert not interpreter.call('after', 'info'), 'timer retained after shutdown'
        assert not any(exists(i) for i in interpreters), 'root retained after shutdown'
    finally:
        for interpreter in interpreters:
            if exists(interpreter):
                interpreter.call('destroy', '.')
assert tk._default_root is None, 'default root retained after shutdown'
'''
        result = subprocess.run(
            [sys.executable, '-c', probe, str(failures), error, "native" if native else "python"], cwd=ROOT,
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
