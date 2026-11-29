from agent.graph import build_saas_graph

saas_graph = build_saas_graph()

# Gera os bytes da imagem PNG usando a API pública mermaid.ink
png_bytes = saas_graph.get_graph().draw_mermaid_png()

with open("grafo_saas.png", "wb") as f:
    f.write(png_bytes)

print("Diagrama salvo com sucesso em grafo_saas.png")