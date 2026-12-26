"""
cogno_gateway.rooms.live.portuguese — the lists of :class:`~cogno_gateway.rooms.live.words.Words` for
Brazilian Portuguese, as people write it in a group chat.

This is language data: the words are Portuguese because the lines are. Every entry is folded (lower case, no
accents), and each list is closed on purpose: what it does not know is not guessed.
"""

from __future__ import annotations

import re

from cogno_gateway.rooms.live.words import Words

__all__ = ["PORTUGUESE"]

# ── sad news ─────────────────────────────────────────────────────────────────────────────────────
#: Whom one loses: «perdi meu pai», and not «perdi meu ônibus».
_KIN = (r"(?:pai|papai|mae|mamae|avos?|vo|vov[oa]|filh[oa]s?|irma|irmao|ti[oa]|prim[oa]|marido|espos[oa]"
        r"|mulher|sogr[oa]|sobrinh[oa]|net[oa]|cunhad[oa]|namorad[oa]|noiv[oa]|companheir[oa]"
        r"|padrinho|madrinha|afilhad[oa]|bebe|amig[oa]|cachorr[oa]|gat[oa])")
#: What is no such news is told apart where it is cheap: laughing to death, a dead battery, a sport whose
#: verb is the word for mourning, a job at the hospital. Anything else in doubt is sad news.
_SAD = re.compile(
    r"\b(?:faleceu|faleceram|falecimento|falecid[oa]s?|velorio|enterro|funeral|pesames|condolencias"
    r"|meus sentimentos|internad[oa]s?|internacao|uti|sepultamento|descans(?:e|ou|a) em paz"
    r"|(?:perdi|perdeu|perdemos|perderam) (?:[oa] )?(?:meu |minha |seu |sua |nosso |nossa |[oa] )"
    rf"(?:querid[oa] )?{_KIN}|nao resisti(?:u|ram)(?: aos ferimentos|(?! (?:a|ao|aos|as|e)\b))"
    r"|(?<!signo de )(?<!sou de )cancer|tumor(?:es)?|leucemia|quimioterapia|avc|aneurisma"
    r"|(?<!quase )infartou|(?<!quase )infarto|(?:sofreu|teve) um acidente|(?<!por )acidente grave"
    r"|se acidentou|atropelad[oa]|cirurgias?|operad[oa] (?!por\b)|(?:foi|ser|sera) operad[oa]"
    r"|operar d[aeo]|(?:no|ao|pro|para o|num) (?<!trabalha no )(?<!trabalho no )hospital"
    r"|hospitalizad[oa]|em coma|(?:em|com) depressao|suicidio|suicidou"
    r"|doentes?(?! (?:por|pelo|pela|de)\b)"
    r"|(?<!bateria )(?<!celular )(?<!notebook )(?<!computador )(?<!servidor )(?<!internet )"
    r"(?<!site )(?<!conversa )(?<!assunto )(?<!grupo )morre(?:u|ram)(?! de (?:rir|vergonha|medo|amores))"
    r"|(?:de|em|o|meu|nosso|seu) luto(?! (?:pelo|do|por|com o) (?:(?:meu|nosso|seu) )?"
    r"(?:time|jogo|gol|selecao|campeonato))|luto na familia)\b")

# ── two people closing an arrangement ────────────────────────────────────────────────────────────
_SETTLES = re.compile(
    r"\W*(?:(?:ta |esta |entao )?(?:combinado|fechado|marcado)\b"
    r"|(?:entao )?te (?:encontro|espero|vejo|pego|busco)\b|nos vemos\b"
    r"|ate (?:ja|logo|la|amanha|mais(?: tarde)?|daqui a pouco)\b)")

# ── a request to stop ────────────────────────────────────────────────────────────────────────────
#: Each at the START of a clause: «para de se meter» asks, «não para de se meter» tells. What follows
#: «falar» and its kin may not name a subject or a person («para de falar do jogo»).
_STOP = re.compile(
    r"(?:(?:para|pare|parem|chega|(?:voce )?pode parar|quer parar|da (?:pra|para) parar) de "
    r"(?:(?:se|te) (?:meter|intrometer)|interromper|dar palpites?|puxar (?:assunto|conversa)"
    r"|(?:falar|responder|comentar|mandar mensagens?)"
    r"(?! (?:a|ao|aos|as|o|os|com|d[aeo]s?|[dn]iss[eo]|mal|para|pra|pro|que|sobre)\b))"
    r"|nao (?:se|te) (?:meta|mete|metas|intrometa)"
    r"|fi(?:ca|que) quiet[oa]|cal[ae] (?:a )?boca|sai(?:a)? da conversa"
    r"|ninguem (?:te|lhe) (?:chamou|perguntou)"
    r"|ninguem (?:chamou|falou com|perguntou (?:nada )?(?:a|para|pra)) voce)\b")
#: What may still follow a request in common words, so that «para de mandar mensagem para o João» and «não
#: te perguntei isso» are not one.
_TAIL = (r"(?: (?:mais|nada|aqui|ai|agora|ja|tanto|toda hora|o tempo todo|sem parar|um pouco|hoje"
         r"|(?:no|nesse|neste|desse) grupo|na (?:conversa|sala)|com a gente|conosco|com nos"
         r"|(?:para|pra) (?:a )?gente|(?:para|pra) nos|por favor))*")
_MESSAGES = r"(?:tant[ao]s? )?(?:msgs?|mensagem|mensagens|audios?|textos?|figurinhas?|coisas?)"
_STOP_WHEN_TOLD = re.compile(
    r"(?:(?:para|pare|parem|chega|(?:(?:voce|vc) )?(?:pode|podia|podes) parar|quer parar"
    r"|da (?:para|pra) parar|(?:eu )?(?:quero|queria) que (?:voce |vc )?pare) (?:de |com )"
    r"(?:(?:o |esse )?spam|(?:tanta )?(?:perguntas?|mensagem|mensagens|msgs?)"
    r"|(?:ficar )?(?:(?:fala|responde|comenta|pergunta|opina|palpita|incomoda|perturba|atrapalha"
    r"|interrompe|conversa|escreve)(?:r|ndo)|(?:se |te )?mete(?:r|ndo)(?: se)?|se intromete(?:r|ndo)"
    r"|(?:manda|envia)(?:r|ndo) " + _MESSAGES + r"|enche(?:r|ndo)(?: (?:o |meu |nosso )?saco"
    r"|(?: a)? paciencia)?|(?:faze(?:r|ndo)) (?:tantas? )?perguntas?))"
    r"|(?:(?:voce|vc) )?(?:pode|podia) parar|(?:eu )?(?:quero|queria) que (?:voce |vc )?pare"
    r"|nao (?:mais )?(?:(?:precisa|precisava|e (?:para|pra)|quero que (?:voce|vc)) )?(?:mais )?"
    r"(?:respond(?:e|a|er)|fal(?:a|e|ar)|coment(?:a|e|ar)|opin(?:a|e|ar)"
    r"|(?:mand(?:a|e|ar)|envi(?:a|e|ar)) (?:mais )?(?:nada|" + _MESSAGES + r"))"
    r"|(?:sai|saia|some|vaza)(?: (?:fora|daqui|(?:do|desse|deste) grupo|da sala))|vaza"
    r"|(?:desliga|desligue|tira|remove|cala)(?: (?:esse|este|o))?"
    r"|deix[ae] (?:a gente|nos)(?: (?:conversar|falar|em paz|quietos?|sozinhos?))?"
    r"|(?:(?:eu|a gente) )?nao (?:(?:te|lhe) (?:chamei|chamou|perguntei|perguntou)"
    r"|(?:chamei|perguntei (?:nada )?(?:a|para|pra)|(?:falei|falou) com) (?:voce|vc))"
    r"|ninguem (?:te )?pediu (?:a )?(?:sua |tua )?opiniao|fi(?:ca|que) (?:calad[oa]|na sua|de fora|fora)"
    r"|cal[ae] (?:essa|sua) boca|menos|basta|ja deu)" + _TAIL)
#: Forms that also tell of something else («o ssh trava, não responde, o que eu faço?»).
_STOP_ONLY_FIRST = re.compile(r"tira$|nao (?:mais )?(?:responde|fala|comenta|opina|manda|envia)\b")
#: «O robô não responde mais» says it broke; «robô, não responde mais» asks. The pause is the difference.
_TELLS = re.compile(r" +nao +(?:responde|fala|comenta|opina|manda|envia)\b")
_STOP_HINT = re.compile(r"\b(?:para|pare|parem|parar|chega|silencio|quiet[oa]|boca|saia?|ninguem"
                        r"|met[ae]s?|intrometa|some|vaza|fora|desligu?[ae]|tira|remove|cala|calad[oa]"
                        r"|deix[ae]|menos|basta|deu|na sua"
                        r"|nao (?:\w+ ){0,5}(?:respon\w+|fal\w+|coment\w+|opin\w+|mand\w+|envi\w+"
                        r"|cham\w+|pergunt\w+))\b")

#: Brazilian Portuguese. Every list is documented in :class:`~cogno_gateway.rooms.live.words.Words`.
PORTUGUESE = Words(
    # «Que», «quando», «como» and «porque» are not here: they open a comment as often as a question.
    question_openers=("alguem sabe", "alguem tem", "alguem conhece", "quem sabe", "quem tem",
                      "cade", "qual", "quais", "onde"),
    whole_room=frozenset(
        "gente pessoal galera turma povo grupo amigos amigas todos todas alguem quem voces".split()),
    greeting=r"(?:oi+|ola|ei|opa|fala|bom dia|boa tarde|boa noite|e ai|entao|mas)",
    you=r"(?:voce|vc|tu)",
    sentence_openers=frozenset(
        "olha olhe nossa serio ah eh ih oh hum hein eita poxa puxa caramba entao mas bem bom tipo alias "
        "afinal enfim agora hoje ontem amanha depois antes segunda terca quarta quinta sexta sabado domingo "
        "beleza blz ok okay certo legal show sim nao claro obrigado obrigada valeu desculpa desculpe "
        "licenca opa cara mano porque pois qual quais quem que onde quando como quanto quantos quantas "
        "genial otimo perfeito verdade ne e ou ai la aqui ainda tambem assim".split()),
    # «Alguém falou com o Fulano?», «cadê Fulano?»
    not_a_call=(r"(?:[oa]|e|ou|em|[nd]?[ao]s|d[eao]|n[ao]|com|por|pel[ao]|pr[ao]|para|ao|que|quem|cade|foi"
                r"|era|sao|seu|sua|meu|minha)"),
    settles=_SETTLES,
    sad=_SAD,
    stop=_STOP,
    stop_when_told=_STOP_WHEN_TOLD,
    stop_alone=frozenset({"para", "pare", "chega", "silencio", "para com isso", "pare com isso"}),
    # «Para, por exemplo, instalar…» goes on.
    stop_alone_last=frozenset({"para"}),
    stop_only_first=_STOP_ONLY_FIRST,
    tells=_TELLS,
    stop_hint=_STOP_HINT,
    bot=frozenset({"robo", "robozinho", "bot"}),
    polite=("por favor", "pfv", "pf", "ei", "ai"),
    silence=("silencio", "silence"),
)
