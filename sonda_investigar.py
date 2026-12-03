#!/usr/bin/env python3
"""SONDA (só LÊ, não grava nada em lugar nenhum) — base do robô investigador de estoque errado (Biel 03/12).

Para UM SKU junta tudo o que o robô vai cruzar e mostra o que cada fonte devolve na conta de vocês:
  1) Bling API: produto, kit (estrutura), saldo por depósito, e testa endpoints de movimentação de estoque
  2) Bling API: pedidos de venda com o SKU no período
  3) Mercado Livre: anúncios do SKU (normal/Full, código do Full), vendas no período, operações do Full
  4) WMS: tudo no banco que cita o SKU (separação, expedição, Full, recebimento, não achado, inventário...)
  5) --tela: o robô abre o produto no Bling, aba Estoque, tira foto, salva o texto e as chamadas internas que a
     tela faz para carregar os lançamentos (é daí que vem o histórico que a API pública não dá)

    venv/bin/python -u sonda_investigar.py --lista            (divergências abertas do inventário, para escolher o SKU)
    venv/bin/python -u sonda_investigar.py SKU [--dias 180] [--tela]
Saída também em downloads/investigar/<SKU>_<data>/ (fotos, texto da tela, chamadas)."""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
BRT = timezone(timedelta(hours=-3))

a = sys.argv[1:]


def _db():
    try:
        from db import db_session
    except ImportError:
        from db.database import db_session
    return db_session()


if a and a[0] == "--lista":
    with _db() as c:
        rows = c.execute("SELECT sku, nome, contado, bling, separados, status, criado_em FROM inv_divergencia "
                         "WHERE status IN ('aberta','recontar') ORDER BY criado_em DESC LIMIT 60").fetchall()
    print(f"{len(rows)} divergência(s) aberta(s):")
    for r in rows:
        r = dict(r)
        dif = (float(r.get("contado") or 0) + float(r.get("separados") or 0)) - float(r.get("bling") or 0)
        print(f"  {str(r['sku']):18} contado={r.get('contado')} bling={r.get('bling')} dif={dif:+g}  {str(r.get('nome'))[:50]}")
    sys.exit(0)
if not a or a[0].startswith("-"):
    print(__doc__); sys.exit(2)
SKU = a[0].strip()
DIAS = int(a[a.index("--dias") + 1]) if "--dias" in a else 180
TELA = "--tela" in a
INI = datetime.now(BRT) - timedelta(days=DIAS)
PASTA = os.path.join(BASE, "downloads", "investigar", f"{re.sub(r'[^A-Za-z0-9_-]', '_', SKU)}_{datetime.now(BRT):%Y%m%d_%H%M%S}")
os.makedirs(PASTA, exist_ok=True)
LOG = open(os.path.join(PASTA, "sonda.txt"), "w", encoding="utf-8")


def p(*x):
    s = " ".join(str(i) for i in x)
    print(s, flush=True)
    LOG.write(s + "\n"); LOG.flush()


def sec(t):
    p("\n" + "=" * 8, t, "=" * 8)


def curto(o, n=600):
    try:
        s = json.dumps(o, ensure_ascii=False, default=str)
    except Exception:
        s = str(o)
    return s if len(s) <= n else s[:n] + f"... (+{len(s) - n})"


p(f"SONDA {SKU} | últimos {DIAS} dias (desde {INI:%d/%m/%Y}) | pasta {PASTA}")

# ─────────────────────────── 1) Bling: produto, kit, saldos, movimentações ───────────────────────────
from services.bling_service import BlingService  # noqa: E402

bs = BlingService()
sec("1. BLING — produto e saldos")
pid, prod = None, {}
try:
    r = bs._get("/produtos", params={"codigo": SKU, "limite": 5})
    lst = [x for x in ((r.json() or {}).get("data") or []) if str(x.get("codigo", "")).strip().lower() == SKU.lower()]
    if lst:
        pid = int(lst[0]["id"])
        prod = (bs._get_json(f"/produtos/{pid}") or {}).get("data") or {}
        p("id:", pid, "| nome:", prod.get("nome"), "| formato:", prod.get("formato"), "| tipo:", prod.get("tipo"),
          "| situação:", prod.get("situacao"))
        est = prod.get("estrutura") or {}
        comps = est.get("componentes") or []
        p("kit/estrutura:", f"{len(comps)} componente(s)" if comps else "não", curto(comps, 400) if comps else "")
        p("estoque (cadastro):", curto((prod.get("estoque") or {}), 300))
    else:
        p("produto NÃO encontrado no Bling pelo código", SKU, "— confira o SKU (use --lista para ver as divergências).")
        sys.exit(1)
except Exception as e:
    p("erro lendo produto:", e)

deps = {}
try:
    r = bs._get("/depositos", params={"limite": 100})
    for d in (r.json() or {}).get("data") or []:
        deps[str(d.get("id"))] = d.get("descricao")
except Exception:
    pass
if pid:
    try:
        s = bs._get("/estoques/saldos", params=[("idsProdutos[]", str(pid))])
        for row in (s.json() or {}).get("data") or []:
            for d in row.get("depositos") or []:
                p(f"  depósito {d.get('id')} {deps.get(str(d.get('id')), '?'):30} físico={d.get('saldoFisico')} virtual={d.get('saldoVirtual')}")
    except Exception as e:
        p("erro saldos:", e)

sec("1b. BLING — a API pública lista movimentações? (testa endpoints)")
if pid:
    ini_s, fim_s = INI.strftime("%Y-%m-%d"), datetime.now(BRT).strftime("%Y-%m-%d")
    cands = [
        ("/estoques", {"idProduto": pid}),
        ("/estoques", {"idsProdutos[]": pid, "dataInicial": ini_s, "dataFinal": fim_s}),
        ("/estoques/movimentacoes", {"idProduto": pid}),
        ("/estoques/lancamentos", {"idProduto": pid}),
        (f"/produtos/{pid}/estoques", {}),
        (f"/produtos/{pid}/movimentacoes", {}),
        ("/estoques/saldos/" + (os.environ.get("BLING_DEPOSITO_ID") or "10488672491"), {"idsProdutos[]": pid}),
    ]
    for path, prm in cands:
        try:
            r = bs._get(path, params=prm)
            p(f"  GET {path} {prm} -> {r.status_code} {r.text[:220]!r}")
        except Exception as e:
            p(f"  GET {path} -> erro {str(e)[:160]}")
        time.sleep(0.4)

# 2) pedidos de venda do Bling por "criterio" NÃO filtra por SKU (03/12: trouxe 2000 pedidos quaisquer) e o detalhe não
#    diz se o estoque foi lançado — o robô usa ML + expedição do WMS + o histórico da tela do Bling.

# ─────────────────────────── 3) Mercado Livre ───────────────────────────
sec("3. MERCADO LIVRE — anúncios, vendas, Full")
try:
    from services.ml_service import MercadoLivreService
    ml = MercadoLivreService()
    uid = ml.user_id
    r = ml._request("GET", f"/users/{uid}/items/search", params={"seller_sku": SKU, "limit": 50})
    ids = (r.json() or {}).get("results") or [] if r is not None and r.status_code == 200 else []
    p(f"anúncios com seller_sku={SKU}: {ids}  (HTTP {getattr(r, 'status_code', '?')})")
    invs = set()
    for iid in ids[:20]:
        it = ml._request("GET", f"/items/{iid}")
        it = it.json() if it is not None and it.status_code == 200 else {}
        lt = (it.get("shipping") or {}).get("logistic_type")
        inv = it.get("inventory_id")
        vinv = [v.get("inventory_id") for v in it.get("variations") or [] if v.get("inventory_id")]
        for x in [inv] + vinv:
            if x:
                invs.add(x)
        p(f"  {iid} {str(it.get('title'))[:50]!r} status={it.get('status')} logística={lt} estoque_ml={it.get('available_quantity')} "
          f"inventory_id={inv} variações_inv={vinv}")
        off, qtd, ped = 0, 0, 0
        while True:
            o = ml._request("GET", "/orders/search", params={
                "seller": uid, "item": iid, "limit": 50, "offset": off, "sort": "date_asc",
                "order.date_created.from": INI.strftime("%Y-%m-%dT00:00:00.000-03:00")})
            if o is None or o.status_code != 200:
                p(f"    pedidos: HTTP {getattr(o, 'status_code', '?')} {getattr(o, 'text', '')[:150]}")
                break
            dj = o.json() or {}
            res = dj.get("results") or []
            for od in res:
                if od.get("status") in ("paid",):
                    ped += 1
                    qtd += sum(int(oi.get("quantity") or 0) for oi in od.get("order_items") or [] if (oi.get("item") or {}).get("id") == iid)
            off += len(res)
            if not res or off >= int((dj.get("paging") or {}).get("total") or 0) or off > 3000:
                break
            time.sleep(0.1)
        p(f"    vendas pagas no período: {ped} pedido(s), {qtd} unidade(s)")
        time.sleep(0.15)
    for inv in sorted(invs):
        st = ml._request("GET", f"/inventories/{inv}/stock/fulfillment")
        p(f"  Full {inv}: estoque agora {curto(st.json() if st is not None and st.status_code == 200 else getattr(st, 'status_code', '?'), 300)}")
        res, t0, erro_op = [], INI, None
        while t0.date() < datetime.now(BRT).date():   # o ML aceita no máximo 60 dias por consulta (e date_from < date_to)
            t1 = min(t0 + timedelta(days=59), datetime.now(BRT))
            if t1.date() <= t0.date():
                break
            off = 0
            while True:
                op = ml._request("GET", "/stock/fulfillment/operations/search", params={
                    "seller_id": uid, "inventory_id": inv, "date_from": t0.strftime("%Y-%m-%d"),
                    "date_to": t1.strftime("%Y-%m-%d"), "limit": 100, "offset": off})
                if op is None or op.status_code != 200:
                    erro_op = f"HTTP {getattr(op, 'status_code', '?')} {getattr(op, 'text', '')[:200]}"
                    break
                dj = op.json() or {}
                lote = dj.get("results") or []
                res += lote
                off += len(lote)
                tot = int((dj.get("paging") or {}).get("total") or 0)
                if not lote or off >= tot:
                    break
                time.sleep(0.1)
            t0 = t1 + timedelta(days=1)
            time.sleep(0.1)
        if erro_op:
            p(f"    operações do Full: {erro_op}")
        json.dump(res, open(os.path.join(PASTA, f"ml_full_operacoes_{inv}.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        soma = {}
        for x in res:
            soma[x.get("type")] = soma.get(x.get("type"), 0) + int(((x.get("detail") or {}).get("available_quantity")) or 0)
        p("    unidades por tipo de operação (disponível): " + ", ".join(f"{k}={v:+d}" for k, v in sorted(soma.items())))
        tipos = {}
        for x in res:
            t = x.get("type")
            q = sum(int((dd.get("quantity") or 0)) for dd in (x.get("detail") or {}).get("available_quantity", []) if isinstance(dd, dict)) \
                if isinstance((x.get("detail") or {}).get("available_quantity"), list) else (x.get("detail") or {}).get("available_quantity")
            tipos.setdefault(t, []).append(q)
        p(f"    operações do Full ({len(res)}): " + ", ".join(f"{t}: {len(v)}x" for t, v in tipos.items()))
        for x in res[:4]:
            p(f"      {curto(x, 400)}")
        for x in [r for r in res if "INBOUND" in str(r.get("type", "")).upper()][:6]:
            p(f"      ENTRADA NO FULL: {curto(x, 400)}")
except Exception as e:
    p("erro ML:", e)

# ─────────────────────────── 4) WMS: tudo que cita o SKU ───────────────────────────
sec("4. WMS — tabelas que citam o SKU")
pares = []
try:
    with _db() as c:
        cols = c.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema='public' "
                         "AND (LOWER(column_name) LIKE ? OR column_name IN ('codigo','codigo_produto'))", ("%sku%",)).fetchall()
        pares = sorted({(r["table_name"], r["column_name"]) for r in cols})
except Exception as e:
    p("não consegui listar as tabelas:", str(e)[:150])
for t, col in pares:
    try:
        with _db() as c:       # uma conexão por tabela: erro numa não derruba as outras (Postgres aborta a transação)
            w = f"UPPER(CAST({col} AS TEXT)) = UPPER(?) OR CAST({col} AS TEXT) LIKE ?"
            n = c.execute(f"SELECT COUNT(*) AS n FROM {t} WHERE {w}", (SKU, f"%{SKU}%")).fetchone()
            n = n["n"] if hasattr(n, "keys") else n[0]
            if n:
                ex = c.execute(f"SELECT * FROM {t} WHERE {w} LIMIT 2", (SKU, f"%{SKU}%")).fetchall()
                p(f"  {t}.{col}: {n} linha(s) | ex.: {curto([dict(e) for e in ex], 350)}")
    except Exception as e:
        p(f"  {t}.{col}: erro {str(e)[:100]}")

# ─────────────────────────── 5) Tela do Bling (robô) ───────────────────────────
if TELA and pid:
    sec("5. BLING TELA — aba Estoque do produto (robô)")
    try:
        from playwright.sync_api import sync_playwright
        from services.bling_entrada_robo import UA, _Tela
        chamadas = []
        with sync_playwright() as pw:
            b = pw.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
            est = os.path.join(BASE, "bling_state.json")
            ctx = b.new_context(storage_state=est if os.path.exists(est) else None, user_agent=UA, locale="pt-BR",
                                viewport={"width": 1500, "height": 1000})
            page = ctx.new_page()

            def resp(rr):
                u = rr.url
                if "bling.com.br" in u and rr.request.resource_type in ("xhr", "fetch") and not re.search(r"\.(js|css|png|svg|woff)", u):
                    try:
                        corpo = rr.text()[:4000]
                    except Exception:
                        corpo = ""
                    chamadas.append({"metodo": rr.request.method, "url": u, "status": rr.status,
                                     "post": (rr.request.post_data or "")[:500], "resposta": corpo})
            page.on("response", resp)
            page.goto(f"https://www.bling.com.br/produtos.php#edit/{pid}", wait_until="domcontentloaded", timeout=60000)
            _Tela().garantir_logado(page)
            if "produtos.php" not in page.url:
                page.goto(f"https://www.bling.com.br/produtos.php#edit/{pid}", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            page.screenshot(path=os.path.join(PASTA, "1_produto.png"), full_page=True)
            n0 = len(chamadas)
            achou = False
            for sel in ("text=Estoque", "a:has-text('Estoque')", "li:has-text('Estoque')", "[role=tab]:has-text('Estoque')"):
                try:
                    loc = page.locator(sel)
                    for i in range(min(loc.count(), 6)):
                        el = loc.nth(i)
                        if el.is_visible():
                            el.click(timeout=4000)
                            achou = True
                            break
                except Exception:
                    pass
                if achou:
                    break
            page.wait_for_timeout(6000)
            page.screenshot(path=os.path.join(PASTA, "2_aba_estoque.png"), full_page=True)
            txt = page.inner_text("body")
            open(os.path.join(PASTA, "2_aba_estoque.txt"), "w", encoding="utf-8").write(txt)
            p(f"aba Estoque {'clicada' if achou else 'NÃO achada'}; texto da tela salvo ({len(txt)} caracteres)")
            i0 = txt.find("Estoque")
            p("   --- texto da aba (trecho) ---")
            for linha in [l.strip() for l in txt[max(0, i0 - 200):i0 + 1800].splitlines() if l.strip()][:45]:
                p("   |", linha[:160])
            # entra mais fundo: links/botões de lançamentos / movimentações / histórico
            n1 = len(chamadas)
            clicados = []
            for rx in (r"lan[çc]amentos", r"movimenta", r"hist[óo]rico", r"ver estoque", r"extrato"):
                try:
                    loc = page.get_by_text(re.compile(rx, re.I))
                    for i in range(min(loc.count(), 4)):
                        el = loc.nth(i)
                        if el.is_visible():
                            t = (el.inner_text() or "")[:60]
                            el.click(timeout=4000)
                            clicados.append(t)
                            page.wait_for_timeout(4000)
                            break
                except Exception:
                    pass
            p(f"   cliquei em: {clicados or 'nada (não achei lançamentos/movimentações/histórico)'}")
            page.screenshot(path=os.path.join(PASTA, "2b_depois_cliques.png"), full_page=True)
            open(os.path.join(PASTA, "2b_depois_cliques.txt"), "w", encoding="utf-8").write(page.inner_text("body"))
            for ch in chamadas[n1:][:20]:
                p(f"   chamada depois dos cliques: {ch['metodo']} {ch['status']} {ch['url'][:170]}")
            for ch in chamadas:
                if re.search(r"/produtos/lotes/(list|lancamentos/count)", ch["url"]):
                    p(f"   resposta {ch['url'][40:140]}: {ch['resposta'][:700]}")
            # ── Controle de Estoques: é onde o Bling mostra os lançamentos (a tela do produto manda ir para lá) ──
            n2 = len(chamadas)
            try:
                page.locator("text=Estoque").first.hover(timeout=5000)
                page.wait_for_timeout(1200)
                links = page.eval_on_selector_all("a", "els => els.filter(e => e.offsetParent !== null).map(e => [e.innerText.trim(), e.href]).filter(x => x[0] && x[0].length < 60)")
                menu = [l for l in links if re.search(r"estoque|invent|lan[çc]a|movimen|dep[óo]sito", l[0], re.I)]
                p(f"   menu Estoque: {menu[:20]}")
                alvo = next((l for l in menu if re.search(r"controle.*estoque", l[0], re.I)), None) or next((l for l in menu if re.search(r"estoque", l[0], re.I) and l[1]), None)
                if alvo and alvo[1]:
                    page.goto(alvo[1], wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(5000)
                    p(f"   abri: {alvo[0]} -> {page.url}")
                    try:
                        cb = page.locator("input[placeholder*='esquis'], input[type=search], input[placeholder*='roduto']").first
                        cb.fill(SKU, timeout=8000); cb.press("Enter"); page.wait_for_timeout(5000)
                    except Exception as e:
                        p(f"   (sem campo de busca: {str(e)[:80]})")
                    page.screenshot(path=os.path.join(PASTA, "5_controle_estoque.png"), full_page=True)
                    try:
                        pl = page.get_by_text(re.compile(re.escape(SKU) + "|Pisseta|" + re.escape(str(prod.get("nome") or "")[:20]), re.I)).first
                        pl.click(timeout=6000); page.wait_for_timeout(6000)
                    except Exception as e:
                        p(f"   (não cliquei no produto: {str(e)[:80]})")
                    page.screenshot(path=os.path.join(PASTA, "6_lancamentos.png"), full_page=True)
                    t6 = page.inner_text("body")
                    open(os.path.join(PASTA, "6_lancamentos.txt"), "w", encoding="utf-8").write(t6)
                    for linha in [l.strip() for l in t6.splitlines() if re.search(r"\d{2}/\d{2}/\d{2,4}", l)][:25]:
                        p("   L|", linha[:180])
                else:
                    p("   não achei o item Controle de Estoques no menu")
            except Exception as e:
                p(f"   erro no Controle de Estoques: {str(e)[:150]}")
            for ch in chamadas[n2:]:
                if "bling.com.br" in ch["url"] and "google" not in ch["url"]:
                    p(f"   CE chamada: {ch['metodo']} {ch['status']} {ch['url'][:170]}")
                    if re.search(r"lan[çc]a|movim|estoque", ch["url"], re.I):
                        p(f"      resposta: {ch['resposta'][:500]}")
            # rotas internas (mesma sessão da tela)
            lotes = []
            for ch in chamadas:
                lotes += re.findall(r"idsLotes%5B%5D=(\d+)", ch["url"])
            lotes = sorted(set(lotes))
            q_lotes = "&".join(f"idsLotes%5B%5D={x}" for x in lotes)
            hoje = datetime.now(BRT).strftime("%Y-%m-%d")
            ini_s = INI.strftime("%Y-%m-%d")
            cands = [f"/Api/v3/produtos/lotes/lancamentos?{q_lotes}" if lotes else None,
                     f"/Api/v3/produtos/lotes/lancamentos?{q_lotes}&pagina=1&limite=100" if lotes else None,
                     f"/Api/v3/estoques/lancamentos?idProduto={pid}",
                     f"/Api/v3/estoques/lancamentos?idsProdutos%5B%5D={pid}&dataInicial={ini_s}&dataFinal={hoje}",
                     f"/Api/v3/estoques/movimentacoes?idProduto={pid}",
                     f"/Api/v3/produtos/{pid}/estoques/lancamentos",
                     f"/Api/v3/produtos/{pid}/lancamentos",
                     f"/Api/v3/produtos/estoques/lancamentos?idProduto={pid}",
                     f"/Api/v3/estoques/{pid}/lancamentos",
                     f"/Api/v3/produtos/{pid}/estoque"]
            p("   --- rotas internas do Bling (sessão da tela) ---")
            for cu in [x for x in cands if x]:
                try:
                    rr = page.request.get("https://www.bling.com.br" + cu, timeout=30000)
                    corpo = rr.text()
                    p(f"   GET {cu[:120]} -> {rr.status} {corpo[:260]!r}")
                    if rr.status == 200:
                        nome = re.sub(r"[^A-Za-z0-9]+", "_", cu)[:80]
                        open(os.path.join(PASTA, f"4_{nome}.json"), "w", encoding="utf-8").write(corpo)
                except Exception as e:
                    p(f"   GET {cu[:120]} -> erro {str(e)[:120]}")
            json.dump(chamadas, open(os.path.join(PASTA, "3_chamadas.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            p(f"{len(chamadas)} chamadas internas da tela ({len(chamadas) - n0} depois de abrir a aba Estoque):")
            for ch in chamadas[n0:][:25]:
                p(f"   {ch['metodo']} {ch['status']} {ch['url'][:160]}")
            try:
                ctx.storage_state(path=est)
            except Exception:
                pass
            b.close()
    except Exception as e:
        p("erro tela:", e)

p(f"\nFIM. Tudo em {PASTA}")
