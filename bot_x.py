import json
import os
import re
import tempfile
import time
import unicodedata
import urllib.request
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


def conectar_x():
    api_key = obter_chave("X_API_KEY")
    api_secret = obter_chave("X_API_SECRET")
    access_token = obter_chave("X_ACCESS_TOKEN")
    access_secret = obter_chave("X_ACCESS_SECRET")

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

    return client_v2, api_v1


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
    arquivos_raiz = [f for f in os.listdir(".") if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
    raise FileNotFoundError(
        f"Imagem '{caminho}' não encontrada.\n"
        f"Arquivos dentro de 'imagens/': {arquivos_imagens}\n"
        f"Imagens soltas na raiz: {arquivos_raiz}"
    )


def subir_imagens(api_v1, caminhos):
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
                midia = api_v1.media_upload(filename=caminho_temp)
                media_ids.append(midia.media_id)
            finally:
                if os.path.exists(caminho_temp):
                    os.remove(caminho_temp)
        else:
            caminho_real = resolver_caminho_imagem(origem)
            midia = api_v1.media_upload(filename=caminho_real)
            media_ids.append(midia.media_id)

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


def publicar_item(client_v2, api_v1, item):
    validar_post(item)
    tipo = item.get("tipo", "thread")
    tweets = item["tweets"]
    ultimo_id = None

    quote_id = None
    if tipo == "quote":
        quote_id = extrair_tweet_id(item["url_tweet_citado"])

    for idx, t in enumerate(tweets):
        texto = t["texto"]
        media_ids = subir_imagens(api_v1, t.get("imagens", []))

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

    client_v2, api_v1 = conectar_x()
    publicar_item(client_v2, api_v1, proximo)

    proximo["postado"] = True
    with open(ARQUIVO_FILA, "w", encoding="utf-8") as f:
        json.dump(fila, f, ensure_ascii=False, indent=2)

    print(f"Publicação '{proximo['id']}' concluída e marcada como postada.")


if __name__ == "__main__":
    executar()
