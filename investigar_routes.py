"""Robô investigador de estoque errado (Biel 03/12/2026).

Quando o inventário fecha uma DIVERGÊNCIA (contou 2x e não bateu com o Bling), este módulo investiga sozinho, em
segundo plano, por que o Bling está errado — o operador já pega a próxima contagem. O laudo aparece na tela de
divergências. O robô NÃO mexe no estoque do Bling: só explica; quem corrige é o admin (botões que já existem).

O que ele cruza, por SKU, nos últimos INV_INVESTIGA_DIAS (180) dias:
  1) LANÇAMENTOS do Bling (entrada/saída/balanço, com origem: pedido, NF, balanço manual) — a API pública não tem;
     vem da rota interna que a tela "Controle de Estoques" usa, com a sessão do robô (bling_state.json).
  2) Saldo por depósito (Local, FULL ...) e lotes (soma dos lotes x saldo do depósito).
  3) Mercado Livre: anúncios do SKU, estoque real no Full, operações do Full (entradas/vendas/retiradas) em fatias de 60 d.
  4) WMS: o que foi expedido (etq_uso / pedidos CONCLUIDO) e o que saiu em remessa Full.
E escreve achados do tipo:
  - FULL_NEGATIVO: depósito Full negativo no Bling (remessa baixa o Local mas não entra no FULL; venda do Full baixa o FULL)
  - LOTES_X_SALDO: soma dos lotes diferente do saldo do depósito (baixa não tira do lote)
  - VENDA_SEM_BAIXA: pedido expedido no WMS sem saída correspondente no Bling
  - BALANCO: balanços manuais no período (quem, quando, quanto)
  - SAIDA_FULL_SEM_REMESSA: venda do Full no ML sem lançamento de saída no Bling
  - KIT: produto é componente de kit (venda do kit baixa o componente) — contexto
  - SEM_EXPLICACAO: o que sobrou da diferença

Rotas (prefixo do blueprint /api):
  GET  /inventario/laudos                         laudos (abertas por padrão; ?status=todas)
  GET  /inventario/laudos/<divergencia_id>        laudo de uma divergência ({laudo: null} = ninguém pediu ainda)
  POST /inventario/laudos/<divergencia_id>/rodar  investiga de novo agora
  POST /inventario/laudos/sku                     {sku} investiga um SKU sem divergência (admin)
  GET  /inventario/laudos/full-negativo           varredura: SKUs com depósito Full negativo (cache 6 h; ?forcar=1)

.env: INV_INVESTIGA=1|0 (padrão 1), INV_INVESTIGA_DIAS=180, INV_INVESTIGA_INTERVALO=120 (s entre olhadas na fila)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import jsonify, request
from flask_login import current_user, login_required

try:
    from db import db_session
except ImportError:                                            # pragma: no cover
    from db.database import db_session

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
try:                                   # script avulso (venv/bin/python -c ...) também cai no banco certo
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:
    pass
BRT = timezone(timedelta(hours=-3))
LIGADO = (os.environ.get("INV_INVESTIGA", "1") or "1").strip() not in ("0", "false", "False")
DIAS = int(os.environ.get("INV_INVESTIGA_DIAS", "180") or 180)
INTERVALO = int(os.environ.get("INV_INVESTIGA_INTERVALO", "120") or 120)
# Biel 03/12: a divergência fica na tela até o galpão procurar o produto; o robô só entra quando alguém clica "Investigar".
AUTOFILA = (os.environ.get("INV_INVESTIGA_AUTOFILA", "0") or "0").strip() in ("1", "true", "True")
_ok_tab = False
_lk = threading.Lock()
_rodando = {"id": None, "sku": None, "desde": 0}
_th = None


def _log(t):
    print(f"[INVESTIGA] {t}", flush=True)


def _agora():
    return int(time.time())


def _pg():
    return bool(os.environ.get("DATABASE_URL"))


def _tabelas():
    """Cria as tabelas UMA vez. 03/12 09:34: 'CREATE ... IF NOT EXISTS' no boot pede lock na tabela mesmo existindo e, com
    uma conexão antiga segurando um UPDATE em inv_laudo, o gunicorn ficou preso antes de registrar as rotas (WMS fora do ar).
    Agora: se as tabelas já existem (catálogo), não roda DDL nenhum; e o DDL tem timeout de 5 s."""
    global _ok_tab
    if _ok_tab:
        return
    pk = "BIGSERIAL PRIMARY KEY" if _pg() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with db_session() as c:
        try:
            if _pg():
                n = c.execute("SELECT COUNT(*) AS n FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('inv_laudo','inv_cache')").fetchone()["n"]
            else:
                n = c.execute("SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name IN ('inv_laudo','inv_cache')").fetchone()["n"]
            if int(n) >= 2:
                _ok_tab = True
                return
            if _pg():
                c.execute("SET LOCAL statement_timeout = 5000")
        except Exception:
            pass
        c.execute(f"""CREATE TABLE IF NOT EXISTS inv_laudo (id {pk}, divergencia_id BIGINT, sku TEXT NOT NULL, sku_key TEXT, nome TEXT,
            status TEXT NOT NULL DEFAULT 'fila', pedido_por TEXT, criado_em BIGINT, comecou_em BIGINT, terminou_em BIGINT,
            dif DOUBLE PRECISION, explicado DOUBLE PRECISION, resumo TEXT, laudo TEXT, erro TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_inv_laudo_div ON inv_laudo (divergencia_id)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_inv_laudo_st ON inv_laudo (status, criado_em)")
        c.execute("CREATE TABLE IF NOT EXISTS inv_cache (chave TEXT PRIMARY KEY, valor TEXT, em BIGINT)")
    _ok_tab = True


def _quem():
    try:
        return getattr(current_user, "username", None) or getattr(current_user, "email", None) or "?"
    except Exception:
        return "?"


def _admin():
    return str(getattr(current_user, "role", "") or "").lower() in ("admin", "administrador")


def _gestor():
    return str(getattr(current_user, "role", "") or "").lower() in ("admin", "administrador", "supervisor")


def _ins(c, sql, args):
    if _pg():
        return c.execute(sql + " RETURNING id", args).fetchone()["id"]
    c.execute(sql, args)
    return c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def _key(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


# ─────────────────────────── fila ───────────────────────────
def pedir(c, sku, nome=None, divergencia_id=None, por="WMS"):
    """Põe o SKU na fila (uma vez por divergência). Chamado pelo inventário quando a divergência nasce."""
    _tabelas()
    if divergencia_id is not None:
        j = c.execute("SELECT id FROM inv_laudo WHERE divergencia_id=? AND status IN ('fila','rodando')", (divergencia_id,)).fetchone()
        if j:
            return j["id"]
    return _ins(c, "INSERT INTO inv_laudo (divergencia_id, sku, sku_key, nome, status, pedido_por, criado_em) VALUES (?,?,?,?,?,?,?)",
                (divergencia_id, sku, _key(sku), nome, "fila", por, _agora()))


def _enfileirar_divergencias_abertas():
    """Divergências abertas sem laudo entram na fila (pega as que nasceram antes do módulo existir)."""
    with db_session() as c:
        try:
            rows = c.execute("""SELECT d.id, d.sku, d.nome FROM inv_divergencia d
                                 WHERE d.status IN ('aberta','recontar') AND NOT EXISTS (SELECT 1 FROM inv_laudo l WHERE l.divergencia_id = d.id)
                                 ORDER BY d.criado_em LIMIT 50""").fetchall()
        except Exception:
            return 0
        for r in rows:
            pedir(c, r["sku"], r["nome"], r["id"], "WMS")
        return len(rows)


def _worker():
    time.sleep(90)                                         # deixa o gunicorn terminar de subir antes de mexer no banco
    while True:
        try:
            _tabelas()
            if AUTOFILA:
                _enfileirar_divergencias_abertas()
            with db_session() as c:
                # pedido na tela (botão Investigar) passa na frente da rodada em lote
                r = c.execute("SELECT * FROM inv_laudo WHERE status='fila' ORDER BY CASE WHEN pedido_por='LOTE' THEN 1 ELSE 0 END, criado_em, id LIMIT 1").fetchone()
                if r:
                    c.execute("UPDATE inv_laudo SET status='rodando', comecou_em=? WHERE id=?", (_agora(), r["id"]))
                # investigação travada há mais de 20 min (processo morreu): volta para a fila uma vez
                c.execute("UPDATE inv_laudo SET status='erro', erro='travou (mais de 20 min)', terminou_em=? WHERE status='rodando' AND comecou_em < ?",
                          (_agora(), _agora() - 1200))
            if r:
                _rodar_em_processo(dict(r))
                continue                                   # próximo da fila sem esperar
        except Exception as e:
            _log(f"worker: {type(e).__name__}: {e}")
        time.sleep(INTERVALO)


def _rodar_em_processo(l):
    """A investigação (Playwright + Bling + ML, minutos) roda num PROCESSO separado: não segura conexão nem thread do
    gunicorn (03/12 09:34: investigar dentro do worker travou o WMS no boot)."""
    _rodando.update({"id": l["id"], "sku": l["sku"], "desde": _agora()})
    try:
        py = os.path.join(BASE_DIR, "venv", "bin", "python")
        if not os.path.exists(py):
            py = sys.executable
        r = subprocess.run([py, "-u", os.path.abspath(__file__), "--rodar", str(l["id"])], cwd=BASE_DIR, timeout=1200,
                           capture_output=True, text=True)
        for linha in (r.stdout or "").splitlines()[-12:]:
            if "INVESTIGA" in linha:
                print(linha, flush=True)
        if r.returncode != 0:
            _log(f"{l['sku']}: processo saiu com {r.returncode}: {(r.stderr or '')[-400:]}")
            with db_session() as c:
                c.execute("UPDATE inv_laudo SET status='erro', terminou_em=?, erro=? WHERE id=? AND status='rodando'",
                          (_agora(), f"processo saiu com {r.returncode}: {(r.stderr or '')[-300:]}", l["id"]))
    except subprocess.TimeoutExpired:
        with db_session() as c:
            c.execute("UPDATE inv_laudo SET status='erro', terminou_em=?, erro='passou de 20 min' WHERE id=?", (_agora(), l["id"]))
        _log(f"{l['sku']}: passou de 20 min, cancelado")
    except Exception as e:
        _log(f"{l['sku']}: {type(e).__name__}: {e}")
    finally:
        _rodando.update({"id": None, "sku": None, "desde": 0})


def ligar_worker():
    global _th
    if not LIGADO or _th:
        return
    _th = threading.Thread(target=_worker, name="investigador", daemon=True)
    _th.start()
    _log(f"ligado (janela {DIAS} d, olha a fila a cada {INTERVALO} s)")


AUTO = (os.environ.get("INV_INVESTIGA_AUTO", "1") or "1").strip() not in ("0", "false", "False")
AUTO_MAX = float(os.environ.get("INV_INVESTIGA_AUTO_MAX", "50") or 50)      # não resolve sozinho diferença maior que isso
CAUSAS_CONCRETAS = {"VENDA_SEM_BAIXA", "DEVOLUCAO_SEM_NF", "RECEBIMENTO_SEM_ENTRADA", "NAO_ACHADO", "BAIXA_DUPLICADA"}


def _auto_resolver(l, laudo):
    """Diferença inteira explicada por causa concreta (venda sem baixa, balanço, devolução sem NF, recebimento sem entrada,
    não achado) e pequena -> o robô põe a contagem no Bling (balanço no depósito Local), fecha a divergência e registra o
    porquê. Fora disso, fica para o admin. Desliga com INV_INVESTIGA_AUTO=0; limite INV_INVESTIGA_AUTO_MAX (50)."""
    if not AUTO or not l.get("divergencia_id") or laudo.get("dif") is None:
        return None
    dif, expl = float(laudo["dif"]), float(laudo.get("explicado") or 0)
    if abs(dif) < 1 or abs(dif) > AUTO_MAX or abs(dif - expl) >= 1:
        return None
    causas = [a for a in laudo["achados"] if a["tipo"] in CAUSAS_CONCRETAS]
    if not causas or any(a["tipo"] == "SEM_EXPLICACAO" for a in laudo["achados"]):
        return None
    # Biel 04/12: causa que se corrige NA ORIGEM (NF de devolução, entrada do recebimento, 'Achei', saída do pedido) o robô
    # não ajusta sozinho — se alguém corrigir pela origem depois, o Bling contaria duas vezes. Fica pro admin.
    if any(a["tipo"] in ("DEVOLUCAO_SEM_NF", "RECEBIMENTO_SEM_ENTRADA", "NAO_ACHADO", "VENDA_SEM_BAIXA") for a in causas):
        return None
    if (os.environ.get("INV_BLING_ESCREVER", "1") or "1").lower() in ("0", "false", "nao", "não", "off"):
        return None
    try:
        import naoachado_routes as NA
        bs = _bling()
        with db_session() as c:
            v = c.execute("SELECT * FROM inv_divergencia WHERE id=? AND status='aberta'", (l["divergencia_id"],)).fetchone()
            if not v:
                return None
            v = dict(v)
        dep = NA._deposito()
        pid = NA._produto_id(bs, v["sku"])
        antes = NA._saldo_no_deposito(bs, pid, dep)
        alvo = antes + dif                     # corrige pelo erro da contagem; o que entrou/saiu depois continua valendo
        if alvo < 0:
            return None
        motivo = "; ".join(f"{a['tipo']} {a['qtd']:+g}" for a in causas)
        corpo = {"produto": {"id": pid}, "deposito": {"id": int(dep)}, "operacao": "B", "quantidade": alvo,
                 "observacoes": f"WMS robô investigador: erro da contagem {dif:+g}; Bling {antes:g} -> {alvo:g}; causa: {motivo}"[:250]}
        w = NA._bling_req(bs._post, "/estoques", json=corpo)
        if w.status_code not in (200, 201):
            return {"ok": False, "msg": f"Bling recusou o balanço automático: HTTP {w.status_code} {w.text[:160]}"}
        depois = NA._saldo_no_deposito(bs, pid, dep)
        ok = abs(depois - alvo) < 1e-6
        msg = f"Robô: {antes:g} -> {depois:g} ({motivo})."
        with db_session() as c:
            c.execute("UPDATE inv_divergencia SET status=?, valor=?, decidido_por=?, decidido_em=?, bling_msg=? WHERE id=? AND status='aberta'",
                      ("substituida" if ok else "aberta", alvo, "ROBO", _agora(), msg[:400], l["divergencia_id"]))
        _log(f"{l['sku']}: resolvido sozinho ({msg})" if ok else f"{l['sku']}: balanço automático não ficou no valor ({msg})")
        return {"ok": ok, "msg": msg}
    except Exception as e:
        return {"ok": False, "msg": f"auto: {type(e).__name__}: {e}"[:200]}


def _rodar(l):
    _rodando.update({"id": l["id"], "sku": l["sku"], "desde": _agora()})
    try:
        laudo = investigar(l["sku"], l.get("divergencia_id"), leve=(l.get("pedido_por") == "LOTE"))
        auto = _auto_resolver(l, laudo)
        if auto:
            laudo["auto"] = auto
            laudo["resumo"] = (laudo.get("resumo") or "") + (" · RESOLVIDO PELO ROBÔ" if auto.get("ok") else f" · auto falhou: {auto.get('msg')}")
        with db_session() as c:
            c.execute("UPDATE inv_laudo SET status='pronto', terminou_em=?, dif=?, explicado=?, resumo=?, laudo=?, erro=NULL, nome=COALESCE(nome, ?) WHERE id=?",
                      (_agora(), laudo.get("dif"), laudo.get("explicado"), laudo.get("resumo"), json.dumps(laudo, ensure_ascii=False, default=str),
                       laudo.get("nome"), l["id"]))
        _log(f"{l['sku']}: {laudo.get('resumo')}")
    except Exception as e:
        with db_session() as c:
            c.execute("UPDATE inv_laudo SET status='erro', terminou_em=?, erro=? WHERE id=?", (_agora(), f"{type(e).__name__}: {e}"[:600], l["id"]))
        _log(f"{l['sku']}: ERRO {type(e).__name__}: {e}")
    finally:
        _rodando.update({"id": None, "sku": None, "desde": 0})


# ─────────────────────────── fontes ───────────────────────────
def _bling():
    from services.bling_service import BlingService
    return BlingService()


def _deposito_local():
    return str(os.environ.get("BLING_DEPOSITO_ID") or os.environ.get("BLING_DEPOSITO_LOCAL_ID") or "10488672491").strip()


def _depositos(bs):
    out = {}
    try:
        r = bs._get("/depositos", params={"limite": 100})
        for d in (r.json() or {}).get("data") or []:
            out[str(d.get("id"))] = d.get("descricao") or ""
    except Exception:
        pass
    return out


def _produto(bs, sku):
    r = bs._get("/produtos", params={"codigo": sku, "limite": 10})
    lst = [x for x in ((r.json() or {}).get("data") or []) if _key(x.get("codigo")) == _key(sku)]
    if not lst:
        raise LookupError(f"produto {sku} não existe no Bling")
    pid = int(lst[0]["id"])
    det = (bs._get_json(f"/produtos/{pid}") or {}).get("data") or {}
    return pid, det


def _saldos(bs, pid):
    s = bs._get("/estoques/saldos", params=[("idsProdutos[]", str(pid))])
    out = {}
    for row in (s.json() or {}).get("data") or []:
        for d in row.get("depositos") or []:
            out[str(d.get("id"))] = float(d.get("saldoFisico") or 0)
    return out


def _lotes_bling(c, sku):
    try:
        rows = c.execute("SELECT lote, validade, saldo FROM fefo_lote WHERE sku_key=?", (_key(sku),)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _kits_que_usam(bs, pid, sku):
    """Kits do Bling que têm este SKU como componente (cache full_kit/receb_kits do WMS; senão busca por nome)."""
    out = []
    try:
        with db_session() as c:
            r = c.execute("SELECT dados FROM receb_kits WHERE sku_key=?", (_key(sku),)).fetchone()
            if r and r["dados"]:
                for k in json.loads(r["dados"]):
                    out.append({"sku": k.get("sku"), "nome": k.get("nome"), "qtd": k.get("qtd")})
    except Exception:
        pass
    return out


def _lancamentos_bling(pid, deposito, desde):
    """Lançamentos do Controle de Estoques do Bling (rota interna, sessão do robô). -> lista ou lança erro com motivo."""
    from playwright.sync_api import sync_playwright
    from services.bling_entrada_robo import UA, _Tela
    est = os.path.join(BASE_DIR, "bling_state.json")
    out = []
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        ctx = b.new_context(storage_state=est if os.path.exists(est) else None, user_agent=UA, locale="pt-BR", viewport={"width": 1400, "height": 900})
        page = ctx.new_page()
        # Biel 04/12 (sonda): a própria tela do Bling chama /estoques/list/lancamentos e recebe 200; o nosso fetch recebia
        # 404 RESOURCE_NOT_FOUND (faltava algum cabeçalho da tela). Agora: deixa a TELA fazer a 1ª chamada, copia os
        # cabeçalhos dela e usa os mesmos nas páginas seguintes.
        cap = {}

        def _req(rq):
            if "/estoques/list/lancamentos" in rq.url and "h" not in cap:
                try:
                    cap["h"] = rq.all_headers()
                except Exception:
                    cap["h"] = dict(rq.headers)

        def _resp(rs):
            if "/estoques/list/lancamentos" in rs.url and "pag1" not in cap and rs.status == 200:
                try:
                    cap["pag1"] = (rs.url, rs.text())
                except Exception:
                    pass
        page.on("request", _req)
        page.on("response", _resp)
        try:
            page.goto(f"https://www.bling.com.br/estoque.php?buscaid={pid}", wait_until="domcontentloaded", timeout=60000)
            _Tela().garantir_logado(page)
            if "estoque.php" not in page.url or "h" not in cap:
                page.goto(f"https://www.bling.com.br/estoque.php?buscaid={pid}", wait_until="domcontentloaded", timeout=60000)
            for _ in range(40):                       # espera a tela pedir os lançamentos (até ~20 s)
                if "pag1" in cap:
                    break
                page.wait_for_timeout(500)
            proibidos = {"cookie", "host", "content-length", "connection", "accept-encoding", "user-agent", "referer", "origin"}
            hdr = {k: v for k, v in (cap.get("h") or {}).items() if not k.startswith(":") and not k.startswith("sec-") and k.lower() not in proibidos}
            hdr.setdefault("X-Requested-With", "XMLHttpRequest")
            hdr.setdefault("Accept", "application/json")
            for dep in ([deposito] if deposito else [""]):
                for pag in range(1, 40):
                    url = (f"https://www.bling.com.br/Api/v3/estoques/list/lancamentos?criterio=ultimos&idProduto={pid}"
                           f"&idDeposito={dep}&pagina={pag}&dataIni=&dataFim=&tipoLancamento=&tipoOrigem=")
                    p1 = cap.get("pag1")
                    if pag == 1 and p1 and f"idProduto={pid}" in p1[0] and f"idDeposito={dep}&" in p1[0]:
                        res = {"status": 200, "text": p1[1]}            # a própria tela já trouxe a página 1
                    else:
                        res = page.evaluate("""async ([u, h]) => { const r = await fetch(u, {credentials: 'include', headers: h});
                                               const t = await r.text(); return {status: r.status, text: t}; }""", [url, hdr])
                    if res["status"] != 200:
                        raise RuntimeError(f"lançamentos do Bling: HTTP {res['status']} (tela {'pediu' if cap.get('h') else 'NÃO pediu'}; "
                                           f"cabeçalhos {sorted(hdr)[:8]}) {res['text'][:120]}")
                    dj = json.loads(res["text"] or "{}") or {}
                    lst = dj.get("data") if isinstance(dj.get("data"), list) else (dj.get("data") or {}).get("data") or []
                    if not lst:
                        break
                    parou = False
                    for x in lst:
                        dt = _dt_br(x.get("data"))
                        item = {"id": str(x.get("id")), "em": dt.isoformat() if dt else x.get("data"), "es": x.get("es"),
                                "entrada": _num(x.get("entrada")), "saida": _num(x.get("saida")), "balanco": _num(x.get("balanco")),
                                "qtd": _num(x.get("quantidade")), "saldo_anterior": _num(x.get("saldoAnterior")),
                                "deposito": str(x.get("idDeposito") or dep), "obs": (x.get("obs") or "")[:200],
                                "origem": _origem(x), "usuario": x.get("usuario") or x.get("nomeUsuario") or ""}
                        out.append(item)
                        if dt and dt < desde:
                            parou = True
                    if parou or len(lst) < 20:
                        break
                    page.wait_for_timeout(250)
            try:
                ctx.storage_state(path=est)
            except Exception:
                pass
        finally:
            b.close()
    return out


def _qtd_no_pedido(bs, numero, sku, pid):
    """Unidades do SKU no pedido de venda nº <numero> do Bling. WMS (pedidos.bling_numero) primeiro; senão API do Bling.
    -> float ou None (não deu pra saber)."""
    try:
        with db_session() as c:
            r = c.execute("""SELECT SUM(pp.quantidade) AS q FROM pedidos p JOIN pedido_produtos pp ON pp.pedido_id = p.id
                              JOIN produtos pr ON pr.id = pp.produto_id WHERE CAST(p.bling_numero AS TEXT) = ? AND UPPER(pr.sku) = UPPER(?)""",
                          (str(numero), sku)).fetchone()
            if r and r["q"] is not None:
                return float(r["q"])
    except Exception:
        pass
    try:
        r = bs._get("/pedidos/vendas", params={"numero": numero, "limite": 5})
        lst = [x for x in ((r.json() or {}).get("data") or []) if str(x.get("numero")) == str(numero)]
        if len(lst) != 1:
            return None
        d = (bs._get(f"/pedidos/vendas/{lst[0]['id']}").json() or {}).get("data") or {}
        q = 0.0
        for it in d.get("itens") or []:
            if str(it.get("codigo") or "").lower() == sku.lower() or str((it.get("produto") or {}).get("id") or "") == str(pid):
                q += float(it.get("quantidade") or 0)
        return q if d.get("itens") else None
    except Exception:
        return None


def _origem(x):
    lo = x.get("linkOrigem") or {}
    if isinstance(lo, dict):
        for k, v in lo.items():
            if isinstance(v, dict):
                return {"tipo": v.get("tipo") or k, "numero": str(v.get("numero") or ""), "titulo": (v.get("title") or "")[:160]}
    te = str(x.get("tipoEntrada") or "")
    return {"tipo": {"B": "Balanço", "M": "Manual", "D": "Documento"}.get(te, te or "?"), "numero": str(x.get("idOrigem") or ""), "titulo": ""}


def _dt_br(s):
    try:
        return datetime.strptime(str(s)[:19], "%d/%m/%Y %H:%M:%S").replace(tzinfo=BRT)
    except Exception:
        try:
            return datetime.strptime(str(s)[:10], "%d/%m/%Y").replace(tzinfo=BRT)
        except Exception:
            return None


def _num(v):
    try:
        return float(str(v).replace(".", "").replace(",", ".")) if isinstance(v, str) and "," in str(v) else float(v or 0)
    except Exception:
        return 0.0


def _ml():
    try:
        from services.ml_service import MercadoLivreService
        return MercadoLivreService()
    except Exception:
        return None


def _ml_full(ml, sku, desde, operacoes=True):
    """Anúncios do SKU, estoque no Full e operações do Full (60 d por consulta). operacoes=False: só o estoque real
    (rodada em lote — as operações estouram a cota do ML: 429 over quota)."""
    out = {"anuncios": [], "full": {}, "operacoes": [], "erro": None}
    if not ml:
        out["erro"] = "ML não configurado"
        return out
    uid = ml.user_id
    r = ml._request("GET", f"/users/{uid}/items/search", params={"seller_sku": sku, "limit": 50})
    ids = (r.json() or {}).get("results") or [] if r is not None and r.status_code == 200 else []
    invs = set()
    for iid in ids[:20]:
        it = ml._request("GET", f"/items/{iid}")
        it = it.json() if it is not None and it.status_code == 200 else {}
        inv = it.get("inventory_id")
        vinv = [v.get("inventory_id") for v in it.get("variations") or [] if v.get("inventory_id")]
        out["anuncios"].append({"id": iid, "titulo": (it.get("title") or "")[:70], "status": it.get("status"),
                                "logistica": (it.get("shipping") or {}).get("logistic_type"), "inventory_id": inv})
        for x in [inv] + vinv:
            if x:
                invs.add(x)
        time.sleep(0.1)
    for inv in sorted(invs):
        st = ml._request("GET", f"/inventories/{inv}/stock/fulfillment")
        if st is not None and st.status_code == 200:
            j = st.json() or {}
            out["full"][inv] = {"total": j.get("total"), "disponivel": j.get("available_quantity"), "indisponivel": j.get("not_available_quantity")}
        t0, hoje = desde, datetime.now(BRT)
        while operacoes and t0.date() < hoje.date():
            t1 = min(t0 + timedelta(days=59), hoje)
            if t1.date() <= t0.date():
                break
            off = 0
            while True:
                for tent in range(4):
                    op = ml._request("GET", "/stock/fulfillment/operations/search", params={
                        "seller_id": uid, "inventory_id": inv, "date_from": t0.strftime("%Y-%m-%d"), "date_to": t1.strftime("%Y-%m-%d"),
                        "limit": 100, "offset": off})
                    if op is not None and op.status_code == 429:
                        time.sleep(5 * (tent + 1)); continue
                    break
                if op is None or op.status_code != 200:
                    out["erro"] = f"operações do Full: HTTP {getattr(op, 'status_code', '?')} {getattr(op, 'text', '')[:120]}"
                    break
                dj = op.json() or {}
                lote = dj.get("results") or []
                for x in lote:
                    out["operacoes"].append({"inv": inv, "em": x.get("date_created"), "tipo": x.get("type"),
                                             "qtd": int(((x.get("detail") or {}).get("available_quantity")) or 0),
                                             "ref": "; ".join(f"{e.get('type')}={e.get('value')}" for e in x.get("external_references") or [])})
                off += len(lote)
                if not lote or off >= int((dj.get("paging") or {}).get("total") or 0):
                    break
                time.sleep(0.15)
            t0 = t1 + timedelta(days=1)
            time.sleep(0.15)
    return out


def _wms_saidas(c, sku, desde_ts):
    """O que o WMS expediu desse SKU: pedidos CONCLUIDO (com quantidade) + remessas Full enviadas."""
    out = {"pedidos": [], "full": []}
    try:
        rows = c.execute("""SELECT p.ml_id, p.bling_numero, p.origem, p.logistic_type, p.status, p.atualizado_em, pp.quantidade, pp.quantidade_bipada
                              FROM pedido_produtos pp JOIN produtos pr ON pr.id = pp.produto_id JOIN pedidos p ON p.id = pp.pedido_id
                             WHERE UPPER(pr.sku) = UPPER(?) AND p.status IN ('CONCLUIDO','ARQUIVADO') ORDER BY p.atualizado_em DESC LIMIT 500""", (sku,)).fetchall()
        for r in rows:
            out["pedidos"].append({"pedido": r["ml_id"], "pv": str(r["bling_numero"] or "").strip(), "origem": r["origem"] or "ML",
                                   "logistica": r["logistic_type"], "status": r["status"],
                                   "qtd": float(r["quantidade"] or 0), "em": str(r["atualizado_em"] or "")})
    except Exception as e:
        out["erro_pedidos"] = str(e)[:150]
    try:
        rows = c.execute("""SELECT r.id, r.frete, r.status, r.enviada_em, i.qtd, i.separado, i.etiquetado FROM full_itens i
                             JOIN full_remessas r ON r.id = i.remessa_id WHERE UPPER(i.sku) = UPPER(?) ORDER BY r.id DESC LIMIT 100""", (sku,)).fetchall()
        for r in rows:
            out["full"].append({"remessa": r["id"], "frete": r["frete"], "status": r["status"], "qtd": float(r["qtd"] or 0),
                                "separado": float(r["separado"] or 0), "em": str(r["enviada_em"] or "")})
    except Exception:
        pass
    return out


def _wms_entradas(c, sku, desde_ts):
    """Coisas que ENTRARAM no galpão e podem não ter entrado no Bling (explicam 'tem mais no galpão'):
    devoluções recebidas sem NF de devolução no Bling; recebimento conferido sem entrada lançada; 'não achado' zerado no Bling
    e depois achado; e o contrário: 'não achado' confirmado (Bling já foi zerado)."""
    out = {"devolucoes": [], "recebimento": [], "nao_achado": []}
    try:
        rows = c.execute("""SELECT id, numero_venda, loja, qtd, status, data_recebimento, nf_dev_numero, nf_dev_situacao, volta_estoque, destino, criado_em
                              FROM devolucoes WHERE sku_key=? AND criado_em >= ? ORDER BY criado_em DESC LIMIT 100""", (_key(sku), desde_ts)).fetchall()
        for r in rows:
            r = dict(r)
            sem_nf = not (r.get("nf_dev_numero") or "") or str(r.get("nf_dev_situacao") or "").lower() in ("", "pendente", "rejeitada", "erro")
            out["devolucoes"].append({"id": r["id"], "venda": r["numero_venda"], "loja": r["loja"], "qtd": float(r["qtd"] or 0), "status": r["status"],
                                      "recebida_em": r["data_recebimento"], "nf": r.get("nf_dev_numero"), "nf_situacao": r.get("nf_dev_situacao"),
                                      "sem_nf": sem_nf, "volta_estoque": r.get("volta_estoque"), "destino": r.get("destino")})
    except Exception as e:
        out["erro_devolucoes"] = str(e)[:120]
    try:
        rows = c.execute("""SELECT n.numero, n.status, n.fornecedor_nome, i.qtd_nf, i.qtd_conferida, n.criado_em FROM receb_itens i JOIN receb_notas n ON n.id = i.nota_id
                             WHERE UPPER(i.sku) = UPPER(?) AND n.criado_em >= ? ORDER BY n.criado_em DESC LIMIT 50""", (sku, desde_ts)).fetchall()
        for r in rows:
            r = dict(r)
            out["recebimento"].append({"nf": r["numero"], "status": r["status"], "fornecedor": (r["fornecedor_nome"] or "")[:40],
                                       "qtd_nf": float(r["qtd_nf"] or 0), "conferida": float(r["qtd_conferida"] or 0),
                                       "entrada_feita": str(r["status"] or "").lower() in ("entrada_ok", "lancada", "concluida", "entrada concluída", "ok")})
    except Exception as e:
        out["erro_recebimento"] = str(e)[:120]
    try:
        rows = c.execute("""SELECT id, qtd, ml_id, estoque_bling, status, reportado_por, reportado_em, parecer, decidido_por FROM nao_achado
                             WHERE sku_key=? AND reportado_em >= ? ORDER BY reportado_em DESC LIMIT 50""", (_key(sku), desde_ts)).fetchall()
        for r in rows:
            r = dict(r)
            out["nao_achado"].append({"id": r["id"], "qtd": float(r["qtd"] or 0), "pedido": r["ml_id"], "bling_antes": r["estoque_bling"], "status": r["status"],
                                      "por": r["reportado_por"], "em": datetime.fromtimestamp(int(r["reportado_em"] or 0), BRT).strftime("%d/%m %H:%M") if r["reportado_em"] else "",
                                      "parecer": r.get("parecer"), "decidido_por": r.get("decidido_por")})
    except Exception as e:
        out["erro_nao_achado"] = str(e)[:120]
    return out


# ─────────────────────────── a investigação ───────────────────────────
def investigar(sku, divergencia_id=None, leve=False):
    desde = datetime.now(BRT) - timedelta(days=DIAS)
    bs = _bling()
    deps = _depositos(bs)
    local = _deposito_local()
    pid, det = _produto(bs, sku)
    nome = det.get("nome") or sku
    saldos = _saldos(bs, pid)
    achados, fontes, avisos = [], {}, []
    real_full, full_neg = None, {}

    div = None
    if divergencia_id:
        with db_session() as c:
            r = c.execute("SELECT * FROM inv_divergencia WHERE id=?", (divergencia_id,)).fetchone()
            div = dict(r) if r else None
    contado = float(div["contado"] or 0) if div else None
    separados = float(div["separados"] or 0) if div else 0.0
    bling_agora = saldos.get(local, 0.0)
    # Biel 04/12: a diferença é a da HORA DA CONTAGEM (venda feita depois não é erro de estoque)
    bling_local = float(div["bling"]) if div and div.get("bling") is not None else bling_agora
    dif = (contado + separados - bling_local) if contado is not None else None     # >0 tem mais no galpão; <0 falta no galpão
    fontes["saldos"] = {deps.get(k, k): v for k, v in saldos.items()}
    fontes["contagem"] = {"contado": contado, "separados": separados, "bling_na_contagem": bling_local, "bling_agora": bling_agora, "dif": dif}

    # 1) Full negativo
    full_neg = {deps.get(k, k): v for k, v in saldos.items() if k != local and re.search(r"full|fulfil|amazon|b2w", deps.get(k, ""), re.I) and v < 0}
    if full_neg:
        achados.append({"tipo": "FULL_NEGATIVO", "qtd": sum(full_neg.values()), "grave": True,
                        "texto": f"Depósito de Full negativo no Bling: {', '.join(f'{k} = {v:g}' for k, v in full_neg.items())}. "
                                 "A remessa baixa o Local mas não dá entrada no FULL; a venda do Full baixa o FULL. "
                                 "Não é falta no galpão: é o FULL do Bling que precisa ser alinhado com o estoque real do ML."})

    # 2) lotes x saldo
    with db_session() as c:
        lotes = _lotes_bling(c, sku)
        saidas = _wms_saidas(c, sku, int(desde.timestamp()))
    if lotes:
        soma = sum(float(x.get("saldo") or 0) for x in lotes)
        fontes["lotes"] = lotes
        if abs(soma - bling_agora) > 0.5:
            achados.append({"tipo": "LOTES_X_SALDO", "qtd": soma - bling_agora, "grave": False,
                            "texto": f"Soma dos lotes no Bling = {soma:g}, saldo do depósito Local = {bling_agora:g}: as saídas estão baixando o "
                                     "depósito sem baixar o lote (lotes " + ", ".join(str(x.get("lote")) for x in lotes) + ")."})

    # 3) kits
    kits = _kits_que_usam(bs, pid, sku)
    if kits:
        fontes["kits"] = kits
        achados.append({"tipo": "KIT", "qtd": 0, "grave": False,
                        "texto": "É componente de kit: " + "; ".join(f"{k.get('nome')} ({k.get('sku')}) usa {float(k.get('qtd') or 0):g}" for k in kits)
                                 + ". Cada venda do kit baixa o componente; no Full isso vira saída grande de uma vez."})

    # 4) lançamentos do Bling (robô)
    lanc, erro_lanc = [], None
    try:
        lanc = _lancamentos_bling(pid, local, desde)
    except Exception as e:
        erro_lanc = f"{type(e).__name__}: {e}"[:300]
        avisos.append(f"Não li os lançamentos do Bling: {erro_lanc}")
    fontes["lancamentos_n"] = len(lanc)
    if lanc:
        fontes["lancamentos"] = lanc[:300]
        bal = [x for x in lanc if (x.get("es") or "").upper() == "B" or x.get("balanco") or (x.get("origem") or {}).get("tipo", "").lower().startswith("balan")]
        if bal:
            # balanço PÕE o saldo num número: o efeito é (novo - anterior). Não dá pra saber se estava certo, então é pista,
            # não explicação (não entra na conta nem no ajuste automático). Antes somava o saldo novo inteiro (errado).
            def _efeito(x):
                novo = x.get("balanco") or x.get("qtd") or 0
                return float(novo) - float(x.get("saldo_anterior") or 0)
            tot = sum(_efeito(x) for x in bal)
            achados.append({"tipo": "BALANCO", "qtd": tot, "grave": False,
                            "texto": f"{len(bal)} balanço(s) manual(is) no período (efeito somado {tot:+g}): " + "; ".join(
                                f"{(x.get('em') or '')[:10]} {x.get('usuario') or ''} saldo {float(x.get('saldo_anterior') or 0):g} -> "
                                f"{float(x.get('balanco') or x.get('qtd') or 0):g} ({_efeito(x):+g})"
                                for x in bal[:8]) + (" …" if len(bal) > 8 else "") + ". Se algum desses foi feito com o número errado, é daí a diferença."})
        # Bling NEGATIVO: refaz o saldo lançamento por lançamento desde o último balanço. Se ficou abaixo de zero e saiu venda
        # mesmo assim, o galpão tinha produto que o Bling não tinha -> o Bling ficou abaixo do real (pista de sobra).
        # (Seladora 04/12: Bling -2 em 30/10 com pedido 61231 e nenhum balanço depois = a sobra de +2 da contagem.)
        try:
            asc = sorted([x for x in lanc if x.get("em")], key=lambda x: str(x["em"]))
            ult_b = max((i for i, x in enumerate(asc) if (x.get("es") or "").upper() == "B"), default=None)

            def _quando_chegou(x):
                # entrada por NF: a mercadoria existia desde a data da nota, mesmo que a entrada tenha sido lançada dias depois
                em = str(x["em"])[:19]
                if (x.get("entrada") or 0) > 0:
                    m = re.search(r"Data:\s*(\d{2})/(\d{2})/(\d{4})\s+(\d{2}):(\d{2})", (x.get("origem") or {}).get("titulo") or "")
                    if m:
                        d = f"{m.group(3)}-{m.group(2)}-{m.group(1)}T{m.group(4)}:{m.group(5)}:00"
                        if d < em:
                            return d
                return em
            if ult_b is not None:
                sald = float(asc[ult_b].get("balanco") or asc[ult_b].get("qtd") or 0)
                minimo, quando = sald, None
                for x in sorted([y for y in asc[ult_b + 1:] if (y.get("es") or "").upper() != "B"], key=_quando_chegou):
                    sald += float(x.get("entrada") or 0) - float(x.get("saida") or 0)
                    if sald < minimo - 1e-9:
                        minimo, quando = sald, x
                fontes["saldo_refeito"] = {"desde_balanco": str(asc[ult_b]["em"])[:10], "refeito": sald, "bling_na_contagem": bling_local, "minimo": minimo}
                if minimo < 0 and quando is not None and abs(sald - bling_agora) < 0.5:
                    o = quando.get("origem") or {}
                    achados.append({"tipo": "BLING_NEGATIVO", "qtd": -minimo, "grave": False,
                                    "texto": f"Refazendo o saldo desde o último balanço ({str(asc[ult_b]['em'])[:10]}), o Bling chegou a {minimo:g} em "
                                             f"{str(quando.get('em'))[:10]} ({o.get('tipo') or ''} {o.get('numero') or ''}). Se essa saída aconteceu de verdade, o galpão "
                                             f"tinha pelo menos {-minimo:g} a mais do que o Bling desde então (entrada que nunca foi lançada ou balanço que tirou demais)."})
        except Exception as e:
            avisos.append(f"saldo refeito: {type(e).__name__}: {e}"[:120])

        # venda sem baixa: pedido expedido pelo WMS cujo número NO BLING (PV) não aparece como origem de saída nos lançamentos.
        # (Biel 04/12: o Bling mostra o nº do pedido dele — 61231 —, não o ID do ML; pedido sem PV no WMS não dá pra conferir.)
        lanc_ini = min((datetime.fromisoformat(x["em"]) for x in lanc if x.get("em") and "T" in str(x["em"])), default=None)
        orig_nums = {str((x.get("origem") or {}).get("numero") or "") for x in lanc if (x.get("saida") or 0) > 0}
        sem = []
        for p in saidas["pedidos"]:
            pv = str(p.get("pv") or "")
            if not pv or pv in orig_nums:
                continue
            try:                                   # mais antigo que os lançamentos lidos: não dá pra afirmar nada
                if lanc_ini and p.get("em") and datetime.fromisoformat(str(p["em"])[:19]).replace(tzinfo=BRT) < lanc_ini:
                    continue
            except Exception:
                pass
            sem.append(p)

        # baixa em dobro: o mesmo pedido de venda baixou o estoque mais vezes do que tinha unidades
        por_ped = {}
        for x in lanc:
            o = x.get("origem") or {}
            num = str(o.get("numero") or "")
            if not num or not str(o.get("tipo") or "").lower().startswith("pedido"):
                continue
            d = por_ped.setdefault(num, {"sai": 0.0, "ent": 0.0, "n": 0, "quando": [], "titulo": o.get("titulo") or ""})
            d["sai"] += x.get("saida") or 0
            d["ent"] += x.get("entrada") or 0
            if (x.get("saida") or 0) > 0:
                d["n"] += 1
                d["quando"].append(str(x.get("em") or "")[:16].replace("T", " "))
        dobro, suspeita = [], []
        for num, d in list(por_ped.items()):
            liq = d["sai"] - d["ent"]
            if d["n"] < 2 or liq <= 0:
                continue
            qp = _qtd_no_pedido(bs, num, sku, pid)
            if qp is None:
                suspeita.append((num, d, liq))
            elif liq - qp >= 1:
                dobro.append((num, d, liq, qp))
            if len(dobro) + len(suspeita) >= 10:
                break
        if dobro:
            q = sum(liq - qp for _, _, liq, qp in dobro)
            achados.append({"tipo": "BAIXA_DUPLICADA", "qtd": q, "grave": True,
                            "texto": f"{len(dobro)} pedido(s) baixaram o estoque a mais no Bling ({q:g} un. a mais): "
                                     + "; ".join(f"pedido {num} tinha {qp:g} e baixou {liq:g} ({', '.join(d['quando'][:4])})" for num, d, liq, qp in dobro[:6])
                                     + ". O produto continua na prateleira e o Bling acha que saiu: lançar entrada da diferença."})
        if suspeita:
            achados.append({"tipo": "BAIXA_DUPLICADA_SUSPEITA", "qtd": sum(liq for _, _, liq in suspeita), "grave": False,
                            "texto": "Pedido(s) que baixaram o estoque mais de uma vez (não consegui ler quantas unidades o pedido tinha): "
                                     + "; ".join(f"pedido {num}: {d['n']} saídas, {liq:g} un. ({', '.join(d['quando'][:4])})" for num, d, liq in suspeita[:6])
                                     + ". Confira no Bling se o pedido tinha essa quantidade."})
        if sem:
            q = sum(p["qtd"] for p in sem)
            achados.append({"tipo": "VENDA_SEM_BAIXA", "qtd": -q, "grave": True,
                            "texto": f"{len(sem)} pedido(s) expedido(s) pelo WMS ({q:g} un.) sem saída desse pedido nos lançamentos do Bling: "
                                     + ", ".join(f"PV {p['pv']} / {p['pedido']} ({p['origem']}, {p['qtd']:g})" for p in sem[:10]) + (" …" if len(sem) > 10 else "")
                                     + ". Confira no Bling se o pedido lançou estoque (pode ter lançado pela NF, com outro número)."})
    fontes["wms_saidas"] = {"pedidos_n": len(saidas["pedidos"]), "full": saidas["full"][:20]}

    # 5) ML / Full
    try:
        mlf = _ml_full(_ml(), sku, desde, operacoes=not leve)
        fontes["ml"] = {"anuncios": mlf["anuncios"], "full": mlf["full"], "operacoes_n": len(mlf["operacoes"]), "erro": mlf.get("erro")}
        if mlf.get("erro"):
            avisos.append(mlf["erro"])
        por_tipo = {}
        for o in mlf["operacoes"]:
            por_tipo[o["tipo"]] = por_tipo.get(o["tipo"], 0) + o["qtd"]
        fontes["ml"]["operacoes_por_tipo"] = por_tipo
        vend_full = -por_tipo.get("SALE_CONFIRMATION", 0) + por_tipo.get("SALE_CANCELATION", 0) + por_tipo.get("SALE_DELIVERY_CANCELATION", 0)
        entr_full = por_tipo.get("TRANSFER_DELIVERY", 0)
        real_full = sum(float((v or {}).get("total") or 0) for v in mlf["full"].values())
        full_bling = sum(v for k, v in saldos.items() if re.search(r"full mercado|full ml|mercado livre", deps.get(k, ""), re.I))
        if mlf["full"]:
            achados.append({"tipo": "FULL_ML", "qtd": real_full - full_bling, "grave": bool(full_neg),
                            "texto": f"Estoque real no Full (ML) = {real_full:g}; depósito FULL do Bling = {full_bling:g}. No período entraram {entr_full:g} no Full "
                                     f"e saíram {vend_full:g} por venda. Para alinhar: balanço de {real_full:g} no depósito FULL do Bling (não mexe no Local)."})
        if full_neg and lanc:
            sa_full = [x for x in lanc if (x.get("saida") or 0) > 0 and re.search(r"full|fulfil", ((x.get("origem") or {}).get("titulo") or "") + x.get("obs", ""), re.I)]
            if sa_full:
                fontes["saidas_full_no_local"] = sa_full[:20]
    except Exception as e:
        avisos.append(f"ML: {type(e).__name__}: {e}"[:200])

    # 5b) entradas no galpão que podem não estar no Bling
    with db_session() as c:
        ent = _wms_entradas(c, sku, int(desde.timestamp()))
    fontes["wms_entradas"] = ent
    # Biel 04/12 (Seladora): status 'armazem_ml' = a devolução foi pro armazém do ML (FULL), NÃO pro galpão; 'esperada' ainda
    # não chegou; 'assistencia' saiu pra assistência; volta_estoque=0 não volta pra prateleira. Só conta o que está no galpão.
    def _na_prateleira(d):
        st = str(d.get("status") or "")
        if st in ("cancelada", "esperada", "armazem_ml", "assistencia"):
            return False
        return d.get("volta_estoque") in (None, 1, True, "1")
    dev_sem_nf = [d for d in ent["devolucoes"] if d["sem_nf"] and _na_prateleira(d)]
    dev_full = [d for d in ent["devolucoes"] if str(d.get("status") or "") == "armazem_ml"]
    if dev_full:
        fontes["devolucoes_no_full"] = dev_full
    if dev_sem_nf:
        q = sum(d["qtd"] for d in dev_sem_nf)
        achados.append({"tipo": "DEVOLUCAO_SEM_NF", "qtd": q, "grave": True,
                        "texto": f"{len(dev_sem_nf)} devolução(ões) chegaram no galpão ({q:g} un.) sem nota de devolução no Bling: "
                                 + ", ".join(f"venda {d['venda']} ({d['loja'] or '?'}, {d['qtd']:g}, {d.get('recebida_em') or 'sem data'})" for d in dev_sem_nf[:8])
                                 + ". O produto está na prateleira e o Bling não sabe: gerar a NF de devolução (tela Devoluções) ou lançar a entrada."})
    rec_sem = [r for r in ent["recebimento"] if r["conferida"] > 0 and not r["entrada_feita"]]
    if rec_sem:
        q = sum(r["conferida"] for r in rec_sem)
        achados.append({"tipo": "RECEBIMENTO_SEM_ENTRADA", "qtd": q, "grave": True,
                        "texto": f"{len(rec_sem)} nota(s) de entrada conferida(s) no galpão ({q:g} un.) e a entrada ainda não foi lançada no Bling: "
                                 + ", ".join(f"NF {r['nf']} {r['fornecedor']} ({r['conferida']:g}, status {r['status']})" for r in rec_sem[:6])
                                 + ". Terminar a entrada no Recebimento resolve."})
    na_zerado = [x for x in ent["nao_achado"] if str(x.get("status") or "") not in ("achei", "restaurado", "cancelado")]
    if na_zerado:
        q = sum(x["qtd"] for x in na_zerado)
        achados.append({"tipo": "NAO_ACHADO", "qtd": q, "grave": True,
                        "texto": f"{len(na_zerado)} relato(s) de 'não encontrei' ({q:g} un.) zeraram o Bling: "
                                 + ", ".join(f"{x['em']} {x['por']} pedido {x['pedido']} (Bling era {x['bling_antes']})" for x in na_zerado[:6])
                                 + ". Se agora contaram o produto, ele foi achado: o Bling tem que voltar (botão 'Achei' em Não achados ou pôr a contagem)."})

    # 6) o que sobrou
    explicado = 0.0
    if dif is not None:
        for a in achados:
            if a["tipo"] in ("VENDA_SEM_BAIXA", "DEVOLUCAO_SEM_NF", "RECEBIMENTO_SEM_ENTRADA", "BAIXA_DUPLICADA"):
                explicado += a["qtd"]
            elif a["tipo"] == "NAO_ACHADO" and dif > 0:
                explicado += min(a["qtd"], dif - explicado)
        resto = dif - explicado
        if abs(resto) >= 1:
            neg = next((a for a in achados if a["tipo"] == "BLING_NEGATIVO"), None)
            if neg and resto > 0 and abs(float(neg["qtd"]) - resto) < 0.5:
                # Seladora 04/12: a pista do Bling negativo bate certinho com a sobra -> diz isso em vez de "sem explicação"
                achados.append({"tipo": "SEM_EXPLICACAO", "qtd": resto, "grave": True, "bate_pista": True,
                                "texto": f"{resto:g} unidade(s) a mais no galpão que nenhum registro explica direto, mas BATE com a pista do Bling negativo abaixo "
                                         "(o Bling ficou abaixo do real desde então). Muito provável que a contagem esteja certa."})
            else:
                achados.append({"tipo": "SEM_EXPLICACAO", "qtd": resto, "grave": True,
                                "texto": f"{abs(resto):g} unidade(s) {'a mais no galpão' if resto > 0 else 'a menos no galpão'} sem explicação nos registros: "
                                         "pode ser saída sem bip (retirada manual, amostra, quebra) ou contagem errada."})
    # Biel 04/12: "o Bling está sempre errado no Full do Meli" — o FULL do Bling não explica a diferença do galpão (Local).
    # Principal = a causa da diferença do galpão; o Full (Bling x estoque real no ML) vai pro fim, como bloco separado.
    LOCAL = CAUSAS_CONCRETAS | {"SEM_EXPLICACAO"}
    ORDEM_FIM = {"BLING_NEGATIVO": -2, "BALANCO": -1, "BAIXA_DUPLICADA_SUSPEITA": 0, "LOTES_X_SALDO": 1, "KIT": 2, "FULL_ML": 3, "FULL_NEGATIVO": 4}
    achados.sort(key=lambda a: (0, -abs(float(a.get("qtd") or 0))) if a["tipo"] in CAUSAS_CONCRETAS
                 else (1, 0) if a["tipo"] == "SEM_EXPLICACAO" else (2, ORDEM_FIM.get(a["tipo"], 0)))
    if full_neg and real_full is not None:
        for a in achados:
            if a["tipo"] == "FULL_NEGATIVO":
                a["texto"] += f" Estoque real no Full pelo Mercado Livre: {real_full:g}."
    graves = [a for a in achados if a["tipo"] in LOCAL]
    if dif is None:
        resumo = f"{len(achados)} achado(s)" + (f"; principal: {graves[0]['tipo']}" if graves else "")
    else:
        resumo = (f"Diferença {dif:+g} (contado {contado:g}+{separados:g} x Bling {bling_local:g} na hora da contagem); explicado {explicado:+g}"
                  + (f"; principal: {graves[0]['tipo']}" if graves else "") + (f"; {len(avisos)} aviso(s)" if avisos else ""))
    return {"sku": sku, "nome": nome, "produto_id": pid, "dias": DIAS, "em": datetime.now(BRT).isoformat(),
            "dif": dif, "explicado": explicado if dif is not None else None, "resumo": resumo,
            "achados": achados, "avisos": avisos, "fontes": fontes,
            "sugestao": _sugestao(achados, real_full, full_neg)}


def _sugestao(achados, real_full, full_neg):
    """O que fazer, na ordem: primeiro o que corrige o galpão (Local), por último o Full (separado)."""
    s = []
    tipos = {a["tipo"] for a in achados}
    corrige_na_origem = False
    if "DEVOLUCAO_SEM_NF" in tipos:
        s.append("Gerar a NF de devolução no Bling pela tela Devoluções (o estoque volta sozinho).")
        corrige_na_origem = True
    if "RECEBIMENTO_SEM_ENTRADA" in tipos:
        s.append("Terminar a entrada da NF no Recebimento (o estoque entra sozinho).")
        corrige_na_origem = True
    if "NAO_ACHADO" in tipos:
        s.append("Em Não achados, marcar 'Achei' para devolver o saldo ao Bling.")
        corrige_na_origem = True
    if "VENDA_SEM_BAIXA" in tipos:
        s.append("Conferir os pedidos listados no Bling: se não lançaram estoque, lançar a saída do pedido.")
        corrige_na_origem = True
    if "BAIXA_DUPLICADA" in tipos:
        s.append("Pedido baixou o estoque em dobro: estornar a saída repetida no Bling (ou usar 'Ajustar no Bling' só para essas unidades).")
    if "BALANCO" in tipos:
        s.append("Olhar os balanços manuais listados: quem fez e por quê.")
    if any(a["tipo"] == "SEM_EXPLICACAO" and a.get("bate_pista") for a in achados):
        s.append("A sobra bate com a pista do Bling negativo: 'Ajustar no Bling'.")
    elif "SEM_EXPLICACAO" in tipos:
        s.append("O que sobrou sem explicação: 'Ajustar no Bling' (ou Recontar se tiver dúvida na contagem).")
    if corrige_na_origem:
        s.append("ATENÇÃO: se corrigir pela origem (nota, entrada, 'Achei', saída do pedido), essas unidades já entram no Bling por lá — "
                 "não use 'Ajustar no Bling' para elas também, senão conta duas vezes. Depois, 'Manter o Bling' ou Recontar.")
    if "LOTES_X_SALDO" in tipos:
        s.append("Lotes: baixas sem lote deixam o FEFO errado (não muda a quantidade total).")
    if "FULL_NEGATIVO" in tipos and real_full is not None:
        s.append(f"Full (separado do galpão): balanço do depósito FULL do Bling para {real_full:g}, que é o estoque real no Mercado Livre. Não mexe no Local.")
    return s


# ─────────────────────────── varredura Full negativo ───────────────────────────
def _catalogo_saldos(forcar=False):
    """Todos os produtos simples ativos do Bling com saldo por depósito (cache 6 h): [{sku, nome, id, saldos{dep_id: n}}]."""
    with db_session() as c:
        r = c.execute("SELECT valor, em FROM inv_cache WHERE chave='catalogo_saldos'").fetchone()
        if r and not forcar and _agora() - int(r["em"] or 0) < 6 * 3600:
            return json.loads(r["valor"])
    bs = _bling()
    prods, pag = [], 1
    while pag < 60:
        d = bs._get_json("/produtos", params={"pagina": pag, "limite": 100, "criterio": 2, "tipo": "P"}) or {}
        lst = d.get("data") or []
        prods += [x for x in lst if str(x.get("formato") or "S") == "S"]
        if len(lst) < 100:
            break
        pag += 1
        time.sleep(0.34)
    out = []
    for i in range(0, len(prods), 50):
        lote = prods[i:i + 50]
        por_id = {str(x["id"]): x for x in lote}
        s = bs._get("/estoques/saldos", params=[("idsProdutos[]", str(x["id"])) for x in lote])
        for row in (s.json() or {}).get("data") or []:
            pr = row.get("produto") or {}
            px = por_id.get(str(pr.get("id")), {})
            out.append({"sku": pr.get("codigo") or px.get("codigo"), "nome": px.get("nome", ""), "id": pr.get("id"),
                        "saldos": {str(x.get("id")): float(x.get("saldoFisico") or 0) for x in row.get("depositos") or []}})
        time.sleep(0.34)
    with db_session() as c:
        c.execute("DELETE FROM inv_cache WHERE chave='catalogo_saldos'")
        c.execute("INSERT INTO inv_cache (chave, valor, em) VALUES (?,?,?)", ("catalogo_saldos", json.dumps(out, ensure_ascii=False), _agora()))
    return out


def varrer_sem_posicao(forcar=False):
    """SKUs com saldo no depósito Local e SEM posição no mapa do galpão (Biel 03/12)."""
    _tabelas()
    local = _deposito_local()
    cat = _catalogo_saldos(forcar)
    with db_session() as c:
        no_mapa = {r["sku_key"] for r in c.execute("SELECT DISTINCT sku_key FROM mapa_localizacao").fetchall()}
        try:
            extras = {r["sku_key"] for r in c.execute("SELECT DISTINCT sku_key FROM mapa_localizacao WHERE sku_key IS NOT NULL").fetchall()}
            no_mapa |= extras
        except Exception:
            pass
    itens = []
    for x in cat:
        if _key(x["sku"]) in no_mapa:
            continue
        loc = float((x.get("saldos") or {}).get(local, 0) or 0)
        if loc > 0:
            itens.append({"sku": x["sku"], "nome": x["nome"], "local": loc})
    itens.sort(key=lambda z: -z["local"])
    return {"em": _agora(), "produtos": len(cat), "n": len(itens), "unidades": sum(z["local"] for z in itens), "itens": itens}


def varrer_full_negativo(forcar=False):
    _tabelas()
    with db_session() as c:
        r = c.execute("SELECT valor, em FROM inv_cache WHERE chave='full_negativo'").fetchone()
        if r and not forcar and _agora() - int(r["em"] or 0) < 6 * 3600:
            return json.loads(r["valor"])
    bs = _bling()
    deps = _depositos(bs)
    local = _deposito_local()
    full = {k for k, v in deps.items() if re.search(r"full|fulfil|amazon|b2w", v, re.I)}
    cat = _catalogo_saldos(forcar)
    prods = cat
    ruins = []
    for x in cat:
        dd = x.get("saldos") or {}
        neg = {deps[k]: v for k, v in dd.items() if k in full and v < 0}
        if neg:
            ruins.append({"sku": x["sku"], "nome": x.get("nome", ""), "local": dd.get(local, 0), "full_negativo": sum(neg.values()), "detalhe": neg})
    ruins.sort(key=lambda x: x["full_negativo"])
    out = {"em": _agora(), "produtos": len(prods), "n": len(ruins), "soma": sum(x["full_negativo"] for x in ruins), "itens": ruins}
    with db_session() as c:
        c.execute("DELETE FROM inv_cache WHERE chave='full_negativo'")
        c.execute("INSERT INTO inv_cache (chave, valor, em) VALUES (?,?,?)", ("full_negativo", json.dumps(out, ensure_ascii=False), _agora()))
    return out


# ─────────────────────────── rotas ───────────────────────────
def registrar(bp):
    ligar_worker()                 # nada de banco no boot: as tabelas são criadas pelo worker (90 s depois) ou na 1ª rota

    @bp.get("/inventario/laudos")
    @login_required
    def laudos_listar():
        if not _gestor():
            return jsonify({"error": "Só admin ou supervisor."}), 403
        _tabelas()
        st = request.args.get("status") or "abertas"
        with db_session() as c:
            if st == "todas":
                rows = c.execute("SELECT * FROM inv_laudo ORDER BY criado_em DESC LIMIT 200").fetchall()
            else:
                rows = c.execute("""SELECT l.* FROM inv_laudo l LEFT JOIN inv_divergencia d ON d.id = l.divergencia_id
                                     WHERE d.id IS NULL OR d.status IN ('aberta','recontar') ORDER BY l.criado_em DESC LIMIT 200""").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["laudo"] = json.loads(d["laudo"]) if d.get("laudo") else None
            if d["laudo"]:
                d["laudo"].pop("fontes", None)               # a lista não leva as fontes (pesado); o detalhe leva
            out.append(d)
        return jsonify({"laudos": out, "rodando": dict(_rodando), "ligado": LIGADO, "dias": DIAS})

    @bp.get("/inventario/laudos/full-negativo")
    @login_required
    def laudos_full_negativo():
        if not _gestor():
            return jsonify({"error": "Só admin ou supervisor."}), 403
        try:
            return jsonify(varrer_full_negativo(forcar=request.args.get("forcar") == "1"))
        except Exception as e:
            return jsonify({"error": f"{type(e).__name__}: {e}"[:300]}), 500

    @bp.get("/inventario/laudos/sem-posicao")
    @login_required
    def laudos_sem_posicao():
        if not _gestor():
            return jsonify({"error": "Só admin ou supervisor."}), 403
        try:
            return jsonify(varrer_sem_posicao(forcar=request.args.get("forcar") == "1"))
        except Exception as e:
            return jsonify({"error": f"{type(e).__name__}: {e}"[:300]}), 500

    @bp.get("/inventario/laudos/<int:did>")
    @login_required
    def laudo_ver(did):
        if not _gestor():
            return jsonify({"error": "Só admin ou supervisor."}), 403
        _tabelas()
        with db_session() as c:
            r = c.execute("SELECT * FROM inv_laudo WHERE divergencia_id=? ORDER BY id DESC LIMIT 1", (did,)).fetchone() \
                or c.execute("SELECT * FROM inv_laudo WHERE id=?", (did,)).fetchone()
        if not r:
            return jsonify({"laudo": None})
        d = dict(r)
        d["laudo"] = json.loads(d["laudo"]) if d.get("laudo") else None
        return jsonify({"laudo": d, "rodando": dict(_rodando)})

    @bp.post("/inventario/laudos/<int:did>/rodar")
    @login_required
    def laudo_rodar(did):
        if not _gestor():
            return jsonify({"error": "Só admin ou supervisor."}), 403
        _tabelas()
        with db_session() as c:
            dv = c.execute("SELECT * FROM inv_divergencia WHERE id=?", (did,)).fetchone()
            if not dv:
                return jsonify({"error": "divergência não existe"}), 404
            c.execute("UPDATE inv_laudo SET status='velho' WHERE divergencia_id=? AND status IN ('fila','rodando','pronto','erro')", (did,))
            lid = pedir(c, dv["sku"], dv["nome"], did, _quem())
        return jsonify({"success": True, "laudo_id": lid, "fila": True})

    @bp.post("/inventario/laudos/sku")
    @login_required
    def laudo_sku():
        if not _admin():
            return jsonify({"error": "Só admin."}), 403
        _tabelas()
        sku = str((request.get_json(silent=True) or {}).get("sku") or "").strip()
        if not sku:
            return jsonify({"error": "sku"}), 400
        with db_session() as c:
            lid = pedir(c, sku, None, None, _quem())
        return jsonify({"success": True, "laudo_id": lid})


if __name__ == "__main__":                                 # python investigar_routes.py --rodar <laudo_id>
    if len(sys.argv) >= 3 and sys.argv[1] == "--rodar":
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        with db_session() as c:
            row = c.execute("SELECT * FROM inv_laudo WHERE id=?", (int(sys.argv[2]),)).fetchone()
        if not row:
            print(f"[INVESTIGA] laudo {sys.argv[2]} não existe", flush=True); sys.exit(2)
        _rodar(dict(row))
    elif len(sys.argv) >= 3 and sys.argv[1] == "--sku":    # investiga um SKU agora, sem fila (teste)
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        with db_session() as c:
            lid = pedir(c, sys.argv[2], None, None, "cli")
            row = dict(c.execute("SELECT * FROM inv_laudo WHERE id=?", (lid,)).fetchone())
        _rodar(row)
        with db_session() as c:
            r = c.execute("SELECT status, erro, resumo, laudo FROM inv_laudo WHERE id=?", (lid,)).fetchone()
        j = json.loads(r["laudo"]) if r and r["laudo"] else {}
        j.pop("fontes", None)
        print(json.dumps({"status": r["status"] if r else None, "erro": r["erro"] if r else None, **j}, ensure_ascii=False, indent=1, default=str))
    elif len(sys.argv) >= 2 and sys.argv[1] == "--todas":
        # Biel 04/12: "põe pra rodar todos os produtos". Enfileira um laudo para cada divergência aberta (o worker do WMS roda um
        # atrás do outro, cada um num processo separado). Em lote: sem histórico de operações do Full (cota do ML).
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        n = pulou = 0
        with db_session() as c:
            for r in c.execute("SELECT id, sku, nome FROM inv_divergencia WHERE status='aberta' ORDER BY ABS(contado - COALESCE(bling, contado))").fetchall():
                if c.execute("SELECT 1 FROM inv_laudo WHERE divergencia_id=? AND status IN ('fila','rodando')", (r["id"],)).fetchone():
                    pulou += 1
                    continue
                _ins(c, "INSERT INTO inv_laudo (divergencia_id, sku, sku_key, nome, status, pedido_por, criado_em) VALUES (?,?,?,?,?,?,?)",
                     (r["id"], r["sku"], _key(r["sku"]), r["nome"], "fila", "LOTE", _agora()))
                n += 1
        print(f"[INVESTIGA] {n} divergência(s) na fila ({pulou} já estavam). O WMS roda uma atrás da outra (~1 a 2 min cada).", flush=True)
        print(f"            Ver o andamento / a lista: venv/bin/python investigar_routes.py --relatorio", flush=True)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--relatorio":
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        import csv
        with db_session() as c:
            st = {r["status"]: int(r["n"]) for r in c.execute(
                "SELECT status, COUNT(*) AS n FROM inv_laudo WHERE pedido_por='LOTE' GROUP BY status").fetchall()}
            rows = c.execute("""SELECT d.id, d.sku, d.nome, d.contado, d.separados, d.bling, d.contado_por, l.status AS lst, l.resumo, l.laudo, l.erro
                                  FROM inv_divergencia d
                                  LEFT JOIN inv_laudo l ON l.id = (SELECT MAX(id) FROM inv_laudo x WHERE x.divergencia_id = d.id)
                                 WHERE d.status='aberta' ORDER BY d.id""").fetchall()
        grupos = {"sem_explicacao": [], "bate_pista": [], "explicado": [], "sem_laudo": []}
        linhas = []
        for r in rows:
            j = {}
            try:
                j = json.loads(r["laudo"]) if r["laudo"] else {}
            except Exception:
                pass
            ach = j.get("achados") or []
            sem = next((a for a in ach if a.get("tipo") == "SEM_EXPLICACAO"), None)
            if r["lst"] != "pronto":
                g = "sem_laudo"
            elif sem and sem.get("bate_pista"):
                g = "bate_pista"
            elif sem:
                g = "sem_explicacao"
            else:
                g = "explicado"
            dif = j.get("dif")
            causas = "; ".join(f"{a['tipo']} {float(a.get('qtd') or 0):+g}" for a in ach if a.get("tipo") in CAUSAS_CONCRETAS)
            pistas = "; ".join(f"{a['tipo']} {float(a.get('qtd') or 0):+g}" for a in ach if a.get("tipo") in ("BLING_NEGATIVO", "BALANCO", "BAIXA_DUPLICADA_SUSPEITA"))
            linha = {"grupo": g, "divergencia": r["id"], "sku": r["sku"], "produto": (r["nome"] or "")[:80], "contado": r["contado"],
                     "separados": r["separados"] or 0, "bling_na_contagem": r["bling"], "diferenca": dif,
                     "explicado": j.get("explicado"), "sem_explicacao": float(sem.get("qtd") or 0) if sem else 0,
                     "causas_achadas": causas, "pistas": pistas, "contou": r["contado_por"] or "",
                     "situacao_laudo": r["lst"] or "sem laudo", "erro": (r["erro"] or "")[:150],
                     "sugestao": " | ".join(j.get("sugestao") or [])[:400]}
            grupos[g].append(linha)
            linhas.append(linha)
        pasta = os.path.join(BASE_DIR, "downloads", "investigar")
        os.makedirs(pasta, exist_ok=True)
        arq = os.path.join(pasta, f"relatorio_divergencias_{datetime.now(BRT).strftime('%Y%m%d_%H%M')}.csv")
        ordem = {"sem_explicacao": 0, "bate_pista": 1, "explicado": 2, "sem_laudo": 3}
        linhas.sort(key=lambda x: (ordem[x["grupo"]], -abs(float(x["sem_explicacao"] or 0))))
        def _br(v):                                       # Excel em português: vírgula decimal
            return f"{v:g}".replace(".", ",") if isinstance(v, (int, float)) and not isinstance(v, bool) else v
        with open(arq, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(linhas[0].keys()) if linhas else ["grupo"], delimiter=";")
            w.writeheader()
            for x in linhas:
                w.writerow({k: _br(v) for k, v in x.items()})
        print(f"Rodada em lote: {st.get('fila', 0)} na fila, {st.get('rodando', 0)} rodando, {st.get('pronto', 0)} prontos, {st.get('erro', 0)} com erro.")
        print(f"Divergências abertas: {len(rows)}  |  SEM EXPLICAÇÃO: {len(grupos['sem_explicacao'])}  |  bate com pista: {len(grupos['bate_pista'])}"
              f"  |  explicadas: {len(grupos['explicado'])}  |  sem laudo ainda: {len(grupos['sem_laudo'])}")
        print("")
        print("SEM EXPLICAÇÃO (maior diferença primeiro):")
        print(f"{'div':>5}  {'sku':<16} {'contado':>7} {'bling':>6} {'dif':>6} {'s/expl':>6}  produto")
        for x in sorted(grupos["sem_explicacao"], key=lambda x: -abs(float(x["sem_explicacao"] or 0))):
            print(f"{x['divergencia']:>5}  {str(x['sku'])[:16]:<16} {float(x['contado'] or 0):>7g} {float(x['bling_na_contagem'] or 0):>6g} "
                  f"{float(x['diferenca'] or 0):>+6g} {float(x['sem_explicacao'] or 0):>+6g}  {x['produto'][:60]}")
        print("")
        print(f"Planilha completa (abre no Excel): {arq}")
    else:
        print(__doc__)
