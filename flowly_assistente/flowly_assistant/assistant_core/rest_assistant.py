from __future__ import annotations

import os
import re
from dataclasses import asdict, is_dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, Optional, Tuple

from flowly_assistant.api_client import APIError, APIResponse, FlowlyAPIClient
from flowly_assistant.api_config import configured_api_base_url
from flowly_assistant.assistant_core.references import (
    FieldProblem,
    NameMatch,
    Option,
    match_name,
    quoted_names,
    quoted_query,
    single,
    team_name,
)
from flowly_assistant.task_queries import TASK_QUERY_KEYS, build_reply, run_query
from flowly_assistant.command_parser import (
    STRICT_PARAM_WORDS,
    CommandParser,
    Match,
    is_write_command,
    resolve_for_role,
    strict_param_value,
)
from flowly_assistant.commands import (
    DISABLED_COMMAND_REPLY,
    DISABLED_COMMANDS,
    WRITES_DISABLED_REPLY,
    Command,
    assistant_writes_enabled,
)


OBJ_ID_RE = re.compile(r"\b[a-fA-F0-9]{24}\b")
WRITE_REQUIRES_CONFIRMATION_REPLY = (
    "Por segurança, alterações pelo assistente só são feitas na conversa, com resumo e confirmação. "
    "Nada foi alterado."
)
PROFILE_UNKNOWN_REPLY = "Não consegui confirmar o seu perfil agora, então nada foi alterado. Tente de novo em instantes."
INTERNAL_ERROR_REPLY = "Ocorreu um erro inesperado. Nada foi alterado."
# Falha ao consultar a API no preparo: nunca e tratada como campo mal preenchido.
SERVICE_UNAVAILABLE_REPLY = "Não consegui consultar o Flowly agora para validar esse pedido. Nada foi alterado."
SERVICE_FORBIDDEN_REPLY = "Você não tem permissão para consultar os dados desse pedido. Nada foi alterado."
SERVICE_UNAUTHORIZED_REPLY = "Sua sessão não é mais válida. Entre novamente no Flowly. Nada foi alterado."
SELF_REFERENCES = frozenset({"eu", "mim", "para mim", "pra mim", "eu mesmo", "eu mesma"})
NO_ASSIGNEE_WORDS = frozenset({"nao", "não", "ninguem", "ninguém", "sem responsavel", "sem responsável"})


def normalize(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def is_object_id(value: str) -> bool:
    return bool(OBJ_ID_RE.fullmatch((value or "").strip()))


def coerce_jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): coerce_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [coerce_jsonable(v) for v in value]
    return str(value)


def tts_payload(text: str, *, enabled: bool = True, language: str = "pt-BR") -> Dict[str, Any]:
    clean = " ".join((text or "").split()).strip()
    return {
        "enabled": bool(enabled and clean),
        "language": language,
        "text": clean,
    }


def reply_text(command_key: str, result: Any) -> str:
    if command_key in TASK_QUERY_KEYS and isinstance(result, dict) and result.get("type"):
        return build_reply(result)[0]

    if command_key in {"my_tasks", "backlog", "list_teams", "my_teams", "list_users"}:
        n = len(result) if isinstance(result, list) else 0
        return f"Ok. Encontrei {n} itens."

    if command_key == "task_details":
        tarefa = (result or {}).get("tarefa") if isinstance(result, dict) else None
        desc = (tarefa or {}).get("descricao") if isinstance(tarefa, dict) else None
        return f"Detalhes carregados. Tarefa: {desc}" if desc else "Detalhes carregados."

    if command_key == "me":
        nome = (result or {}).get("nome") if isinstance(result, dict) else None
        return f"Aqui está o seu perfil, {nome}." if nome else "Aqui está o seu perfil."

    return "Ação concluída com sucesso."


def has_permission(user_type: Optional[str], required: str) -> bool:
    if required == "any":
        return True
    if user_type not in {"admin", "user"}:
        return required != "admin"
    if required == "admin":
        return user_type == "admin"
    if required == "user":
        return user_type == "user"
    return False


class RestAssistant:
    """Stateless assistant use case for HTTP/REST callers."""

    def __init__(
        self,
        *,
        api_base_url: str,
        token: str,
        timeout_sec: float = 20.0,
        debug: bool = False,
        match_threshold: int = 78,
        tts_enabled: bool = True,
        language: str = "pt-BR",
    ) -> None:
        self.api = FlowlyAPIClient(
            base_url=api_base_url,
            token=token,
            timeout_sec=timeout_sec,
            debug=debug,
        )
        self.parser = CommandParser(threshold=match_threshold)
        self.tts_enabled = tts_enabled
        self.language = language
        self.debug = debug
        # Perfil do dono do JWT (/users/me) lido nesta mensagem. Cada mensagem cria um RestAssistant novo: nada e
        # reaproveitado entre pedidos nem entre usuarios. So resposta valida e guardada (falha consulta de novo).
        self._profile: Optional[Dict[str, Any]] = None

    def authenticated_profile(self) -> Any:
        if self._profile is not None:
            return self._profile
        me = self.api.me()
        if isinstance(me, dict) and str(me.get("_id") or me.get("id") or "").strip():
            self._profile = me
        return me

    def handle(self, utterance: str, params: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], int]:
        utterance = (utterance or "").strip()
        if not utterance:
            return self._error("missing_utterance", "Diga um comando.", 400)
        # Leitura (escritas nunca executam por aqui: sao recusadas ou vao para a confirmacao compartilhada).

        user_type = self._detect_user_type(reuse=True)
        # Perfil validado pela API: "listar tarefas" de um colaborador vira a consulta das proprias tarefas.
        match = resolve_for_role(self.parser.match(utterance), user_type, self.parser.commands)
        if match is None:
            return self._error("unrecognized_command", "Não consegui identificar o comando. Pode repetir?", 400)

        if match.command.key == "exit":
            return self._ok(
                {
                    "command": {"key": "exit"},
                    "message": "noop",
                    "reply_text": "Encerrando.",
                    "tts": tts_payload("Encerrando.", enabled=self.tts_enabled, language=self.language),
                }
            )

        # Antes de resolver nomes ou chamar a API: comando desativado nao executa nada.
        if match.command.key in DISABLED_COMMANDS:
            return self._error("command_disabled", DISABLED_COMMAND_REPLY, 403, command={"key": match.command.key})

        # handle() executa sem estado nem confirmacao (rota legada /assist e o ultimo passo das consultas com
        # perguntas): so leituras. Escritas passam por prepare_write + execute_prepared, apos a confirmacao em
        # /api/v1/messages. Vale para qualquer frase e qualquer params enviado pelo cliente.
        if is_write_command(match.command):
            return self._error(
                "write_requires_confirmation",
                WRITE_REQUIRES_CONFIRMATION_REPLY,
                403,
                command={"key": match.command.key},
            )

        if user_type and not has_permission(user_type, match.command.role_required):
            return self._error("forbidden", "Você não tem permissão para esse comando.", 403)

        resolved_params = self._merge_params(match, params or {})
        # status/acao/urgencia so seguem com valor conhecido (vale para frase, params do cliente e fluxo pendente).
        invalid = []
        for param in STRICT_PARAM_WORDS:
            if resolved_params.get(param):
                value = strict_param_value(param, resolved_params[param])
                if value is None:
                    invalid.append(param)
                else:
                    resolved_params[param] = value
        if invalid:
            return self._error(
                "invalid_params",
                "Não entendi: " + ", ".join(invalid) + ". Nada foi alterado.",
                400,
                invalid=invalid,
            )

        missing = [p for p in match.command.required_params if not resolved_params.get(p)]
        if missing:
            missing_txt = ", ".join(missing)
            return self._error(
                "missing_params",
                f"Preciso de mais informações: {missing_txt}.",
                400,
                missing=missing,
            )

        try:
            self._resolve_refs(resolved_params, user_type or "user")
            result = self._execute(match, resolved_params)
        except APIError as exc:
            return self._error("api_error", str(exc), 400, message=str(exc))
        except Exception as exc:
            if self.debug:
                print(f"[ASSISTANT] internal_error: {exc}")
            return self._error("internal_error", "Ocorreu um erro inesperado.", 500, message=str(exc))

        text = reply_text(match.command.key, result)
        return self._ok(
            {
                "command": {
                    "key": match.command.key,
                    "title": match.command.title,
                    "method": match.command.method,
                    "route": match.command.route,
                    "controller_method": match.command.controller_method,
                    "role_required": match.command.role_required,
                    "score": match.score,
                },
                "user_type": user_type,
                "params": resolved_params,
                "result": coerce_jsonable(result),
                "reply_text": text,
                "tts": tts_payload(text, enabled=self.tts_enabled, language=self.language),
            }
        )

    def prepare_write(self, command: Command, params: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
        """Valida e resolve uma escrita SEM executar: permissao, valores, parametros e alvos (so leituras na API)."""
        if not assistant_writes_enabled():
            return self._error("assistant_writes_disabled", WRITES_DISABLED_REPLY, 403, command={"key": command.key})
        if command.key in DISABLED_COMMANDS:
            return self._error("command_disabled", DISABLED_COMMAND_REPLY, 403, command={"key": command.key})
        user_type = self._detect_user_type()
        if not user_type:  # fail-closed: sem perfil identificado (falha no /users/me ou tipo ausente), nao prepara
            return self._error("user_type_unknown", PROFILE_UNKNOWN_REPLY, 403)
        if not has_permission(user_type, command.role_required):
            return self._error("forbidden", "Você não tem permissão para esse comando.", 403)
        resolved = {str(k): str(v) for k, v in params.items() if v is not None}
        invalid = []
        for param in STRICT_PARAM_WORDS:
            if resolved.get(param):
                value = strict_param_value(param, resolved[param])
                if value is None:
                    invalid.append(param)
                else:
                    resolved[param] = value
        if invalid:
            return self._error("invalid_params", "Não entendi: " + ", ".join(invalid) + ". Nada foi alterado.", 400, invalid=invalid)
        missing = [p for p in command.required_params if not resolved.get(p)]
        if missing:
            return self._error("missing_params", "Faltam informações para esse comando. Nada foi alterado.", 400, missing=missing)
        try:
            if command.key == "create_task":
                self._resolve_task_creation_refs(resolved)
            else:
                self._resolve_refs(resolved, user_type)
        except APIError as exc:
            return self.prepare_error(exc)
        except Exception as exc:
            # Erro inesperado: resposta JSON segura, sem detalhes internos; nada foi alterado.
            if self.debug:
                print(f"[ASSISTANT] internal_error (preparo): {type(exc).__name__}")
            return self._error("internal_error", INTERNAL_ERROR_REPLY, 500)
        return self._ok({"command": {"key": command.key, "title": command.title}, "user_type": user_type, "params": resolved})

    def prepare_error(self, exc: APIError) -> Tuple[Dict[str, Any], int]:
        """Recusa do preparo: campo a corrigir ("missing"/"field"), ou falha de rede, permissao ou servidor (sem
        detalhe tecnico e sem apontar campo nenhum: a resposta da pessoa nao estava errada)."""
        if isinstance(exc, FieldProblem):
            return self._error("invalid_params", str(exc), 400, missing=[exc.field])
        if exc.kind is None:  # erro de negocio do proprio assistente (ex.: tarefa nao encontrada pelo nome)
            field = getattr(exc, "field", None)
            return self._error("api_error", str(exc), 400, message=str(exc), **({"field": field} if field else {}))
        if exc.category == "unauthenticated":
            return self._error("unauthorized", SERVICE_UNAUTHORIZED_REPLY, 401)
        if exc.category == "forbidden":
            return self._error("forbidden", SERVICE_FORBIDDEN_REPLY, 403)
        return self._error("service_unavailable", SERVICE_UNAVAILABLE_REPLY, 503)

    def execute_prepared(self, command: Command, params: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
        """Executa uma escrita ja preparada e confirmada; refaz a verificacao de permissao antes de escrever."""
        if not assistant_writes_enabled():  # confirmacao preparada antes do desligamento tambem para aqui
            return self._error("assistant_writes_disabled", WRITES_DISABLED_REPLY, 403, command={"key": command.key})
        if command.key in DISABLED_COMMANDS:
            return self._error("command_disabled", DISABLED_COMMAND_REPLY, 403, command={"key": command.key})
        user_type = self._detect_user_type()
        if not user_type:  # fail-closed: perfil nao identificado no momento da confirmacao, nao executa
            return self._error("user_type_unknown", PROFILE_UNKNOWN_REPLY, 403)
        if not has_permission(user_type, command.role_required):
            return self._error("forbidden", "Você não tem permissão para esse comando.", 403)
        # Alvos ja resolvidos no preparo: executa exatamente o que foi resumido, sem nova interpretacao de nomes.
        resolved = {str(k): str(v) for k, v in params.items() if v is not None}
        try:
            result = self._execute(Match(command=command, score=100, params=resolved), resolved)
        except APIError as exc:
            return self._error("api_error", str(exc), 400, message=str(exc))
        except Exception as exc:
            if self.debug:
                print(f"[ASSISTANT] internal_error (execucao): {type(exc).__name__}")
            return self._error("internal_error", "Ocorreu um erro inesperado.", 500)
        text = reply_text(command.key, result)
        return self._ok(
            {
                "command": {"key": command.key, "title": command.title},
                "user_type": user_type,
                "params": resolved,
                "result": coerce_jsonable(result),
                "reply_text": text,
                "tts": tts_payload(text, enabled=self.tts_enabled, language=self.language),
            }
        )

    def execute_with_key(
        self, command_key: str, params: Dict[str, str], *, idempotency_key: str, timeout_sec: float
    ) -> APIResponse:
        """Escrita de uma operacao compartilhada ja reivindicada (claim).

        Usa SO o commandKey e os params devolvidos pelo claim (sem reinterpretar frase, resumo ou params do
        cliente) e a Idempotency-Key da operacao (a mesma em toda tentativa). Cliente HTTP proprio, com o timeout
        decidido pelo servidor do assistente: o timeout_sec do corpo do pedido nao vale aqui. Erros sobem como
        APIError (estruturado) para quem registra o desfecho; a API publica faz a autorizacao final.
        """
        client = FlowlyAPIClient(base_url=self.api.base_url, token=self.api.token, timeout_sec=timeout_sec, debug=self.debug)
        p = {str(k): str(v) for k, v in (params or {}).items()}
        key = idempotency_key
        if command_key == "create_team":
            data = client.create_team(team_name(p["nome"]), idempotency_key=key)
        elif command_key == "create_task":
            data = client.create_task(
                descricao=p["nome"],
                detalhes=p.get("descricao"),
                dataEntrega=p["dataEntrega"],
                urgencia=p["urgencia"],
                equipe=p["equipe"],
                user=p.get("user"),
                idempotency_key=key,
            )
        elif command_key == "add_comment":
            data = client.add_comment(p["task_id"], p["texto"], idempotency_key=key)
        elif command_key == "add_subtask":
            data = client.add_subtask(p["task_id"], p["descricao"], idempotency_key=key)
        elif command_key == "assign_to_me":
            data = client.assign_to_me(p["task_id"], idempotency_key=key)
        elif command_key == "update_status":
            data = client.update_status(p["task_id"], p["status"], idempotency_key=key)
        elif command_key == "timer":
            data = client.timer(p["task_id"], p["acao"], idempotency_key=key)
        else:
            # Nunca DELETE nem comando fora das sete escritas; nada foi enviado.
            raise APIError(f"Comando não executável: {command_key}", kind="invalid_request")
        # Com o cliente HTTP real, last_response traz status e Idempotency-Replayed.
        return client.last_response or APIResponse(200, data)

    def _detect_user_type(self, *, reuse: bool = False) -> Optional[str]:
        """Perfil do dono do JWT. reuse=True (so leituras desta mensagem) aproveita o perfil ja lido nela; preparar,
        confirmar e executar escritas sempre consultam /users/me de novo (validacao independente, fail-closed)."""
        try:
            me = self.authenticated_profile() if reuse else self.api.me()
            tipo = (me or {}).get("tipo")
            if isinstance(tipo, str) and tipo.strip().lower() in {"admin", "user"}:
                return tipo.strip().lower()
        except Exception as exc:
            if self.debug:
                print(f"[ASSISTANT] user_type lookup failed: {exc}")
        return None

    def _merge_params(self, match: Match, raw_params: Dict[str, Any]) -> Dict[str, str]:
        params = {str(k): str(v) for k, v in raw_params.items() if v is not None}
        params.update(match.params)
        return params

    def _resolve_refs(self, params: Dict[str, str], user_type: str) -> None:
        if params.get("team_id") and not is_object_id(params["team_id"]):
            team_id, label = self._named("team_id", self._resolve_team_ref, params["team_id"])
            params["team_id"] = team_id
            params.setdefault("_team_label", label)

        if params.get("equipe") and not is_object_id(params["equipe"]):
            team_id, label = self._resolve_team_ref(params["equipe"])
            params["equipe"] = team_id
            params.setdefault("_team_label", label)

        if params.get("task_id") and not is_object_id(params["task_id"]):
            task_id, label = self._named(
                "task_id", self._resolve_task_ref, user_type, params["task_id"],
                team_id=params.get("team_id") or params.get("equipe"),
            )
            params["task_id"] = task_id
            params.setdefault("_task_label", label)

        if params.get("user") and params["user"] != "__none__" and not is_object_id(params["user"]):
            user_id, label = self._resolve_user_ref(params["user"], team_id=params.get("equipe") or params.get("team_id"))
            params["user"] = user_id
            params.setdefault("_user_label", label)

    @staticmethod
    def _named(field: str, resolve: Any, *args: Any, **kwargs: Any) -> Any:
        """Marca o campo na recusa do proprio assistente; falha da API (kind preenchido) sobe como veio."""
        try:
            return resolve(*args, **kwargs)
        except APIError as exc:
            if exc.kind is None and not getattr(exc, "field", None):
                exc.field = field
            raise

    # --- Criacao de tarefa: equipe e responsavel nunca sao escolhidos por aproximacao -----------------------------

    def _resolve_task_creation_refs(self, params: Dict[str, str]) -> None:
        """Equipe e responsavel da nova tarefa, sempre conferidos nas listas que a API devolve para este usuario.

        Vale tambem para IDs: um ID vindo do cliente so e aceito se estiver nessas listas, e o rotulo mostrado no
        resumo e sempre o da API.
        """
        params["equipe"], params["_team_label"] = self.resolve_task_team(params["equipe"])
        params["user"], params["_user_label"] = self.resolve_task_assignee(
            params["user"], team_id=params["equipe"], team=params["_team_label"])

    def resolve_task_team(self, ref: str) -> Option:
        """(id, nome) de UMA equipe da pessoa; FieldProblem se nao existir ou se houver mais de uma possivel."""
        if normalize(ref) in SELF_REFERENCES:
            raise FieldProblem("equipe", "Não entendi qual equipe. Diga o nome da equipe. Nada foi alterado.")
        teams = self._options(self.api.list_my_teams())
        if not teams:
            raise FieldProblem("equipe", "Não encontrei nenhuma equipe sua para receber a tarefa. Nada foi alterado. "
                                         "Para desistir, diga cancelar.")
        if is_object_id(ref):
            team = next((t for t in teams if t[0].lower() == ref.strip().lower()), None)
            if team is None:
                raise FieldProblem("equipe", f"Não encontrei essa equipe entre as suas. {self._available_teams(teams)} "
                                             "Nada foi alterado. Para qual equipe?")
            return team
        found = match_name(ref, teams)
        team = single(found)
        if team is not None:
            return team
        if found.identical:
            raise FieldProblem("equipe", f"Há mais de uma equipe chamada {quoted_names(found.matches)} e não consigo "
                                         "distinguir qual é a certa, então não escolhi nenhuma. Nada foi alterado. "
                                         "Diga outra equipe, ou crie essa tarefa pela tela de Tarefas do Flowly.")
        if found.matches:
            raise FieldProblem("equipe", f"Encontrei mais de uma equipe para {quoted_query(ref)}: "
                                         f"{quoted_names(found.matches)}. Nada foi alterado. "
                                         "Diga o nome completo da equipe.")
        hint = (f"Você quis dizer {quoted_names(found.suggestions, 'ou')}?" if found.suggestions
                else self._available_teams(teams))
        raise FieldProblem("equipe", f"Não encontrei a equipe {quoted_query(ref)} entre as suas. {hint} "
                                     "Nada foi alterado. Diga o nome da equipe.")

    def resolve_task_assignee(self, ref: str, *, team_id: str, team: str) -> Option:
        """(id, nome) de UM colaborador da equipe. Administrador nunca; ninguem de fora da equipe e consultado."""
        query = normalize(ref)
        if query == "__none__" or query in NO_ASSIGNEE_WORDS:
            return "__none__", "sem responsável"
        retry = "Nada foi alterado. Diga o nome de um colaborador da equipe, ou diga não para criar sem responsável."
        if query in SELF_REFERENCES:
            # So administradores criam tarefas, e administrador nao pode ser responsavel.
            raise FieldProblem("user", "Administradores não podem ser responsáveis por tarefas. " + retry)
        members = self.api.team_members(team_id)
        if not isinstance(members, list):
            raise APIError("Resposta inesperada dos membros da equipe", kind="invalid_response")
        people = [m for m in members if isinstance(m, dict)]
        # Fail-closed: so quem a API identifica como colaborador.
        eligible_ids = {str(m.get("_id") or "") for m in people if str(m.get("tipo") or "").strip().lower() == "user"}
        everyone = self._options(people)
        eligible = [p for p in everyone if p[0] in eligible_ids]
        if not eligible:
            raise FieldProblem("user", f'A equipe "{team}" não tem colaboradores que possam ser responsáveis. Nada foi '
                                       "alterado. Diga não para criar sem responsável, ou diga cancelar.")
        if is_object_id(ref):
            person = next((p for p in eligible if p[0].lower() == ref.strip().lower()), None)
            if person is None:
                raise FieldProblem("user", f'Essa pessoa não pode ser responsável por tarefas da equipe "{team}". ' + retry)
            return person
        # O nome e comparado com todos os membros: "Ana", administradora, nao pode virar "Ana Lima" por aproximacao.
        found = match_name(ref, everyone)
        allowed = NameMatch([p for p in found.matches if p[0] in eligible_ids], [])
        person = single(allowed)
        if person is not None:
            return person
        if found.matches and not allowed.matches:
            raise FieldProblem("user", f"{quoted_names(found.matches)} não pode ser responsável por tarefas, porque "
                                       "não tem perfil de colaborador. " + retry)
        if allowed.identical:
            raise FieldProblem("user", f'Há mais de uma pessoa chamada {quoted_names(allowed.matches)} na equipe "{team}" '
                                       "e não consigo distinguir qual é a certa, então não escolhi nenhuma. " + retry)
        if allowed.matches:
            raise FieldProblem("user", f"Encontrei mais de uma pessoa para {quoted_query(ref)}: "
                                       f"{quoted_names(allowed.matches)}. Nada foi alterado. "
                                       "Diga o nome completo, ou diga não para criar sem responsável.")
        close = [p for p in found.suggestions if p[0] in eligible_ids]
        hint = (f"Você quis dizer {quoted_names(close, 'ou')}?" if close
                else f"Colaboradores: {quoted_names(eligible)}.")
        raise FieldProblem("user", f'Não encontrei {quoted_query(ref)} entre os colaboradores da equipe "{team}". '
                                   f"{hint} {retry}")

    @staticmethod
    def _available_teams(teams: list) -> str:
        return f"Suas equipes: {quoted_names(teams)}."

    @staticmethod
    def _options(items: Any) -> list:
        """(id, nome) de cada item da lista da API. Outra coisa no lugar da lista e falha do servidor, nao do nome."""
        if not isinstance(items, list):
            raise APIError("Resposta inesperada da API", kind="invalid_response")
        options = []
        for item in items:
            if isinstance(item, dict):
                option = (str(item.get("_id") or "").strip(), str(item.get("nome") or "").strip())
                if is_object_id(option[0]) and option[1] and option not in options:
                    options.append(option)
        return options

    def _resolve_team_ref(self, ref: str) -> Tuple[str, str]:
        query = normalize(ref)
        if query in {"eu", "mim", "para mim", "pra mim", "eu mesmo", "eu mesma"}:
            # Uma pessoa nao e uma equipe. Este trecho devolvia o ID do usuario como equipe e quebrava antes
            # disso (team_id usado sem existir neste metodo); a equipe precisa ser dita pelo nome.
            raise APIError("Não entendi qual equipe. Diga o nome da equipe. Nada foi alterado.")
        if len(query) < 2:
            raise APIError("Nome da equipe inválido")

        equipes = self.api.list_my_teams()
        if not isinstance(equipes, list) or not equipes:
            raise APIError("Nenhuma equipe encontrada")

        scored = []
        for equipe in equipes:
            if not isinstance(equipe, dict):
                continue
            team_id = str(equipe.get("_id") or "").strip()
            name = str(equipe.get("nome") or "").strip()
            if team_id and name:
                scored.append((self._token_set_ratio(query, name), team_id, name))

        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored or scored[0][0] < 65:
            raise APIError("Não consegui encontrar essa equipe pelo nome")
        return scored[0][1], scored[0][2]

    def _resolve_task_ref(self, user_type: str, ref: str, team_id: Optional[str] = None) -> Tuple[str, str]:
        query = normalize(ref)
        if len(query) < 2:
            raise APIError("Descrição da tarefa inválida")

        tasks = []
        if user_type == "admin":
            res = self.api.list_tasks()
            if isinstance(res, list):
                tasks.extend([t for t in res if isinstance(t, dict)])
        else:
            for getter in (self.api.my_tasks, self.api.backlog):
                res = getter()
                if isinstance(res, list):
                    tasks.extend([t for t in res if isinstance(t, dict)])

        if not tasks:
            raise APIError("Nenhuma tarefa disponível para buscar pelo nome")

        seen = set()
        scored = []
        for task in tasks:
            task_id = str(task.get("_id") or "").strip()
            if not task_id or task_id in seen:
                continue
            seen.add(task_id)
            equipe = task.get("equipe")
            task_team_id = str(equipe.get("_id") or equipe.get("id") or "") if isinstance(equipe, dict) else str(equipe or "")
            if team_id and task_team_id and str(task_team_id) != str(team_id):
                continue
            desc = str(task.get("descricao") or "").strip()
            if not desc:
                continue
            team_name = str(equipe.get("nome") or "").strip() if isinstance(equipe, dict) else ""
            label = f"{desc} (equipe {team_name})" if team_name else desc
            scored.append((self._token_set_ratio(query, desc), task_id, label))

        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored or scored[0][0] < 62:
            raise APIError("Não consegui encontrar essa tarefa pelo nome/descrição")
        return scored[0][1], scored[0][2]

    def _resolve_user_ref(self, ref: str, team_id: Optional[str] = None) -> Tuple[str, str]:
        query = normalize(ref)
        if query in {"nao", "não", "ninguem", "ninguém", "sem responsavel", "sem responsável"}:
            return "__none__", "sem responsavel"
        if len(query) < 2:
            raise APIError("Nome do responsavel invalido")

        users = self.api.team_members(team_id) if team_id else self.api.search_users(query)
        if team_id and (not isinstance(users, list) or not users):
            raise APIError("Nao encontrei membros na equipe alvo")
        if not team_id and (not isinstance(users, list) or not users):
            users = self.api.search_users(query)
        if not isinstance(users, list) or not users:
            users = self.api.list_users()

        scored = []
        for user in [item for item in users if isinstance(item, dict)]:
            user_id = str(user.get("_id") or user.get("id") or "").strip()
            name = str(user.get("nome") or "").strip()
            email = str(user.get("email") or "").strip()
            if not user_id:
                continue
            label = f"{name} ({email})" if email else name
            candidate = normalize(f"{name} {email}")
            score = max(self._token_set_ratio(query, name), self._token_set_ratio(query, email))
            if query == normalize(name) or query == normalize(email):
                score = 100
            elif re.search(rf"\b{re.escape(query)}\b", candidate):
                score = max(score, 92)
            scored.append((score, user_id, label or user_id))

        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored or scored[0][0] < 55:
            raise APIError("Nao consegui encontrar esse usuario entre os membros da equipe alvo")
        return scored[0][1], scored[0][2]

    def _is_user_in_team(self, user_id: str, team_id: str) -> bool:
        members = self.api.team_members(team_id)
        if not isinstance(members, list):
            return False
        return any(
            str((member or {}).get("_id") or (member or {}).get("id") or "") == str(user_id)
            for member in members
            if isinstance(member, dict)
        )

    def _execute(self, match: Match, params: Dict[str, str]) -> Any:
        key = match.command.key
        if key in DISABLED_COMMANDS:
            raise APIError(DISABLED_COMMAND_REPLY)
        if key == "me":
            return self.api.me()
        if key == "list_users":
            return self.api.list_users()
        if key == "search_users":
            return self.api.search_users(params["q"])
        if key == "my_teams":
            return self.api.list_my_teams()
        if key == "list_teams":
            return self.api.list_teams()
        if key == "team_members":
            return self.api.team_members(params["team_id"])
        if key == "team_messages":
            return self.api.team_messages(params["team_id"])
        if key == "create_team":
            return self.api.create_team(team_name(params["nome"]))
        if key == "task_details":
            return self.api.task_details(params["task_id"])
        if key == "add_comment":
            return self.api.add_comment(params["task_id"], params["texto"])
        if key == "add_subtask":
            return self.api.add_subtask(params["task_id"], params["descricao"])
        if key == "my_tasks":
            return self.api.my_tasks()
        if key in TASK_QUERY_KEYS:
            # Somente leitura: as tarefas do proprio usuario (a API autoriza), filtradas aqui pelo periodo.
            return run_query(TASK_QUERY_KEYS[key], self.api.my_tasks())
        if key == "backlog":
            return self.api.backlog()
        if key == "assign_to_me":
            return self.api.assign_to_me(params["task_id"])
        if key == "update_status":
            return self.api.update_status(params["task_id"], params["status"])
        if key == "timer":
            return self.api.timer(params["task_id"], params["acao"])
        if key == "create_task":
            return self.api.create_task(
                descricao=params["nome"],
                detalhes=params.get("descricao"),
                dataEntrega=params["dataEntrega"],
                urgencia=params["urgencia"],
                equipe=params["equipe"],
                user=params.get("user"),
            )
        if key == "list_tasks":
            return self.api.list_tasks()
        raise APIError(f"Comando não implementado: {key}")

    def _ratio(self, a: str, b: str) -> int:
        return int(round(SequenceMatcher(None, a, b).ratio() * 100))

    def _token_set_ratio(self, a: str, b: str) -> int:
        a = normalize(a)
        b = normalize(b)
        if not a or not b:
            return 0
        tokens_a = set(a.split())
        tokens_b = set(b.split())
        intersection = tokens_a & tokens_b
        diff_a = tokens_a - intersection
        diff_b = tokens_b - intersection
        sect = " ".join(sorted(intersection))
        combo_a = " ".join(sorted(intersection | diff_a))
        combo_b = " ".join(sorted(intersection | diff_b))
        return max(self._ratio(sect, combo_a), self._ratio(sect, combo_b), self._ratio(combo_a, combo_b))

    def _ok(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
        return {"ok": True, **payload}, 200

    def _error(self, error: str, text: str, status: int, **extra: Any) -> Tuple[Dict[str, Any], int]:
        return {
            "ok": False,
            "error": error,
            **extra,
            "reply_text": text,
            "tts": tts_payload(text, enabled=self.tts_enabled, language=self.language),
        }, status


def assistant_from_http_body(body: Dict[str, Any], token: str, *, debug: bool = False) -> RestAssistant:
    return RestAssistant(
        api_base_url=configured_api_base_url(),
        token=token,
        timeout_sec=float(body.get("timeout_sec") or os.getenv("FLOWLY_API_TIMEOUT_SEC", "20")),
        debug=debug,
        match_threshold=int(os.getenv("FLOWLY_MATCH_THRESHOLD", "78")),
        tts_enabled=str(body.get("tts_enabled", os.getenv("FLOWLY_TTS_ENABLED", "true"))).lower()
        not in {"0", "false", "no", "off"},
        language=str(body.get("language") or os.getenv("FLOWLY_LANGUAGE", "pt-BR")),
    )
