#!/usr/bin/env python3
"""SONDA (só LÊ) — SKUs com saldo NEGATIVO em depósito de Full no Bling (Biel 03/12).

Venda do Full baixa o depósito "FULL Mercado Livre"; se o envio para o Full nunca foi transferido no Bling
(Local -> FULL), o FULL fica negativo e o Local fica com estoque que não existe mais no galpão.
Lista todos os produtos simples ativos com algum depósito de Full negativo, do pior para o melhor, e salva CSV.

    venv/bin/python -u sonda_full_negativo.py
"""
import csv
import os
import re
import sys
import time
from datetime import datetime

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass
BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
from services.bling_service import BlingService  # noqa: E402

bs = BlingService()
deps = {}
r = bs._get("/depositos", params={"limite": 100})
for d in (r.json() or {}).get("data") or []:
    deps[str(d.get("id"))] = d.get("descricao") or ""
full = {k: v for k, v in deps.items() if re.search(r"full|fulfil|amazon|b2w", v, re.I)}
local = os.environ.get("BLING_DEPOSITO_ID") or os.environ.get("BLING_DEPOSITO_LOCAL_ID") or "10488672491"
print("depósitos:", deps)
print("considerados Full:", full, "| Local:", local, deps.get(local))

prods, pag = [], 1
while True:
    d = bs._get_json("/produtos", params={"pagina": pag, "limite": 100, "criterio": 2, "tipo": "P"}) or {}
    lst = d.get("data") or []
    prods += [x for x in lst if str(x.get("formato") or "S") == "S"]
    print(f"\rprodutos lidos: {len(prods)} (página {pag})", end="", flush=True)
    if len(lst) < 100:
        break
    pag += 1
    time.sleep(0.34)
print()

ruins = []
for i in range(0, len(prods), 50):
    lote = prods[i:i + 50]
    s = bs._get("/estoques/saldos", params=[("idsProdutos[]", str(x["id"])) for x in lote])
    por_id = {str(x["id"]): x for x in lote}
    for row in (s.json() or {}).get("data") or []:
        pr = row.get("produto") or {}
        dd = {str(x.get("id")): float(x.get("saldoFisico") or 0) for x in row.get("depositos") or []}
        neg = {full[k]: v for k, v in dd.items() if k in full and v < 0}
        if neg:
            px = por_id.get(str(pr.get("id")), {})
            ruins.append({"sku": pr.get("codigo") or px.get("codigo"), "nome": px.get("nome", ""), "local": dd.get(local, 0),
                          "full_negativo": sum(neg.values()), "detalhe": "; ".join(f"{k}={v:g}" for k, v in neg.items())})
    print(f"\rsaldos lidos: {min(i + 50, len(prods))}/{len(prods)} | com Full negativo: {len(ruins)}", end="", flush=True)
    time.sleep(0.34)
print()

ruins.sort(key=lambda x: x["full_negativo"])
arq = os.path.join(BASE, "downloads", "investigar", f"full_negativo_{datetime.now():%Y%m%d_%H%M}.csv")
os.makedirs(os.path.dirname(arq), exist_ok=True)
with open(arq, "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=["sku", "nome", "local", "full_negativo", "detalhe"], delimiter=";")
    w.writeheader()
    w.writerows(ruins)
tot = sum(x["full_negativo"] for x in ruins)
print(f"\n{len(ruins)} de {len(prods)} produtos com depósito de Full NEGATIVO no Bling (soma {tot:g} unidades).")
print("Os 30 piores (Local = o que o Bling diz que tem no galpão):")
for x in ruins[:30]:
    print(f"  {str(x['sku']):16} Local={x['local']:>7g}  {x['detalhe']:40}  {x['nome'][:45]}")
print(f"\nCSV completo: {arq}")
