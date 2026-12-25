"""Every log line of `cogno_gateway.groups` is in LOGGING.md, and everything that list says is logged."""

from __future__ import annotations

import re
from pathlib import Path

import cogno_gateway.groups as package

SOURCES = sorted(Path(package.__file__).parent.glob("*.py"))
CATALOGUE = Path(__file__).resolve().parents[2] / "LOGGING.md"
EVENT = re.compile(r"event=([a-z_]+)")


def _listed() -> str:
    """The entry of the package: from its own bullet to the next one at the margin."""
    text = CATALOGUE.read_text(encoding="utf-8")
    start = text.index("- **The lines of `cogno_gateway.groups`")
    return text[start:text.index("\n- ", start + 1)]


def test_the_catalogue_and_the_code_name_the_same_events():
    logged = {name for path in SOURCES for name in EVENT.findall(path.read_text(encoding="utf-8"))}
    assert len(SOURCES) == 4 and len(logged) == 10
    assert logged == set(EVENT.findall(_listed()))


def test_the_catalogue_names_every_reason_a_budget_is_unreadable():
    door = next(p for p in SOURCES if p.name == "door.py").read_text(encoding="utf-8")
    reasons = set(re.findall(r'_over\("([a-z_]+)"\)', door)) | set(re.findall(r"reason=([a-z_]+)", door))
    assert "reader_failed" in reasons and len(reasons) == 7
    assert [r for r in sorted(reasons) if f"`{r}`" not in _listed()] == []


def test_no_line_has_a_place_for_anything_but_codes_counts_and_classes():
    allowed = {"event", "error", "reason", "outcome", "count", "found", "existing", "linked",
               "not_registered", "registered", "applied"}
    for path in SOURCES:
        source = path.read_text(encoding="utf-8")
        for call in re.findall(r"logger\.\w+\((.*?)\n\n|logger\.\w+\((.*?)\)\n", source, re.S):
            text = "".join(call)
            assert set(re.findall(r"([a-z_]+)=", text)) <= allowed, path.name
            assert "exc)" not in text.replace("type(exc)", "")
