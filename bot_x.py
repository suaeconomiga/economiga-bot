import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import tempfile
import time
import unicodedata
import urllib.request
import requests

MODO_AQUECIMENTO = True
ARQUIVO_FILA = "fila_posts.json"
ARQUIVO_TOKEN = ".token_cache.enc"


def normalizar_nome(texto):
    return unicodedata.normalize("NFC", texto).strip().lower()


def obter_chave(nome):
    valor = os.getenv(nome)
    if not valor:
        raise RuntimeError(f"Secret '{nome}' não encontrado no GitHub Actions.")
    return valor.strip()


def _derivar_chaves(segredo):
    enc_key = hashlib.sha256(b"enc:" + segredo.encode("utf-8")).digest()
    mac_key = hashlib.sha256(b"mac:" + segredo.encode("utf-8")).digest()
    return enc_key, mac_key


def criptografar_texto(texto, segredo):
    enc_key, mac_key = _derivar_chaves(segredo)
    nonce = os.urandom(16)
    dados = texto.encode("utf-8")
    stream = bytearray()
    contador = 0
    while len(stream) < len(dados):
        bloco = hashlib.sha256(enc_key + nonce + contador.to_bytes(4, "big")).digest()
        stream.extend(bloco)
        contador += 1
    cifrado = bytes(a ^ b for a, b in zip(dados, stream[: len(dados)]))
    tag = hmac.new(mac_key, nonce + cifrado, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + tag + cifrado).decode("ascii")


def descriptografar_texto(token_b64, segredo):
    enc_key, mac_key = _derivar_chaves(segredo)
    bruto = base64.urlsafe_b64decode(token_b64.encode("ascii"))
    nonce, tag, cifrado = bruto[:16], bruto[16:48], bruto[48:]
    tag_esperada = hmac.new(mac_key, nonce + cifrado, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, tag_esperada):
        raise ValueError("Falha de integridade ao ler .token_cache.enc.")
    stream = bytearray()
    contador = 0
    while len(stream) < len(cifrado):
        bloco = hashlib.sha256(enc_key + nonce + contador.to_bytes(4, "big")).digest()
        stream.extend(bloco)
        contador += 1
    dados = bytes(a ^ b for a, b in zip(cifrado, stream[: len(cifrado)]))
    return dados.decode("utf-8")


# --- FUNÇÃO AQUI (substitui a autenticação antiga) ---
def obter_access_token_oauth2():
    client_id = obter_chave("X_CLIENT_ID")
    segredo_cache = (os.getenv("X_CLIENT_SECRET") or client_id).strip()

    if not os.path.exists(ARQUIVO_TOKEN):
        raise RuntimeError(
            "Autorização inicial pendente: rode primeiro o workflow 'Autorizar Conta X' na aba Actions."
        )

    with open(ARQUIVO_TOKEN, "r", encoding="utf-8") as f:
        refresh_token = descriptografar_texto(f.read().strip(), segredo_cache)

    resp = requests.post(
        "https://api.x.com/2/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            "client_id": client_id,
        },
        timeout=30,
    )

    if resp.status_code != 200:
        raise RuntimeError(
            f"Erro ao renovar token OAuth 2.0 ({resp.status_code}): {resp.text}"
        )

    tokens = resp.json()
    novo_access = tokens["access_token"]
    novo_refresh = tokens.get("refresh_token", refresh_token)

    with open(ARQUIVO_TOKEN, "w", encoding="utf-8") as f:
        f.write(criptografar_texto(novo_refresh, segredo_cache))

    return novo_access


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


def upload_imagem_v2(access_token, caminho_arquivo):
    mime_type = mimetypes.guess_type(caminho_arquivo)[0] or "image/jpeg"
    with open(caminho_arquivo, "rb") as img:
        resp = requests.post(
            "https://api.x.com/2/media/upload",
            headers={"Authorization": f"Bearer {access_token}"},
            files={"media": (os.path.basename(caminho_arquivo), img, mime_type)},
            data={"media_category": "tweet_image", "media_type": mime_type},
            timeout=30,
        )

    if resp.status_code not in (200, 201, 202):
        raise RuntimeError(f"Erro no upload de imagem ({resp.status_code}): {resp.text}")

    return str(resp.json()["data"]["id"])


def subir_imagens(access_token, caminhos):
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
                media_ids.append(upload_imagem_v2(access_token, caminho_temp))
            finally:
                if os.path.exists(caminho_temp):
                    os.remove(caminho_temp)
        else:
            caminho_real = resolver_caminho_imagem(origem)
            media_ids.append(upload_imagem_v2(access_token, caminho_real))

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


def publicar_item(access_token, item):
    validar_post(item)
    tipo = item.get("tipo", "thread")
    tweets = item["tweets"]
    ultimo_id = None

    quote_id = None
    if tipo == "quote":
        quote_id = extrair_tweet_id(item["url_tweet_citado"])

    for idx, t in enumerate(tweets):
        texto = t["texto"]
        media_ids = subir_imagens(access_token, t.get("imagens", []))

        payload = {"text": texto}
        if media_ids:
            payload["media"] = {"media_ids": media_ids}

        if idx == 0:
            if quote_id:
                payload["quote_tweet_id"] = quote_id
        else:
            time.sleep(4)
            payload["reply"] = {"in_reply_to_tweet_id": ultimo_id}

        resp = requests.post(
            "https://api.x.com/2/tweets",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30,
        )

        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Erro ao publicar tweet ({resp.status_code}): {resp.text}")

        ultimo_id = resp.json()["data"]["id"]
        print(f"[{item['id']}] Tweet {idx + 1}/{len(tweets)} publicado! ID: {ultimo_id}")


def executar():
    with open(ARQUIVO_FILA, "r", encoding="utf-8") as f:
        fila = json.load(f)

    proximo = next((item for item in fila if not item.get("postado", False)), None)
    if not proximo:
        print("Nenhum post pendente na fila_posts.json.")
        return

    access_token = obter_access_token_oauth2()
    publicar_item(access_token, proximo)

    proximo["postado"] = True
    with open(ARQUIVO_FILA, "w", encoding="utf-8") as f:
        json.dump(fila, f, ensure_ascii=False, indent=2)

    print(f"Publicação '{proximo['id']}' concluída e marcada como postada.")


if __name__ == "__main__":
    executar()
