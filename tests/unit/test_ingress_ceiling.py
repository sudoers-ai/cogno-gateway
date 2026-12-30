"""How much of what one sender wrote is read: one message, and one turn."""

import logging

import pytest

from cogno_gateway import ButtonReply, InboundMessage, MediaRef
from cogno_gateway.ingress.ceiling import bounded_message, bounded_turn

LOG = "cogno_gateway.ingress.ceiling"
SEED = "\N{SEEDLING}"          # outside the basic plane: one character here, two units for some providers


def message(text="", title=None, **more):
    tapped = None if title is None else ButtonReply(id="slot-1", title=title)
    return InboundMessage(channel="whatsapp", sender="s", text=text, selection=tapped, **more)


def lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOG]


# ── one message ───────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("msg", [
    message("x" * 10), message("x" * 9), message(""), message(None), message(SEED * 10),
    message(title="x" * 10), message("x" * 10, title=SEED * 10), message(title=None), message("x", title=""),
], ids=["at it", "one under", "blank", "no text", "wide characters", "a title at it", "both at it", "nothing",
        "a blank title"])
def test_up_to_the_ceiling_it_is_the_same_message(msg, caplog):
    with caplog.at_level(logging.DEBUG, LOG):
        assert bounded_message(msg, max_chars=10) is msg
    assert lines(caplog) == []


@pytest.mark.parametrize("text, title, kept, chars", [
    pytest.param("x" * 11, None, ("x" * 10, None), 11, id="one over"),
    pytest.param("x" * 5000, None, ("x" * 10, None), 5000, id="far over"),
    pytest.param("", "y" * 11, ("", "y" * 10), 11, id="a title"),
    pytest.param("x" * 12, "y" * 30, ("x" * 10, "y" * 10), 30, id="both"),
    pytest.param("x" * 12, "yes", ("x" * 10, "yes"), 12, id="a text beside a short title"),
    pytest.param("x" * 9 + SEED * 2, None, ("x" * 9 + SEED, None), 11, id="a wide character at the cut"),
    pytest.param("x" * 10 + SEED, None, ("x" * 10, None), 11, id="a wide character after the cut"),
])
def test_over_the_ceiling_the_beginning_is_read(text, title, kept, chars, caplog):
    msg = message(text, title, message_id="m1", reply_to="z" * 40, raw={"any": "thing"},
                  media=MediaRef(ref="r"))
    with caplog.at_level(logging.DEBUG, LOG):
        cut = bounded_message(msg, max_chars=10)
    assert (cut.text, cut.selection and cut.selection.title) == kept
    assert cut.text.encode("utf-8").decode("utf-8") == cut.text
    assert cut.selection is None or cut.selection.id == "slot-1"          # what was tapped is told by its id
    for same in ("channel", "sender", "message_id", "reply_to", "raw", "media"):
        assert getattr(cut, same) is getattr(msg, same)
    assert msg.text == text                                               # the one that came is not changed
    assert lines(caplog) == [f"event=inbound_text_cut channel=whatsapp chars={chars}"]
    assert [r.levelname for r in caplog.records] == ["WARNING"]


# ── one turn ──────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text", ["x" * 10, SEED * 10, "", None],
                         ids=["at it", "wide characters", "blank", "none"])
def test_a_turn_up_to_its_ceiling_is_the_same_text(text, caplog):
    with caplog.at_level(logging.DEBUG, LOG):
        assert bounded_turn(text, max_chars=10, channel="web") is text
    assert lines(caplog) == []


def test_a_turn_over_its_ceiling_is_its_beginning(caplog):
    joined = "\n".join(["first"] + ["more"] * 4)             # five messages, none over five letters
    with caplog.at_level(logging.DEBUG, LOG):
        assert bounded_turn(joined, max_chars=8, channel="telegram") == "first\nmo"
        assert bounded_turn("x" * 7 + SEED * 2, max_chars=8, channel="telegram") == "x" * 7 + SEED
    assert lines(caplog) == ["event=turn_text_cut channel=telegram chars=25",
                             "event=turn_text_cut channel=telegram chars=9"]


# ── the log, and the number ───────────────────────────────────────────────────────────────────────
def test_the_line_says_how_long_and_never_what(caplog):
    typed = "my address is Moss Lane"
    with caplog.at_level(logging.DEBUG, LOG):
        bounded_message(message(typed, typed), max_chars=3)
        bounded_turn(typed, max_chars=3, channel=f"web\nevent={typed}")
    assert lines(caplog) == ["event=inbound_text_cut channel=whatsapp chars=23",
                             "event=turn_text_cut channel=- chars=23"]
    assert "add" not in caplog.text and "Moss" not in caplog.text


@pytest.mark.parametrize("ceiling", [0, -1, True, None, 10.0, "10"], ids=repr)
def test_a_ceiling_is_a_positive_integer(ceiling):
    """Said for a short text too, so that a wrong setting is seen at the first message."""
    with pytest.raises(ValueError, match="max_chars"):
        bounded_message(message("hi"), max_chars=ceiling)
    with pytest.raises(ValueError, match="max_chars"):
        bounded_turn("hi", max_chars=ceiling, channel="web")


def test_neither_number_has_a_default():
    with pytest.raises(TypeError, match="max_chars"):
        bounded_message(message("hi"))
    with pytest.raises(TypeError, match="max_chars"):
        bounded_turn("hi", channel="web")
