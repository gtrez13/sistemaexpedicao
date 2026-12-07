#!/usr/bin/env python3
"""Reautoriza a loja da Shopee quando o refresh_token vence (Biel 07/12: a Partner Key venceu em 26/11, o sistema não
conseguiu renovar o acesso e o refresh_token expirou junto).

Uso (na pasta do backend):
  venv/bin/python shopee_autorizar.py link [https://dominio-de-redirect]
      -> imprime o link de autorização (vale 5 min). Abra, entre com a conta da LOJA e autorize.
         O navegador vai para o redirect com ?code=...&shop_id=... na barra de endereço (a página pode nem abrir: tudo bem).
  venv/bin/python shopee_autorizar.py token "<endereço inteiro que ficou na barra>"
  venv/bin/python shopee_autorizar.py token <code> <shop_id>
      -> troca o code (vale 10 min, uma vez só) por access_token + refresh_token novos e grava no .env (backup antes).
Depois: sudo systemctl restart <serviço>.

O redirect tem que ser do domínio cadastrado no app (Shopee Open Platform > app > Edit > Live Redirect URL Domain).
Padrão: SHOPEE_REDIRECT do .env, senão https://www.lhvmed.com.br
"""
import hashlib
import hmac
import os
import shutil
import sys
import time
import urllib.parse

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
ENV = os.path.join(BASE, ".env")


def _env():
    out = {}
    with open(ENV, encoding="utf-8") as f:
        for linha in f:
            linha = linha.strip()
            if not linha or linha.startswith("#") or "=" not in linha:
                continue
            k, v = linha.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _gravar(novos):
    """Troca só as linhas dessas chaves no .env (acrescenta se faltar). Backup .env.bak_shopee_<data>."""
    bk = f"{ENV}.bak_shopee_{time.strftime('%Y%m%d%H%M%S')}"
    shutil.copy2(ENV, bk)
    with open(ENV, encoding="utf-8") as f:
        linhas = f.read().splitlines()
    feitos = set()
    for i, linha in enumerate(linhas):
        k = linha.split("=", 1)[0].strip() if "=" in linha and not linha.lstrip().startswith("#") else None
        if k in novos:
            linhas[i] = f"{k}={novos[k]}"
            feitos.add(k)
    for k, v in novos.items():
        if k not in feitos:
            linhas.append(f"{k}={v}")
    with open(ENV, "w", encoding="utf-8") as f:
        f.write("\n".join(linhas) + "\n")
    return bk


cfg = _env()
PID = int(cfg["SHOPEE_PARTNER_ID"])
KEY = cfg["SHOPEE_PARTNER_KEY"].strip()
TESTE = str(cfg.get("SHOPEE_ENV", "")).strip().lower() in ("test", "teste", "sandbox")
HOST = cfg.get("SHOPEE_HOST") or ("https://partner.test-stable.shopeemobile.com" if TESTE else "https://partner.shopeemobile.com")


def _assinar(path, ts):
    return hmac.new(KEY.encode(), f"{PID}{path}{ts}".encode(), hashlib.sha256).hexdigest()


def link(redirect):
    path, ts = "/api/v2/shop/auth_partner", int(time.time())
    return (f"{HOST}{path}?partner_id={PID}&timestamp={ts}&sign={_assinar(path, ts)}"
            f"&redirect={urllib.parse.quote(redirect, safe='')}")


def token(code, shop_id):
    path, ts = "/api/v2/auth/token/get", int(time.time())
    r = requests.post(f"{HOST}{path}", params={"partner_id": PID, "timestamp": ts, "sign": _assinar(path, ts)},
                      json={"code": code, "shop_id": int(shop_id), "partner_id": PID}, timeout=30)
    try:
        j = r.json()
    except Exception:
        j = {"error": f"HTTP {r.status_code}", "message": r.text[:300]}
    if j.get("error") or not j.get("access_token"):
        sys.exit(f"A Shopee recusou: {j.get('error')} - {j.get('message')}\n"
                 "(code vale 10 min e uma vez só: gere o link de novo e autorize outra vez)")
    novos = {"SHOPEE_ACCESS_TOKEN": j["access_token"], "SHOPEE_REFRESH_TOKEN": j["refresh_token"]}
    if str(shop_id) != str(cfg.get("SHOPEE_SHOP_ID") or ""):
        print(f"Atenção: a loja autorizada ({shop_id}) é diferente do SHOPEE_SHOP_ID do .env ({cfg.get('SHOPEE_SHOP_ID')}): atualizei também.")
        novos["SHOPEE_SHOP_ID"] = str(shop_id)
    bk = _gravar(novos)
    print(f"OK: tokens novos gravados no .env (access ...{j['access_token'][-4:]}, refresh ...{j['refresh_token'][-4:]}, "
          f"access vale {int(j.get('expire_in') or 0) // 3600} h e o sistema renova sozinho).")
    print(f"Backup do .env: {bk}")
    print("Agora reinicie o serviço do WMS (sudo systemctl restart wms-russia.service) e sincronize a Shopee.")


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "link":
        red = sys.argv[2] if len(sys.argv) >= 3 else (cfg.get("SHOPEE_REDIRECT") or "https://www.lhvmed.com.br")
        print("Abra este link em até 5 minutos, entre com a conta da LOJA da Shopee e autorize:\n")
        print(link(red))
        print(f"\nDepois copie o endereço inteiro que ficar na barra (começa com {red}) e rode:")
        print('  venv/bin/python shopee_autorizar.py token "<endereço>"')
    elif len(sys.argv) >= 3 and sys.argv[1] == "token":
        if len(sys.argv) >= 4:
            token(sys.argv[2], sys.argv[3])
        else:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(sys.argv[2]).query)
            if not q.get("code") or not q.get("shop_id"):
                sys.exit("Não achei code e shop_id nesse endereço. Cole o endereço INTEIRO da barra, entre aspas.")
            token(q["code"][0], q["shop_id"][0])
    else:
        print(__doc__)
