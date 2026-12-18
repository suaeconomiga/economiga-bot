import json
import os
import re
import tempfile
import time
import unicodedata
import urllib.request
import requests
from requests_oauthlib import OAuth1
import tweepy

MODO_AQUECIMENTO = True
ARQUIVO_FILA = "fila_posts.json"


def normalizar_nome(texto):
    return unicodedata.normalize("NFC", texto).strip().lower()


def obter_chave(nome):
    valor = os.getenv(nome)
    if not valor:
        raise RuntimeError(f"Secret '{nome}' não encontrado no GitHub Actions.")
    return valor.strip()


def diagnosticar_formato_chaves(api_key, api_secret, access_token, access_secret):
    problemas = []
    if api_key.startswith("AAAA") or "%" in api_key:
        problemas.append("X_API_KEY parece ser um Bearer Token (deve ser a API Key de Consumer Keys).")
    if "_" in api_key or ":" in api_key or len(api_key) > 35:
        problemas.append("X_API_KEY parece ser o OAuth 2.0 Client ID (use a API Key de Consumer Keys).")
    if "-" not in access_token:
        problemas.append("X_ACCESS_TOKEN inválida: o Access Token precisa ter números e hífen (ex: 123456-xxxx).")
    if len(api_secret) < 35:
        problemas.append("X_API_SECRET está curta demais (verifique se copiou o API Key Secret completo).")
    if len(access_secret) < 35:
        problemas.append("X_ACCESS_SECRET está curta demais (verifique se copiou o Access Token Secret completo).")

    print(
        f"Diagnóstico de tamanho das chaves -> "
        f"API_KEY: {len(api_key)} chars | API_SECRET: {len(api_secret)} chars | "
        f"ACCESS_TOKEN: {len(access_token)} chars (tem hífen: {'-' in access_token}) | "
        f"ACCESS_SECRET: {len(access_secret)} chars"
    )
    if problemas:
        raise ValueError("Chaves inválidas nos Secrets do GitHub:\n- " + "\n- ".join(problemas))


def conectar_x():
    api_key = obter_chave("X_API_KEY")
    api_secret = obter_chave("X_API_SECRET")
    access_token = obter_chave("X_ACCESS_TOKEN")
    access_secret = obter_chave("X_ACCESS_SECRET")

    diagnosticar_formato_chaves(api_key, api_secret, access_token, access_secret)

    client_v2 = tweepy.Client(
        consumer_key=api_key,
        consumer_secret=api_secret,
        access_token=access_token,
        access_token_secret=access_secret,
    )

    auth = tweepy.OAuth1UserHandler(
        api_key, api_secret, access_token, access_secret
    )
    api_v1 = tweepy.API(auth)
    oauth1_req = OAuth1(api_key, api_secret, access_token, access_secret)

    # Valida a conta antes de tentar subir imagens
    try:
        me = client_v2.get_me(user_auth=True)
        print(f"Autenticado com sucesso na conta: @{me.data.username}")
    except Exception as e:
        raise RuntimeError(
            f"Falha ao autenticar no X ({e}). Confira se:\n"
            "1) O App está dentro de um Project no X Developer Portal (não Standalone);\n"
            "2) Em User authentication settings, OAuth 1.0a está ativado como 'Web App, Automated App or Bot' com 'Read and write';\n"
            "3) As 4 chaves nos Secrets do GitHub são de Consumer Keys e Authentication Tokens."
        )

    return client_v2, api_v1, oauth1_req


def extrair_tweet_id(url):
    match = re.search(r"/status/(\d+)", url)
    if not match:
        raise ValueError(f"URL de tweet inválida para quote: {url}")
    return match.group(1)


def tamanho_efetivo_tweet(texto):
    texto_sem_urls = re.sub(r"https?://\S+", "x" * 23, texto)
    return len(texto_sem_urls)


def resolver_caminho_imagem(caminho):
    if os.path.exists(caminho):
        return caminho

    pasta = os.path.dirname(caminho) or "."
    nome_base = normalizar_nome(os.path.splitext(os.path.basename(caminho))[0])

    for diretorio in [pasta, "."]:
        if os.path.isdir(diretorio):
            for arquivo in os.listdir(diretorio):
                base_atual = normalizar_nome(os.path.splitext(arquivo)[0])
                if base_atual == nome_base:
                    encontrado = os.path.join(diretorio, arquivo) if diretorio != "." else arquivo
                    print(f"Aviso: usando '{encontrado}' no lugar de '{caminho}'.")
                    return encontrado

    arquivos_imagens = os.listdir("imagens") if os.path.isdir("imagens") else ["(pasta imagens não encontrada)"]
    raise FileNotFoundError(
        f"Imagem '{caminho}' não encontrada. Arquivos em 'imagens/': {arquivos_imagens}"
    )


def upload_arquivo_x(api_v1, oauth1_req, caminho_arquivo):
    # Tenta primeiro o upload padrão v1.1; se o X retornar 400/215, usa o endpoint v2
    try:
        midia = api_v1.media_upload(filename=caminho_arquivo)
        return str(midia.media_id)
    except tweepy.errors.HTTPException as erro_v1:
        print(f"Upload v1.1 recusado ({erro_v1}), enviando via API v2...")
        with open(caminho_arquivo, "rb") as img:
            resp = requests.post(
                "https://api.x.com/2/media/upload",
                auth=oauth1_req,
                files={"media": img},
                data={"media_category": "tweet_image"},
                timeout=30,
            )
        if resp.status_code not in (200, 201, 202):
            raise RuntimeError(f"Erro no upload v2 ({resp.status_code}): {resp.text}")
        dados = resp.json()
        return str(dados["data"]["id"])


def subir_imagens(api_v1, oauth1_req, caminhos):
    if not caminhos:
        return None

    media_ids = []
    for origem in caminhos[:4]:
        if origem.startswith(("http://", "https://")):
            sufixo = os.path.splitext(origem.split("?")[0])[1] or ".jpg"
            with tempfile.NamedTemporaryFile(delete=False, suffix=sufixo) as tmp:
                caminho_temp = tmp.name
            try:
                urllib.request.urlretrieve(origem, caminho_temp)
                media_ids.append(upload_arquivo_x(api_v1, oauth1_req, caminho_temp))
            finally:
                if os.path.exists(caminho_temp):
                    os.remove(caminho_temp)
        else:
            caminho_real = resolver_caminho_imagem(origem)
            media_ids.append(upload_arquivo_x(api_v1, oauth1_req, caminho_real))

    return media_ids


def validar_post(item):
    tweets = item.get("tweets", [])
    if not tweets:
        raise ValueError(f"Item '{item['id']}' não possui tweets.")

    for idx, t in enumerate(tweets):
        texto = t.get("texto", "")
        tamanho = tamanho_efetivo_tweet(texto)
        if tamanho > 280:
            raise ValueError(
                f"Item '{item['id']}', tweet {idx + 1} excede 280 caracteres ({tamanho})."
            )
        if MODO_AQUECIMENTO and ("http://" in texto or "https://" in texto):
            raise ValueError(
                f"MODO_AQUECIMENTO ativo: link bloqueado no item '{item['id']}', tweet {idx + 1}."
            )


def publicar_item(client_v2, api_v1, oauth1_req, item):
    validar_post(item)
    tipo = item.get("tipo", "thread")
    tweets = item["tweets"]
    ultimo_id = None

    quote_id = None
    if tipo == "quote":
        quote_id = extrair_tweet_id(item["url_tweet_citado"])

    for idx, t in enumerate(tweets):
        texto = t["texto"]
        media_ids = subir_imagens(api_v1, oauth1_req, t.get("imagens", []))

        kwargs = {"text": texto}
        if media_ids:
            kwargs["media_ids"] = media_ids

        if idx == 0:
            if quote_id:
                kwargs["quote_tweet_id"] = quote_id
        else:
            time.sleep(4)
            kwargs["in_reply_to_tweet_id"] = ultimo_id

        resposta = client_v2.create_tweet(**kwargs)
        ultimo_id = resposta.data["id"]
        print(f"[{item['id']}] Tweet {idx + 1}/{len(tweets)} publicado! ID: {ultimo_id}")


def executar():
    with open(ARQUIVO_FILA, "r", encoding="utf-8") as f:
        fila = json.load(f)

    proximo = next((item for item in fila if not item.get("postado", False)), None)
    if not proximo:
        print("Nenhum post pendente na fila_posts.json.")
        return

    client_v2, api_v1, oauth1_req = conectar_x()
    publicar_item(client_v2, api_v1, oauth1_req, proximo)

    proximo["postado"] = True
    with open(ARQUIVO_FILA, "w", encoding="utf-8") as f:
        json.dump(fila, f, ensure_ascii=False, indent=2)

    print(f"Publicação '{proximo['id']}' concluída e marcada como postada.")


if __name__ == "__main__":
    executar()
