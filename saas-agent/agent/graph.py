import ast
import os
from typing import Literal
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from agent.prompts import SYSTEM_PROMPT
from agent.state import SaasAgentState
from agent.tools import LIMITE_MAXIMO_CREDITOS_API, SAAS_TOOLS

MAX_ITERATIONS = int(os.getenv("AGENT_MAX_ITERATIONS", "10"))


def _get_llm():
    model_name = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
    llm = ChatGroq(model=model_name, temperature=0)
    return llm.bind_tools(SAAS_TOOLS)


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

    llm = _get_llm()
    messages = [SystemMessage(content=SYSTEM_PROMPT)] + state["messages"]
    response = llm.invoke(messages)
    return {"messages": [response], "iteracoes": iteracao_atual}


def rule_validation_node(state: SaasAgentState) -> dict:
    """
    Nó intermediário de validação:
    1. Sincroniza os dados estruturados retornados pelas tools anteriores no State.
    2. Bloqueia qualquer tentativa de chamada a `incluir_creditos` se a assinatura não estiver ATIVA
       ou se os créditos ultrapassarem 3000 / forem inválidos.
    """
    updates: dict = {"violacao_regra": None}
    status_por_assinatura: dict[int, str] = {}

    # 1. Extrai dados operacionais das observações (ToolMessages) já executadas
    for msg in state["messages"]:
        if not isinstance(msg, ToolMessage):
            continue
        text = str(msg.content)
        if text.startswith("EMPRESA_ENCONTRADA:"):
            try:
                empresa = ast.literal_eval(text.split(":", 1)[1].strip())
                updates["empresa_id"] = empresa["id"]
                updates["nome_fantasia"] = empresa["nome_fantasia"]
            except Exception:
                pass
        elif text.startswith("ASSINATURAS_ENCONTRADAS:"):
            try:
                assinaturas = ast.literal_eval(text.split(":", 1)[1].strip())
                for a in assinaturas:
                    status_por_assinatura[a["id"]] = a["status"]
                # Prioriza a assinatura ATIVA quando houver exatamente uma; senão usa a única existente
                ativas = [a for a in assinaturas if str(a["status"]).upper() == "ATIVA"]
                escolhida = ativas[0] if len(ativas) == 1 else (assinaturas[0] if len(assinaturas) == 1 else None)
                if escolhida:
                    updates["assinatura_id"] = escolhida["id"]
                    updates["plano"] = escolhida["plano"]
                    updates["status_assinatura"] = escolhida["status"]
                    updates["saldo_creditos_api"] = escolhida["saldo_creditos_api"]
            except Exception:
                pass
        elif text.startswith("CREDITOS_INCLUIDOS_SUCESSO:"):
            try:
                a = ast.literal_eval(text.split(":", 1)[1].strip())
                updates["saldo_creditos_api"] = a["saldo_creditos_api"]
                updates["status_operacao"] = "CREDITOS_INCLUIDOS"
            except Exception:
                pass

    # 2. Valida argumentos da chamada de ferramenta solicitada pelo LLM
    last_message = state["messages"][-1]
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        bloqueios: list[ToolMessage] = []
        motivo_bloqueio = None

        for tc in last_message.tool_calls:
            if tc["name"] == "incluir_creditos":
                args = tc["args"]
                qtd = int(args.get("quantidade", 0))
                updates["creditos_solicitados"] = qtd

                # Usa o status da assinatura que o LLM está tentando creditar
                assinatura_alvo = args.get("assinatura_id")
                status_alvo = status_por_assinatura.get(
                    assinatura_alvo,
                    updates.get("status_assinatura", state.get("status_assinatura")),
                )

                if qtd <= 0 or qtd > LIMITE_MAXIMO_CREDITOS_API:
                    motivo_bloqueio = (
                        f"Quantidade solicitada ({qtd} créditos) fora da faixa permitida (1 a {LIMITE_MAXIMO_CREDITOS_API})."
                    )
                elif status_alvo and str(status_alvo).upper() != "ATIVA":
                    motivo_bloqueio = (
                        f"A assinatura encontra-se com status '{status_alvo}'. Apenas assinaturas ATIVAS podem receber créditos."
                    )

                if motivo_bloqueio:
                    bloqueios.append(
                        ToolMessage(
                            tool_call_id=tc["id"],
                            name=tc["name"],
                            content=f"BLOQUEIO_REGRA_NEGOCIO: {motivo_bloqueio} Não prossiga com a inclusão.",
                        )
                    )

        if bloqueios:
            updates["violacao_regra"] = motivo_bloqueio
            updates["status_operacao"] = "RECUSADO_REGRA_NEGOCIO"
            updates["messages"] = bloqueios

    return updates


tool_execution_node = ToolNode(SAAS_TOOLS)


def final_response_node(state: SaasAgentState) -> dict:
    """Consolida o status final da execução antes do encerramento (END)."""
    status_atual = state.get("status_operacao", "CONCLUIDO")
    if status_atual == "EM_PROCESSAMENTO":
        if state.get("violacao_regra"):
            status_atual = "RECUSADO_REGRA_NEGOCIO"
        else:
            status_atual = "CONCLUIDO_CONSULTA_OU_RECUSA_ESCOPO"
    return {"status_operacao": status_atual}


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
