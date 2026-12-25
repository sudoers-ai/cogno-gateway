"""The conversation key: the bytes a host has stored, and the inputs that would let two people share one."""

import re
from hashlib import sha256

import pytest

from cogno_gateway.ingress import ids
from cogno_gateway.ingress.ids import (
    AmbiguousId,
    canonical_provider,
    canonical_sender_id,
    channel_family,
    feedback_conversation,
    group_line_like,
    group_line_sql,
    group_room_key,
    group_room_key_sql,
    group_session_id,
    group_session_prefix,
    is_cloud_api,
    is_group_session_line,
    log_name,
    log_sha,
    normalize_whatsapp_id,
    same_whatsapp_id,
    sender_sha,
    session_id_for,
)

PHONE_HOST = "@s.whatsapp" + ".net"
NUMBER = "447700900123"
JID = NUMBER + PHONE_HOST
ROOM = "120363001" + "@g.us"


def digest(value):
    return sha256(value.encode()).hexdigest()[:10]


# ── golden keys: a stored conversation is found again by exactly these bytes ──
@pytest.mark.parametrize("args,key", [
    (("fern", "whatsapp", JID), "fern:whatsapp:447700900123"),
    (("fern", "WHATSAPP_EVO", "+44 7700 900-123"), "fern:whatsapp:447700900123"),
    (("fern", "whatsapp_cloud", "(44) 7700 900123"), "fern:whatsapp:447700900123"),
    (("fern", "whatsapp", "7731@LID"), "fern:whatsapp:7731@lid"),
    (("fern", "whatsapp", "@Marigold"), "fern:whatsapp:@marigold"),
    (("fern", "whatsapp", "marigold.k"), "fern:whatsapp:marigold.k"),
    (("fern", "whatsapp", "-100771"), "fern:whatsapp:-100771"),
    (("fern", "telegram", "+44 7700"), "fern:telegram:+44 7700"),
    (("fern", " Web ", "visit-9"), "fern:web:visit-9"),
    (("fern", "", "visit-9"), "fern::visit-9"),
])
def test_the_key_of_a_conversation(args, key):
    assert session_id_for(*args) == key
    assert session_id_for(*args, prefix="trial/") == "trial/" + key


def test_the_key_of_a_member_of_a_room():
    head = f"fern:whatsapp:g:{ROOM}:"
    assert group_session_prefix("fern", "evolution", ROOM) == head
    assert group_session_id("fern", "evolution", ROOM, JID) == head + JID
    assert group_session_id("fern", "telegram", "-1009", 77, prefix="p.") == "p.fern:telegram:g:-1009:77"


# ── one key, one conversation ──
REFUSED = [
    (("", "web", "v1"), "tenant is blank"),
    (("  ", "web", "v1"), "tenant is blank"),
    ((None, "web", "v1"), "tenant is blank"),
    (("fern:web", "web", "v1"), "tenant carries"),
    (("fern", "we:b", "v1"), "channel carries"),
    (("fern", "G", "v1"), "channel reads as"),
    (("fern", "web", ""), "sender is blank"),
    (("fern", "web", " "), "sender is blank"),
    (("fern", "web", None), "sender is blank"),
    (("fern", "web", "g:lobby:ana"), "sender reads as"),
    (("fern", "web", "v1:g:lobby"), "sender reads as"),
]


@pytest.mark.parametrize("args,why", REFUSED)
def test_a_part_that_could_be_somebody_elses_key_is_refused(args, why):
    with pytest.raises(AmbiguousId, match=why):
        session_id_for(*args)


def test_the_option_composes_whatever_it_is_given():
    assert session_id_for("", "web", "", allow_ambiguous=True) == ":web:"
    assert session_id_for("a:b", "web", "g:x:y", allow_ambiguous=True) == "a:b:web:g:x:y"
    assert group_session_prefix("fern", "g", "a:b", allow_ambiguous=True) == "fern:g:g:a:b:"
    assert group_session_id("fern", "web", "", "", allow_ambiguous=True) == "fern:web:g::"


@pytest.mark.parametrize("almost", [None, 0, 1, "true", "yes"])
def test_only_a_literal_true_relaxes_the_check(almost):
    with pytest.raises(AmbiguousId):
        session_id_for("", "web", "v1", allow_ambiguous=almost)
    with pytest.raises(AmbiguousId):
        group_session_prefix("fern", "web", "", allow_ambiguous=almost)
    with pytest.raises(AmbiguousId):
        group_session_id("fern", "web", "lobby", "", allow_ambiguous=almost)
    assert feedback_conversation("fern", "web", "g:a:b", allow_ambiguous=almost) == ""


def test_a_browser_cannot_name_itself_into_another_conversation():
    """The sender of a web widget is what the browser sent."""
    victim = group_session_id("fern", "web", "lobby", "ana")
    with pytest.raises(AmbiguousId):
        session_id_for("fern", "web", victim.removeprefix("fern:web:"))
    neighbour = session_id_for("fern", "web", "whatsapp:447700900123")
    assert neighbour != session_id_for("fern", "whatsapp", NUMBER)


@pytest.mark.parametrize("room,author,why", [
    ("", "ana", "room is blank"), (None, "ana", "room is blank"), (" ", "ana", "room is blank"),
    ("a:b", "ana", "room carries"), ("lobby", "", "author is blank"), ("lobby", None, "author is blank"),
    ("lobby", " ", "author is blank"),
])
def test_a_room_or_an_author_nobody_can_tell_apart_is_refused(room, author, why):
    with pytest.raises(AmbiguousId, match=why):
        group_session_id("fern", "telegram", room, author)
    if author == "ana":
        with pytest.raises(AmbiguousId, match=why):
            group_session_prefix("fern", "telegram", room)


def test_the_refusal_never_quotes_the_value():
    with pytest.raises(AmbiguousId) as said:
        session_id_for("fern", "web", "g:private-name")
    assert "private-name" not in str(said.value)
    assert isinstance(said.value, ValueError)


# ── who a sender is ──
def test_every_spelling_of_a_number_is_one_contact():
    spellings = [JID, NUMBER + PHONE_HOST.upper(), "+44 7700 900123", "44.7700.900123", f" {NUMBER} ",
                 f" {JID} "]
    assert {normalize_whatsapp_id(s) for s in spellings} == {NUMBER}
    assert {canonical_sender_id("whatsapp", s) for s in spellings} == {NUMBER}
    assert all(same_whatsapp_id(s, NUMBER) for s in spellings)


def test_what_is_not_a_number_is_left_alone():
    assert normalize_whatsapp_id(" 55@LID ") == "55@lid"
    assert normalize_whatsapp_id("Marigold") == "marigold"
    assert canonical_sender_id("whatsapp", "u1") == "u1"
    assert canonical_sender_id("whatsapp", "()") == "()" and canonical_sender_id("whatsapp", " ") == " "
    assert canonical_sender_id("whatsapp", None) is None
    assert canonical_sender_id("telegram", JID) == JID
    assert not same_whatsapp_id("55@lid", "55")
    assert not same_whatsapp_id("", "")
    assert not same_whatsapp_id(None, None)


def test_channel_names():
    assert {channel_family(n) for n in ("whatsapp_evo", " Evolution", "META", "cloud", "whatsapp_cloud",
                                        "whatsapp")} == {"whatsapp"}
    assert channel_family("Signal") == "signal" and channel_family(None) == ""
    assert is_cloud_api(" Meta ") and not is_cloud_api("whatsapp_evo") and not is_cloud_api(None)
    assert canonical_provider(" telegram ") == "TELEGRAM" and canonical_provider(None) == ""


# ── feedback links ──
def test_a_feedback_link_is_kept_apart_by_tenant_channel_and_chat():
    links = {feedback_conversation(t, c, s) for t in ("fern", "moss") for c in ("telegram", "web")
             for s in ("7", "8")}
    assert len(links) == 8 and "fern:telegram:7" in links


@pytest.mark.parametrize("args", [("", "web", "7"), (None, "web", "7"), ("fern", "web", " "),
                                  ("fern", "web", None), ("fern", "web", "g:a:b"), ("a:b", "web", "7")])
def test_no_conversation_no_link(args):
    assert feedback_conversation(*args) == ""


def test_the_option_reaches_the_feedback_link():
    assert feedback_conversation("fern", "web", "g:a:b", allow_ambiguous=True) == "fern:web:g:a:b"
    assert feedback_conversation("", "web", "7", allow_ambiguous=True) == ""
    assert feedback_conversation(" ", "web", "7", allow_ambiguous=True) == ""
    assert feedback_conversation("fern", "web", " ", allow_ambiguous=True) == ""


# ── reading a key back, in Python and in SQL ──
def _like(pattern, text):
    """LIKE, with the backslash as its escape."""
    out, i = "", 0
    while i < len(pattern):
        if pattern[i] == "\\":
            i += 1
            out += re.escape(pattern[i])
        else:
            out += {"%": ".*", "_": "."}.get(pattern[i], re.escape(pattern[i]))
        i += 1
    return re.fullmatch(out, text, re.DOTALL) is not None


LINES = [
    group_session_id("fern", "whatsapp", ROOM, JID), group_session_id("moss", "telegram", "-5", "7"),
    session_id_for("fern", "whatsapp", NUMBER), session_id_for("moss", "web", "v:1"),
    group_session_id("f_rn", "web", "lobby", "ana"), "", "g:", "fern:web:",
]


@pytest.mark.parametrize("tenant", ["fern", "moss", "f_rn", "f%", "", "a\\b"])
def test_the_query_and_the_python_filter_agree(tenant):
    (condition, (pattern,)) = group_line_sql("ledger.session_id", tenant)
    assert condition == "ledger.session_id LIKE %s" and pattern == group_line_like(tenant)
    assert [_like(pattern, line) for line in LINES] == [is_group_session_line(line, tenant) for line in LINES]


def test_only_this_tenants_group_lines():
    assert [line for line in LINES if is_group_session_line(line, "fern")] == [LINES[0]]
    assert group_line_like("f_%") == "f\\_\\%:%:g:%" and group_line_like("a\\b") == "a\\\\b:%:g:%"
    assert group_line_like("fern", like_prefix=lambda head: f"<{head}>") == "<fern:>:g:%"
    assert group_line_sql("c", "fern", like_prefix=lambda head: "x")[1] == ["x:g:%"]


def test_the_room_of_a_line():
    assert group_room_key(LINES[0]) == ROOM
    assert group_room_key(LINES[1]) == "-5"
    assert group_room_key(LINES[2]) is None
    assert group_room_key("fern:web:g::ana") is None
    assert group_room_key(":g:lobby:ana") == "lobby"
    assert group_room_key_sql("session_id") == ("split_part(split_part(session_id, %s, 2), %s, 1)",
                                                [":g:", ":"])


@pytest.mark.parametrize("column", ["1=1 OR x", "a;b", "", "a.b.c", 'x"', "a\n", None, 7])
def test_a_column_is_only_ever_a_column(column):
    with pytest.raises(ValueError):
        group_line_sql(column, "fern")
    with pytest.raises(ValueError):
        group_room_key_sql(column)


# ── what a log line may say ──
def test_one_contact_has_one_digest_and_never_its_number():
    assert sender_sha("whatsapp", JID, digest=digest) == digest(NUMBER)
    assert sender_sha("evolution", "+44 7700 900123", digest=digest) == digest(NUMBER)
    assert sender_sha("web", JID, digest=digest) == digest(JID)


def test_a_log_field_never_raises():
    def broken(_):
        raise RuntimeError(NUMBER)

    assert sender_sha("whatsapp", JID, digest=broken) == ""
    assert sender_sha(None, None, digest=digest) == ""
    assert sender_sha("web", "", digest=lambda _: "never asked") == ""
    assert log_sha("fern", None) == log_sha("fern", broken) == log_sha("fern", lambda _: "") == "-"
    assert log_sha("fern", digest) == digest("fern")


def test_a_name_in_a_log_line_is_one_plain_word():
    assert log_name(" WhatsApp_Evo ") == "whatsapp_evo" and log_name("w" * 40) == "w" * 40
    for typed in ("a b", "x\nevent", "", None, "é", "w" * 41, 7):
        assert log_name(typed) == "-"


def test_the_exported_names_exist():
    assert all(hasattr(ids, name) for name in ids.__all__)
