import os
import httpx
from langchain_core.tools import tool
from pydantic import BaseModel, Field


SAAS_API_URL = os.getenv("SAAS_API_BASE_URL", "http://localhost:8002")
LIMITE_MAXIMO_CREDITOS_API = 3000
TIMEOUT_SEGUNDOS = 10.0


def _format_http_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        detail = exc.response.text
        if status == 404:
            return f"Erro HTTP 404 (Não Encontrado): Recurso inexistente na API SaaS. Detalhe: {detail}"
        if status == 422:
            return f"Erro HTTP 422 (Dados Inválidos): Parâmetros rejeitados pelo contrato da API. Detalhe: {detail}"
        return f"Erro HTTP {status} na API SaaS: {detail}"
    if isinstance(exc, httpx.TimeoutException):
        return f"Erro de Timeout: A API SaaS excedeu o tempo limite de resposta ({int(TIMEOUT_SEGUNDOS)}s)."
    return f"Erro de conexão com a API SaaS: {str(exc)}"


class BuscarEmpresaInput(BaseModel):
    nome: str = Field(..., min_length=2, description="Nome fantasia (ou parte dele) da empresa cliente.")


@tool(args_schema=BuscarEmpresaInput)
def buscar_empresa(nome: str) -> str:
    """Busca empresas clientes pelo nome fantasia (GET /empresas?nome=...) para obter empresa_id, nome_fantasia, cnpj e dominio_corporativo. Pode retornar nenhuma, uma ou várias empresas."""
    try:
        with httpx.Client(base_url=SAAS_API_URL, timeout=TIMEOUT_SEGUNDOS) as client:
            response = client.get("/empresas", params={"nome": nome.strip()})
            response.raise_for_status()
            empresas = response.json()
            if not empresas:
                return f"RESULTADO_VAZIO: Nenhuma empresa encontrada para '{nome}'."
            if len(empresas) > 1:
                return f"RESULTADO_AMBIGUO: {len(empresas)} empresas encontradas para '{nome}': {empresas}"
            return f"EMPRESA_ENCONTRADA: {empresas[0]}"
    except Exception as exc:
        return _format_http_error(exc)


class ConsultarAssinaturaInput(BaseModel):
    empresa_id: int = Field(..., gt=0, description="ID numérico positivo da empresa (obtido via buscar_empresa).")


@tool(args_schema=ConsultarAssinaturaInput)
def consultar_assinatura(empresa_id: int) -> str:
    """Consulta as assinaturas da empresa (GET /assinaturas/{empresa_id}), retornando id (assinatura_id), plano, status, saldo_creditos_api e limite_usuarios."""
    try:
        with httpx.Client(base_url=SAAS_API_URL, timeout=TIMEOUT_SEGUNDOS) as client:
            response = client.get(f"/assinaturas/{empresa_id}")
            response.raise_for_status()
            assinaturas = response.json()
            if not assinaturas:
                return f"RESULTADO_VAZIO: Nenhuma assinatura encontrada para a empresa_id {empresa_id}."
            return f"ASSINATURAS_ENCONTRADAS: {assinaturas}"
    except Exception as exc:
        return _format_http_error(exc)


class IncluirCreditosInput(BaseModel):
    assinatura_id: int = Field(..., gt=0, description="ID numérico positivo da assinatura (obtido via consultar_assinatura).")
    quantidade: int = Field(
        ...,
        gt=0,
        le=LIMITE_MAXIMO_CREDITOS_API,
        description="Quantidade positiva de créditos de API a incluir (máximo permitido: 3000 por operação).",
    )
    motivo: str = Field(..., min_length=3, description="Justificativa operacional da inclusão de créditos.")


@tool(args_schema=IncluirCreditosInput)
def incluir_creditos(assinatura_id: int, quantidade: int, motivo: str) -> str:
    """Inclui créditos extras de API em uma assinatura ATIVA (POST /assinaturas/{assinatura_id}/creditos). Limite máximo: 3000 créditos por operação. Só use após validar que a assinatura está ativa."""
    if quantidade <= 0:
        return "VALIDACAO_RECUSADA: A quantidade de créditos deve ser estritamente maior que zero."
    if quantidade > LIMITE_MAXIMO_CREDITOS_API:
        return (
            f"VALIDACAO_RECUSADA: A quantidade solicitada ({quantidade}) excede o teto operacional "
            f"de {LIMITE_MAXIMO_CREDITOS_API} créditos por operação."
        )

    try:
        with httpx.Client(base_url=SAAS_API_URL, timeout=TIMEOUT_SEGUNDOS) as client:
            response = client.post(
                f"/assinaturas/{assinatura_id}/creditos",
                json={"quantidade": quantidade, "motivo": motivo.strip()},
            )
            response.raise_for_status()
            return f"CREDITOS_INCLUIDOS_SUCESSO: {response.json()}"
    except Exception as exc:
        return _format_http_error(exc)


SAAS_TOOLS = [
    buscar_empresa,
    consultar_assinatura,
    incluir_creditos,
]