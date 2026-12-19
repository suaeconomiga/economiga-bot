import base64
import hashlib
import hmac
import json
import os
import time
import unicodedata
import urllib.parse
import requests

ARQUIVO_FILA = "fila_posts.json"
ARQUIVO_TOKEN = ".threads_token.enc"
BASE_URL_API = "https://graph.threads.net/v1.0"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com/suaeconomiga/economiga-bot/main"


def obter_env(nome):
    valor = os.getenv(nome)
    if not valor:
        raise RuntimeError(f"Secret '{nome}' não encontrado no GitHub Actions.")
    return valor.strip()


def _derivar_chaves(segredo):
    enc_key = hashlib.sha256(b"threads-enc:" + segredo.encode("utf-8")).digest()
    mac_key = hashlib.sha256(b"threads-mac:" + segredo.encode("utf-8")).digest()
    return enc_key, mac_key


def criptografar_dados(dados_dict, segredo):
    enc_key, mac_key = _derivar_chaves(segredo)
    nonce = os.urandom(16)
    bruto = json.dumps(dados_dict).encode("utf-8")
    stream = bytearray()
    contador = 0
    while len(stream) < len(bruto):
        stream.extend(hashlib.sha256(enc_key + nonce + contador.to_bytes(4, "big")).digest())
        contador += 1
    cifrado = bytes(a ^ b for a, b in zip(bruto, stream[: len(bruto)]))
    tag = hmac.new(mac_key, nonce + cifrado, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + tag + cifrado).decode("ascii")


def descriptografar_dados(token_b64, segredo):
    enc_key, mac_key = _derivar_chaves(segredo)
    bruto = base64.urlsafe_b64decode(token_b64.encode("ascii"))
    nonce, tag, cifrado = bruto[:16], bruto[16:48], bruto[48:]
    tag_esperada = hmac.new(mac_key, nonce + cifrado, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, tag_esperada):
        raise ValueError("Falha de integridade ao ler .threads_token.enc.")
    stream = bytearray()
    contador = 0
    while len(stream) < len(cifrado):
        stream.extend(hashlib.sha256(enc_key + nonce + contador.to_bytes(4, "big")).digest())
        contador += 1
    dados = bytes(a ^ b for a, b in zip(cifrado, stream[: len(cifrado)]))
    return json.loads(dados.decode("utf-8"))


def trocar_por_token_longa_duracao(short_token, app_secret):
    resp = requests.get(
        f"{BASE_URL_API}/access_token",
        params={
            "grant_type": "th_exchange_token",
            "client_secret": app_secret,
            "access_token": short_token,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Erro ao converter token do Threads ({resp.status_code}): {resp.text}")
    dados = resp.json()
    return {
        "access_token": dados["access_token"],
        "expira_em": time.time() + int(dados.get("expires_in", 5184000)),
    }


def renovar_token_longa_duracao(long_token):
    resp = requests.get(
        f"{BASE_URL_API}/refresh_access_token",
        params={
            "grant_type": "th_refresh_token",
            "access_token": long_token,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Erro ao renovar token do Threads ({resp.status_code}): {resp.text}")
    dados = resp.json()
    return {
        "access_token": dados["access_token"],
        "expira_em": time.time() + int(dados.get("expires_in", 5184000)),
    }


def obter_access_token():
    app_secret = obter_env("THREADS_APP_SECRET")

    if os.path.exists(ARQUIVO_TOKEN):
        with open(ARQUIVO_TOKEN, "r", encoding="utf-8") as f:
            estado = descriptografar_dados(f.read().strip(), app_secret)
        # Renova automaticamente se faltar menos de 10 dias para vencer
        if estado.get("expira_em", 0) - time.time() < 10 * 86400:
            print("Renovando token de longa duração do Threads...")
            estado = renovar_token_longa_duracao(estado["access_token"])
            with open(ARQUIVO_TOKEN, "w", encoding="utf-8") as f:
                f.write(criptografar_dados(estado, app_secret))
        return estado["access_token"]

    token_inicial = obter_env("THREADS_INITIAL_TOKEN")
    print("Configurando token de longa duração (60 dias) pela primeira vez...")
    try:
        estado = trocar_por_token_longa_duracao(token_inicial, app_secret)
    except Exception:
        # Caso o token colado já seja de longa duração
        estado = renovar_token_longa_duracao(token_inicial)

    with open(ARQUIVO_TOKEN, "w", encoding="utf-8") as f:
        f.write(criptografar_dados(estado, app_secret))
    return estado["access_token"]


def normalizar_nome(texto):
    return unicodedata.normalize("NFC", texto).strip().lower()


def resolver_url_imagem(caminho):
    if caminho.startswith(("http://", "https://")):
        return caminho

    caminho_real = None
    if os.path.exists(caminho):
        caminho_real = caminho
    else:
        pasta = os.path.dirname(caminho) or "."
        nome_base = normalizar_nome(os.path.splitext(os.path.basename(caminho))[0])
        for diretorio in [pasta, "imagens", "."]:
            if os.path.isdir(diretorio):
                for arquivo in os.listdir(diretorio):
                    if normalizar_nome(os.path.splitext(arquivo)[0]) == nome_base:
                        caminho_real = os.path.join(diretorio, arquivo) if diretorio != "." else arquivo
                        break
            if caminho_real:
                break

    if not caminho_real:
        raise FileNotFoundError(f"Imagem '{caminho}' não encontrada no repositório.")

    caminho_limpo = caminho_real.lstrip("./").replace("\\", "/")
    partes_url = [urllib.parse.quote(p) for p in caminho_limpo.split("/")]
    return f"{GITHUB_RAW_BASE}/" + "/".join(partes_url)


def aguardar_container(access_token, container_id):
    for _ in range(15):
        resp = requests.get(
            f"{BASE_URL_API}/{container_id}",
            params={"fields": "status,error_message", "access_token": access_token},
            timeout=30,
        )
        if resp.status_code == 200:
            dados = resp.json()
            status = dados.get("status")
            if status == "FINISHED":
                return
            if status == "ERROR":
                raise RuntimeError(f"Erro ao processar mídia no Threads: {dados.get('error_message')}")
        time.sleep(3)


def criar_e_publicar_post(access_token, texto, imagens=None, reply_to_id=None):
    imagens = (imagens or [])[:10]

    if len(texto) > 500:
        raise ValueError(f"Texto excede 500 caracteres do Threads ({len(texto)} chars).")

    if not imagens:
        payload = {
            "media_type": "TEXT",
            "text": texto,
            "access_token": access_token,
        }
        if reply_to_id:
            payload["reply_to_id"] = reply_to_id

        resp = requests.post(f"{BASE_URL_API}/me/threads", data=payload, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Erro ao criar post de texto ({resp.status_code}): {resp.text}")
        creation_id = resp.json()["id"]

    elif len(imagens) == 1:
        url_img = resolver_url_imagem(imagens[0])
        payload = {
            "media_type": "IMAGE",
            "image_url": url_img,
            "text": texto,
            "access_token": access_token,
        }
        if reply_to_id:
            payload["reply_to_id"] = reply_to_id

        resp = requests.post(f"{BASE_URL_API}/me/threads", data=payload, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Erro ao criar post com imagem ({resp.status_code}): {resp.text}")
        creation_id = resp.json()["id"]
        aguardar_container(access_token, creation_id)

    else:
        children_ids = []
        for img in imagens:
            url_img = resolver_url_imagem(img)
            r_item = requests.post(
                f"{BASE_URL_API}/me/threads",
                data={
                    "media_type": "IMAGE",
                    "image_url": url_img,
                    "is_carousel_item": "true",
                    "access_token": access_token,
                },
                timeout=30,
            )
            if r_item.status_code != 200:
                raise RuntimeError(f"Erro ao criar item de carrossel ({r_item.status_code}): {r_item.text}")
            item_id = r_item.json()["id"]
            aguardar_container(access_token, item_id)
            children_ids.append(item_id)

        payload = {
            "media_type": "CAROUSEL",
            "children": ",".join(children_ids),
            "text": texto,
            "access_token": access_token,
        }
        if reply_to_id:
            payload["reply_to_id"] = reply_to_id

        resp = requests.post(f"{BASE_URL_API}/me/threads", data=payload, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Erro ao criar carrossel ({resp.status_code}): {resp.text}")
        creation_id = resp.json()["id"]
        aguardar_container(access_token, creation_id)

    time.sleep(2)
    pub = requests.post(
        f"{BASE_URL_API}/me/threads_publish",
        data={"creation_id": creation_id, "access_token": access_token},
        timeout=30,
    )
    if pub.status_code != 200:
        raise RuntimeError(f"Erro ao publicar no Threads ({pub.status_code}): {pub.text}")

    return pub.json()["id"]


def executar():
    with open(ARQUIVO_FILA, "r", encoding="utf-8") as f:
        fila = json.load(f)

    proximo = next((item for item in fila if not item.get("postado", False)), None)
    if not proximo:
        print("Nenhum achadinho pendente na fila_posts.json.")
        return

    # Aceita tanto a chave nova 'posts' quanto a antiga 'tweets' para manter compatibilidade
    blocos = proximo.get("posts") or proximo.get("tweets") or []
    if not blocos:
        raise ValueError(f"Item '{proximo['id']}' não possui posts para publicar.")

    access_token = obter_access_token()
    ultimo_id = None

    for idx, bloco in enumerate(blocos):
        if idx > 0:
            time.sleep(5)
        ultimo_id = criar_e_publicar_post(
            access_token=access_token,
            texto=bloco["texto"],
            imagens=bloco.get("imagens", []),
            reply_to_id=ultimo_id,
        )
        print(f"[{proximo['id']}] Post {idx + 1}/{len(blocos)} publicado no Threads! ID: {ultimo_id}")

    proximo["postado"] = True
    with open(ARQUIVO_FILA, "w", encoding="utf-8") as f:
        json.dump(fila, f, ensure_ascii=False, indent=2)

    print(f"Achadinho '{proximo['id']}' publicado com sucesso no @asuaeconomiga!")


if __name__ == "__main__":
    executar()
