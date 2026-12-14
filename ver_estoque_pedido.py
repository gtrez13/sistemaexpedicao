"""Por que o Bling não gera a NF-e de um pedido de venda ("Algum(s) item(s) da venda não possuem estoque disponível", código 74).
Só lê: mostra cada item do pedido com o saldo físico e virtual em cada depósito (e os componentes, se for kit).
Uso, na pasta do backend:  venv/bin/python ver_estoque_pedido.py <id do pedido no Bling ou nº do pedido ML> [...]
                           venv/bin/python ver_estoque_pedido.py -p <código ou EAN do produto> [...]"""
import sys
import time

from services.bling_service import BlingService

b = BlingService()
b.get_access_token()


def get(path, params=None):
    time.sleep(0.35)                       # Bling: 3 req/s
    return b._get_json(path, params=params) or {}


deps = {d["id"]: d.get("descricao") or str(d["id"]) for d in (get("/depositos", {"limite": 100}).get("data") or [])}


def saldos(pid):
    d = (get("/estoques/saldos", {"idsProdutos[]": pid}).get("data") or [{}])[0]
    por_dep = {deps.get((x.get("deposito") or {}).get("id") or x.get("id"), "?"): (x.get("saldoFisico"), x.get("saldoVirtual"))
               for x in (d.get("depositos") or [])}
    return d.get("saldoFisicoTotal"), d.get("saldoVirtualTotal"), por_dep


def mostrar(pid, qtd, rec=""):
    p = get(f"/produtos/{pid}").get("data") or {}
    fis, vir, por_dep = saldos(pid)
    falta = " <<< SEM ESTOQUE" if (vir or 0) < qtd else ""
    print(f"{rec}- {p.get('codigo')} | {(p.get('nome') or '')[:55]} | pede {qtd:g} | físico {fis} | virtual {vir}{falta}")
    for nome, (f, v) in por_dep.items():
        if f or v:
            print(f"{rec}     depósito {nome}: físico {f} | virtual {v}")
    if p.get("formato") == "E":                                   # kit (composição): o Bling baixa os componentes
        for c in (p.get("estrutura") or {}).get("componentes") or []:
            cid = (c.get("produto") or {}).get("id")
            if cid:
                mostrar(cid, qtd * float(c.get("quantidade") or 1), rec + "    (componente) ")


args = sys.argv[1:] or ["27682770483"]
if args[0] in ("-p", "--produto"):                                # 14/12: pelo código/EAN do produto
    for cod in args[1:]:
        ps = [x for x in get("/produtos", {"codigos[]": cod, "limite": 10}).get("data") or [] if str(x.get("codigo")) == cod]
        if not ps:                                                 # EAN: confere no cadastro (a busca do Bling traz parecidos)
            for x in get("/produtos", {"pesquisa": cod, "limite": 20}).get("data") or []:
                det = get(f"/produtos/{x['id']}").get("data") or {}
                if cod in (str(det.get("gtin") or ""), str(det.get("gtinEmbalagem") or ""), str(det.get("codigo") or "")):
                    ps.append(det)
        if not ps:
            print(f"\n{cod}: produto não encontrado no Bling")
        for p in ps:
            print(f"\nProduto {cod}:")
            mostrar(p["id"], 1)
    sys.exit(0)

for arg in args:
    pv = arg
    if len(arg) >= 13:                                            # nº do pedido do Mercado Livre
        lst = get("/pedidos/vendas", {"numerosLojas[]": arg, "limite": 10}).get("data") or []
        if not lst:
            print(f"\n{arg}: pedido não encontrado no Bling")
            continue
        pv = lst[0]["id"]
    d = get(f"/pedidos/vendas/{pv}").get("data") or {}
    print(f"\nPedido Bling {d.get('numero')} (id {pv}, ML {d.get('numeroLoja')}) situação {(d.get('situacao') or {}).get('id')} "
          f"nota {(d.get('notaFiscal') or {}).get('id')}")
    for it in d.get("itens") or []:
        pid = (it.get("produto") or {}).get("id")
        if pid:
            mostrar(pid, float(it.get("quantidade") or 0))
        else:
            print(f"- item sem produto no cadastro: {it.get('codigo')} {it.get('descricao')}")
