"""Balanço no depósito Local do Bling desta empresa: deixa o físico do produto igual à contagem do galpão.
Usado quando o Bling recusa a NF-e por "item sem estoque disponível" (código 74) e o produto está na prateleira (MedicalD 14/12).
Uso, na pasta do backend:  venv/bin/python acertar_local.py <código ou EAN> <contagem>          (só mostra)
                           venv/bin/python acertar_local.py <código ou EAN> <contagem> --fazer  (lança o balanço)"""
import sys
import time

from services.bling_service import BlingService

if len(sys.argv) < 3:
    sys.exit(__doc__)
cod, fazer = sys.argv[1].strip(), "--fazer" in sys.argv
try:
    n = float(sys.argv[2].replace(",", "."))
except ValueError:
    sys.exit("A contagem precisa ser um número. Nada foi alterado.")
if n < 0:
    sys.exit("Contagem negativa não. Nada foi alterado.")

b = BlingService()
b.get_access_token()


def get(path, params=None):
    time.sleep(0.35)
    return b._get_json(path, params=params) or {}


import os
_deps = get("/depositos", {"limite": 100}).get("data") or []
_env = str(os.getenv("BLING_DEPOSITO_ID") or "").strip()
_d = (next((d for d in _deps if str(d["id"]) == _env), None) if _env else None) \
    or next((d for d in _deps if (d.get("descricao") or "").strip().lower() == "local"), None) \
    or next((d for d in _deps if d.get("padrao")), None)
if not _d:
    sys.exit("Não achei o depósito (BLING_DEPOSITO_ID, 'Local' ou o padrão) no Bling. Nada foi alterado.")
dep, DEP_NOME = _d["id"], _d.get("descricao") or str(_d["id"])

ps = [p for p in get("/produtos", {"codigos[]": cod, "limite": 10}).get("data") or [] if str(p.get("codigo")) == cod]
if not ps:                                         # pode ser o EAN (GTIN): confere no cadastro
    for p in get("/produtos", {"pesquisa": cod, "limite": 20}).get("data") or []:
        det = get(f"/produtos/{p['id']}").get("data") or {}
        if cod in (str(det.get("gtin") or ""), str(det.get("gtinEmbalagem") or ""), str(det.get("codigo") or "")):
            ps.append(det)
if len(ps) != 1:
    sys.exit(f"{len(ps)} produto(s) com código/EAN {cod} no Bling: " + "; ".join(f"{p.get('codigo')} {p.get('nome')}" for p in ps)
             + ". Nada foi alterado.")
p = get(f"/produtos/{ps[0]['id']}").get("data") or ps[0]
if p.get("formato") == "E":
    sys.exit(f"{p.get('codigo')} é KIT: acerte os componentes, não o kit. Nada foi alterado.")


def local():
    s = (get("/estoques/saldos", {"idsProdutos[]": p["id"]}).get("data") or [{}])[0]
    x = next((x for x in s.get("depositos") or [] if (x.get("deposito") or {}).get("id", x.get("id")) == dep), {})
    return x.get("saldoFisico"), x.get("saldoVirtual")


f0, v0 = local()
print(f"Produto: {p.get('codigo')} | {p.get('nome')} | EAN {p.get('gtin') or '-'}")
print(f"Depósito: {DEP_NOME} (id {dep})")
print(f"ANTES  {DEP_NOME}: físico {f0} | disponível {v0}")
print(f"Contagem: {n:g}  ->  disponível deve ficar perto de {(v0 or 0) + n - (f0 or 0):g}")
if not fazer:
    print("\n(só mostrando; para lançar, rode de novo com --fazer no final)")
    sys.exit(0)
r = b._post("/estoques", json={"produto": {"id": p["id"]}, "deposito": {"id": dep}, "operacao": "B", "quantidade": n,
                               "observacoes": f"Contagem fisica {time.strftime('%d/%m')} - liberar faturamento (NF-e sem estoque)"})
print("STATUS", r.status_code, (r.text or "")[:300])
f1, v1 = local()
print(f"DEPOIS {DEP_NOME}: físico {f1} | disponível {v1}")
if (v1 or 0) < 0:
    print("ATENÇÃO: disponível ainda negativo. Tem mais pedido reservado do que a contagem: algum vai continuar travado.")
