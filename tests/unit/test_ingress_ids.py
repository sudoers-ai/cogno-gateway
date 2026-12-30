"""The conversation key: the bytes a host has stored, and the inputs that would let two people share one."""

import inspect
import random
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
    (("fern", "whatsapp", NUMBER + ":4" + PHONE_HOST), "fern:whatsapp:447700900123"),
    (("fern", "whatsapp", "7731:4@lid"), "fern:whatsapp:7731@lid"),
    (("fern", "whatsapp", "US.77aB31"), "fern:whatsapp:US.77aB31"),
    (("fern", "whatsapp", f"crm-{NUMBER}"), f"fern:whatsapp:crm-{NUMBER}"),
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


@pytest.mark.parametrize("compose", [session_id_for, group_session_id, group_session_prefix,
                                     feedback_conversation], ids=lambda f: f.__name__)
def test_no_option_relaxes_the_check(compose):
    options = {name for name, p in inspect.signature(compose).parameters.items() if p.kind is p.KEYWORD_ONLY}
    assert options <= {"prefix"}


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


def test_the_device_is_no_part_of_the_number():
    for device in (":0", ":4", ":12", "_1", "_1:4"):
        assert normalize_whatsapp_id(NUMBER + device + PHONE_HOST) == NUMBER
        assert canonical_sender_id("evolution", f"7731{device}@lid") == "7731@lid"
    assert not same_whatsapp_id(NUMBER + ":4" + PHONE_HOST, NUMBER + "4")
    assert sender_sha("whatsapp", NUMBER + ":4" + PHONE_HOST, digest=digest) == digest(NUMBER)


@pytest.mark.parametrize("named", [f"crm-{NUMBER}", f"{NUMBER} ana", f"x{NUMBER}", f"{NUMBER}b",
                                   f"crm-{NUMBER}" + PHONE_HOST, f"US.{NUMBER}"])
def test_an_id_with_a_letter_is_not_a_phone(named):
    assert canonical_sender_id("whatsapp", named) == named
    assert normalize_whatsapp_id(named).lower() == named.lower()
    assert not same_whatsapp_id(named, NUMBER) and same_whatsapp_id(named, named)


@pytest.mark.parametrize("unclear", [
    f"{NUMBER}:4", f"{NUMBER}.0:4" + PHONE_HOST, f"{NUMBER}.0" + PHONE_HOST, f"{NUMBER}/4", f"{NUMBER}, 4",
    f"{NUMBER} {NUMBER}", f"{NUMBER}-1600000000", f"{NUMBER}:4:5" + PHONE_HOST, f"{NUMBER};4",
    PHONE_HOST, ":4" + PHONE_HOST, "@lid", ":4@lid",
])
def test_what_cannot_be_read_as_one_contact_is_refused_and_not_guessed(unclear):
    with pytest.raises(AmbiguousId) as said:
        normalize_whatsapp_id(unclear)
    assert NUMBER not in str(said.value)
    for compose in (canonical_sender_id, lambda channel, sender: session_id_for("fern", channel, sender)):
        with pytest.raises(AmbiguousId):
            compose("whatsapp", unclear)
    assert not same_whatsapp_id(unclear, unclear) and not same_whatsapp_id(NUMBER, unclear)
    assert feedback_conversation("fern", "whatsapp", unclear) == ""
    assert sender_sha("whatsapp", unclear, digest=digest) == digest(unclear)
    assert canonical_sender_id("telegram", unclear) == unclear


def test_only_a_number_after_the_user_is_the_device():
    assert normalize_whatsapp_id("ana_1@lid") == "ana_1@lid"                    # a name that ends like an agent
    assert normalize_whatsapp_id(f"{NUMBER}_12:345" + PHONE_HOST) == NUMBER
    for cut in (f"{NUMBER}:", f"{NUMBER}_", f"{NUMBER}:4\n"):
        with pytest.raises(AmbiguousId):
            normalize_whatsapp_id(cut + PHONE_HOST)


def test_a_sixteenth_digit_is_not_of_the_phone():
    assert normalize_whatsapp_id("+99 " + "1" * 13) == "99" + "1" * 13
    with pytest.raises(AmbiguousId):
        normalize_whatsapp_id("+99 " + "1" * 14)


def test_a_tab_is_a_space_and_a_raised_digit_is_not_a_digit():
    assert normalize_whatsapp_id("+44\t7700\n900123") == NUMBER
    with pytest.raises(AmbiguousId):
        normalize_whatsapp_id(f"{NUMBER}\u00b2")                                # the superscript two


def test_a_group_id_with_a_space_in_front_is_still_no_phone():
    assert canonical_sender_id("whatsapp", " -100771") == "-100771"


@pytest.mark.parametrize("channel", ["telegram", "WEB", "signal", "", None, "whatsapp"])
def test_the_space_around_an_id_is_not_of_the_id_on_any_channel(channel):
    """Somebody pasted it, and the person who writes has no such space: one person, one key."""
    for who in ("90210", "-100771", "@marigold", "crm key 7", "g h"):
        for written in (f" {who}", f"{who}\n", f"\t{who} ", f"\u00a0{who}\u2003"):
            assert canonical_sender_id(channel, written) == canonical_sender_id(channel, who) == who
            assert session_id_for("acme", channel or "web", written) == session_id_for("acme", channel or "web", who)
    for blank in (" ", "\n\u00a0"):
        with pytest.raises(AmbiguousId):
            session_id_for("acme", channel or "web", blank)
    with pytest.raises(AmbiguousId):                                    # and it hides no mark of a room
        session_id_for("acme", channel or "web", " g:room-7:somebody")


#: Invented numbers, as each country writes its own. ``#`` is a digit the generator draws.
WRITTEN = ["+44 7700 900###", "+1 (###) 555-01##", "+55 (00) 90000-####", "+55 (00) 0000-####",
           "+351 900 000 ###", "+33 6 00 00 ## ##", "+49 (000) 0000####", "+81 90-0000-####", "+7 (900) 000-##-##"]


def people(count, seed=5):
    """``(who, [every spelling of that one])``: phones, and ids that are somebody else's although they are
    made of the same digits."""
    draw = random.Random(seed)
    for _ in range(count):
        written = re.sub("#", lambda _: str(draw.randrange(10)), draw.choice(WRITTEN))
        phone = re.sub(r"\D", "", written)
        device = draw.randrange(100)
        yield phone, [phone, written, f"+{phone}", f"  {written} ", written.replace(" ", "."),
                      written.replace(" ", "\u00a0").replace("-", "\u2011"), f"\u202a{written}\u202c",
                      phone + PHONE_HOST, phone + PHONE_HOST.upper(), f"+{phone}" + PHONE_HOST,
                      f"{phone}:{device}" + PHONE_HOST, f"{phone}_1:{device}" + PHONE_HOST]
        yield f"{phone}{device}", [f"{phone}{device}"]                  # the number the device would make
        yield f"hidden {phone}", [f"{phone}@lid", f"{phone}@LID", f"{phone}:{device}@lid"]
        for other in (f"US.{phone}", f"US.a{phone}", f"US.A{phone}", f"crm-{phone}", f"{phone}x", f"@{phone}",
                      f"-{phone}", f"{phone}@g.us", f"{phone}-1600000000" + "@g.us", f"{phone}@broadcast"):
            yield other, [other]


def test_two_people_never_share_a_key_and_the_spellings_of_one_do():
    owner, keys = {}, {}
    for who, spellings in people(1500):
        for spelling in spellings:
            key = canonical_sender_id("whatsapp", spelling)
            assert key == normalize_whatsapp_id(spelling)
            assert owner.setdefault(key, who) == who, "two people, one key"
            assert keys.setdefault(who, key) == key, "one person, two keys"
            assert same_whatsapp_id(spelling, spellings[0])
    assert len(owner) == len(keys) > 10_000


def test_one_person_the_provider_knows_by_two_ids_has_two_keys():
    """Nothing in either id says so: a host that knows joins them itself."""
    assert not same_whatsapp_id("+55 (00) 90000-1234", "+55 (00) 0000-1234")       # the ninth digit
    assert not same_whatsapp_id(NUMBER, f"{NUMBER}@lid")
    for abroad in ("07700 900123", "0044 7700 900123", "+44 (0)7700 900123"):
        assert not same_whatsapp_id(abroad, NUMBER)


def test_what_is_not_a_number_is_left_alone():
    assert normalize_whatsapp_id(" 55@LID ") == "55@lid"
    assert normalize_whatsapp_id("Marigold") == "marigold"
    assert canonical_sender_id("whatsapp", "u1") == "u1"
    assert canonical_sender_id("whatsapp", "()") == "()" and canonical_sender_id("whatsapp", " ") == ""
    assert canonical_sender_id("whatsapp", None) is None
    assert canonical_sender_id("telegram", JID) == JID
    assert not same_whatsapp_id("55@lid", "55")
    assert normalize_whatsapp_id("US.aB") == "US.aB" and normalize_whatsapp_id("US.ENT.aB") == "US.ENT.aB"
    assert normalize_whatsapp_id("US.aB-c") == "us.ab-c" and normalize_whatsapp_id("xUS.aB") == "xus.ab"
    assert normalize_whatsapp_id("9" * 40) == "9" * 40                # digits alone hide no second number
    assert normalize_whatsapp_id("+99 " + "0" * 13) == "99" + "0" * 13          # fifteen, the longest there is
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
