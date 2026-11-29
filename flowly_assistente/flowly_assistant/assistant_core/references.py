"""Nomes ditos pela pessoa na criacao de equipes e tarefas: comparacao sem escolha arbitraria e grafia preservada.

Sem rede. Quem chama traz so o que a API ja autorizou (as equipes da pessoa, os membros da equipe escolhida); nada
aqui amplia essa lista.
"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable, List, Optional, Sequence, Tuple

from flowly_assistant.api_client import APIError
from flowly_assistant.command_parser import plain_words

Option = Tuple[str, str]  # (id, nome) devolvidos pela API

OPTIONS_SHOWN = 5
QUERY_SHOWN = 60  # so na mensagem de erro; o valor recusado nunca e gravado
SUGGESTION_RATIO = 0.6

# "a equipe Alfa", "na equipe Alfa", "Equipe Alfa" e "Alfa" falam da mesma equipe.
_LEADING_WORDS = frozenset({
    "a", "o", "na", "no", "da", "do", "de", "e", "para", "pra", "pro", "equipe", "time", "team", "chamada", "chamado",
    "usuario", "usuaria", "responsavel", "colaborador", "colaboradora", "pessoa", "membro",
})
_SMALL_WORDS = frozenset({"a", "o", "e", "da", "de", "do", "das", "dos", "para", "pra", "com"})
# Continuacao da frase depois do nome ("projeto web com urgência alta"): nunca faz parte do nome.
_TAIL_WORDS = frozenset({
    "com", "para", "pra", "ate", "por", "urgencia", "prioridade", "data", "entrega", "prazo", "descricao", "detalhe",
    "detalhes", "responsavel", "hoje", "amanha",
})


class FieldProblem(APIError):
    """Um campo precisa ser respondido de novo (nao e falha de rede, de permissao nem do servidor)."""

    def __init__(self, field: str, text: str) -> None:
        super().__init__(text)
        self.field = field


@dataclass(frozen=True)
class NameMatch:
    matches: List[Option]
    suggestions: List[Option]

    @property
    def identical(self) -> bool:
        """Mais de um candidato e o nome completo nao os diferencia."""
        return len(self.matches) > 1 and len({_plain(name) for _id, name in self.matches}) == 1


def _plain(name: str) -> str:
    return " ".join(str(name or "").lower().split())


def _core(words: Sequence[str]) -> List[str]:
    start = 0
    while start < len(words) and words[start] in _LEADING_WORDS:
        start += 1
    return list(words[start:]) or list(words)


def _sound(word: str) -> str:
    """Grafias que a fala nao distingue ("Alpha"/"Alfa", "Thiago"/"Tiago", "Luiz"/"Luis"); so para nome inteiro."""
    for source, target in (("ph", "f"), ("th", "t"), ("y", "i"), ("z", "s"), ("w", "v"), ("k", "c")):
        word = word.replace(source, target)
    return "".join(ch for i, ch in enumerate(word) if i == 0 or ch != word[i - 1])


def _starts_with_then_tail(query: List[str], name: List[str]) -> bool:
    return 0 < len(name) < len(query) and query[:len(name)] == name and query[len(name)] in _TAIL_WORDS


def match_name(query: str, options: Sequence[Option]) -> NameMatch:
    """Do criterio mais forte para o mais fraco; para no primeiro que encontrar alguem e devolve TODOS os dele.

    Um unico resultado e uma escolha; mais de um e ambiguidade, e quem chama pergunta de novo. Semelhanca de letras
    nunca escolhe: so vira sugestao.
    """
    wanted = _plain(query)
    words = plain_words(query)
    core = _core(words)
    significant = [w for w in core if w not in _SMALL_WORDS and (len(w) > 1 or w.isdigit())]
    sound = [_sound(w) for w in core]

    tests: List[Callable[[str, List[str]], bool]] = [
        lambda name, _words: _plain(name) == wanted,
        lambda _name, name_words: bool(words) and name_words == words,
        lambda _name, name_words: bool(core) and _core(name_words) == core,
        lambda _name, name_words: _starts_with_then_tail(core, _core(name_words)),
        lambda _name, name_words: bool(significant) and set(significant) <= set(name_words),
        lambda _name, name_words: bool(significant) and [_sound(w) for w in _core(name_words)] == sound,
    ]
    named = [(option, plain_words(option[1])) for option in options]
    for index, test in enumerate(tests):
        found = [(option, name_words) for option, name_words in named if test(option[1], name_words)]
        if index == 3 and found:  # "Projeto" e "Projeto Web" antes de "com ...": vale o nome mais completo
            longest = max(len(name_words) for _option, name_words in found)
            found = [item for item in found if len(item[1]) == longest]
        if found:
            return NameMatch([option for option, _words in found], [])

    target = " ".join(core)
    scored = []
    for option, name_words in named:
        ratio = SequenceMatcher(None, target, " ".join(_core(name_words))).ratio() if target else 0.0
        if ratio >= SUGGESTION_RATIO or set(significant) & set(name_words):
            scored.append((ratio, option))
    scored.sort(key=lambda item: item[0], reverse=True)
    return NameMatch([], [option for _ratio, option in scored])


def quoted_query(value: str) -> str:
    text = " ".join(str(value or "").split())
    return f'"{text if len(text) <= QUERY_SHOWN else text[:QUERY_SHOWN].rstrip() + "…"}"'


def quoted_names(options: Sequence[Option], last: str = "e") -> str:
    """Nomes para a mensagem, sem repetir e sem despejar a lista inteira."""
    names: List[str] = []
    for _id, name in options:
        if name not in names:
            names.append(name)
    shown = [f'"{name}"' for name in names[:OPTIONS_SHOWN]]
    if len(names) > OPTIONS_SHOWN:
        return ", ".join(shown) + f" e mais {len(names) - OPTIONS_SHOWN}"
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + f" {last} {shown[-1]}"


# --- Nome de equipe -----------------------------------------------------------------------------------------------

_NAME_SMALL_WORDS = frozenset({"da", "de", "do", "das", "dos", "e"})


def team_name(value: str) -> str:
    """Formatacao convencional ("marketing de produto" -> "Marketing de Produto") sem mexer na grafia informada.

    Palavra com maiuscula fica como veio ("TI", "API", "DevOps"); so as inteiramente minusculas ganham a inicial.
    Sigla dita e transcrita em minusculas ("ti") nao e adivinhada: vira "Ti", como qualquer palavra.
    """
    result: List[str] = []
    for index, word in enumerate(str(value or "").split()):
        if index > 0 and word.lower() in _NAME_SMALL_WORDS and (word == word.lower() or word == word.capitalize()) \
                and len(word) > 1:
            result.append(word.lower())
        elif index > 0 and word == "e":
            result.append(word)
        elif word == word.lower():
            result.append(word[:1].upper() + word[1:])
        else:
            result.append(word)
    return " ".join(result)


def stored_team_name(value: str) -> str:
    """Nome que a API grava hoje (formatarNomeEquipe, equipeController.js): reescreve as maiusculas.

    Usado so para o resumo dizer o que sera gravado. Se a API passar a preservar a grafia, basta remover.
    """
    words = str(value or "").lower().split()
    return " ".join(
        word if index > 0 and word in _NAME_SMALL_WORDS else word[:1].upper() + word[1:]
        for index, word in enumerate(words)
    )


def api_length(text: str) -> int:
    """Tamanho como a API conta (unidades UTF-16 do JavaScript), para o limite valer igual dos dois lados."""
    return len(str(text or "").encode("utf-16-le", "surrogatepass")) // 2


def single(match: NameMatch) -> Optional[Option]:
    return match.matches[0] if len(match.matches) == 1 else None
