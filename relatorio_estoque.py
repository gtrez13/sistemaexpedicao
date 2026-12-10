#!/usr/bin/env python3
"""Relatório de estoque: NOME DO PRODUTO | SKU | ESTOQUE | CUSTO DE NOTA DO PRODUTO (Biel 09/12).

    venv/bin/python relatorio_estoque.py                 # todos os produtos do Bling
    venv/bin/python relatorio_estoque.py --so-com-saldo  # só quem tem saldo no Local
    venv/bin/python relatorio_estoque.py --total         # estoque = soma de todos os depósitos (padrão: só o depósito Local)

Lê o catálogo do Bling (paginado), o saldo por depósito (/estoques/saldos em lotes) e o custo do produto
(detalhe do produto: precoCusto / fornecedor.precoCusto). Como segunda referência, o custo unitário da última NF
conferida no Recebimento do WMS (receb_itens.valor_unit). Grava .xlsx e .csv em downloads/investigar/.
"""
import argparse
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

import requests  # noqa: E402
from catalogo_sync import BASE, LIMITE, TIMEOUT, Bling, Parar  # noqa: E402
from db import db_session  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 09/12: tomou 429 logo na 2ª página. O WMS no ar usa o MESMO token e o limite do Bling é por conta (~3 req/s): o relatório
# anda devagar (1 req/s por padrão) e, se tomar 429, espera pouco e vai dobrando (2, 4, 8… até 60 s) em vez de 60 s fixos.
PAUSA = float(os.environ.get("RELATORIO_PAUSA", "1.0") or 1.0)


class BlingDevagar(Bling):
    def get(self, path, params=None):
        espera_429 = 2
        for _ in range(12):
            t = self.bs._load_tokens() or {}
            try:
                exp = float(t.get("expires_at") or 0)
            except (TypeError, ValueError):
                exp = 0.0
            if not t.get("access_token") or time.time() > exp - 120:
                raise Parar("token vencido — espere o cron renovar (renovar_bling_tokens.sh)")
            falta = self.ultima + PAUSA - time.time()
            if falta > 0:
                time.sleep(falta)
            self.ultima = time.time()
            self.chamadas += 1
            try:
                r = requests.get(BASE + path, params=params, timeout=TIMEOUT,
                                 headers={"Authorization": f"Bearer {t['access_token']}", "Accept": "application/json"})
            except requests.RequestException as e:
                print(f"   rede: {e} — de novo em 10 s", flush=True)
                time.sleep(10)
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                txt = r.text.lower()
                if "di\u00e1ri" in txt or "diari" in txt or "daily" in txt or "por dia" in txt:
                    raise Parar("limite DIÁRIO do Bling estourado — rode amanhã (ou à noite, depois da virada)")
                try:
                    ra = int(r.headers.get("Retry-After") or 0)
                except ValueError:
                    ra = 0
                seg = max(ra, espera_429)
                print(f"   429 — esperando {seg} s", flush=True)
                time.sleep(seg)
                espera_429 = min(espera_429 * 2, 60)
                continue
            if r.status_code in (401, 403):
                raise Parar(f"Bling respondeu {r.status_code} — token/permissão")
            if r.status_code == 404:
                return None
            print(f"   HTTP {r.status_code}: {r.text[:160]} — de novo em 5 s", flush=True)
            time.sleep(5)
        raise Parar("muitas falhas seguidas")


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _custo_do_detalhe(d):
    """Procura o custo no detalhe do produto: precoCusto no topo, no fornecedor padrão, ou qualquer chave *custo* > 0."""
    if not isinstance(d, dict):
        return None, ""
    for k in ("precoCusto", "preco_custo", "custo"):
        v = _num(d.get(k))
        if v:
            return v, k
    f = d.get("fornecedor") or {}
    if isinstance(f, dict):
        for k in ("precoCusto", "precoCompra"):
            v = _num(f.get(k))
            if v:
                return v, f"fornecedor.{k}"
    for fs in (d.get("fornecedores") or []):
        if isinstance(fs, dict):
            for k in ("precoCusto", "precoCompra"):
                v = _num(fs.get(k))
                if v:
                    return v, f"fornecedores.{k}"
    # último recurso: qualquer chave que contenha 'custo'
    pilha = [("", d)]
    while pilha:
        pref, o = pilha.pop()
        if isinstance(o, dict):
            for k, v in o.items():
                if "custo" in str(k).lower() and _num(v):
                    return _num(v), (pref + "." + k).strip(".")
                if isinstance(v, (dict, list)):
                    pilha.append((pref + "." + str(k), v))
        elif isinstance(o, list):
            for i, v in enumerate(o[:5]):
                pilha.append((f"{pref}[{i}]", v))
    return None, ""


# ─────────── custo de NOTA: XML das NF-e de entrada no Bling (Biel 09/12: "pegar o XML do produto e baixar o valor") ───────────
import re as _re
import xml.etree.ElementTree as _ET
_NS = {"n": "http://www.portalfiscal.inf.br/nfe"}


def _g(el, path):
    if el is None:
        return ""
    x = el.find(path, _NS)
    return (x.text or "").strip() if x is not None and x.text else ""


def _f(el, path):
    try:
        return float(_g(el, path) or 0)
    except ValueError:
        return 0.0


def _itens_xml(txt):
    """-> (cnpj_emitente, numero, emissao, [item]) com valor unitário da nota e custo com IPI/ST/frete/seguro/outras − desconto."""
    root = _ET.fromstring(txt.encode("utf-8") if isinstance(txt, str) else txt)
    inf = root.find(".//n:infNFe", _NS)
    if inf is None:
        return None
    emit, ide = inf.find("n:emit", _NS), inf.find("n:ide", _NS)
    out = []
    for det in inf.findall("n:det", _NS):
        p, imp = det.find("n:prod", _NS), det.find("n:imposto", _NS)
        q = _f(p, "n:qCom") or 0
        vprod = _f(p, "n:vProd")
        extras = (_f(p, "n:vFrete") + _f(p, "n:vSeg") + _f(p, "n:vOutro") - _f(p, "n:vDesc")
                  + _f(imp, ".//n:IPI/n:IPITrib/n:vIPI") + _f(imp, ".//n:ICMS//n:vICMSST") + _f(imp, ".//n:ICMS//n:vFCPST"))
        ean = _g(p, "n:cEAN")
        out.append({"cprod": _g(p, "n:cProd"), "ean": "" if ean.upper().startswith("SEM") else _re.sub(r"\D", "", ean),
                    "xprod": _g(p, "n:xProd"), "un": _g(p, "n:uCom"), "q": q, "vun": _f(p, "n:vUnCom"),
                    "vun_imp": round((vprod + extras) / q, 4) if q else None})
    cnpj = _re.sub(r"\D", "", _g(emit, "n:CNPJ") or _g(emit, "n:CPF"))
    return cnpj, _g(ide, "n:nNF"), _g(ide, "n:dhEmi")[:10], _g(emit, "n:xNome"), out


POR_MULT = {}     # 10/12: (cnpj, cprod) -> unidades por pacote (CX C/12), do Recebimento do WMS


def _vinculos_wms():
    """(cnpj, cprod) -> sku e ean -> sku, do que o Recebimento do WMS já ligou."""
    por_cod, por_ean = {}, {}
    POR_MULT.clear()
    try:
        with db_session() as c:
            for r in c.execute("""SELECT n.fornecedor_cnpj, i.cprod, MAX(i.mult) AS m FROM receb_itens i JOIN receb_notas n ON n.id = i.nota_id
                                   WHERE i.mult IS NOT NULL GROUP BY n.fornecedor_cnpj, i.cprod""").fetchall():
                try:
                    m = int(float(r["m"] or 1))
                except (TypeError, ValueError):
                    m = 1
                if m > 1:
                    POR_MULT[(str(r["fornecedor_cnpj"]), str(r["cprod"] or "").strip().upper())] = m
    except Exception:
        pass                                            # banco sem a coluna mult ainda: segue sem pacote
    try:
        with db_session() as c:
            for r in c.execute("SELECT fornecedor_cnpj, cprod, sku FROM receb_vinculos").fetchall():
                por_cod[(str(r["fornecedor_cnpj"]), str(r["cprod"]).strip().upper())] = r["sku"]
            for r in c.execute("""SELECT n.fornecedor_cnpj, i.cprod, i.ean, i.sku FROM receb_itens i JOIN receb_notas n ON n.id = i.nota_id
                                   WHERE i.sku IS NOT NULL AND i.sku <> ''""").fetchall():
                por_cod.setdefault((str(r["fornecedor_cnpj"]), str(r["cprod"] or "").strip().upper()), r["sku"])
                if r["ean"]:
                    por_ean.setdefault(str(r["ean"]), r["sku"])
    except Exception as e:
        print(f"   (sem vínculos do Recebimento do WMS: {e})", flush=True)
    # 10/12: EAN da caixa que o galpão bipou no inventário -> SKU (fora kit, que é outro SKU)
    try:
        with db_session() as c:
            for r in c.execute("SELECT codigo, sku FROM inv_scan_cod WHERE COALESCE(kit, 0) = 0 AND sku IS NOT NULL AND sku <> ''").fetchall():
                cod = _re.sub(r"\D", "", str(r["codigo"] or ""))
                if len(cod) in (8, 12, 13, 14):
                    por_ean.setdefault(cod, r["sku"])
    except Exception as e:
        print(f"   (sem códigos bipados do inventário: {e})", flush=True)
    return por_cod, por_ean


# 10/12: cache em disco — parou no meio (Ctrl+C / pkill) ou rodou de novo, não baixa de novo o que já leu
import json as _json
import signal as _signal
CACHE_DIR = os.path.join(BASE_DIR, "downloads", "investigar", ".cache_relatorio")
LISTA_TTL_H = float(os.environ.get("RELATORIO_LISTA_TTL_H", "12"))
INTERROMPIDO = {"sim": False}


def _cache_ler(nome, padrao):
    try:
        with open(os.path.join(CACHE_DIR, nome), encoding="utf-8") as f:
            return _json.load(f)
    except Exception:
        return padrao


def _cache_gravar(nome, obj):
    os.makedirs(CACHE_DIR, exist_ok=True)
    arq = os.path.join(CACHE_DIR, nome)
    with open(arq + ".tmp", "w", encoding="utf-8") as f:
        _json.dump(obj, f, ensure_ascii=False)
    os.replace(arq + ".tmp", arq)


def _sigterm(*_):
    raise KeyboardInterrupt


NOSSOS_CNPJS = {x for x in _re.sub(r"[^0-9,]", "", os.environ.get("NOSSOS_CNPJS", "37672907000107")).split(",") if x}
# raiz de CNPJ de quem emite nota pra nós sem ser compra: Mercado Livre / Ebazar (Full), Shopee, Amazon, Magalu
NAO_FORNECEDOR = {"03007331", "03361252", "35635824", "15436940", "47960950"} | \
    {x[:8] for x in _re.sub(r"[^0-9,]", "", os.environ.get("NAO_FORNECEDOR", "")).split(",") if x}


def custo_por_nota(b, skus, precisa, meses=12, relistar=False):
    """Varre as NF-e de ENTRADA do Bling (mais nova primeiro), baixa o XML de cada uma e guarda, por SKU, o custo da
    nota mais recente. Para cedo quando todos os SKUs de `precisa` (com saldo) já têm custo."""
    from datetime import timedelta
    por_cod, por_ean = _vinculos_wms()
    sku_up = {s.upper(): s for s in skus}
    ini = (datetime.now() - timedelta(days=30 * meses)).strftime("%Y-%m-%d")
    fim = datetime.now().strftime("%Y-%m-%d")
    notas, pagina = [], 1
    lc = _cache_ler("notas_lista.json", {})
    listar = True
    if not relistar and lc.get("ini") == ini and time.time() - float(lc.get("em") or 0) < LISTA_TTL_H * 3600:
        notas, listar = lc.get("notas") or [], False
        print(f">> NF-e de entrada: usando a lista de {datetime.fromtimestamp(lc['em']).strftime('%d/%m %H:%M')} "
              f"({len(notas)} de fornecedor; --relistar pra ler de novo)", flush=True)
    else:
        print(f">> NF-e de entrada no Bling desde {ini}… (~{300 * PAUSA / 60:.0f} min só pra listar)", flush=True)
    try:
      while listar:
        res = b.get("/nfe", {"tipo": 0, "dataEmissaoInicial": ini, "dataEmissaoFinal": fim, "pagina": pagina, "limite": 100})
        data = (res or {}).get("data") or []
        for n in data:
            if int(n.get("situacao") or 0) == 2:                              # 2 = cancelada
                continue
            # 09/12: "tipo 0" no Bling traz 31 mil notas no ano — quase tudo é devolução de venda que a própria LHVMED emite
            # (contato = cliente, CPF). Nota de COMPRA tem como contato o fornecedor: CNPJ, e não é o nosso.
            # 09/12 (2ª): por contato ainda vieram 30 mil — o grosso é nota que NÓS emitimos (devolução de venda, retorno do
            # Full) ou que marketplace emite. Quem emitiu está na chave de acesso (posições 7-20): compra = emitida pelo fornecedor.
            ch = _re.sub(r"\D", "", str(n.get("chaveAcesso") or ""))
            emit = ch[6:20] if len(ch) == 44 else ""
            if not emit or emit in NOSSOS_CNPJS or emit[:8] in NAO_FORNECEDOR:
                continue
            n["_emit"] = emit
            notas.append(n)
        if len(data) < 100:
            _cache_gravar("notas_lista.json", {"ini": ini, "em": time.time(), "notas": notas})
            break
        if pagina % 20 == 0:
            print(f"   lista: página {pagina} · {len(notas)} de fornecedor até agora", flush=True)
        pagina += 1
    except KeyboardInterrupt:
        INTERROMPIDO["sim"] = True
        print("\n   PAROU ainda listando as notas: gravo a planilha sem custo de nota novo (só WMS/cadastro)", flush=True)
        return {}
    notas.sort(key=lambda n: str(n.get("dataEmissao") or ""), reverse=True)
    from collections import Counter
    top = Counter(n["_emit"] for n in notas).most_common(8)
    if top:
        print("   quem mais emitiu (CNPJ: notas): " + ", ".join(f"{c}: {q}" for c, q in top), flush=True)
    print(f"   {len(notas)} nota(s) emitidas por fornecedor; {len(precisa)} produto(s) com saldo pra achar custo (~{len(notas) * 2 * PAUSA / 60:.0f} min no máximo)", flush=True)
    achou, falta = {}, set(s.upper() for s in precisa)
    sem_vinculo, ex_sem = 0, []
    xc = _cache_ler("notas_xml.json", {})
    ja = sum(1 for n in notas if str(n["id"]) in xc)
    if ja:
        print(f"   {ja} nota(s) já lidas antes (cache): só baixa as outras {len(notas) - ja} (~{(len(notas) - ja) * 2 * PAUSA / 60:.0f} min)", flush=True)
    novas = 0
    try:
      for i, n in enumerate(notas, 1):
        if not falta:
            print(f"   todos os produtos com saldo já têm custo de nota (parou na {i - 1}ª nota)", flush=True)
            break
        x = xc.get(str(n["id"]))
        if x is None:
            det = (b.get(f"/nfe/{n['id']}") or {}).get("data") or {}
            url = det.get("xml")
            if not url:
                continue
            try:
                falta_t = b.ultima + PAUSA - time.time()
                if falta_t > 0:
                    time.sleep(falta_t)
                b.ultima = time.time()
                r = _itens_xml(b.bs._download(url).decode("utf-8", "ignore"))
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print(f"   NF {n.get('numero')}: XML não veio ({str(e)[:80]})", flush=True)
                continue
            if not r:
                continue
            x = {"r": list(r), "cods": [str(t.get("codigo") or "") for t in (det.get("itens") or [])]}
            xc[str(n["id"])] = x
            novas += 1
            if novas % 10 == 0:
                _cache_gravar("notas_xml.json", xc)
        cnpj, numero, emissao, forn, itens = x["r"]
        cods_bl = x.get("cods") or []
        for k, it in enumerate(itens):
            sku = None
            cod_bl = str((cods_bl[k] if k < len(cods_bl) else "") or "").strip().upper()
            if cod_bl in sku_up:
                sku = sku_up[cod_bl]
            sku = sku or por_cod.get((cnpj, it["cprod"].upper())) or (por_ean.get(it["ean"]) if it["ean"] else None)
            if not sku and it["cprod"].upper() in sku_up:
                sku = sku_up[it["cprod"].upper()]
            if not sku:
                sem_vinculo += 1
                if len(ex_sem) < 8:
                    ex_sem.append(f"{it['xprod'][:40]} (cód {it['cprod']}, EAN {it['ean'] or '-'}, NF {numero})")
                continue
            su = str(sku).upper()
            if su in achou:
                continue                                    # já tem de uma nota mais nova
            k_pac = POR_MULT.get((cnpj, it["cprod"].upper()), 1)
            achou[su] = {"vun": round(it["vun"] / k_pac, 4), "vun_imp": round(it["vun_imp"] / k_pac, 4) if it["vun_imp"] else None,
                         "un": it["un"] + (f" (pacote de {k_pac}, custo por unidade)" if k_pac > 1 else ""),
                         "nf": numero, "data": emissao, "forn": forn}
            falta.discard(su)
        if i % 25 == 0:
            print(f"   {i}/{len(notas)} notas · {len(achou)} produtos com custo de nota · faltam {len(falta)} com saldo", flush=True)
    except KeyboardInterrupt:
        INTERROMPIDO["sim"] = True
        print(f"\n   PAROU no meio: gravo a planilha com o custo de nota das {len(achou)} produto(s) achados até aqui "
              f"(rodando de novo, continua de onde parou)", flush=True)
    if novas:
        _cache_gravar("notas_xml.json", xc)
    if sem_vinculo:
        print(f"   ({sem_vinculo} item(ns) de nota sem ligação com SKU — código do fornecedor que o WMS/Bling não conhecem). Exemplos:", flush=True)
        for e in ex_sem:
            print(f"     - {e}", flush=True)
    return achou


def _ultimo_custo_nf():
    """sku -> (valor_unit, numero NF, data) da última NF conferida no WMS."""
    out = {}
    try:
        with db_session() as c:
            q = """SELECT i.sku, i.valor_unit, {m} AS mult, n.numero, n.criado_em
                     FROM receb_itens i JOIN receb_notas n ON n.id = i.nota_id
                    WHERE i.sku IS NOT NULL AND i.sku <> '' AND i.valor_unit IS NOT NULL
                    ORDER BY n.criado_em DESC, i.id DESC"""
            try:
                rows = c.execute(q.format(m="i.mult")).fetchall()
            except Exception:
                rows = None
        if rows is None:                                # banco sem a coluna mult: sessão nova, sem pacote
            with db_session() as c:
                rows = c.execute(q.format(m="NULL")).fetchall()
        for r in rows:
            k = str(r["sku"]).strip().upper()
            if k not in out:
                try:
                    m = max(1, int(float(r["mult"] or 1)))
                except (TypeError, ValueError):
                    m = 1
                out[k] = (round(float(r["valor_unit"] or 0) / m, 4), r["numero"], r["criado_em"])
    except Exception as e:
        print(f"   (sem custo das NFs do WMS: {e})", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--so-com-saldo", action="store_true")
    ap.add_argument("--total", action="store_true", help="estoque = todos os depósitos (padrão: só o Local)")
    ap.add_argument("--sem-detalhe", action="store_true", help="não busca o custo no detalhe do produto (muito mais rápido)")
    ap.add_argument("--meses", type=int, default=12, help="quantos meses de NF de entrada varrer (padrão 12)")
    ap.add_argument("--sem-nota", action="store_true", help="não lê os XMLs das notas de entrada")
    ap.add_argument("--relistar", action="store_true", help="lê de novo a lista de notas do Bling (senão usa a de até 12 h atrás)")
    a = ap.parse_args()

    import naoachado_routes as NA
    dep = str(NA._deposito())
    b = BlingDevagar()
    ini = time.time()

    # 1) catálogo
    print(">> lendo o catálogo do Bling…", flush=True)
    produtos = []
    pagina = 1
    while True:
        res = b.get("/produtos", {"pagina": pagina, "limite": LIMITE})
        data = (res or {}).get("data") or []
        if not data:
            break
        for p in data:
            cod = (p.get("codigo") or "").strip()
            if not cod or not p.get("id"):
                continue
            custo, origem = _custo_do_detalhe(p)
            produtos.append({"id": int(p["id"]), "sku": cod, "nome": p.get("nome") or p.get("descricao") or "", "formato": p.get("formato"),
                             "situacao": p.get("situacao"), "custo": custo, "custo_origem": origem, "saldo": None, "saldo_total": None})
        print(f"   página {pagina}: {len(data)} (total {len(produtos)})", flush=True)
        if len(data) < LIMITE:
            break
        pagina += 1

    # 2) saldos em lotes
    print(f">> saldos por depósito (Local = {dep})…", flush=True)
    por_id = {p["id"]: p for p in produtos}
    ids = list(por_id)
    LOTE = 100
    for i in range(0, len(ids), LOTE):
        bloco = ids[i:i + LOTE]
        res = b.get("/estoques/saldos", [("idsProdutos[]", str(x)) for x in bloco])
        for row in (res or {}).get("data") or []:
            pid = row.get("produto", {}).get("id") if isinstance(row.get("produto"), dict) else row.get("produto")
            p = por_id.get(int(pid)) if pid is not None else None
            if not p:
                continue
            p["saldo_total"] = _num(row.get("saldoFisicoTotal"))
            for d in (row.get("depositos") or []):
                if str(d.get("id")) == dep:
                    p["saldo"] = _num(d.get("saldoFisico")) or 0.0
        print(f"   {min(i + LOTE, len(ids))}/{len(ids)}", flush=True)
    for p in produtos:
        if p["saldo"] is None:
            p["saldo"] = 0.0

    est = (lambda p: p["saldo_total"] if a.total else p["saldo"])
    if a.so_com_saldo:
        produtos = [p for p in produtos if (est(p) or 0) > 0]

    # 3) custo de NOTA primeiro (é o que vale); 10/12: Ctrl+C ou pkill aqui não perde nada — grava com o que achou
    nota = {}
    if not a.sem_nota:
        _signal.signal(_signal.SIGTERM, _sigterm)
        nota = custo_por_nota(b, [p["sku"] for p in produtos], [p["sku"] for p in produtos if (est(p) or 0) > 0],
                              meses=a.meses, relistar=a.relistar)
        _signal.signal(_signal.SIGTERM, _signal.SIG_DFL)

    # 3b) cadastro: detalhe do produto só de quem tem saldo e ficou sem nota (e não se parou no meio)
    if not a.sem_detalhe and not INTERROMPIDO["sim"]:
        falta = [p for p in produtos if not p["custo"] and (est(p) or 0) > 0 and p["sku"].upper() not in nota]
        print(f">> custo no detalhe do produto: {len(falta)} produto(s) com saldo e sem custo na lista (~{len(falta) * PAUSA / 60:.0f} min)…", flush=True)
        for i, p in enumerate(falta, 1):
            det = b.get(f"/produtos/{p['id']}")
            p["custo"], p["custo_origem"] = _custo_do_detalhe((det or {}).get("data") or {})
            if i % 50 == 0:
                print(f"   {i}/{len(falta)}", flush=True)

    # 4) custo da última NF no WMS
    nf = _ultimo_custo_nf()
    for p in produtos:
        u = nf.get(p["sku"].upper())
        p["custo_nf_wms"] = u[0] if u else None
        p["nf_wms"] = u[1] if u else None
        if not p["custo"] and p["custo_nf_wms"]:
            p["custo"], p["custo_origem"] = p["custo_nf_wms"], f"última NF no WMS ({p['nf_wms']})"

    # 5) junta: XML da NF de entrada no Bling > XML conferido no Recebimento do WMS > cadastro
    for p in produtos:
        p["custo_cadastro"] = p["custo"] if p["custo_origem"] and not str(p["custo_origem"]).startswith("última NF") else None
        n = nota.get(p["sku"].upper())
        p["nota"] = n
        if n:
            p["custo"], p["custo_origem"] = n["vun"], f"XML NF {n['nf']} ({n['data']})"
        elif p["custo_nf_wms"]:
            p["custo"], p["custo_origem"] = p["custo_nf_wms"], f"XML NF {p['nf_wms']} (Recebimento WMS)"
        elif p["custo"]:
            p["custo_origem"] = "cadastro do Bling (sem nota no período)"

    produtos.sort(key=lambda p: (p["nome"] or "").lower())
    com_nota = sum(1 for p in produtos if p.get("nota") or (p["custo_origem"] or "").startswith("XML"))
    com_saldo_sem = sum(1 for p in produtos if (est(p) or 0) > 0 and not (p.get("nota") or (p["custo_origem"] or "").startswith("XML")))
    print(f">> {len(produtos)} produtos · {com_nota} com custo de NOTA · {com_saldo_sem} com saldo e sem nota no período (ficou o cadastro) · {b.chamadas} chamadas, {int(time.time() - ini)} s", flush=True)

    # 5) arquivos
    pasta = os.path.join(BASE_DIR, "downloads", "investigar")
    os.makedirs(pasta, exist_ok=True)
    stamp = datetime.now().strftime("%d-%m-%Y %H%M")
    csv_path = os.path.join(pasta, f"Estoque e custo {stamp}.csv")
    with open(csv_path, "w", encoding="utf-8-sig") as f:
        f.write("NOME DO PRODUTO;SKU;ESTOQUE;CUSTO DE NOTA DO PRODUTO;ORIGEM DO CUSTO;CUSTO NOTA C/ IMPOSTOS;FORNECEDOR\n")
        for p in produtos:
            f.write(";".join([
                (p["nome"] or "").replace(";", ","), p["sku"], f"{(est(p) or 0):g}".replace(".", ","),
                (f"{p['custo']:.2f}".replace(".", ",") if p["custo"] else ""), p["custo_origem"] or "",
                (f"{(p.get('nota') or {}).get('vun_imp'):.2f}".replace(".", ",") if (p.get('nota') or {}).get('vun_imp') else ""),
                ((p.get('nota') or {}).get('forn') or "").replace(";", ",")]) + "\n")
    print(f"CSV: {csv_path}")
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.table import Table, TableStyleInfo
        wb = Workbook()
        ws = wb.active
        ws.title = "Estoque"
        cab = ["NOME DO PRODUTO", "SKU", "ESTOQUE", "CUSTO DE NOTA DO PRODUTO", "VALOR EM ESTOQUE", "ORIGEM DO CUSTO",
               "CUSTO NOTA C/ IPI, ST E FRETE", "UNIDADE NA NOTA", "FORNECEDOR", "CUSTO NO CADASTRO DO BLING"]
        for i, t in enumerate(cab, 1):
            c = ws.cell(row=1, column=i, value=t)
            c.font = Font(name="Arial", bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F3864")
            c.alignment = Alignment(vertical="center", wrap_text=True)
        for r, p in enumerate(produtos, 2):
            ws.cell(row=r, column=1, value=p["nome"])
            ws.cell(row=r, column=2, value=p["sku"])
            ws.cell(row=r, column=3, value=est(p) or 0)
            ws.cell(row=r, column=4, value=p["custo"])
            ws.cell(row=r, column=5, value=f"=IF(D{r}=\"\",\"\",C{r}*D{r})")
            ws.cell(row=r, column=6, value=p["custo_origem"] or "")
            n = p.get("nota") or {}
            ws.cell(row=r, column=7, value=n.get("vun_imp"))
            ws.cell(row=r, column=8, value=n.get("un"))
            ws.cell(row=r, column=9, value=n.get("forn"))
            ws.cell(row=r, column=10, value=p.get("custo_cadastro"))
            ws.cell(row=r, column=3).number_format = "#,##0"
            for col in (4, 5, 7, 10):
                ws.cell(row=r, column=col).number_format = 'R$ #,##0.00'
            for col in range(1, 11):
                ws.cell(row=r, column=col).font = Font(name="Arial", size=10)
        n = len(produtos) + 1
        tot = n + 1
        ws.cell(row=tot, column=1, value="TOTAL").font = Font(name="Arial", bold=True)
        ws.cell(row=tot, column=3, value=f"=SUM(C2:C{n})").font = Font(name="Arial", bold=True)
        ws.cell(row=tot, column=5, value=f"=SUM(E2:E{n})").font = Font(name="Arial", bold=True)
        ws.cell(row=tot, column=3).number_format = "#,##0"
        ws.cell(row=tot, column=5).number_format = 'R$ #,##0.00'
        for col, w in zip("ABCDEFGHIJ", (60, 18, 11, 16, 16, 30, 16, 10, 34, 16)):
            ws.column_dimensions[col].width = w
        if produtos:
            tab = Table(displayName="Estoque", ref=f"A1:J{n}")
            tab.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
            ws.add_table(tab)
        ws.freeze_panes = "A2"
        ws.cell(row=tot + 2, column=1, value=f"Gerado em {datetime.now().strftime('%d/%m/%Y %H:%M')} · estoque = {'todos os depósitos' if a.total else 'depósito Local (' + dep + ')'} · custo = valor unitário da NF de entrada mais recente (XML); sem nota no período, o cadastro do Bling").font = Font(name="Arial", size=9, color="666666")
        xl = os.path.join(pasta, f"Estoque e custo {stamp}.xlsx")
        wb.save(xl)
        print(f"Planilha: {xl}")
    except ImportError:
        print("(sem .xlsx: venv/bin/pip install openpyxl)")


if __name__ == "__main__":
    try:
        main()
    except Parar as e:
        print(f"PAROU: {e}")
        sys.exit(1)
