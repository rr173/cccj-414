"""Standalone test runner (no pytest available in this environment).

Provides a tiny pytest-compatible surface: `pytest.fixture`, `pytest.raises`,
and fixture injection by parameter name (`sb`, `tmp_path`).
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
import tempfile
import traceback
import types


def _install_pytest_stub() -> None:
    if "pytest" in sys.modules:
        return
    mod = types.ModuleType("pytest")

    def fixture(*a, **k):
        if a and callable(a[0]):
            a[0]._is_fixture = True
            return a[0]

        def deco(fn):
            fn._is_fixture = True
            return fn

        return deco

    @contextlib.contextmanager
    def raises(exc_type):
        box = {}
        try:
            yield box
        except exc_type as e:  # noqa: F841
            return
        raise AssertionError(f"did not raise {exc_type.__name__}")

    mod.fixture = fixture
    mod.raises = raises
    sys.modules["pytest"] = mod


def _load(path: str):
    spec = importlib.util.spec_from_file_location("tmod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(paths):
    _install_pytest_stub()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, root)
    total = passed = failed = 0
    failures = []
    for path in paths:
        mod = _load(path)
        fixtures = {n: f for n, f in vars(mod).items()
                    if callable(f) and getattr(f, "_is_fixture", False)}
        tests = [(n, f) for n, f in vars(mod).items()
                 if n.startswith("test_") and callable(f)]
        for name, fn in sorted(tests):
            total += 1
            kwargs = {}
            tmpdir = tempfile.mkdtemp()
            for arg in fn.__code__.co_varnames[: fn.__code__.co_argcount]:
                if arg in fixtures:
                    fx = fixtures[arg]
                    fx_params = fx.__code__.co_varnames[: fx.__code__.co_argcount]
                    kwargs[arg] = fx(tmpdir) if fx_params else fx()
                elif arg == "tmp_path":
                    kwargs[arg] = tmpdir
                else:
                    raise RuntimeError(f"unknown fixture {arg} in {name}")
            try:
                fn(**kwargs)
                passed += 1
                print(f"PASS {name}")
            except Exception:
                failed += 1
                failures.append((name, traceback.format_exc()))
                print(f"FAIL {name}")
    print(f"\n{passed}/{total} passed, {failed} failed")
    for name, tb in failures:
        print("\n=== " + name + " ===")
        print(tb)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["cases/test_core.py"]))
