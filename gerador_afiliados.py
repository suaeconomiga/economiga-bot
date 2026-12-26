import os
import json
import re
import requests
from bs4 import BeautifulSoup
from google import genai

# Configurações
FILA_PATH = "fila_posts.json"
LINKS_PATH = "links_pendentes.txt"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-BR,pt;q=0.9"
}

def extrair_dados_produto(url_afiliado):
    """Segue o link encurtado, extrai título, descrição e foto oficial do produto."""
    resp = requests.get(url_afiliado, headers=HEADERS, allow_redirects=True, timeout=15)
    soup = BeautifulSoup(resp.text, "html.parser")

    # Título (Amazon / Shopee / OpenGraph)
    titulo = ""
    el_titulo = soup.find(id="productTitle") or soup.find("meta", property="og:title")
    if el_titulo:
        titulo = el_titulo.get("content") if el_titulo.name == "meta" else el_titulo.get_text(strip=True)

    # Descrição / Sinopse
    descricao = ""
    el_desc = (
        soup.find(id="bookDescription_feature_div")
        or soup.find(id="feature-bullets")
        or soup.find("meta", property="og:description")
    )
    if el_desc:
        descricao = el_desc.get("content") if el_desc.name == "meta" else el_desc.get_text(" ", strip=True)

    # Foto principal oficial do produto
    imagem_url = ""
    el_img = (
        soup.find(id="landingImage")
        or soup.find(id="imgBlkFront")
        or soup.find("meta", property="og:image")
    )
    if el_img:
        if el_img.name == "meta":
            imagem_url = el_img.get("content", "")
        else:
            # Tenta pegar a versão em alta resolução da Amazon
            dynamic = el_img.get("data-a-dynamic-image")
            if dynamic:
                try:
                    urls_dict = json.loads(dynamic)
                    imagem_url = max(urls_dict.keys(), key=lambda u: urls_dict[u][0] * urls_dict[u][1])
                except Exception:
                    imagem_url = el_img.get("src", "")
            else:
                imagem_url = el_img.get("src", "")

    return {
        "titulo": titulo[:200],
        "descricao": descricao[:1200],
        "imagem_url": imagem_url,
        "link_afiliado": url_afiliado.strip()
    }

def gerar_copy_economiga(dados_produto):
    """Usa o Gemini para analisar o produto e escrever no tom exato da @asuaeconomiga."""
    client = genai.Client(api_key=GEMINI_API_KEY)

    prompt = f"""
Você é a persona do perfil @asuaeconomiga no Threads.
Sua personalidade:
- Escreve tudo em letras minúsculas, de forma natural, conversacional e direta (como uma amiga sincera mandando áudio/mensagem).
- Usa abreviações naturais de internet brasileira com moderação ("q", "vc", "vcs", "pra", "pro", "tô").
- É cética com promessas exageradas, valoriza custo-benefício real, boas histórias e achados que realmente valem a pena.
- NUNCA usa hashtags, NUNCA usa emojis exagerados, NUNCA usa linguagem de vendedor ("compre agora!", "imperdível!", "link na bio!", "corre!").

Analise este produto e escreva APENAS o texto do POST PRINCIPAL (máximo de 380 caracteres, dividido em 2 ou 3 parágrafos curtos com \\n\\n).
IMPORTANTE: NÃO inclua nenhum link no post principal — o foco é gerar curiosidade e identificação genuína sobre o produto/história.

Produto: {dados_produto['titulo']}
Detalhes/Sinopse: {dados_produto['descricao']}

Responda apenas com o texto final do post principal, sem aspas e sem comentários extras.
"""
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    return response.text.strip()

def processar_fila():
    if not os.path.exists(LINKS_PATH):
        print("Nenhum arquivo links_pendentes.txt encontrado.")
        return

    with open(LINKS_PATH, "r", encoding="utf-8") as f:
        links = [l.strip() for l in f if l.strip() and not l.startswith("#")]

    if not links:
        print("Nenhum link novo na fila para processar.")
        return

    with open(FILA_PATH, "r", encoding="utf-8") as f:
        fila = json.load(f)

    # Verifica o ritmo: exige pelo menos 3 posts orgânicos desde o último afiliado
    organicos_desde_ultimo_link = 0
    for item in reversed(fila):
        if item["id"].startswith("afiliado_"):
            break
        organicos_desde_ultimo_link += 1

    if organicos_desde_ultimo_link < 3 and any(i["id"].startswith("afiliado_") for i in fila):
        print(f"Aguardando ritmo 3:1 (apenas {organicos_desde_ultimo_link} posts orgânicos desde o último link).")
        return

    link_atual = links.pop(0)
    print(f"Analisando produto: {link_atual}")
    dados = extrair_dados_produto(link_atual)
    texto_principal = gerar_copy_economiga(dados)

    proximo_num = sum(1 for i in fila if i["id"].startswith("afiliado_")) + 1
    novo_bloco = {
        "id": f"afiliado_{proximo_num:02d}_auto",
        "postado": False,
        "tipo": "thread",
        "posts": [
            {
                "texto": texto_principal,
                "imagens": [dados["imagem_url"]] if dados["imagem_url"] else []
            },
            {
                "texto": f"pra quem pediu ou quiser conferir onde eu peguei: {dados['link_afiliado']}",
                "imagens": []
            }
        ]
    }

    fila.append(novo_bloco)

    with open(FILA_PATH, "w", encoding="utf-8") as f:
        json.dump(fila, f, ensure_ascii=False, indent=2)

    with open(LINKS_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(links) + ("\n" if links else ""))

    print(f"Post {novo_bloco['id']} criado com sucesso e adicionado à fila!")

if __name__ == "__main__":
    processar_fila()
