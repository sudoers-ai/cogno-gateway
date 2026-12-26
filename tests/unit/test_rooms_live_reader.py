"""What a line says: a question and whom it is for, sad news, a request to stop, a silence. Closed lists over
invented lines, and what a member may put in a line or in a display name changes nothing else."""

from __future__ import annotations

import re
import sys
import time
import unicodedata
from dataclasses import MISSING, fields

import pytest

from cogno_gateway.rooms.live.portuguese import PORTUGUESE
from cogno_gateway.rooms.live.reader import LineReader, up_to_first_question
from cogno_gateway.rooms.live.words import Words
from tests.unit.live_fakes import READER
from tests.unit.rooms_fakes import fold

OTHERS = ["Norberto Quina", "Zuleica Prado", "Ivonete Brás"]
NAMES = ["Folha", "auxiliar"]


# ── a question ────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text, asks, ends", [
    ("abre no feriado?", True, True), ("abre no feriado ?! 🌱", True, True), ("abre no feriado?)", True, True),
    ("Alguém sabe do regador", True, False), ("  cadê a enxada", True, False),
    ("onde guardam o adubo", True, False), ("ondeira é outra coisa", False, False),
    ("não sei onde guardam o adubo", False, False), ("abre no feriado!", False, False),
    ("abre? sim_", False, False), ("abre? sim 7", False, False), ("", False, False), ("?", True, True),
    (None, False, False), ("🌱 🌱", False, False), ("abre?_", False, False),
    ("quem   tem um regador", True, False)])
def test_a_question(text, asks, ends):
    assert READER.is_question(text) is asks and READER.ends_in_question(text) is ends


@pytest.mark.parametrize("text, first", [
    ("Que horta! Quem regou? E o adubo? Pronto.", "Que horta! Quem regou?"),
    ("Quem regou?! Eu não.", "Quem regou?!"), ("*Quem regou?* Eu não.", "*Quem regou?*"),
    ("Veja https://horta.example/a?b=1 e diga: serve? Obrigado", "Veja https://horta.example/a?b=1 e diga: serve?"),
    ("Sem pergunta.", "Sem pergunta."), ("", ""), ("Quem regou?", "Quem regou?"),
    ("a??b c? d", "a??b c?"), ("a?b? c", "a?b?"), ("a?x? c", "a?x?"), ("(quem regou?) eu", "(quem regou?)")])
def test_the_text_up_to_its_first_question(text, first):
    assert up_to_first_question(text) == first


# ── whom it is for ────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text, who", [
    ("Zuleica, a mangueira ficou aberta", "zuleica"), ("zuleica você fechou a torneira", "zuleica"),
    ("bom dia Zuleica", "zuleica"), ("oi, Zuleica Prado: chegou o adubo", "zuleica"),
    ("ficou lindo o canteiro, Ivonete!", "ivonete"), ("Zuleica vai regar amanhã?", "zuleica"),
    ("vai regar amanhã Ivonete?", "ivonete"), ("alguém falou com a Ivonete?", ""),
    ("a Zuleica regou ontem", ""), ("gente, Zuleica vai regar?", ""), ("regou ontem a Zuleica", ""),
    ("Prado, regou?", "prado"), ("Prado regou ontem", ""), ("Prado, a mangueira ficou aberta", ""),
    ("🌱 zuleica vai regar amanhã?", "zuleica"), ("a Ivonete?", ""), ("Zuleica regou ontem", ""), ("regou ontem Zuleica", ""), ("abre?", ""), ("12?", ""),
    ("você falou com a Ivonete?", ""), ("é o canteiro da Ivonete?", ""), ("cadê Ivonete?", ""),
    ("Zuleica, vai regar agora, Ivonete?", "ivonete"),
    # A name nobody in the lines has.
    ("Teobaldo, traz a pá?", "teobaldo"), ("teobaldo, você traz a pá?", "teobaldo"),
    ("oi Teobaldo, traz a pá?", "teobaldo"), ("Teo\x7fbaldo, você vem?", "teobaldo"),
    ("Teo\x1fbaldo, você vem?", "teobaldo"), ("Teobaldo~, você vem?", ""), ("bom dia teobaldo, você traz a pá?", "teobaldo"),
    ("Ana Lúcia, você traz a pá?", "ana"), ("Teobaldo, traz a pá", ""), ("teobaldo, traz a pá?", ""),
    ("Nossa, traz a pá?", ""), ("Bom dia, traz a pá?", ""), ("Boa Noite, traz a pá?", ""),
    ("Pessoal, você traz a pá?", ""), ("ah legal, traz a pá?", ""), ("Zé, traz?", "ze"), ("", "")])
def test_whom_a_line_calls(text, who):
    assert READER.addressed_to(text, OTHERS) == who
    assert READER.calls_another(text, OTHERS, NAMES) is bool(who)


def test_the_name_of_the_bot_is_not_another_person():
    for text in ("Folha, traz a previsão?", "Zumbi, você abre?", "robô, você abre?"):
        assert READER.addressed_to(text, OTHERS) != "" and not READER.calls_another(text, OTHERS, NAMES)
    assert READER.calls_another("Folha, traz a previsão?", OTHERS)      # another room's persona is somebody
    assert READER.calls_another("Verde, traz a pá?", OTHERS, ["Folha Verde"])        # and so is who has half of it


@pytest.mark.parametrize("text, another", [
    ("Folha, você regou, Zuleica?", True), ("Zuleica, você regou, Folha?", True), ("oi Folha, tudo certo, Ivonete", True),
    ("Teobaldo, você traz a pá, Folha?", True), ("Folha, você regou?", False), ("que horas abre, Folha?", False),
    ("Folha, bom dia, Folha", False)])
def test_a_member_who_shares_the_bots_name_does_not_hide_the_others(text, another):
    assert READER.calls_another(text, ["Folha Nunes", *OTHERS], NAMES) is another


def test_a_display_name_is_letters_and_never_a_pattern():
    """Whatever somebody calls themselves: a pattern in a name matches nobody, and breaks nothing."""
    for label in (".*", "(", "[a-z]+", "(?:)", "\\", "a{9}", "^", "$|.", "\x00", "🌱", " ", ""):
        assert READER.addressed_to("traz a pá?", [label]) == ""
        assert not READER.names_somebody("A Horta Abre", [label])
        assert not READER.asks_to_hush("traz a pá", names=[label], addressed=False)
        assert not READER.is_only_a_name("traz a pá", [label])


@pytest.mark.parametrize("text, named", [
    ("Que beleza, Zuleica!", True), ("o canteiro da Brás", True), ("IVONETE", True), ("prado verde", False),
    ("Prados verdes", False), ("um canteiro", False), ("", False)])
def test_a_text_that_names_somebody(text, named):
    assert READER.names_somebody(text, OTHERS) is named


def test_a_name_too_short_to_be_told_from_a_word():
    assert READER.names_somebody("Boa, Ana!", ["Ana"]) and not READER.names_somebody("Boa, Zé!", ["Zé"])
    assert READER.name_words(["Ana de Sá", "Zé"], first_only=False) == {"ana"}


def test_a_text_that_is_only_a_name():
    assert READER.is_only_a_name("Folha:", NAMES) and READER.is_only_a_name(" **AUXILIAR** ", NAMES)
    assert not READER.is_only_a_name("Folha verde", NAMES) and not READER.is_only_a_name("", ["", NAMES[0]])


# ── when to leave the room alone ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text, sad", [
    ("minha avó faleceu hoje cedo", True), ("Perdemos nosso cachorro", True), ("o tio está na UTI", True),
    ("ele não resistiu", True), ("não resisti a um pastel", False), ("ela não resistiu a um doce", False),
    ("a bateria morreu", False), ("morreram de rir", False), ("perdi o ônibus", False),
    ("o pé de couve pegou", False), ("", False), (None, False)])
def test_sad_news(text, sad):
    assert READER.is_sad(text) is sad


@pytest.mark.parametrize("text, settles", [
    ("Combinado!", True), ("então te espero no portão", True), ("até amanhã cedo", True),
    ("a gente combinou ontem", False), ("", False)])
def test_closing_an_arrangement(text, settles):
    assert READER.settles(text) is settles


@pytest.mark.parametrize("text, silent", [
    ("", True), ("   ", True), (None, True), ("silêncio", True), ("[SILENCE]", True), ("** Silêncio. **", True),
    ("Pensei bem. [ silencio ]", True), ("[NO_REPLY]", True), ("... [sem resposta] ...", True),
    ("O silêncio da horta é bom.", False), ("[aviso] a horta fecha", False), ("a horta [fecha]", False),
    ("[a] horta [b]", False), ("ok [sem resposta]", False), ("[sem resposta] ok", False), ("[-]", True),
    ("...", False), ("Pensei bem. [silence]", True), ("Silence.", True)])
def test_a_model_that_chose_to_say_nothing(text, silent):
    assert READER.chose_silence(text) is silent


# ── the request to stop ───────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text, told, after, nobody", [
    ("para de se meter", True, True, False), ("por favor, chega de dar palpite!", True, True, False),
    ("fica quieto aí", True, True, False), ("@fulano para de se intrometer", True, True, False),
    ("para", True, False, False), ("Silêncio!", True, False, False), ("robô, para", True, True, True),
    ("Folha, fica fora", True, True, True), ("pode parar", True, False, False),
    ("não manda mais mensagem aqui, robozinho", True, True, True), ("fica quieto Zumbi", True, True, True),
    ("para, por exemplo, regar cedo", False, False, False), ("não para de chover", False, False, False),
    ("para de falar do vizinho", False, False, False), ("o robô não responde mais", False, False, False),
    ("robô, não responde mais", True, True, True), ("a bomba quebrou, não responde", False, False, False),
    ("a horta para no feriado", False, False, False), ("", False, False, False),
    ("robô, valeu, pode parar", True, True, True), ("robô para", True, True, True), ("por favor para de se meter", True, True, False),
    ("Folha fica fora por favor", True, True, True), ("pode parar @fulano", True, False, False),
    ("@fulano pode parar", True, False, False), ("robô não responde mais", False, False, False),
    ("Folha não responde mais", False, False, False),
    ("robô, pode parar, o trirrobô não responde", True, True, True)])
def test_a_request_to_stop(text, told, after, nobody):
    """Told to the bot; right after a line of the bot's; and said to nobody in particular."""
    assert READER.asks_to_hush(text, names=NAMES, addressed=True) is told
    assert READER.asks_to_hush(text, names=NAMES, after_bot=True) is after
    assert READER.asks_to_hush(text, names=NAMES) is nobody
    assert told is False or READER.may_ask_to_stop(text)


def test_the_names_of_the_bot():
    def hush(text, *names):
        return READER.asks_to_hush(text, names=iter(names))

    assert hush("dona folha, para", "Dona Folha")
    assert hush("folha verde para", "Folha", "Folha Verde")                     # the longest one, whole
    assert hush("para dona folha", "Folha", "Dona Folha")
    assert not hush("Folha não responde mais", "Folha")                         # read twice, given once
    assert READER.asks_to_hush("pode parar! não responde", names=["🌱"], addressed=True)
    assert not READER.asks_to_hush("pode parar? o robô não responde", addressed=True)
    assert READER.asks_to_hush("arobô não responde, pode parar", addressed=True)
    assert READER._clauses("por favor zito", ["favor zito"]) == (["zito"], False)   # no word is read twice
    assert READER._clauses("Folha Verde!", ["Folha", "Folha Verde"]) == ([], True)


def test_a_fold_that_keeps_the_spaces():
    """The host's own may, and then a line break parts two clauses and a run of spaces is one."""
    reader = LineReader(PORTUGUESE, fold=lambda text: "".join(
        c for c in unicodedata.normalize("NFD", text.lower()) if not unicodedata.combining(c)), bot_words=())
    assert reader.is_question("quem \n tem um regador")
    assert reader.asks_to_hush("robô\nhoje não vou\npara")
    assert reader.asks_to_hush(" não responde mais, Folha", names=["Folha"])
    assert reader.addressed_to("bom   dia\nIvonete, vamos", ["Ivonete Brás"]) == "ivonete"
    assert not reader.asks_to_hush("robô   não responde") and reader.is_sad("meu  avô\nfaleceu")


def test_a_line_that_says_stop_is_one_whoever_it_is_for():
    assert READER.says_stop("Norberto, para de se meter") and READER.says_stop("chega!")
    assert READER.says_stop("ei, silêncio, por favor") and not READER.says_stop("robô")
    assert not READER.says_stop("chega cedo amanhã") and not READER.says_stop("")
    assert not READER.says_stop("Norberto, chega, vou regar")


def test_the_line_worth_a_lookup():
    assert READER.may_ask_to_stop("fica na sua") and not READER.may_ask_to_stop("a couve cresceu")


# ── the language is the host's ────────────────────────────────────────────────────────────────────
def test_no_list_has_a_default_and_the_words_are_the_hosts():
    assert all(f.default is MISSING and f.default_factory is MISSING for f in fields(Words))
    none = re.compile(r"(?!)")
    english = LineReader(Words(
        question_openers=("does anyone know",), whole_room=frozenset({"everybody"}), greeting="(?:hi|hello)",
        you="you", sentence_openers=frozenset({"well"}), not_a_call="(?:to|with)", settles=none,
        sad=re.compile(r"\bpassed away\b"), stop=re.compile(r"stop butting in\b"), stop_when_told=none,
        stop_alone=frozenset({"stop"}), stop_alone_last=frozenset(), stop_only_first=none, tells=none,
        stop_hint=re.compile(r"\bstop\b"), bot=frozenset({"bot"}), polite=("please",), silence=("silence",)),
        fold=fold, bot_words=())
    assert english.is_question("Does anyone know the gate code") and not english.is_question("onde fica")
    assert english.addressed_to("Hello Zuleica", OTHERS) == "zuleica"
    assert english.asks_to_hush("bot, stop please") and not english.asks_to_hush("para", addressed=True)
    assert english.is_sad("Grandpa passed away") and english.chose_silence("[silence]")


def test_what_the_bot_is_called_is_a_collection():
    with pytest.raises(ValueError):
        LineReader(PORTUGUESE, fold=fold, bot_words="Folha")


# ── the work grows with the line, and no faster ───────────────────────────────────────────────────
def _steps(call) -> int:
    """How many lines of Python ``call`` runs in the reader. What the patterns do is not in the count:
    the next test compares them."""
    seen = 0

    def watch(frame, event, arg):
        nonlocal seen
        if frame.f_code.co_filename.endswith("reader.py"):
            seen += event == "line"
            return watch
        return None

    before = sys.gettrace()
    sys.settrace(watch)
    try:
        call()
    finally:
        sys.settrace(before)
    return seen


PASTED = ["? ", "?", "?!", "[", "[a ", "a, ", "para, ", "ei ", "por favor ", "@a ", " ", "!", "a", "Aa ", "robo ",
          "oi ", "silencio ", "\n", "robo  nao ", "nao ", "te ", "_?", ")", "?)", "zuleica "]
READINGS = {
    "question": READER.is_question, "whom": lambda t: READER.addressed_to(t, OTHERS),
    "names": lambda t: READER.names_somebody(t, OTHERS), "sad": READER.is_sad, "settles": READER.settles,
    "silence": READER.chose_silence, "first": up_to_first_question, "hint": READER.may_ask_to_stop,
    "stop": lambda t: READER.says_stop(t, NAMES),
    "hush": lambda t: READER.asks_to_hush(t, names=NAMES, addressed=True)}


@pytest.mark.parametrize("name", sorted(READINGS))
def test_a_line_four_times_as_long_takes_about_four_times_the_steps(name):
    read = READINGS[name]
    for piece in PASTED:
        for tail in ("", "x", "?"):
            short, long = (_steps(lambda n=n: read(piece * n + tail)) for n in (100, 400))
            assert long <= 5 * short + 200, (piece, tail, short, long)


def _growth(read, text: str) -> float:
    """How many times longer four of these texts take than one. A square would say sixteen."""
    took = []
    for said in (text, text * 4):
        start = time.process_time_ns()
        read(said)
        took.append(time.process_time_ns() - start)
    return took[1] / max(took[0], 1)


@pytest.mark.parametrize("name", sorted(READINGS))
def test_no_pattern_goes_back_over_a_long_line(name):
    """A pause of the machine may spoil one comparison and not six of them, and a square spoils them all."""
    for piece in PASTED:
        assert min(_growth(READINGS[name], piece * 700) for _ in range(6)) < 9, piece
