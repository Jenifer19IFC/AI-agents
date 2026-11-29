import ast
import os
import re
from typing import Literal
from groq import BadRequestError
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from agent.prompts import SYSTEM_PROMPT
from agent.state import SaasAgentState
from agent.tools import LIMITE_MAXIMO_CREDITOS_API, SAAS_TOOLS

MAX_ITERATIONS = int(os.getenv("AGENT_MAX_ITERATIONS", "10"))
MAX_TENTATIVAS_LLM = 3


AVISO_RESPOSTA_INVALIDA = (
    "Sua resposta anterior não pôde ser processada. Não escreva o raciocínio como texto: "
    "se precisar de dados ou de uma ação, chame a ferramenta adequada via tool calling; "
    "caso contrário, responda diretamente no formato da resposta final."
)


# Erros do Groq causados por saída mal formada do modelo (raciocínio como texto ou nome de tool
# inventado, ex.: "incluír_creditos"). São intermitentes e valem uma nova tentativa.
ERROS_GERACAO_LLM = ("output_parse_failed", "tool_use_failed")


def _get_llm(temperature: float = 0):
    model_name = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
    kwargs = {}
    if model_name.startswith("openai/gpt-oss"):
        # Com esforço de raciocínio alto o gpt-oss erra bem menos o formato das chamadas de ferramenta
        kwargs["reasoning_effort"] = os.getenv("LLM_REASONING_EFFORT", "high")
    llm = ChatGroq(model=model_name, temperature=temperature, **kwargs)
    return llm.bind_tools(SAAS_TOOLS)


def _parse_payload(text: str):
    return ast.literal_eval(text.split(":", 1)[1].strip())


def _sincronizar_dados(messages: list) -> tuple[dict, dict[int, str], int]:
    """
    Lê as observações (ToolMessages) já executadas e devolve:
    - os dados operacionais para atualizar o State;
    - o status de cada assinatura consultada (assinatura_id -> status);
    - o total de créditos já incluídos com sucesso nesta execução.
    """
    dados: dict = {}
    status_por_assinatura: dict[int, str] = {}
    quantidade_por_chamada: dict[str, int] = {}
    total_incluido = 0

    for msg in messages:
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                if tc["name"] == "incluir_creditos":
                    try:
                        quantidade_por_chamada[tc["id"]] = int(tc["args"].get("quantidade", 0))
                    except (TypeError, ValueError):
                        pass
            continue
        if not isinstance(msg, ToolMessage):
            continue

        text = str(msg.content)
        try:
            if text.startswith("EMPRESA_ENCONTRADA:"):
                empresa = _parse_payload(text)
                dados["empresa_id"] = empresa["id"]
                dados["nome_fantasia"] = empresa["nome_fantasia"]
            elif text.startswith("ASSINATURAS_ENCONTRADAS:"):
                assinaturas = _parse_payload(text)
                for a in assinaturas:
                    status_por_assinatura[a["id"]] = a["status"]
                # Prioriza a assinatura ATIVA quando houver exatamente uma; senão usa a única existente
                ativas = [a for a in assinaturas if str(a["status"]).upper() == "ATIVA"]
                escolhida = ativas[0] if len(ativas) == 1 else (assinaturas[0] if len(assinaturas) == 1 else None)
                if escolhida:
                    dados["assinatura_id"] = escolhida["id"]
                    dados["plano"] = escolhida["plano"]
                    dados["status_assinatura"] = escolhida["status"]
                    dados["saldo_creditos_api"] = escolhida["saldo_creditos_api"]
            elif text.startswith("CREDITOS_INCLUIDOS_SUCESSO:"):
                a = _parse_payload(text)
                dados["assinatura_id"] = a["id"]
                dados["saldo_creditos_api"] = a["saldo_creditos_api"]
                dados["status_operacao"] = "CREDITOS_INCLUIDOS"
                total_incluido += quantidade_por_chamada.get(msg.tool_call_id, 0)
        except Exception:
            pass

    return dados, status_por_assinatura, total_incluido


def reasoning_node(state: SaasAgentState) -> dict:
    """Nó de raciocínio e planejamento ReAct com controle explícito de iterações."""
    iteracao_atual = state.get("iteracoes", 0) + 1
    if iteracao_atual > MAX_ITERATIONS:
        return {
            "iteracoes": iteracao_atual,
            "status_operacao": "LIMITE_ITERACOES_EXCEDIDO",
            "messages": [
                AIMessage(
                    content=(
                        f"Execução encerrada por segurança após atingir o limite máximo de {MAX_ITERATIONS} iterações. "
                        "Verifique a disponibilidade da API SaaS ou reformule a solicitação."
                    )
                )
            ],
        }

    messages = [SystemMessage(content=SYSTEM_PROMPT)] + state["messages"]

    # O Groq pode rejeitar a geração (ERROS_GERACAO_LLM) quando o modelo escreve o raciocínio
    # como texto ou erra o nome da ferramenta. Nas novas tentativas,
    # avisa o modelo do erro e usa uma temperatura um pouco maior para não repetir a mesma saída.
    for tentativa in range(1, MAX_TENTATIVAS_LLM + 1):
        try:
            if tentativa == 1:
                response = _get_llm().invoke(messages)
            else:
                response = _get_llm(temperature=0.3).invoke(
                    messages + [SystemMessage(content=AVISO_RESPOSTA_INVALIDA)]
                )
            return {"messages": [response], "iteracoes": iteracao_atual}
        except BadRequestError as exc:
            if not any(codigo in str(exc) for codigo in ERROS_GERACAO_LLM) or tentativa == MAX_TENTATIVAS_LLM:
                return {
                    "iteracoes": iteracao_atual,
                    "status_operacao": "FALHA_LLM",
                    "messages": [
                        AIMessage(
                            content=(
                                "Não foi possível concluir a solicitação: o modelo de linguagem retornou uma resposta "
                                "inválida. Nenhuma operação adicional foi realizada. Tente novamente em instantes."
                            )
                        )
                    ],
                }


def rule_validation_node(state: SaasAgentState) -> dict:
    """
    Nó intermediário de validação:
    1. Sincroniza os dados estruturados retornados pelas tools anteriores no State.
    2. Bloqueia qualquer tentativa de chamada a `incluir_creditos` se a assinatura não estiver ATIVA,
       se a quantidade for inválida ou se o total da execução ultrapassar 3000 (impede dividir o pedido).
    """
    dados, status_por_assinatura, total_incluido = _sincronizar_dados(state["messages"])
    updates: dict = {"violacao_regra": None, **dados}

    # 2. Valida argumentos da chamada de ferramenta solicitada pelo LLM
    last_message = state["messages"][-1]
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        bloqueios: list[ToolMessage] = []
        motivo_bloqueio = None
        total_previsto = total_incluido

        for tc in last_message.tool_calls:
            if tc["name"] != "incluir_creditos":
                continue
            args = tc["args"]
            try:
                qtd = int(args.get("quantidade", 0))
            except (TypeError, ValueError):
                qtd = 0
            updates["creditos_solicitados"] = qtd
            total_previsto += qtd

            # Usa o status da assinatura que o LLM está tentando creditar
            status_alvo = status_por_assinatura.get(
                args.get("assinatura_id"),
                updates.get("status_assinatura", state.get("status_assinatura")),
            )

            motivo = None
            if qtd <= 0 or qtd > LIMITE_MAXIMO_CREDITOS_API:
                motivo = f"Quantidade solicitada ({qtd} créditos) fora da faixa permitida (1 a {LIMITE_MAXIMO_CREDITOS_API})."
            elif total_previsto > LIMITE_MAXIMO_CREDITOS_API:
                motivo = (
                    f"O total de créditos nesta solicitação ({total_previsto}) ultrapassa o limite de "
                    f"{LIMITE_MAXIMO_CREDITOS_API}. Não é permitido dividir o pedido em várias operações."
                )
            elif status_alvo and str(status_alvo).upper() != "ATIVA":
                motivo = f"A assinatura encontra-se com status '{status_alvo}'. Apenas assinaturas ATIVAS podem receber créditos."

            if motivo:
                motivo_bloqueio = motivo
                bloqueios.append(
                    ToolMessage(
                        tool_call_id=tc["id"],
                        name=tc["name"],
                        content=f"BLOQUEIO_REGRA_NEGOCIO: {motivo} Não prossiga com a inclusão.",
                    )
                )

        if bloqueios:
            # Responde também às demais chamadas da mesma mensagem, para manter o histórico consistente
            bloqueados = {m.tool_call_id for m in bloqueios}
            for tc in last_message.tool_calls:
                if tc["id"] not in bloqueados:
                    bloqueios.append(
                        ToolMessage(
                            tool_call_id=tc["id"],
                            name=tc["name"],
                            content="BLOQUEIO_REGRA_NEGOCIO: Chamada cancelada porque outra chamada desta etapa violou uma regra.",
                        )
                    )
            updates["violacao_regra"] = motivo_bloqueio
            updates["status_operacao"] = "RECUSADO_REGRA_NEGOCIO"
            updates["messages"] = bloqueios

    return updates


tool_execution_node = ToolNode(SAAS_TOOLS)


def _resposta_reprovou_validacao(messages: list) -> bool:
    """True quando a resposta final do modelo marca a validação como reprovada (recusa antes de chamar a tool)."""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.content:
            return re.search(r"valida[çc][ãa]o\W*\s*reprovada", str(msg.content), re.IGNORECASE) is not None
    return False


def final_response_node(state: SaasAgentState) -> dict:
    """Sincroniza os dados das últimas observações e consolida o status final antes do END."""
    dados, _, _ = _sincronizar_dados(state["messages"])
    updates: dict = {k: v for k, v in dados.items() if k != "status_operacao"}

    status_atual = state.get("status_operacao", "EM_PROCESSAMENTO")
    if status_atual in ("LIMITE_ITERACOES_EXCEDIDO", "FALHA_LLM"):
        pass
    elif dados.get("status_operacao") == "CREDITOS_INCLUIDOS":
        status_atual = "CREDITOS_INCLUIDOS"
    elif (
        state.get("violacao_regra")
        or status_atual == "RECUSADO_REGRA_NEGOCIO"
        or _resposta_reprovou_validacao(state["messages"])
    ):
        status_atual = "RECUSADO_REGRA_NEGOCIO"
    else:
        status_atual = "CONCLUIDO_CONSULTA_OU_RECUSA_ESCOPO"

    updates["status_operacao"] = status_atual
    return updates


def route_after_reasoning(state: SaasAgentState) -> Literal["validate_rules", "final_response"]:
    if state.get("iteracoes", 0) > MAX_ITERATIONS:
        return "final_response"
    last_message = state["messages"][-1]
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        return "validate_rules"
    return "final_response"


def route_after_validation(state: SaasAgentState) -> Literal["reasoning", "execute_tools"]:
    if state.get("violacao_regra"):
        return "reasoning"
    return "execute_tools"


def build_saas_graph():
    workflow = StateGraph(SaasAgentState)

    # Informa os nós
    workflow.add_node("reasoning", reasoning_node)
    workflow.add_node("validate_rules", rule_validation_node)
    workflow.add_node("execute_tools", tool_execution_node)
    workflow.add_node("final_response", final_response_node)

    # Informa as arestas (as relações entre os nós)
    workflow.add_edge(START, "reasoning")
    workflow.add_conditional_edges(
        "reasoning",
        route_after_reasoning,  # função de roteamento condicional decide entre as duas abaixo
        {
            "validate_rules": "validate_rules",
            "final_response": "final_response",
        },
    )
    workflow.add_conditional_edges(  # função de roteamento condicional decide entre as duas abaixo
        "validate_rules",
        route_after_validation,
        {
            "reasoning": "reasoning",
            "execute_tools": "execute_tools",
        },
    )
    workflow.add_edge("execute_tools", "reasoning")
    workflow.add_edge("final_response", END)

    return workflow.compile()
