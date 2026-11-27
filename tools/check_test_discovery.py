#!/usr/bin/env python3
"""Fail when a tests/test*.py file contributes no tests to unittest discovery.

``python -m unittest discover`` ignores a file that defines no tests and
reports an import-time skip as a skip, so one whole file can stop running while
the suite still reports OK.  This check compares the modules the loader really
collected with the test files on disk.

Policy: a test file whose module never appears in discovery is a failure, so a
module-level skip has to be fixed rather than ignored.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


def test_module_names(tests_dir: Path) -> set[str]:
    return {path.stem for path in tests_dir.glob("test*.py")}


def discovered_module_names(tests_dir: Path) -> set[str]:
    root = str(tests_dir.resolve())
    if root not in sys.path:
        sys.path.insert(0, root)
    suite = unittest.TestLoader().discover(root)
    names: set[str] = set()
    pending = [suite]
    while pending:
        item = pending.pop()
        if isinstance(item, unittest.TestSuite):
            pending.extend(item)
        else:
            names.add(type(item).__module__.rsplit(".", 1)[-1])
    return names


def missing_modules(tests_dir: Path) -> list[str]:
    return sorted(test_module_names(tests_dir) - discovered_module_names(tests_dir))


def main(argv: list[str]) -> int:
    tests_dir = Path(argv[1] if len(argv) > 1 else "tests")
    missing = missing_modules(tests_dir)
    if missing:
        print("test files that contributed no tests: " + ", ".join(missing))
        return 1
    print(f"every test file under {tests_dir} was collected")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
