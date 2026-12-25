"""Every example under ``examples/`` can be imported: the names it takes from this package exist.

An example is what a reader copies first, and no other test opens one. Importing it runs its imports and
its configuration, never its ``main``.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

EXAMPLES = sorted((Path(__file__).resolve().parents[2] / "examples").glob("*.py"))
#: Another library of the same family, which an example may use and an installation may not have.
SISTER = re.compile(r"cogno_(?!gateway\b)\w+")


def _imported(path: Path):
    spec = importlib.util.spec_from_file_location(f"example_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ModuleNotFoundError as missing:
        name = (missing.name or "").split(".")[0]
        if not SISTER.fullmatch(name):
            raise
        pytest.skip(f"{path.name} uses {name}, an optional sister library that is not installed")
    return module


def test_there_are_examples_to_import():
    assert [path.name for path in EXAMPLES] == ["host_choices.py", "host_min.py"]


@pytest.mark.parametrize("path", EXAMPLES, ids=[path.name for path in EXAMPLES])
def test_an_example_can_be_imported(path):
    assert callable(_imported(path).main)


def test_only_a_missing_sister_is_a_reason_to_skip(tmp_path):
    asks = tmp_path / "asks.py"
    asks.write_text("import cogno_sister_that_is_not_there\n", encoding="utf-8")
    with pytest.raises(pytest.skip.Exception, match="uses cogno_sister_that_is_not_there"):
        _imported(asks)
    for line in ("import cogno_gateway.nothing_there", "from cogno_gateway import nothing_there",
                 "import a_module_that_is_not_there"):
        asks.write_text(line + "\n", encoding="utf-8")
        with pytest.raises(ImportError):
            _imported(asks)
