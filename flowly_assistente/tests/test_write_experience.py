"""Experiencia das escritas do assistente (PR #71), sem afrouxar nenhuma protecao.

1. equipe e responsavel ambiguos nunca sao escolhidos; 2. resposta invalida repete so o campo; 3. resumo completo e
igual ao que e gravado; 4. datas no fuso de Sao Paulo; 5. grafia do nome da equipe; 6. protecoes preservadas.

A API do Flowly e simulada e a rede real e bloqueada: nenhum dado real e lido ou alterado.
"""

import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from test_command_safety import CONVERSATION_ID, TASKS, TEAM_ID, USERS_BY_TOKEN, AssistantFlowTestCase, FakeFlowlyAPI
from flowly_assistant import task_queries  # noqa: E402
from flowly_assistant.api_client import APIError  # noqa: E402
from flowly_assistant.assistant_core.message_agent import MessageAgent, spoken_summary  # noqa: E402
from flowly_assistant.assistant_core.references import match_name, stored_team_name, team_name  # noqa: E402
from flowly_assistant.command_parser import CommandParser  # noqa: E402

WEB, MOBILE, SUPORTE, API_TEAM = "a" * 24, "b" * 24, "c" * 24, "d" * 24
TEAMS = [{"_id": WEB, "nome": "Projeto Web"}, {"_id": MOBILE, "nome": "Projeto Mobile"},
         {"_id": SUPORTE, "nome": "Suporte"}]
SOUZA, LIMA, BRUNO, CARLA, CHEFE = "1" * 24, "2" * 24, "3" * 24, "4" * 24, "5" * 24


def person(person_id, name, tipo="user"):
    return {"_id": person_id, "nome": name, "tipo": tipo, "email": f"{person_id[:4]}@example.test"}


MEMBERS = {
    WEB: [person(SOUZA, "Ana Souza"), person(LIMA, "Ana Lima"), person(CHEFE, "Rita Chefe", "admin")],
    MOBILE: [person(BRUNO, "Bruno Alves"), person(CARLA, "Carla Dias")],
    SUPORTE: [person(CHEFE, "Rita Chefe", "admin")],
}
UP_TO_TEAM = ("criar tarefa", "Preparar demo", "Roteiro da equipe com prazo e entrega", "25/12/2026", "alta")


class ExperienceAPI(FakeFlowlyAPI):
    def __init__(self):
        super().__init__()
        self.teams, self.members = [dict(t) for t in TEAMS], {k: list(v) for k, v in MEMBERS.items()}
        self.fail = {}  # trecho final do caminho -> APIError (um uso)

    def __call__(self, client, method, path, **kwargs):
        for suffix in list(self.fail):
            if method == "GET" and path.endswith(suffix):
                self.calls.append((method, path, None))
                raise self.fail.pop(suffix)
        if method == "GET" and path == "/equipes/minhas":
            self.calls.append((method, path, None))
            return self.teams
        if method == "GET" and path.endswith("/membros"):
            self.calls.append((method, path, None))
            return self.members.get(path.split("/")[2], [])
        return super().__call__(client, method, path, **kwargs)


class ExperienceTestCase(AssistantFlowTestCase):
    token = "token-admin"

    def setUp(self):
        with patch("test_command_safety.FakeFlowlyAPI", ExperienceAPI):
            super().setUp()

    def say(self, *contents):
        for content in contents:
            payload, status = self.send(self.token, content)
        return payload, status

    def up_to_team(self):
        payload, _status = self.say(*UP_TO_TEAM)
        self.assertEqual(payload["conversation"]["next_param"], "equipe", payload["reply_text"])

    def up_to_assignee(self, team="Projeto Web"):
        self.up_to_team()
        payload, _status = self.say(team)
        self.assertEqual(payload["conversation"]["next_param"], "user", payload["reply_text"])

    def assert_asks(self, answer, field, *texts):
        payload, status = answer
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"])  # a conversa por voz so continua com ok
        self.assertFalse(payload["action_executed"])
        self.assertEqual(payload["conversation"]["status"], "awaiting_params", payload["reply_text"])
        self.assertEqual(payload["conversation"]["next_param"], field)
        for text in texts:
            self.assertIn(text, payload["reply_text"])
        state = self.pending(self.token)
        self.assertEqual(state["missing"][0], field)
        self.assertNotIn(field, state["params"])
        self.assertEqual(set(state), {"command_key", "params", "missing"})  # mesmo contrato do contexto
        self.assertEqual(self.ops.ops, [])
        self.assert_no_writes()
        return payload

    def assert_kept(self, **expected):
        params = self.pending(self.token)["params"]
        base = {"nome": "Preparar demo", "descricao": "Roteiro da equipe com prazo e entrega",
                "dataEntrega": "2026-12-25", "urgencia": "alta"}
        self.assertEqual({k: v for k, v in params.items() if v}, {**base, **expected})

    def assert_summary(self, answer, *texts):
        payload, status = answer
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["conversation"]["status"], "awaiting_confirmation", payload["reply_text"])
        for text in texts:
            self.assertIn(text, payload["reply_text"])
        self.assertEqual(payload["conversation"]["summary"], self.ops.ops[-1]["summary"])
        self.assert_no_writes()
        return payload


class MatchNameTests(unittest.TestCase):
    OPTIONS = [(WEB, "Projeto Web"), (MOBILE, "Projeto Mobile"), (SUPORTE, "Suporte Técnico")]

    def names(self, query, options=None):
        return [name for _id, name in match_name(query, options or self.OPTIONS).matches]

    def test_criteria_from_strongest_to_weakest(self):
        for query, expected in (
            ("Projeto Web", ["Projeto Web"]), ("projeto  WEB", ["Projeto Web"]),
            ("a equipe projeto web", ["Projeto Web"]), ("na equipe Projeto Mobile", ["Projeto Mobile"]),
            ("suporte tecnico", ["Suporte Técnico"]), ("suporte", ["Suporte Técnico"]), ("web", ["Projeto Web"]),
            ("projeto web com urgência alta", ["Projeto Web"]), ("projeto", ["Projeto Web", "Projeto Mobile"]),
            ("Projeto Desktop", []), ("Projeto Webinar", []), ("", []), ("?", []),
        ):
            with self.subTest(query=query):
                self.assertEqual(self.names(query), expected)

    def test_exact_match_wins_over_longer_names(self):
        options = [(WEB, "Projeto"), (MOBILE, "Projeto Web"), (SUPORTE, "Equipe A"), (API_TEAM, "Equipe Ágil")]
        self.assertEqual(self.names("projeto", options), ["Projeto"])
        self.assertEqual(self.names("Projeto Web", options), ["Projeto Web"])
        self.assertEqual(self.names("projeto web com prazo amanhã", options), ["Projeto Web"])
        self.assertEqual(self.names("equipe a", options), ["Equipe A"])
        self.assertEqual(self.names("Projeto Mobile", options), [])  # "Projeto" nao e "Projeto Mobile"

    def test_accents_distinguish_only_when_spoken(self):
        options = [(WEB, "Gestão"), (MOBILE, "Gestao")]
        self.assertEqual(self.names("gestão", options), ["Gestão"])
        self.assertEqual(self.names("gestao", options), ["Gestao"])

    def test_letters_alike_never_choose(self):
        people = [(SOUZA, "Ana Souza"), (LIMA, "Mariana Lima")]
        for query in ("Joana", "Joana Souza", "Anna Maria", "Mari"):
            with self.subTest(query=query):
                self.assertEqual(self.names(query, people), [])
        self.assertEqual(match_name("Joana Souza", people).suggestions[0], (SOUZA, "Ana Souza"))

    def test_same_sound_of_the_whole_name_is_enough_only_when_unique(self):
        self.assertEqual(self.names("equipe alpha", [(WEB, "Equipe Alfa"), (MOBILE, "Equipe Beta")]), ["Equipe Alfa"])
        self.assertEqual(self.names("Thiago Sousa", [(SOUZA, "Tiago Souza")]), ["Tiago Souza"])
        self.assertEqual(len(self.names("Luis", [(SOUZA, "Luiz"), (LIMA, "Luyz")])), 2)
        self.assertEqual(self.names("Luis", [(SOUZA, "Luiz Silva")]), [])  # som parecido de parte do nome: sugestao

    def test_symbols_are_not_lost_in_the_exact_match(self):
        options = [(WEB, "Time C++"), (MOBILE, "Time C#")]
        self.assertEqual(self.names("time c#", options), ["Time C#"])
        self.assertEqual(len(self.names("time c", options)), 2)


class AmbiguityTests(ExperienceTestCase):
    """Melhoria 1."""

    def test_ambiguous_team_lists_the_options_and_keeps_the_rest(self):
        self.up_to_team()
        payload = self.assert_asks(self.say("Projeto"), "equipe", '"Projeto Web" e "Projeto Mobile"', "Nada foi alterado")
        self.assertNotIn("Suporte", payload["reply_text"])
        self.assert_kept()
        self.say("Projeto Mobile")
        self.assert_kept(equipe="Projeto Mobile")
        self.assert_summary(self.say("Bruno Alves"), 'na equipe "Projeto Mobile"', "responsável: Bruno Alves")
        self.assertEqual(self.ops.ops[-1]["params"]["equipe"], MOBILE)

    def test_ambiguous_assignee_lists_the_options_and_keeps_the_rest(self):
        self.up_to_assignee()
        payload = self.assert_asks(self.say("Ana"), "user", '"Ana Souza" e "Ana Lima"')
        self.assertNotIn("Rita", payload["reply_text"])
        self.assertNotIn("@", payload["reply_text"])
        self.assertNotIn(SOUZA, json.dumps(payload))
        self.assert_kept(equipe="Projeto Web")
        self.assert_summary(self.say("Ana Lima"), "responsável: Ana Lima")
        self.assertEqual(self.ops.ops[-1]["params"]["user"], LIMA)

    def test_unique_partial_name_is_resolved_and_shown_in_full(self):
        self.up_to_assignee("web")
        self.assert_summary(self.say("Souza"), 'na equipe "Projeto Web"', "responsável: Ana Souza")

    def test_identical_names_are_never_chosen(self):
        self.api.teams.append({"_id": API_TEAM, "nome": "projeto web"})
        self.up_to_team()
        self.assert_asks(self.say("Projeto Web"), "equipe", "não consigo distinguir", "não escolhi nenhuma")
        self.say("Projeto Mobile")
        self.api.members[MOBILE].append(person("6" * 24, "Bruno Alves"))
        self.assert_asks(self.say("Bruno Alves"), "user", "não consigo distinguir", "não escolhi nenhuma")
        self.assert_summary(self.say("não"), "sem responsável")

    def test_administrator_is_never_an_assignee(self):
        for answer, text in (("Rita Chefe", "não pode ser responsável"), ("rita", "não pode ser responsável"),
                             ("para mim", "Administradores não podem"), ("eu", "Administradores não podem")):
            with self.subTest(answer=answer):
                self.up_to_assignee()
                self.assert_asks(self.say(answer), "user", text)
                self.say("cancelar")
        self.assert_no_writes()

    def test_admin_with_the_exact_name_does_not_become_a_similar_collaborator(self):
        self.api.members[WEB] = [person(CHEFE, "Ana", "admin"), person(LIMA, "Ana Lima")]
        self.up_to_assignee()
        self.assert_asks(self.say("Ana"), "user", "não pode ser responsável")

    def test_member_without_a_known_profile_is_not_eligible(self):
        for tipo in (None, "", "gestor"):
            with self.subTest(tipo=tipo):
                self.api.members[WEB] = [person(SOUZA, "Ana Souza", tipo), person(LIMA, "Ana Lima")]
                self.up_to_assignee()
                self.assert_asks(self.say("Ana Souza"), "user", "não pode ser responsável")
                self.say("cancelar")

    def test_assignee_is_searched_only_in_the_selected_team(self):
        self.up_to_assignee()
        payload = self.assert_asks(self.say("Bruno Alves"), "user", "Não encontrei")
        self.assertNotIn('"Carla', payload["reply_text"])
        paths = [path for _method, path, _body in self.api.calls]
        self.assertFalse([p for p in paths if p.startswith("/users") and p != "/users/me"], paths)
        self.assertFalse([p for p in paths if MOBILE in p], paths)

    def test_team_without_eligible_collaborators_allows_only_no_assignee(self):
        self.up_to_assignee("Suporte")
        self.assert_asks(self.say("Rita Chefe"), "user", "não tem colaboradores")
        self.assert_summary(self.say("não"), "sem responsável")

    def test_ids_and_labels_from_the_client_prove_nothing(self):
        base = {"nome": "Preparar demo", "descricao": "Roteiro", "dataEntrega": "2026-12-25", "urgencia": "alta"}
        for extra, field in (
            ({"equipe": "e" * 24, "user": "__none__", "_team_label": "Projeto Web"}, "equipe"),  # equipe alheia
            ({"equipe": WEB, "user": BRUNO, "_user_label": "Ana Lima"}, "user"),  # de outra equipe
            ({"equipe": WEB, "user": CHEFE}, "user"),  # administradora
            ({"equipe": WEB, "user": "9" * 24}, "user"),
        ):
            with self.subTest(extra=extra):
                payload, status = self.frontend_send(self.token, {
                    "conversationId": CONVERSATION_ID, "content": "criar tarefa", "channelId": "voice-assistant",
                    "params": {**base, **extra}})
                self.assert_asks((payload, status), field)
                self.say("cancelar")
        payload, status = self.frontend_send(self.token, {
            "conversationId": CONVERSATION_ID, "content": "criar tarefa", "channelId": "voice-assistant",
            "params": {**base, "equipe": WEB, "user": LIMA, "_team_label": "Falsa", "_user_label": "Falsa"}})
        self.assert_summary((payload, status), 'na equipe "Projeto Web"', "responsável: Ana Lima")
        self.assertNotIn("Falsa", payload["reply_text"])

    def test_spoken_label_distinguishes_teams(self):
        self.api.teams = [{"_id": WEB, "nome": "Equipe Web"}, {"_id": MOBILE, "nome": "Time Web"}]
        self.up_to_team()
        self.assert_asks(self.say("Web"), "equipe", '"Equipe Web" e "Time Web"')
        self.say("Time Web")
        self.assert_kept(equipe="Time Web")

    def test_long_option_lists_are_summarized(self):
        self.api.teams = [{"_id": f"{i:024x}", "nome": f"Projeto {i}"} for i in range(1, 13)]
        self.up_to_team()
        self.assert_asks(self.say("Projeto"), "equipe", '"Projeto 5" e mais 7')

    def test_ambiguous_team_in_the_first_phrase_is_asked_before_the_rest(self):
        self.assert_asks(self.say("criar tarefa Preparar demo na equipe Projeto"), "equipe",
                         '"Projeto Web" e "Projeto Mobile"')
        payload, _status = self.say("Projeto Web")
        self.assertEqual(payload["conversation"]["next_param"], "descricao")
        self.assertEqual(self.pending(self.token)["params"]["equipe"], "Projeto Web")

    def test_due_date_in_the_first_phrase_is_not_taken_as_a_person(self):
        payload, _status = self.say("criar tarefa Preparar demo para amanhã")
        self.assertEqual(payload["conversation"]["next_param"], "descricao", payload["reply_text"])
        self.assertNotIn("user", self.pending(self.token)["params"])


class RecoveryTests(ExperienceTestCase):
    """Melhoria 2."""

    def test_unknown_team_then_a_valid_answer(self):
        self.up_to_team()
        for answer in ("Financeiro Zeta", "Projeto Desktop", "eu", "para mim"):
            with self.subTest(answer=answer):
                self.assert_asks(self.say(answer), "equipe")
                self.assert_kept()
        self.assert_asks(self.say("para mim"), "equipe", "Não entendi qual equipe")
        payload, _status = self.say("Projeto Web")
        self.assertEqual(payload["conversation"]["next_param"], "user")
        self.assert_summary(self.say("Ana Souza"), 'criar a tarefa "Preparar demo"')
        payload, _status = self.say("confirmar")
        self.assertTrue(payload["action_executed"], payload)
        self.assertEqual(len(self.api.writes()), 1)

    def test_unknown_assignee_then_a_valid_answer(self):
        self.up_to_assignee()
        for answer in ("Zzyx Qwk", "Joana", "sim"):
            with self.subTest(answer=answer):
                payload = self.assert_asks(self.say(answer), "user")
                self.assertNotIn("já estava completo", payload["reply_text"])
                self.assert_kept(equipe="Projeto Web")
        self.assert_summary(self.say("Ana Lima"), "responsável: Ana Lima")

    def test_invalid_dates_are_asked_again_immediately(self):
        self.say(*UP_TO_TEAM[:3])
        for answer in ("sexta-feira", "31/02/2026", "5/12/20266", "25/12/202", "2026-02-30", "depois de amanhã", "32/13"):
            with self.subTest(answer=answer):
                self.assert_asks(self.say(answer), "dataEntrega", "Não entendi a data de entrega")
        payload, _status = self.say("25/12/2026")
        self.assertEqual(payload["conversation"]["next_param"], "urgencia")
        self.assertEqual(self.pending(self.token)["params"]["dataEntrega"], "2026-12-25")

    def test_texts_over_the_limit_are_asked_again_without_losing_the_rest(self):
        self.say("criar tarefa")
        self.assert_asks(self.say("n" * 121), "nome", "o limite é 120")
        self.say("Preparar demo")
        self.assert_asks(self.say("d" * 2001), "descricao", "o limite é 2000")
        self.assert_asks(self.say("😀" * 1001), "descricao", "o limite é 2000")  # a API conta UTF-16
        payload, _status = self.say("d" * 2000)
        self.assertEqual(payload["conversation"]["next_param"], "dataEntrega")

    def test_confirmation_words_never_become_a_value(self):
        self.up_to_team()
        self.say("Financeiro Zeta")
        for answer in ("confirmar", "Confirmo.", "sim, confirmar"):
            with self.subTest(answer=answer):
                self.assert_asks(self.say(answer), "equipe", "Ainda não há nada para confirmar")
                self.assert_kept()

    def test_cancel_at_any_step_including_after_a_correction(self):
        corrections = {
            "nome": ("criar tarefa", "n" * 121),
            "dataEntrega": UP_TO_TEAM[:3] + ("sexta-feira",),
            "urgencia": UP_TO_TEAM[:4] + ("talvez",),
            "equipe": UP_TO_TEAM + ("Projeto",),
            "user": UP_TO_TEAM + ("Projeto Web", "Ana"),
        }
        for field, steps in corrections.items():
            with self.subTest(field=field):
                self.assert_asks(self.say(*steps), field)
                payload, _status = self.say("cancelar")
                self.assertEqual(payload["conversation"]["status"], "cancelled")
                self.assertIsNone(self.pending(self.token))
                payload, _status = self.say("confirmar")
                self.assertFalse(payload["action_executed"])
        # Corrigido, com o resumo na tela: cancelar tambem encerra e "confirmar" depois nao executa.
        self.up_to_team()
        self.say("Projeto", "Projeto Web", "Ana")
        self.assert_summary(self.say("Ana Souza"))
        payload, _status = self.say("cancelar")
        self.assertEqual(payload["conversation"]["status"], "cancelled")
        self.say("confirmar")
        self.assert_no_writes()

    def test_changing_the_team_drops_the_previous_assignee(self):
        # A equipe deixa de valer depois da resposta (removida, por exemplo): o responsavel dela nao acompanha.
        self.up_to_assignee()
        self.api.teams = [t for t in self.api.teams if t["_id"] != WEB]
        self.assert_asks(self.say("Ana Souza"), "equipe", "Não encontrei a equipe")
        self.assert_kept()
        payload, _status = self.say("Projeto Mobile")
        self.assertEqual(payload["conversation"]["next_param"], "user")
        self.assert_kept(equipe="Projeto Mobile")
        self.assert_asks(self.say("Ana Souza"), "user", "Não encontrei")
        self.assert_summary(self.say("Carla Dias"), "Projeto Mobile", "Carla Dias")

    def test_assignee_in_the_request_is_not_carried_to_another_team(self):
        payload, status = self.frontend_send(self.token, {
            "conversationId": CONVERSATION_ID, "content": "criar tarefa", "channelId": "voice-assistant",
            "params": {"nome": "Preparar demo", "descricao": "Roteiro da equipe com prazo e entrega",
                       "dataEntrega": "2026-12-25", "urgencia": "alta", "equipe": "Projeto", "user": SOUZA}})
        self.assert_asks((payload, status), "equipe")
        self.assert_kept()
        payload, _status = self.say("Projeto Mobile")
        self.assertEqual(payload["conversation"]["next_param"], "user")

    def test_no_assignee_survives_a_team_correction(self):
        payload, status = self.frontend_send(self.token, {
            "conversationId": CONVERSATION_ID, "content": "criar tarefa", "channelId": "voice-assistant",
            "params": {"nome": "Preparar demo", "descricao": "Roteiro", "dataEntrega": "2026-12-25", "urgencia": "alta",
                       "equipe": "Projeto", "user": "__none__"}})
        self.assert_asks((payload, status), "equipe")
        self.assert_summary(self.say("Projeto Mobile"), "responsável: sem responsável")

    FAILURES = (
        (dict(kind="timeout"), 503, "service_unavailable"),
        (dict(kind="network"), 503, "service_unavailable"),
        (dict(kind="http", status_code=500), 503, "service_unavailable"),
        (dict(kind="http", status_code=503), 503, "service_unavailable"),
        (dict(kind="invalid_response"), 503, "service_unavailable"),
        (dict(kind="http", status_code=401), 401, "unauthorized"),
        (dict(kind="http", status_code=403), 403, "forbidden"),
    )

    def test_service_failures_are_not_reported_as_wrong_answers(self):
        for route, steps, answer, field in (
            ("/equipes/minhas", UP_TO_TEAM, "Projeto Web", "equipe"),
            ("/membros", UP_TO_TEAM + ("Projeto Web",), "Ana Souza", "user"),
        ):
            for failure, http, error in self.FAILURES:
                with self.subTest(route=route, failure=failure):
                    self.say(*steps)
                    self.api.fail[route] = APIError("HTTP 500 em GET /equipes: detalhe interno", **failure)
                    payload, status = self.say(answer)
                    self.assertEqual((status, payload["error"], payload["ok"]), (http, error, False), payload)
                    text = payload["reply_text"]
                    self.assertIn("Nada foi alterado", text)
                    for wrong in ("Não encontrei", "detalhe interno", "HTTP", "/equipes"):
                        self.assertNotIn(wrong, json.dumps(payload, ensure_ascii=False))
                    if error == "forbidden":
                        self.assertEqual(payload["conversation"]["status"], "cancelled")
                        self.assertIsNone(self.pending(self.token))
                        continue
                    # A resposta nao foi aceita nem recusada: a mesma pergunta continua aberta, com o resto guardado.
                    self.assertEqual(payload["conversation"]["next_param"], field)
                    self.assertNotIn(field, self.pending(self.token)["params"])
                    payload, _status = self.say(answer)
                    self.assertTrue(payload["ok"], payload)
                    self.say("cancelar")
        self.assert_no_writes()

    def test_malformed_lists_are_a_service_failure(self):
        self.up_to_team()
        for broken in (None, {"equipes": []}, "erro"):
            with self.subTest(broken=broken):
                with patch.object(self.api, "teams", broken):
                    payload, status = self.say("Projeto Web")
                self.assertEqual((status, payload["error"]), (503, "service_unavailable"), payload)

    def test_unknown_profile_keeps_the_question_open(self):
        self.up_to_assignee()
        with patch("flowly_assistant.assistant_core.rest_assistant.RestAssistant._detect_user_type", return_value=None):
            payload, status = self.say("Ana Souza")
        self.assertEqual((status, payload["error"]), (403, "user_type_unknown"))
        self.assertEqual(payload["conversation"]["next_param"], "user")
        self.assert_summary(self.say("Ana Souza"))

    def test_the_outcome_of_the_shared_confirmation_is_not_overwritten(self):
        self.up_to_assignee()
        self.ops.fail_before["create"] = APIError("x", kind="http", status_code=403)
        payload, status = self.say("Ana Souza")
        self.assertEqual((status, payload["conversation"]["status"]), (503, "unavailable"))
        self.assertIsNone(self.pending(self.token))
        payload, _status = self.say("Ana Souza")
        self.assertNotIn("já estava completo", payload["reply_text"])
        self.assert_no_writes()

    def test_other_writes_also_recover_the_wrong_reference(self):
        self.token = "token-user"
        self.say("adicionar comentário")
        payload, _status = self.say("Tarefa que ninguém criou", "revisar o texto")
        self.assertEqual(payload["conversation"]["next_param"], "task_id", payload)
        self.assertEqual(self.pending(self.token)["params"], {"texto": "revisar o texto"})
        payload, _status = self.say("Relatório final")
        self.assertEqual(payload["conversation"]["status"], "awaiting_confirmation", payload["reply_text"])
        self.say("confirmar")
        self.assertEqual(self.api.writes(),
                         [("POST", f"/tarefas/{TASKS[0]['_id']}/comentarios", {"texto": "revisar o texto"})])


class SummaryTests(ExperienceTestCase):
    """Melhoria 3."""

    def create(self, description, name="Preparar demo", assignee="Ana Souza"):
        self.say("criar tarefa", name, description, "25/12/2026", "alta", "Projeto Web")
        return self.say(assignee)

    def test_summary_shows_everything_that_is_persisted(self):
        description = 'Revisar a equipe, o prazo e a entrega: "API" do João'
        payload = self.assert_summary(
            self.create(description), 'criar a tarefa "Preparar demo"', f'com a descrição "{description}"',
            'na equipe "Projeto Web"', "com entrega em 25/12/2026", "urgência alta", "responsável: Ana Souza")
        op = self.ops.ops[-1]
        self.assertEqual(payload["conversation"]["operation_id"], op["operationId"])
        self.assertEqual(op["params"], {"nome": "Preparar demo", "descricao": description, "dataEntrega": "2026-12-25",
                                        "urgencia": "alta", "equipe": WEB, "user": SOUZA})
        payload, _status = self.say("confirmar")
        self.assertEqual(self.api.writes(), [("POST", "/tarefas", {
            "descricao": "Preparar demo", "detalhes": description, "equipe": WEB, "dataEntrega": "2026-12-25",
            "urgencia": "alta", "user": SOUZA})])
        self.assertEqual(self.api.keys, [op["idempotencyKey"]])
        self.assertIn(description, payload["reply_text"])

    def test_dictated_description_is_not_cut_at_a_field_word(self):
        for description in ("Definir a equipe responsável", "Combinar prazo com o cliente", "Data da entrega final",
                            "Time de suporte e urgência do chamado"):
            with self.subTest(description=description):
                self.assert_summary(self.create(description), f'"{description}"')
                self.assertEqual(self.ops.ops[-1]["params"]["descricao"], description)
                self.say("cancelar")

    def test_no_assignee_is_explicit(self):
        self.assert_summary(self.create("Roteiro", assignee="não"), "responsável: sem responsável")

    def test_longest_accepted_values_fit_and_are_never_truncated(self):
        description = ("palavra " * 250).strip()[:2000]
        payload = self.assert_summary(self.create(description, name="n" * 120), description)
        self.assertEqual(self.ops.ops[-1]["params"]["descricao"], description)
        self.assertIn(description, payload["conversation"]["summary"])
        # A fala abrevia so a descricao longa e diz que abreviou; tela e operacao trazem tudo.
        spoken = payload["tts"]["text"]
        self.assertIn(f"descrição longa, de {len(description)} caracteres", spoken)
        self.assertIn("completa no resumo da tela", spoken)
        self.assertLess(len(spoken), 800)
        for part in ("Projeto Web", "25/12/2026", "urgência alta", "Ana Souza", 'diga "confirmar"'):
            self.assertIn(part, spoken)
        payload, _status = self.say("confirmar")
        self.assertIn(description, payload["reply_text"])
        self.assertLess(len(payload["tts"]["text"]), 800)
        self.assertEqual(self.api.writes()[0][2]["detalhes"], description)

    def test_short_descriptions_are_spoken_in_full(self):
        payload = self.assert_summary(self.create("Roteiro curto"))
        self.assertEqual(payload["tts"]["text"], payload["reply_text"])
        self.assertEqual(spoken_summary("qualquer outro texto"), "qualquer outro texto")

    def test_summary_is_built_from_the_immutable_params(self):
        self.create("Roteiro")
        op = self.ops.ops[-1]
        agent = MessageAgent(token=self.token, body={})
        labels = {"_team_label": "Projeto Web", "_user_label": "Ana Souza"}
        self.assertEqual(op["summary"], agent._write_summary("create_task", {**op["params"], **labels}))

    def test_incomplete_summary_is_never_presented(self):
        cases = {
            "sem descricao": lambda text: text.replace("Roteiro", "R…"),
            "outra equipe": lambda text: text.replace("Projeto Web", "Projeto Mobile"),
            "outro responsavel": lambda text: text.replace("Ana Souza", "Ana Lima"),
            "outra data": lambda text: text.replace("25/12/2026", "26/12/2026"),
            "outra urgencia": lambda text: text.replace("alta", "baixa"),
            "outro nome": lambda text: text.replace("Preparar demo", "Outra"),
        }
        original = MessageAgent._write_summary
        for label, change in cases.items():
            with self.subTest(label):
                with patch.object(MessageAgent, "_write_summary",
                                  lambda agent, key, params: change(original(agent, key, params))):
                    payload, _status = self.create("Roteiro")
                self.assertFalse(payload["ok"])
                self.assertEqual(self.ops.ops, [])
                self.assertIsNone(self.pending(self.token))
        self.assert_no_writes()

    def test_operation_that_differs_from_the_summary_is_not_presented(self):
        original = self.ops.create
        changes = (
            lambda op: {**op, "summary": "criar outra coisa"},
            lambda op: {**op, "paramsFingerprint": "0" * 64},
            lambda op: {k: v for k, v in op.items() if k != "paramsFingerprint"},
        )
        for change in changes:
            with self.subTest(change=change):
                with patch.object(self.ops, "create", lambda *args: change(original(*args))):
                    payload, status = self.create("Roteiro")
                self.assertEqual((status, payload["error"]), (409, "confirmation_mismatch"), payload)
                self.assertNotIn("operation_id", payload["conversation"])
                self.ops.ops.clear()
        self.assert_no_writes()


class TimezoneTests(ExperienceTestCase):
    """Melhoria 4."""

    def date_of(self, answer, utc):
        with patch.object(task_queries, "_now", lambda: datetime(*utc, tzinfo=timezone.utc)):
            return MessageAgent(token=self.token, body={})._normalize_due_date(answer)

    def test_relative_and_explicit_dates_use_the_day_in_sao_paulo(self):
        for utc, answer, expected in (
            # 21h a meia-noite no Brasil: ja e o dia seguinte em UTC.
            ((2026, 11, 29, 0, 0), "hoje", "2026-11-28"), ((2026, 11, 29, 2, 59), "hoje", "2026-11-28"),
            ((2026, 11, 29, 3, 0), "hoje", "2026-11-29"), ((2026, 11, 29, 0, 30), "amanhã", "2026-11-29"),
            ((2026, 11, 29, 0, 30), "amanha", "2026-11-29"), ((2026, 11, 29, 0, 30), "Para hoje.", "2026-11-28"),
            ((2026, 11, 29, 0, 30), "para amanhã", "2026-11-29"),
            ((2026, 11, 29, 0, 30), "semana que vem", "2026-12-05"),
            ((2026, 11, 29, 15, 0), "semana que vem", "2026-12-06"), ((2026, 11, 29, 15, 0), "próxima semana", "2026-12-06"),
            # Virada de mes e de ano.
            ((2026, 12, 1, 1, 0), "hoje", "2026-11-30"), ((2026, 12, 1, 1, 0), "amanhã", "2026-12-01"),
            ((2027, 1, 1, 1, 0), "hoje", "2026-12-31"), ((2027, 1, 1, 1, 0), "amanhã", "2027-01-01"),
            ((2027, 1, 1, 1, 0), "25/12", "2026-12-25"), ((2027, 1, 1, 4, 0), "25/12", "2027-12-25"),
            ((2027, 1, 1, 1, 0), "semana que vem", "2027-01-07"), ((2028, 2, 29, 1, 0), "amanhã", "2028-02-29"),
            # Explicitas: nao dependem do relogio; data passada continua aceita (regra de negocio inalterada).
            ((2027, 1, 1, 1, 0), "25/06/2026", "2026-06-25"), ((2026, 11, 29, 0, 30), "5/6/27", "2027-06-05"),
            ((2026, 11, 29, 0, 30), "dia 25/12/2026.", "2026-12-25"), ((2026, 11, 29, 0, 30), "25-12-2026", "2026-12-25"),
            # ISO nunca vira dia/mes trocado.
            ((2026, 11, 29, 0, 30), "2026-05-06.", "2026-05-06"), ((2026, 11, 29, 0, 30), "2026-12-01", "2026-12-01"),
        ):
            with self.subTest(utc=utc, answer=answer):
                self.assertEqual(self.date_of(answer, utc), expected)

    def test_the_configured_timezone_is_respected(self):
        with patch.dict(os.environ, {"FLOWLY_TIMEZONE": "UTC"}):
            self.assertEqual(self.date_of("hoje", (2026, 11, 29, 0, 30)), "2026-11-29")

    def test_the_same_day_reaches_the_summary_and_the_api_at_night(self):
        with patch.object(task_queries, "_now", lambda: datetime(2026, 12, 1, 1, 30, tzinfo=timezone.utc)):
            self.say("criar tarefa", "Preparar demo", "Roteiro", "hoje", "alta", "Projeto Web")
            self.assert_summary(self.say("não"), "com entrega em 30/11/2026")
            self.say("confirmar")
        self.assertEqual(self.api.writes()[0][2]["dataEntrega"], "2026-11-30")


class TeamNameTests(ExperienceTestCase):
    """Melhoria 5."""

    NAMES = {
        "Gestão de TI": "Gestão de TI", "Projeto API": "Projeto API", "QA": "QA", "DevOps": "DevOps",
        "Comunicação e Integração": "Comunicação e Integração", "marketing": "Marketing",
        "marketing de produto": "Marketing de Produto", "gestão de ti": "Gestão de Ti",  # sigla nao e inventada
        "Projeto Dos Sonhos": "Projeto dos Sonhos", "iOS": "iOS", "  Projeto   API  ": "Projeto API",
        "pós-venda": "Pós-venda", "Projeto E": "Projeto E", "ação e reação": "Ação e Reação", "Da Vinci": "Da Vinci",
    }

    def test_formatting_keeps_the_identity_of_the_name(self):
        for given, expected in self.NAMES.items():
            with self.subTest(given=given):
                self.assertEqual(team_name(given), expected)
                self.assertEqual(team_name(expected), expected)

    def test_parser_keeps_the_spelling_of_the_first_phrase(self):
        parser = CommandParser(threshold=78)
        for phrase, expected in (
            ("criar equipe Gestão de TI", "Gestão de TI"), ("Criar Equipe Projeto API", "Projeto API"),
            ("criar equipe QA", "QA"), ("criar equipe DevOps", "DevOps"), ("criar equipe chamada DevOps", "DevOps"),
            ("criar  equipe  Comunicação", "Comunicação"), ("criar equipe marketing", "marketing"),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(parser.match(phrase).params["nome"], expected)
        self.assertNotIn("nome", parser.match("criar equipe qa").params)  # minusculas curtas: continua perguntando

    def test_guided_and_single_phrase_send_the_same_name(self):
        for name in ("Gestão de TI", "Projeto API", "QA", "DevOps", "Comunicação"):
            for steps in (("criar equipe", name), (f"criar equipe {name}",)):
                with self.subTest(steps=steps):
                    self.api.calls.clear()
                    self.assert_summary(self.say(*steps), f'criar a equipe "{name}"')
                    self.say("confirmar")
                    self.assertEqual(self.api.writes(), [("POST", "/equipes", {"nome": name, "membros": []})])
                    self.api.calls.clear()

    def test_summary_discloses_the_name_the_api_will_store(self):
        # Limitacao da API publicada (formatarNomeEquipe): reescreve as maiusculas. O resumo nao pode esconder isso.
        for name, stored in (("Gestão de TI", "Gestão de Ti"), ("DevOps", "Devops"), ("QA", "Qa")):
            with self.subTest(name=name):
                self.assertEqual(stored_team_name(name), stored)
                self.assert_summary(self.say(f"criar equipe {name}"), f'o Flowly grava o nome como "{stored}"')
                self.say("cancelar")
        payload = self.assert_summary(self.say("criar equipe Comunicação"))
        self.assertNotIn("o Flowly grava", payload["reply_text"])


class ProtectionTests(ExperienceTestCase):
    """As protecoes existentes continuam valendo nos fluxos novos."""

    def test_repeated_confirmation_never_duplicates(self):
        self.up_to_team()
        self.say("Projeto", "Projeto Web", "Ana", "Ana Lima")
        payload, _status = self.say("confirmar")
        self.assertTrue(payload["action_executed"])
        for _ in range(3):
            payload, _status = self.say("confirmar")
            self.assertFalse(payload["action_executed"])
        self.assertEqual(len(self.api.writes()), 1)
        self.assertEqual(len(set(self.api.keys)), 1)

    def test_collaborator_creates_neither_team_nor_task(self):
        self.token = "token-user"
        base = {"nome": "X demo", "descricao": "Y", "dataEntrega": "2026-12-25", "urgencia": "alta",
                "equipe": "Projeto Web", "user": "Ana Souza"}
        for content, params in (("criar equipe Marketing", {}), ("criar tarefa", base)):
            with self.subTest(content=content):
                payload, status = self.frontend_send(self.token, {
                    "conversationId": CONVERSATION_ID, "content": content, "channelId": "voice-assistant", "params": params})
                self.assertEqual((status, payload["error"]), (403, "forbidden"), payload)
        # Fluxo guiado: recusado no preparo, sem consultar membros nem mostrar equipes, e encerrado.
        self.api.calls.clear()
        payload, status = self.say(*UP_TO_TEAM, "Projeto", "Ana")
        self.assertEqual((status, payload["error"]), (403, "forbidden"), payload)
        self.assertEqual(payload["conversation"]["status"], "cancelled")
        self.assertNotIn("Projeto Web", payload["reply_text"])
        self.assertFalse([p for _m, p, _b in self.api.calls if p.endswith("/membros")])
        self.assertIsNone(self.pending(self.token))
        self.assertEqual(self.ops.ops, [])
        self.assert_no_writes()

    def test_deletion_stays_blocked_even_during_a_correction(self):
        payload, _status = self.say("excluir tarefa relatório final")
        self.assertEqual(payload["error"], "command_disabled")
        self.up_to_team()
        self.say("Projeto", "excluir tarefa relatório final")
        self.say("confirmar")
        self.assert_no_writes()

    def test_kill_switch_stops_a_correction_in_progress(self):
        self.up_to_team()
        self.say("Projeto")
        for value in ("false", "", "nao"):
            with self.subTest(value=value), patch.dict(os.environ, {"FLOWLY_ASSISTANT_WRITES_ENABLED": value}):
                payload, status = self.say("Projeto Web")
                if payload.get("error"):
                    self.assertEqual((status, payload["error"]), (403, "assistant_writes_disabled"))
                self.assertEqual(self.ops.ops, [])
        self.assert_no_writes()

    def test_conversations_and_users_do_not_share_the_correction(self):
        self.up_to_team()
        self.say("Projeto")
        self.assertIsNone(self.pending(self.token, "voice-outra-1767225600000"))
        self.assertIsNone(self.pending("token-user"))
        self.assertIn(self.token, USERS_BY_TOKEN)

    def test_default_team_fixture_still_resolves(self):
        self.api.teams = [{"_id": TEAM_ID, "nome": "Equipe Alfa"}]
        self.up_to_assignee("equipe alfa")
        self.assert_kept(equipe="Equipe Alfa")


if __name__ == "__main__":
    unittest.main()
