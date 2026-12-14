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
Janela (07/12): só conta como causa o que aconteceu entre o ÚLTIMO BALANÇO do Local e a HORA DA CONTAGEM — o balanço
absorve o erro anterior e o que veio depois da contagem não entra na diferença.

Causas (entram na conta):
  - VENDA_SEM_BAIXA: pedido expedido no WMS sem saída do pedido no Bling (pedido do Full fora; baixa pela NF casa por qtd/data)
  - REMESSA_FULL_SEM_NF: remessa da tela Full saiu do galpão e o Local do Bling não teve saída perto da data (ML confirma a chegada)
  - DEVOLUCAO_SEM_NF / RECEBIMENTO_SEM_ENTRADA / NAO_ACHADO: entrou no galpão (ou foi achado) e o Bling não sabe
  - BAIXA_DUPLICADA / ENTRADA_DUPLICADA: pedido baixou em dobro / nota entrou em dobro
Pistas (não entram na conta): BLING_NEGATIVO, BALANCO, LANCAMENTO_MANUAL, UNIDADE_ERRADA (caixa x unidade), RECONTAGEM,
  CAUSAS_A_MAIS, *_SUSPEITA, LOTES_X_SALDO, KIT. Full (separado do galpão): FULL_ML, FULL_NEGATIVO.
SEM_EXPLICACAO: o que sobrou. VEREDITO: uma ação (Corrigir na origem / Ajustar no Bling / Recontar / Recontar em unidades / Bateu).

CLI: venv/bin/python investigar_routes.py --sku <SKU> | --devolucoes [--ver] | --todas [--completo] | --relatorio | --balancar [--fazer] [--confiar] [--sku X [--forcar]] [--forcar-todos] | --pendentes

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


def _desde():
    """Desde quando o robô LÊ registros. Biel 07/12: "pegar desde o começo do ano, vai que" — INV_INVESTIGA_DESDE (AAAA-MM-DD)
    ou 1º de janeiro do ano atual; nunca menos que INV_INVESTIGA_DIAS. (A CONTA continua a partir do último balanço do
    Bling; o que é de antes aparece no histórico marcado 'antes do balanço'.)"""
    d = (os.environ.get("INV_INVESTIGA_DESDE") or "").strip()
    agora = datetime.now(BRT)
    try:
        ini = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=BRT) if len(d) == 10 else agora.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    except Exception:
        ini = agora.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return min(ini, agora - timedelta(days=DIAS))
INTERVALO = int(os.environ.get("INV_INVESTIGA_INTERVALO", "120") or 120)
# Biel 03/12: a divergência fica na tela até o galpão procurar o produto; o robô só entra quando alguém clica "Investigar".
AUTOFILA = (os.environ.get("INV_INVESTIGA_AUTOFILA", "0") or "0").strip() in ("1", "true", "True")
# Biel 08/12: "o WMS está muito lento, não tankou 5 bipando" — o LOTE (laudos em massa, cada um abre um Chromium) só roda fora
# do expediente. Pedido da tela (botão Investigar) roda a qualquer hora. INV_INVESTIGA_LOTE_HORAS="19-06" (vazio = sempre).
LOTE_HORAS = (os.environ.get("INV_INVESTIGA_LOTE_HORAS", "19-06") or "").strip()


def _hora_de_lote():
    if not LOTE_HORAS:
        return True
    try:
        a, b = (int(x) for x in LOTE_HORAS.split("-"))
    except Exception:
        return True
    h = datetime.now(BRT).hour
    return (a <= h or h < b) if a > b else (a <= h < b)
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
                if _hora_de_lote():
                    r = c.execute("SELECT * FROM inv_laudo WHERE status='fila' ORDER BY CASE WHEN pedido_por IN ('LOTE','LOTE_COMPLETO') THEN 1 ELSE 0 END, criado_em, id LIMIT 1").fetchone()
                else:   # expediente: só o que alguém pediu na tela
                    r = c.execute("SELECT * FROM inv_laudo WHERE status='fila' AND pedido_por NOT IN ('LOTE','LOTE_COMPLETO') ORDER BY criado_em, id LIMIT 1").fetchone()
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
        # nice 15 + ionice: o laudo (Chromium + Bling + ML) nunca disputa CPU/disco com o WMS
        r = subprocess.run(["nice", "-n", "15", "ionice", "-c", "3", py, "-u", os.path.abspath(__file__), "--rodar", str(l["id"])], cwd=BASE_DIR, timeout=1200,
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
CAUSAS_CONCRETAS = {"VENDA_SEM_BAIXA", "DEVOLUCAO_SEM_NF", "DEVOLUCAO_ML_SEM_REGISTRO", "RECEBIMENTO_SEM_ENTRADA", "NAO_ACHADO", "BAIXA_DUPLICADA",
                    "REMESSA_FULL_SEM_NF", "ENTRADA_DUPLICADA", "RECEBIMENTO_A_MENOS", "PEDIDO_CANCELADO_COM_BAIXA", "ESTORNO_APOS_BALANCO"}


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
    if not causas or any(a["tipo"] in ("SEM_EXPLICACAO", "CAUSAS_A_MAIS", "UNIDADE_ERRADA") for a in laudo["achados"]):
        return None
    # Biel 04/12: causa que se corrige NA ORIGEM (NF de devolução, entrada do recebimento, 'Achei', saída do pedido) o robô
    # não ajusta sozinho — se alguém corrigir pela origem depois, o Bling contaria duas vezes. Fica pro admin.
    # nota que chegou a menos também não: o resto pode chegar depois sem nota nova (o Bling ficaria curto)
    if any(a["tipo"] in ORIGEM or a["tipo"] == "RECEBIMENTO_A_MENOS" for a in causas):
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
        rows = c.execute("SELECT lote, validade, saldo FROM fefo_lote WHERE UPPER(sku_key)=?", (_key(sku),)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _kits_que_usam(bs, pid, sku):
    """Kits do Bling que têm este SKU como componente (cache full_kit/receb_kits do WMS; senão busca por nome)."""
    out = []
    try:
        with db_session() as c:
            r = c.execute("SELECT dados FROM receb_kits WHERE UPPER(sku_key)=?", (_key(sku),)).fetchone()
            if r and r["dados"]:
                for k in json.loads(r["dados"]):
                    out.append({"sku": k.get("sku"), "nome": k.get("nome"), "qtd": k.get("qtd")})
    except Exception:
        pass
    return out


def _lancamentos_bling(pid, deposito, desde, bruto=False):
    """Lançamentos do Controle de Estoques do Bling (rota interna, sessão do robô). -> lista ou lança erro com motivo."""
    from playwright.sync_api import sync_playwright
    from services.bling_entrada_robo import UA, _Tela
    est = os.path.join(BASE_DIR, "bling_state.json")
    out = []
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        ctx = b.new_context(bypass_csp=True, storage_state=est if os.path.exists(est) else None, user_agent=UA, locale="pt-BR", viewport={"width": 1400, "height": 900})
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
                for pag in range(1, 120):           # 07/12: lê desde o começo do ano (120 pág. x 20 = 2400 lançamentos)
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
                                "deposito": str(x.get("idDeposito") or dep), "obs": (x.get("obs") or x.get("obsOriginal") or "")[:200],
                                "origem": _origem(x), "usuario": _usuario(x)}
                        if bruto:
                            item["_bruto"] = x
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


def _usuario(x):
    """Quem lançou: o Bling não manda sempre no mesmo campo (07/12: veio vazio no guincho)."""
    for k in ("usuario", "nomeUsuario", "usuarioNome", "nome_usuario", "responsavel", "user", "criadoPor", "usuarioLancamento"):
        v = x.get(k)
        if isinstance(v, dict):
            v = v.get("nome") or v.get("name") or v.get("login") or v.get("email")
        if v and str(v).strip():
            return str(v).strip()[:40]
    return ""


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
        if not d.get("itens"):
            return None
        q, achou, duvida = 0.0, False, False
        for it in d.get("itens") or []:
            ipid = str((it.get("produto") or {}).get("id") or "")
            if str(it.get("codigo") or "").lower() == sku.lower() or ipid == str(pid):
                q += float(it.get("quantidade") or 0)
                achou = True
                continue
            # 07/12 (Espéculos/Sondas/Pisseta): o pedido vende um KIT que tem este produto dentro. O Bling baixa
            # qtd do kit x qtd do componente; antes o robô contava 0 aqui e acusava "baixou em dobro" o pedido inteiro.
            comps = _componentes(bs, ipid) if ipid else {}
            if comps is None:
                duvida = True
            elif str(pid) in comps:
                q += float(it.get("quantidade") or 0) * comps[str(pid)]
                achou = True
        if not achou:
            return None          # o produto nem aparece no pedido (nem dentro de kit): não dá pra afirmar nada
        return None if duvida and q == 0 else q
    except Exception:
        return None


_ESTR = {}


def _componentes(bs, prod_id):
    """{id do componente: qtd} se o produto é kit/estrutura no Bling; {} se não é; None se o Bling não respondeu."""
    if prod_id in _ESTR:
        return _ESTR[prod_id]
    out = {}
    try:
        d = (bs._get(f"/produtos/{int(prod_id)}").json() or {}).get("data") or {}
        if not d:
            out = None
        elif str(d.get("formato") or "S").upper() == "E":
            for cmp_ in ((d.get("estrutura") or {}).get("componentes") or []):
                pr = cmp_.get("produto") or {}
                if pr.get("id"):
                    out[str(pr["id"])] = float(cmp_.get("quantidade") or 1)
    except Exception:
        out = None
    _ESTR[prod_id] = out
    return out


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


def _ts(v):
    """Data do WMS/Bling/ML (epoch s ou ms, datetime, ISO, 'dd/mm/aaaa hh:mm') -> epoch em segundos (sem fuso = Brasília). None se não deu."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=BRT)).timestamp()
    if isinstance(v, (int, float)):
        v = float(v)
        return v / 1000.0 if v > 1e11 else (v if v > 0 else None)
    s = str(v).strip()
    if re.fullmatch(r"\d{9,13}(\.\d+)?", s):
        return _ts(float(s))
    if re.match(r"\d{4}-\d{2}-\d{2}", s):
        try:
            return datetime.fromisoformat(s[:19].replace(" ", "T")).replace(tzinfo=BRT).timestamp()
        except Exception:
            pass
    d = _dt_br(s)
    return d.timestamp() if d else None


def _dia(ts):
    return datetime.fromtimestamp(ts, BRT).strftime("%d/%m") if ts else "?"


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


class _CotaML(Exception):
    pass


def _cache_get(chave, ttl):
    try:
        with db_session() as c:
            r = c.execute("SELECT valor, em FROM inv_cache WHERE chave=?", (chave,)).fetchone()
        if r and _agora() - int(r["em"] or 0) < ttl:
            return json.loads(r["valor"])
    except Exception:
        pass
    return None


def _cache_set(chave, valor, em=None):
    try:
        with db_session() as c:
            c.execute("DELETE FROM inv_cache WHERE chave=?", (chave,))
            c.execute("INSERT INTO inv_cache (chave, valor, em) VALUES (?,?,?)", (chave, json.dumps(valor, ensure_ascii=False, default=str), em or _agora()))
    except Exception:
        pass


def _ml_get(ml, path, params=None):
    """GET no ML aguentando a cota (07/12): 429 -> espera 4/8/12 s e tenta de novo; seguiu 429 -> pausa o ML do robô por 3 min
    (vale para todos os processos: fica no banco) e a investigação segue sem o ML em vez de martelar."""
    pausa = _cache_get("ml_pausa", 10 ** 9)
    if pausa and float(pausa) > time.time():
        raise _CotaML()
    r = None
    for tent in range(4):
        r = ml._request("GET", path, params=params)
        if r is None or r.status_code != 429:
            return r
        time.sleep(4 * (tent + 1))
    _cache_set("ml_pausa", time.time() + 180)
    raise _CotaML()


def _ml_full(ml, sku, desde, operacoes=True):
    """Anúncios do SKU, estoque real no Full e operações do Full (60 d por consulta). operacoes=False: só o estoque real
    (rodada em lote). Os anúncios/inventários do SKU ficam 12 h em cache (mudam pouco e são a maior parte das chamadas)."""
    out = {"anuncios": [], "full": {}, "operacoes": [], "erro": None}
    if not ml:
        out["erro"] = "ML não configurado"
        return out
    uid = ml.user_id
    try:
        cache = _cache_get(f"ml_anuncios:{_kz(sku)}", 12 * 3600)
        if cache:
            out["anuncios"], invs = cache["anuncios"], set(cache["invs"])
        else:
            r = _ml_get(ml, f"/users/{uid}/items/search", params={"seller_sku": sku, "limit": 50})
            ids = ((r.json() or {}).get("results") or []) if r is not None and r.status_code == 200 else []
            invs = set()
            for iid in ids[:20]:
                it = _ml_get(ml, f"/items/{iid}")
                it = it.json() if it is not None and it.status_code == 200 else {}
                inv = it.get("inventory_id")
                vinv = [v.get("inventory_id") for v in it.get("variations") or [] if v.get("inventory_id")]
                out["anuncios"].append({"id": iid, "titulo": (it.get("title") or "")[:70], "status": it.get("status"),
                                        "logistica": (it.get("shipping") or {}).get("logistic_type"), "inventory_id": inv})
                invs.update(x for x in [inv] + vinv if x)
                time.sleep(0.1)
            if r is not None and r.status_code == 200:
                _cache_set(f"ml_anuncios:{_kz(sku)}", {"anuncios": out["anuncios"], "invs": sorted(invs)})
        for inv in sorted(invs):
            st = _ml_get(ml, f"/inventories/{inv}/stock/fulfillment")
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
                    op = _ml_get(ml, "/stock/fulfillment/operations/search", params={
                        "seller_id": uid, "inventory_id": inv, "date_from": t0.strftime("%Y-%m-%d"), "date_to": t1.strftime("%Y-%m-%d"),
                        "limit": 100, "offset": off})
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
    except _CotaML:
        out["erro"] = "cota do Mercado Livre estourada (429): o Full ficou de fora desta vez — investigue de novo em alguns minutos"
    return out


def _kz(s):
    """Chave de comparação: só letras/números, maiúsculo, sem zero à esquerda (etiqueta, Bling e ML às vezes diferem nisso)."""
    return _key(s).lstrip("0")


def _wms_saidas(c, sku, desde_ts):
    """O que o WMS expediu desse SKU: pedidos CONCLUIDO (com quantidade) + remessas Full (unidades físicas que saíram do
    galpão, inclusive como componente de kit)."""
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
        out["erro_pedidos"] = f"{type(e).__name__}: {e}"[:150]
    return out


def _wms_remessas_full(c, sku):
    """Remessas do Full (tela Full do WMS) com unidades desse SKU. 07/12: antes lia colunas que não existem (enviada_em,
    etiquetado) e a consulta falhava calada — o robô nunca via remessa. Kit: conta o componente pelo que foi bipado (comp.bip)."""
    kz = _kz(sku)
    rem = {}
    rows = c.execute("""SELECT r.id, r.nome, r.status, r.data_envio, r.fechado_em, r.atualizado_em, r.criado_em, i.sku, i.qtd, i.separado, i.comp
                          FROM full_itens i JOIN full_remessas r ON r.id = i.remessa_id
                         WHERE r.status <> 'cancelada' AND (UPPER(i.sku) = UPPER(?) OR LOWER(COALESCE(i.comp,'')) LIKE ?)
                         ORDER BY r.id DESC LIMIT 400""", (sku, f"%{str(sku).lower()}%")).fetchall()
    for r in rows:
        r = dict(r)
        try:
            comp = json.loads(r["comp"]) if r.get("comp") else []
        except Exception:
            comp = []
        un = 0.0
        if comp:
            un = sum(float(x.get("bip") or 0) for x in comp if _kz(x.get("sku")) == kz)
        elif _kz(r.get("sku")) == kz:
            un = float(min(int(r.get("separado") or 0), int(r.get("qtd") or 0)))
        if un <= 0:
            continue
        ts = _ts(r.get("fechado_em")) if r["status"] == "enviada" else None
        ts = ts or _ts(r.get("data_envio")) or _ts(r.get("atualizado_em")) or _ts(r.get("criado_em"))
        d = rem.setdefault(r["id"], {"remessa": r["id"], "nome": r.get("nome") or "", "status": r["status"], "ts": ts, "unid": 0.0})
        d["unid"] += un
    return sorted(rem.values(), key=lambda x: x["ts"] or 0)


def _wms_entradas(c, sku, desde_ts):
    """Coisas que ENTRARAM no galpão e podem não ter entrado no Bling (explicam 'tem mais no galpão'):
    devoluções recebidas sem NF de devolução no Bling; recebimento conferido sem entrada lançada; 'não achado' zerado no Bling
    e depois achado; e o contrário: 'não achado' confirmado (Bling já foi zerado)."""
    out = {"devolucoes": [], "recebimento": [], "nao_achado": []}
    try:
        rows = c.execute("""SELECT id, numero_venda, loja, qtd, status, data_recebimento, nf_dev_numero, nf_dev_situacao, volta_estoque, destino, criado_em, ml_claim_id, bipado, ml_envio
                              FROM devolucoes WHERE UPPER(sku_key)=? AND criado_em >= ? ORDER BY criado_em DESC LIMIT 100""", (_key(sku), desde_ts)).fetchall()
        for r in rows:
            r = dict(r)
            sem_nf = not (r.get("nf_dev_numero") or "") or str(r.get("nf_dev_situacao") or "").lower() in ("", "pendente", "rejeitada", "erro")
            out["devolucoes"].append({"id": r["id"], "venda": r["numero_venda"], "loja": r["loja"], "qtd": float(r["qtd"] or 0), "status": r["status"],
                                      "ts": _ts(r.get("data_recebimento")) or _ts(r.get("criado_em")), "claim": r.get("ml_claim_id"),
                                      "bipado": bool(r.get("bipado")), "ml_envio": r.get("ml_envio"),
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
                                       "qtd_nf": float(r["qtd_nf"] or 0), "conferida": float(r["qtd_conferida"] or 0), "ts": _ts(r.get("criado_em")),
                                       "entrada_feita": str(r["status"] or "").lower() in ("entrada_ok", "lancada", "concluida", "entrada concluída", "ok")})
    except Exception as e:
        out["erro_recebimento"] = str(e)[:120]
    try:
        rows = c.execute("""SELECT id, qtd, ml_id, estoque_bling, status, reportado_por, reportado_em, parecer, decidido_por FROM nao_achado
                             WHERE UPPER(sku_key)=? AND reportado_em >= ? ORDER BY reportado_em DESC LIMIT 50""", (_key(sku), desde_ts)).fetchall()
        for r in rows:
            r = dict(r)
            out["nao_achado"].append({"id": r["id"], "qtd": float(r["qtd"] or 0), "pedido": r["ml_id"], "bling_antes": r["estoque_bling"], "status": r["status"],
                                      "ts": _ts(r.get("reportado_em")),
                                      "por": r["reportado_por"], "em": datetime.fromtimestamp(int(r["reportado_em"] or 0), BRT).strftime("%d/%m %H:%M") if r["reportado_em"] else "",
                                      "parecer": r.get("parecer"), "decidido_por": r.get("decidido_por")})
    except Exception as e:
        out["erro_nao_achado"] = str(e)[:120]
    return out


# ─────────────────────────── devoluções: ML x WMS x Bling, e a correção ───────────────────────────
CORRIGIR = (os.environ.get("INV_ROBO_CORRIGIR", "1") or "1").strip() not in ("0", "false", "False")   # o robô corrige devolução sozinho
# Biel 07/12: "tem que ser apenas os 5" — sozinho o robô só GERA NF de devolução já conferida. Registrar no WMS a devolução
# que o ML tem e ninguém registrou fica como aviso pro operador (INV_ROBO_REGISTRAR=1 liga).
REGISTRAR = (os.environ.get("INV_ROBO_REGISTRAR", "0") or "0").strip() in ("1", "true", "True")
ML_DEV_DIAS = int(os.environ.get("INV_ML_DEV_DIAS", "120") or 120)


def _dv():
    import devolucoes_routes as DV
    return DV


def _ml_claims(ml):
    """Todas as reclamações (abertas + fechadas) da conta, últimas ML_DEV_DIAS: [{id, order, status, em}]. Cache 2 h."""
    cache = _cache_get("ml_claims", 2 * 3600)
    if cache is not None:
        return cache
    corte = (datetime.now(BRT) - timedelta(days=ML_DEV_DIAS)).strftime("%Y-%m-%d")
    out = []
    for st in ("opened", "closed"):
        off = 0
        while off < 1000:
            r = _ml_get(ml, "/post-purchase/v1/claims/search", {"status": st, "limit": 50, "offset": off})
            if r is None or r.status_code != 200:
                raise _CotaML() if (r is not None and r.status_code == 429) else RuntimeError(f"claims {st}: HTTP {getattr(r, 'status_code', '?')}")
            pg = (r.json() or {}).get("data") or []
            vel = False
            for c in pg:
                if c.get("resource") != "order":
                    continue
                if str(c.get("date_created") or "")[:10] < corte:
                    vel = True
                    continue
                out.append({"id": str(c.get("id")), "order": str(c.get("resource_id")), "status": c.get("status"),
                            "em": str(c.get("date_created") or "")[:10], "reason": c.get("reason_id")})
            off += 50
            if len(pg) < 50 or vel:
                break
            time.sleep(0.2)
    _cache_set("ml_claims", out)
    return out


def _ml_retorno(ml, cid):
    """Envio de volta da reclamação: {tem, destino, status}. Cache 7 d (uma chamada por reclamação)."""
    cache = _cache_get(f"ml_ret:{cid}", 7 * 86400)
    if cache is not None:
        return cache
    r = _ml_get(ml, f"/post-purchase/v2/claims/{cid}/returns")
    if r is None:
        return None
    if r.status_code == 404:
        out = {"tem": False, "destino": "", "status": None}
    elif r.status_code == 200:
        tem, destino, st = _dv()._destino_da_devolucao(r.json() or {})
        out = {"tem": tem, "destino": destino, "status": st}
    else:
        return None
    _cache_set(f"ml_ret:{cid}", out)
    return out


def _ml_itens_pedido(ml, order_id):
    """[{kz, sku, qtd}] dos itens do pedido do ML (cache 30 d: pedido fechado não muda)."""
    ck = f"ml_ord:{order_id}"
    cache = _cache_get(ck, 30 * 86400)
    if cache is not None:
        return cache
    r = _ml_get(ml, f"/orders/{order_id}")
    if r is None or r.status_code != 200:
        return None
    out = []
    for it in (r.json() or {}).get("order_items") or []:
        item = it.get("item") or {}
        cod = item.get("seller_sku") or item.get("seller_custom_field") or ""
        if cod:
            out.append({"kz": _kz(cod), "sku": cod, "qtd": float(it.get("quantity") or 0)})
    _cache_set(ck, out)
    return out


def _esperar_cota():
    """Espera a pausa de cota do ML acabar (só no modo de linha de comando, que pode esperar)."""
    pausa = _cache_get("ml_pausa", 10 ** 9)
    falta = (float(pausa) - time.time()) if pausa else 0
    if falta > 0:
        print(f"    (cota do ML: esperando {int(falta) + 5} s e continuando de onde parou)", flush=True)
        time.sleep(falta + 5)
    else:
        time.sleep(30)


def _ml_mapa_devolucoes(ml, esperar=False, orcamento=None):
    """Todas as reclamações do ML (180 d) com o SKU de cada pedido: ({kz: [{claim, order, qtd, em}]}, completo?).
    Biel 07/12: 'o robô tem que investigar de cabo a rabo' — pega devolução de pedido que o WMS nunca viu.
    Cada pedido aberto fica 30 d no cache, então o mapa vai completando entre uma rodada e outra.
    esperar=True (linha de comando): na cota estourada espera e continua. orcamento: máx. de pedidos novos a abrir (laudo)."""
    cache = _cache_get("ml_dev_mapa", 2 * 3600)
    if cache is not None:
        return cache, True
    while True:
        try:
            claims = _ml_claims(ml)
            break
        except _CotaML:
            if not esperar:
                return {}, False
            _esperar_cota()
    mapa, completo, novos = {}, True, 0
    for i, c in enumerate(claims, 1):
        itens = _cache_get(f"ml_ord:{c['order']}", 30 * 86400)
        if itens is None:
            if orcamento is not None and novos >= orcamento:
                completo = False
                continue
            while True:
                try:
                    itens = _ml_itens_pedido(ml, c["order"])
                    break
                except _CotaML:
                    if not esperar:
                        itens = None
                        break
                    _esperar_cota()
            novos += 1
            if itens is None:
                completo = False
                continue
            if esperar and novos % 50 == 0:
                print(f"    pedidos do ML abertos: {i}/{len(claims)}", flush=True)
            time.sleep(0.12)
        for it in itens or []:
            mapa.setdefault(it["kz"], []).append({"claim": c["id"], "order": c["order"], "qtd": it["qtd"], "em": c["em"]})
    if completo:
        _cache_set("ml_dev_mapa", mapa)
    return mapa, completo


def _devolucoes_ml(ml, sku, pedidos, ent, esperar=False):
    """Devolução que existe no MERCADO LIVRE (caixa voltou pro galpão) e o WMS não registrou -> [{claim, venda, qtd, em}].
    Cruza as reclamações da conta com os pedidos desse SKU que o WMS expediu."""
    if not ml:
        return [], None
    aviso = None
    try:
        mapa, completo = _ml_mapa_devolucoes(ml, esperar=esperar, orcamento=None if esperar else 15)
        claims = _cache_get("ml_claims", 10 ** 9) or []
        if not completo:
            aviso = ("ML: ainda não abri todos os pedidos com reclamação (cota) — rode 'investigar_routes.py --devolucoes' "
                     "para completar; o que já foi aberto foi conferido")
    except Exception as e:
        return [], f"reclamações do ML: {e}"[:120]
    por_pedido = {str(p["pedido"]): p for p in pedidos if p.get("pedido")}
    conhecidas = {str(d.get("claim") or "") for d in ent["devolucoes"]} | {str(d.get("venda") or "") for d in ent["devolucoes"]}
    cand = {}
    for c in claims:                                         # pedidos que o WMS expediu
        if c["order"] in por_pedido:
            cand[c["id"]] = {"claim": c["id"], "order": c["order"], "qtd": float(por_pedido[c["order"]].get("qtd") or 0), "em": c["em"], "fonte": "WMS"}
    for x in mapa.get(_kz(sku), []):                         # qualquer pedido do ML com esse SKU (o WMS pode nunca ter visto)
        cand.setdefault(x["claim"], {**x, "fonte": "ML"})
    out, n = [], 0
    try:
        for c in sorted(cand.values(), key=lambda z: z["em"], reverse=True):
            if c["claim"] in conhecidas or c["order"] in conhecidas:
                continue
            if n >= 30:
                break
            n += 1
            while True:
                try:
                    ret = _ml_retorno(ml, c["claim"])
                    break
                except _CotaML:
                    if not esperar:
                        raise
                    _esperar_cota()
            if not ret or not ret["tem"] or ret["destino"] == "warehouse" or ret["status"] != "delivered":
                continue
            out.append({"claim": c["claim"], "venda": c["order"], "qtd": float(c.get("qtd") or 0), "em": c["em"],
                        "status_envio": ret["status"], "fonte": c["fonte"]})
    except _CotaML:
        return out, "cota do ML no meio das devoluções: conferi só parte"
    return out, aviso


def _corrigir_devolucoes(sku, sem_registro, sem_nf):
    """A correção automática (Biel 07/12: 'tem que seguir com a correção no próprio sistema'):
      1) devolução do ML que o WMS não tinha -> registra no WMS (mesma importação da tela Devoluções); o galpão ainda
         precisa conferir na prancheta (bipar) antes da nota.
      2) devolução recebida, bipada, produto bom (vai pro Local) e sem NF -> gera a NF de devolução no Bling pelo MESMO
         fluxo do botão da tela (prévia tem que passar limpa; SEFAZ segue a regra NF_DEV_ENVIAR_AUTO). Tudo fica no
         histórico da devolução (devolucao_nf_log, por='ROBO').
    -> lista de ações [{o_que, devolucao, venda, ok, msg, nf}]"""
    acoes = []
    DV = _dv()
    for d in sem_registro:
        a = {"o_que": "registrar devolução do ML no WMS", "venda": d["venda"], "claim": d["claim"], "ok": False, "msg": ""}
        if not CORRIGIR or not REGISTRAR:
            a["msg"] = "registrar na tela Devoluções (Importar do ML pela venda) e conferir na prancheta — o robô não registra sozinho"
        else:
            try:
                r = DV.importar_do_ml(so_venda=d["venda"], pausa=0.2)
                a["ok"] = bool(r.get("ok")) and bool(r.get("devolucao_id"))
                a["devolucao"] = r.get("devolucao_id")
                a["msg"] = (r.get("msg") or r.get("erro") or "")[:200]
            except Exception as e:
                a["msg"] = f"{type(e).__name__}: {e}"[:200]
        acoes.append(a)
    for d in sem_nf:
        did = d["id"]
        a = {"o_que": "gerar NF de devolução no Bling", "devolucao": did, "venda": d["venda"], "ok": False, "msg": ""}
        acoes.append(a)
        if not CORRIGIR:
            a["msg"] = "correção automática desligada (INV_ROBO_CORRIGIR=0)"
            continue
        try:
            with db_session() as c:
                r = c.execute("SELECT * FROM devolucoes WHERE id=?", (did,)).fetchone()
            if not r:
                a["msg"] = "devolução não existe mais"
                continue
            if r["nf_dev_numero"] or r["nf_dev_id"]:
                a["ok"], a["nf"], a["msg"] = True, r["nf_dev_numero"] or r["nf_dev_id"], "já tinha nota"
                continue
            if DV._rodando(r):
                a["msg"] = "alguém já está gerando a nota agora"
                continue
            if not r["bipado"] or not r["chegada"]:
                a["msg"] = "falta o galpão conferir na prancheta (bipar e marcar como chegou) — o robô não gera nota sem isso"
                continue
            sug = DV._deposito_sugerido(r)
            if sug != "LOCAL":
                a["msg"] = ("produto com problema: vai pra Defeitos/Garantia, não volta pro Local (o operador decide na tela)" if sug == "DEFEITOS"
                            else "o operador precisa escolher o depósito (caixa danificada / usado): não é automático")
                continue
            plano = DV._plano_nf_dev(r, "LOCAL")
            ruim = [x for x in plano["pontos"] if x["ok"] is not True]
            if plano.get("bloqueio") or ruim:
                a["msg"] = "prévia da nota não passou limpa: " + "; ".join(f"{x['item']}: {x['detalhe']}" for x in ruim[:3])[:220]
                continue
            DV._nf_log(did, "robô investigador: gerando a nota", True, "wms", None, f"divergência do inventário no SKU {sku}", por="ROBO")
            DV._job_nf_dev(did, "LOCAL", "ROBO")
            with db_session() as c:
                r2 = c.execute("SELECT nf_dev_numero, nf_dev_id, nf_dev_situacao, nf_dev_msg, nf_dev_etapa FROM devolucoes WHERE id=?", (did,)).fetchone()
            if r2 and (r2["nf_dev_numero"] or r2["nf_dev_id"]):
                a["ok"], a["nf"] = True, r2["nf_dev_numero"] or r2["nf_dev_id"]
                a["msg"] = f"NF {a['nf']} ({r2['nf_dev_situacao'] or 'criada'}): {r2['nf_dev_msg'] or ''}"[:220]
            else:
                a["msg"] = f"não gerou: {(r2['nf_dev_msg'] if r2 else '') or 'sem retorno'}"[:220]
        except Exception as e:
            a["msg"] = f"{type(e).__name__}: {e}"[:200]
    return acoes


def _historico_devolucoes(c, sku):
    """Todas as devoluções do SKU com o que aconteceu em cada uma (pra 'ver o histórico')."""
    out = []
    try:
        rows = c.execute("SELECT * FROM devolucoes WHERE UPPER(sku_key)=? ORDER BY id DESC LIMIT 40", (_key(sku),)).fetchall()
    except Exception:
        return out
    for r in rows:
        r = dict(r)
        robo = []
        try:
            robo = [f"{_dia(x['em'])} {x['acao']}: {'ok' if x['ok'] else 'falhou'} {x['mensagem'] or ''}"[:140]
                    for x in c.execute("SELECT acao, ok, mensagem, em FROM devolucao_nf_log WHERE devolucao_id=? AND por='ROBO' ORDER BY id DESC LIMIT 5", (r["id"],)).fetchall()]
        except Exception:
            pass
        out.append({"id": r["id"], "venda": r.get("numero_venda"), "loja": r.get("loja"), "qtd": r.get("qtd"), "status": r.get("status"),
                    "recebida_em": r.get("data_recebimento"), "bipado": bool(r.get("bipado")), "chegada": r.get("chegada"),
                    "volta_estoque": r.get("volta_estoque"), "nf": r.get("nf_dev_numero"), "nf_situacao": r.get("nf_dev_situacao"),
                    "nf_por": r.get("nf_dev_por"), "nf_em": _dia(r.get("nf_dev_em")) if r.get("nf_dev_em") else None,
                    "origem": r.get("responsavel"), "criada_em": _dia(_ts(r.get("criado_em"))), "robo": robo})
    return out


# ─────────────────────────── a investigação ───────────────────────────
ORIGEM = {"VENDA_SEM_BAIXA", "DEVOLUCAO_SEM_NF", "DEVOLUCAO_ML_SEM_REGISTRO", "RECEBIMENTO_SEM_ENTRADA", "NAO_ACHADO",
          "REMESSA_FULL_SEM_NF", "PEDIDO_CANCELADO_COM_BAIXA"}                                                                       # corrige pela origem
DOBRO = {"BAIXA_DUPLICADA", "ENTRADA_DUPLICADA", "RECEBIMENTO_A_MENOS", "ESTORNO_APOS_BALANCO"}                                       # Bling lançou a mais
CURTO = {"VENDA_SEM_BAIXA": "venda sem baixa", "DEVOLUCAO_SEM_NF": "devolução sem NF", "DEVOLUCAO_ML_SEM_REGISTRO": "devolução do ML fora do WMS", "RECEBIMENTO_SEM_ENTRADA": "entrada da NF não lançada",
         "NAO_ACHADO": "'não achado' que zerou o Bling", "REMESSA_FULL_SEM_NF": "remessa Full sem NF", "BAIXA_DUPLICADA": "pedido baixou em dobro",
         "ENTRADA_DUPLICADA": "nota entrou em dobro", "RECEBIMENTO_A_MENOS": "nota entrou inteira e chegou menos", "ESTORNO_APOS_BALANCO": "estorno de pedido depois do balanço",
         "PEDIDO_CANCELADO_COM_BAIXA": "pedido cancelado que baixou o Bling"}


def _sessao(fn, *a, padrao=None):
    """Cada leitura no próprio db_session: no Postgres um SELECT que falha aborta a transação e as leituras seguintes
    voltariam vazias sem ninguém saber."""
    try:
        with db_session() as c:
            return fn(c, *a)
    except Exception:
        return padrao


def _hora_contagem(c, sku, div):
    """Quando o produto foi contado (último bip que vale). A diferença é dessa hora: o que aconteceu depois não entra."""
    r = c.execute("SELECT MAX(em) AS em FROM inv_scan WHERE LTRIM(LOWER(sku_key),'0')=? AND COALESCE(descartado,0)=0",
                  (str(sku).strip().lower().lstrip("0"),)).fetchone()
    if r and r["em"]:
        return float(r["em"])
    return _ts(div.get("criado_em")) if div else None


def _ultima_recontagem(c, sku):
    r = c.execute("SELECT antes, depois, por, terminou_em FROM inv_recontar WHERE LTRIM(LOWER(sku_key),'0')=? AND status='feita' "
                  "ORDER BY id DESC LIMIT 1", (str(sku).strip().lower().lstrip("0"),)).fetchone()
    return dict(r) if r else None


def _bling_situacao_pv(bs, numero):
    """Nome da situação do pedido de venda nº <numero> no Bling ('Cancelado', 'Atendido'…). Cache 3 d; None se não deu."""
    ck = f"bl_ped:{numero}"
    cache = _cache_get(ck, 3 * 86400)
    if cache is not None:
        return cache or None
    try:
        time.sleep(0.35)                                     # Bling: 3 chamadas/s
        r = bs._get("/pedidos/vendas", params={"numero": numero, "limite": 5})
        lst = [x for x in ((r.json() or {}).get("data") or []) if str(x.get("numero")) == str(numero)]
        if len(lst) != 1:
            _cache_set(ck, "")
            return None
        sid = (lst[0].get("situacao") or {}).get("id")
        nome = _cache_get(f"bl_sit:{sid}", 30 * 86400)
        if nome is None and sid:
            time.sleep(0.35)
            nome = ((bs._get(f"/situacoes/{sid}").json() or {}).get("data") or {}).get("nome") or ""
            _cache_set(f"bl_sit:{sid}", nome)
        _cache_set(ck, nome or "")
        return nome or None
    except Exception:
        return None


def _wms_status_por_pv(c, pvs):
    """{nº do pedido no Bling: status no WMS} para os pedidos que o WMS conhece (qualquer produto)."""
    out = {}
    pvs = [str(x) for x in pvs if str(x).strip()]
    for i in range(0, len(pvs), 200):
        lote = pvs[i:i + 200]
        for r in c.execute(f"SELECT CAST(bling_numero AS TEXT) AS pv, status FROM pedidos WHERE CAST(bling_numero AS TEXT) IN ({','.join('?' * len(lote))})",
                           tuple(lote)).fetchall():
            out[str(r["pv"])] = r["status"]
    return out


def _wms_pedidos_inicio(c):
    r = c.execute("SELECT MIN(criado_em) AS t FROM pedidos WHERE bling_numero IS NOT NULL").fetchone()
    return _ts(r["t"]) if r else None


def _receb_numeros(c):
    """(números das NFs que passaram pelo Recebimento, desde quando o Recebimento é usado)."""
    nums = {str(r["numero"] or "").lstrip("0") for r in c.execute("SELECT numero FROM receb_notas").fetchall()}
    r = c.execute("SELECT MIN(criado_em) AS t FROM receb_notas").fetchone()
    return nums, (_ts(r["t"]) if r else None)


def _qtd_na_nf_entrada(c, numero, sku):
    """Unidades do SKU na NF de entrada nº <numero>, pelo Recebimento do WMS. None = o WMS não conhece essa nota."""
    r = c.execute("""SELECT SUM(i.qtd_nf) AS q FROM receb_itens i JOIN receb_notas n ON n.id = i.nota_id
                      WHERE LTRIM(CAST(n.numero AS TEXT),'0') = ? AND UPPER(i.sku) = UPPER(?)""", (str(numero).lstrip("0"), sku)).fetchone()
    return float(r["q"]) if r and r["q"] is not None else None


def _tam_embalagem(nome):
    """'Luva c/ 100', 'Gaze cx 50', 'Pacote com 10 unidades' -> 100 / 50 / 10. None se o nome não diz."""
    s = (nome or "").lower()
    for p in (r"(?:c/|com|cx\.?|caixa\s*(?:c/|com)?|pct\.?|pacote\s*(?:c/|com)?|embalagem\s*(?:c/|com)?|fardo\s*(?:c/|com)?|kit\s*(?:c/|com))\s*(\d{1,4})\b",
              r"\b(\d{1,4})\s*(?:un|und|unid|unidades|p[çc]s|pe[çc]as)\b"):
        m = re.search(p, s)
        if m and int(m.group(1)) >= 2:
            return int(m.group(1))
    return None


def _eh_balanco(x):
    return (x.get("es") or "").upper() == "B" or bool(x.get("balanco")) or str((x.get("origem") or {}).get("tipo") or "").lower().startswith("balan")


def _eh_pedido(x):
    """Pedido de VENDA (o Bling manda tipo 'Pedido de venda'); pedido de COMPRA é entrada de fornecedor, não venda."""
    t = str((x.get("origem") or {}).get("tipo") or "").lower()
    return t.startswith("pedido") and "compra" not in t


def _linha_lanc(t, x, tirar=None):
    """'22/11 joao -6 (amostra)' — um lançamento numa linha curta pro laudo."""
    obs = re.sub(tirar, "", x.get("obs") or "", flags=re.I) if tirar else (x.get("obs") or "")
    obs = obs.strip(" ()")
    q = f"+{float(x['entrada']):g}" if (x.get("entrada") or 0) > 0 else f"-{float(x.get('saida') or 0):g}"
    return f"{_dia(t)}{(' ' + x['usuario']) if x.get('usuario') else ''} {q}" + (f" ({obs[:80].strip()})" if obs else "")


def _eh_manual(x):
    o = x.get("origem") or {}
    return str(o.get("tipo") or "").lower() in ("manual", "?", "") or not str(o.get("numero") or "").strip("0 ")


def investigar(sku, divergencia_id=None, leve=False):
    desde = _desde()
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
        div = _sessao(lambda c: (lambda r: dict(r) if r else None)(c.execute("SELECT * FROM inv_divergencia WHERE id=?", (divergencia_id,)).fetchone()))
    t_conta = _sessao(_hora_contagem, sku, div)
    recont = _sessao(_ultima_recontagem, sku)
    lotes = _sessao(_lotes_bling, sku, padrao=[])
    saidas = _sessao(_wms_saidas, sku, int(desde.timestamp()), padrao={"pedidos": []})
    remessas = _sessao(_wms_remessas_full, sku)
    if remessas is None:
        remessas = []
        avisos.append("Não li as remessas do Full do WMS.")
    ent = _sessao(_wms_entradas, sku, int(desde.timestamp()), padrao={"devolucoes": [], "recebimento": [], "nao_achado": []})
    if saidas.get("erro_pedidos"):
        avisos.append(f"Pedidos do WMS: {saidas['erro_pedidos']}")

    contado = float(div["contado"] or 0) if div else None
    separados = float(div["separados"] or 0) if div else 0.0
    bling_agora = saldos.get(local, 0.0)
    # Biel 04/12: a diferença é a da HORA DA CONTAGEM (venda feita depois não é erro de estoque)
    bling_local = float(div["bling"]) if div and div.get("bling") is not None else bling_agora
    dif = (contado + separados - bling_local) if contado is not None else None     # >0 tem mais no galpão; <0 falta no galpão
    fontes["saldos"] = {deps.get(k, k): v for k, v in saldos.items()}
    fontes["contagem"] = {"contado": contado, "separados": separados, "bling_na_contagem": bling_local, "bling_agora": bling_agora, "dif": dif,
                          "contado_em": datetime.fromtimestamp(t_conta, BRT).strftime("%d/%m %H:%M") if t_conta else None}

    # 1) Full negativo (contexto: separado do galpão)
    full_neg = {deps.get(k, k): v for k, v in saldos.items() if k != local and re.search(r"full|fulfil|amazon|b2w", deps.get(k, ""), re.I) and v < 0}
    if full_neg:
        achados.append({"tipo": "FULL_NEGATIVO", "qtd": sum(full_neg.values()), "grave": True,
                        "texto": f"Depósito de Full negativo no Bling: {', '.join(f'{k} = {v:g}' for k, v in full_neg.items())}. "
                                 "A remessa baixa o Local mas não dá entrada no FULL; a venda do Full baixa o FULL. "
                                 "Não é falta no galpão: é o FULL do Bling que precisa ser alinhado com o estoque real do ML."})

    # 2) lotes x saldo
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

    # 4) caixa x unidade (Biel 04/12: sonda contada em pacote, bandagem pequena junto com grande)
    if contado is not None and contado + separados > 0 and bling_local > 0:
        tot, n_emb = contado + separados, _tam_embalagem(nome)
        un = None
        if n_emb and abs(tot * n_emb - bling_local) <= max(1.0, 0.1 * bling_local):
            un = {"forte": True, "curto": f"Parece que contaram PACOTES/CAIXAS de {n_emb} em vez de unidades ({tot:g} x {n_emb} = {tot * n_emb:g}, Bling {bling_local:g}). Reconte em unidades antes de mexer no Bling."}
        elif n_emb and abs(bling_local * n_emb - tot) <= max(1.0, 0.1 * tot):
            un = {"forte": True, "curto": f"Parece que o Bling está em PACOTES/CAIXAS de {n_emb} e a contagem em unidades ({bling_local:g} x {n_emb} = {bling_local * n_emb:g}, contado {tot:g}). Confira a unidade do cadastro antes de ajustar."}
        else:
            r_ = max(tot, bling_local) / min(tot, bling_local)
            if r_ >= 5 and round(r_) in (5, 6, 10, 12, 20, 24, 25, 30, 40, 48, 50, 60, 100, 120, 144, 200, 250, 500, 1000) and abs(r_ - round(r_)) <= 0.05 * r_:
                un = {"forte": False, "curto": f"Contagem e Bling diferem quase exatamente {round(r_)} vezes ({tot:g} x {bling_local:g}): cara de unidade trocada (caixa x unidade). Reconte em unidades."}
        if un:
            achados.append({"tipo": "UNIDADE_ERRADA", "qtd": 0, "grave": un["forte"], "texto": un["curto"], **un})

    # 5) recontagem: duas contagens iguais = contagem confiável
    if recont and recont.get("depois") is not None:
        a_, d_ = float(recont.get("antes") or 0), float(recont.get("depois") or 0)
        quando = datetime.fromtimestamp(int(recont["terminou_em"]), BRT).strftime("%d/%m %H:%M") if recont.get("terminou_em") else ""
        if a_ > 0 and abs(d_ - a_) < 1:
            txt = f"Recontado por {recont.get('por') or '?'} ({quando}): deu {d_:g} de novo. A contagem se confirmou."
        elif a_ > 0:
            txt = f"Recontado por {recont.get('por') or '?'} ({quando}): antes {a_:g}, na recontagem {d_:g}. As contagens não bateram entre si."
        else:
            txt = f"Recontado do zero por {recont.get('por') or '?'} ({quando}): {d_:g}."
        achados.append({"tipo": "RECONTAGEM", "qtd": 0, "grave": False, "texto": txt})

    # 6) lançamentos do Bling (robô) + janela de tempo
    lanc, erro_lanc = [], None
    try:
        lanc = _lancamentos_bling(pid, local, desde)
    except Exception as e:
        erro_lanc = f"{type(e).__name__}: {e}"[:300]
        avisos.append(f"Não li os lançamentos do Bling: {erro_lanc}")
    fontes["lancamentos_n"] = len(lanc)
    lanc_ts = [(_ts(x.get("em")), x) for x in lanc]
    lanc_ini = min((t for t, _ in lanc_ts if t), default=None)
    t_fim = (t_conta or time.time()) + 120
    # 07/12: causa ANTES do último balanço já foi absorvida por ele (o balanço pôs o saldo num número); DEPOIS da contagem não
    # entra na diferença. Antes contava 180 dias inteiros e uma venda sem baixa de agosto "explicava" a contagem de dezembro.
    t_bal = max((t for t, x in lanc_ts if t and t <= t_fim and _eh_balanco(x)), default=None)
    jan_ini = t_bal or lanc_ini or desde.timestamp()

    def na_jan(ts):
        return ts is None or jan_ini < ts <= t_fim
    fontes["janela"] = {"de": datetime.fromtimestamp(jan_ini, BRT).strftime("%d/%m/%Y %H:%M"), "ate": datetime.fromtimestamp(t_fim, BRT).strftime("%d/%m/%Y %H:%M"),
                        "leu_desde": desde.strftime("%d/%m/%Y"),
                        "corte": "último balanço do Bling" if t_bal else ("lançamentos mais antigos lidos" if lanc_ini else f"{DIAS} dias")}
    lanc_jan = [(t, x) for t, x in lanc_ts if t and jan_ini < t <= t_fim and not _eh_balanco(x)]
    fora = {"pedidos": 0, "devolucoes": 0, "recebimento": 0, "nao_achado": 0, "remessas": 0}

    if lanc:
        fontes["lancamentos"] = lanc[:300]
        bal = [x for x in lanc if _eh_balanco(x)]
        if bal:
            # balanço PÕE o saldo num número: o efeito é (novo - o que tinha antes). 07/12 (guincho): nessa lista o Bling manda
            # saldoAnterior=0 sempre -> o "antes" vem do saldo refeito lançamento por lançamento desde o balanço anterior.
            antes_de, run = {}, None
            for x in sorted(lanc, key=lambda y: str(y.get("em") or "")):
                if _eh_balanco(x):
                    sa = float(x.get("saldo_anterior") or 0)
                    antes_de[x["id"]] = run if run is not None else (sa if sa else None)
                    run = float(x.get("balanco") or x.get("qtd") or 0)
                elif run is not None:
                    run += float(x.get("entrada") or 0) - float(x.get("saida") or 0)

            def _efeito(x):
                a = antes_de.get(x["id"])
                return None if a is None else float(x.get("balanco") or x.get("qtd") or 0) - a
            efs = [_efeito(x) for x in bal]
            tot = sum(e for e in efs if e is not None)
            achados.append({"tipo": "BALANCO", "qtd": tot, "grave": False,
                            "texto": f"{len(bal)} balanço(s) manual(is) no período" + (f" (efeito conhecido {tot:+g})" if any(e is not None for e in efs) else "") + ": "
                                     + "; ".join(f"{(x.get('em') or '')[:10]} saldo "
                                                 + (f"{antes_de[x['id']]:g}" if antes_de.get(x["id"]) is not None else "?")
                                                 + f" -> {float(x.get('balanco') or x.get('qtd') or 0):g}"
                                                 + (f" ({e:+g})" if e is not None else "")
                                                 for x, e in list(zip(bal, efs))[:8]) + (" …" if len(bal) > 8 else "")
                                     + ". Se algum desses foi feito com o número errado, é daí a diferença."})
        # Bling NEGATIVO: refaz o saldo desde o último balanço (Seladora 04/12)
        try:
            asc = sorted([x for x in lanc if x.get("em")], key=lambda x: str(x["em"]))
            ult_b = max((i for i, x in enumerate(asc) if (x.get("es") or "").upper() == "B"), default=None)

            def _quando_chegou(x):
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

    # 7) Mercado Livre / Full (antes da remessa: a entrada no Full confirma que a remessa saiu)
    mlf = {"operacoes": [], "full": {}, "anuncios": []}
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
                            "texto": f"Estoque real no Full (ML) = {real_full:g}; depósito FULL do Bling = {full_bling:g}."
                                     + (f" No período entraram {entr_full:g} no Full e saíram {vend_full:g} por venda." if mlf["operacoes"] else "")
                                     + f" Para alinhar: balanço de {real_full:g} no depósito FULL do Bling (não mexe no Local)."})
        if full_neg and lanc:
            sa_full = [x for x in lanc if (x.get("saida") or 0) > 0 and re.search(r"full|fulfil", ((x.get("origem") or {}).get("titulo") or "") + x.get("obs", ""), re.I)]
            if sa_full:
                fontes["saidas_full_no_local"] = sa_full[:20]
    except Exception as e:
        avisos.append(f"ML: {type(e).__name__}: {e}"[:200])

    # saídas do Local que não são de pedido (NF de remessa, NF de venda, saída manual): casam com remessa Full e com venda baixada pela NF
    livres = [(t, x) for t, x in lanc_ts if t and (x.get("saida") or 0) > 0 and not _eh_pedido(x) and not _eh_balanco(x)]
    usados = set()

    # 8) remessa Full sem NF (Biel 04/12: "às vezes a nota nem foi emitida"): saiu do galpão pela tela Full do WMS e o Local do
    # Bling não tem saída perto dessa data. O ML confirma a chegada no Full quando dá pra ler as operações.
    rem_sem, rem_ok = [], []
    if lanc:
        for rm in remessas:
            if rm["status"] != "enviada" or not rm.get("ts"):
                continue
            if not na_jan(rm["ts"]) or (lanc_ini and rm["ts"] < lanc_ini):
                fora["remessas"] += 1
                continue
            falta, casou = rm["unid"], []
            for _, t, x in sorted(((abs(t - rm["ts"]), t, x) for t, x in livres
                                   if x["id"] not in usados and rm["ts"] - 3 * 86400 <= t <= rm["ts"] + 15 * 86400), key=lambda z: z[0]):
                if falta <= 0.5:
                    break
                usados.add(x["id"])
                falta -= float(x["saida"] or 0)
                casou.append(f"{_dia(t)} {(x.get('origem') or {}).get('tipo') or ''} {(x.get('origem') or {}).get('numero') or ''} -{float(x['saida'] or 0):g}".strip())
            chegou = sum(o["qtd"] for o in mlf["operacoes"] if o["tipo"] == "TRANSFER_DELIVERY" and rm["ts"] - 86400 <= (_ts(o["em"]) or 0) <= rm["ts"] + 30 * 86400)
            linha = {"remessa": rm["remessa"], "nome": rm["nome"], "em": _dia(rm["ts"]), "unid": rm["unid"], "saidas_bling": casou, "ml_recebeu": chegou or None}
            if falta > 0.5:
                rem_sem.append({**linha, "falta": falta})
            else:
                rem_ok.append(linha)
        fontes["remessas_full"] = {"com_saida_no_bling": rem_ok[:20], "sem_saida_no_bling": rem_sem[:20], "fora_da_janela": fora["remessas"]}
    if rem_sem:
        q = sum(r["falta"] for r in rem_sem)
        achados.append({"tipo": "REMESSA_FULL_SEM_NF", "qtd": -q, "grave": True,
                        "texto": f"{len(rem_sem)} remessa(s) pro Full saíram do galpão ({q:g} un.) sem saída no Local do Bling perto da data (nem NF de remessa, nem saída manual): "
                                 + "; ".join(f"remessa {r['remessa']} {r['nome'][:30]} em {r['em']} com {r['unid']:g}"
                                             + (f" (o ML confirma {r['ml_recebeu']:g} recebidas no Full)" if r.get("ml_recebeu") else "") for r in rem_sem[:6])
                                 + ". O produto saiu e o Bling ainda conta no Local: emitir a NF de remessa (o Local baixa sozinho)."})

    if lanc:
        # 9) venda sem baixa: pedido expedido pelo WMS cujo nº no Bling (PV) não aparece como origem de saída. Pedido do Full não
        # sai do galpão (fora). Se o Bling baixa pela NF e não pelo pedido, casa com saída sem pedido de mesma quantidade (±3 dias).
        orig_nums = {str((x.get("origem") or {}).get("numero") or "") for x in lanc if (x.get("saida") or 0) > 0}
        sem, por_nf = [], 0
        for p in saidas["pedidos"]:
            if str(p.get("logistica") or "").lower() == "fulfillment":
                continue
            pv = str(p.get("pv") or "")
            if not pv or pv in orig_nums:
                continue
            pts = _ts(p.get("em"))
            if (lanc_ini and pts and pts < lanc_ini) or not na_jan(pts):
                fora["pedidos"] += 1
                continue
            m = None
            if pts:
                m = next((x for t, x in sorted(livres, key=lambda tx: abs(tx[0] - pts))
                          if x["id"] not in usados and abs(t - pts) <= 3 * 86400 and abs(float(x.get("saida") or 0) - p["qtd"]) < 1e-6), None)
            if m:
                usados.add(m["id"])
                por_nf += 1
                continue
            sem.append(p)
        if por_nf:
            fontes["vendas_baixadas_pela_nf"] = por_nf

        # 10) baixa em dobro: o mesmo pedido baixou mais do que tinha (só dentro da janela)
        por_ped = {}
        for t, x in lanc_jan:
            o = x.get("origem") or {}
            num = str(o.get("numero") or "")
            if not num or not _eh_pedido(x):
                continue
            d = por_ped.setdefault(num, {"sai": 0.0, "ent": 0.0, "n": 0, "quando": []})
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

        # 11) nota de ENTRADA lançada em dobro (07/12): a mesma NF deu entrada 2x -> o Bling tem a mais do que o galpão
        por_doc = {}
        for t, x in lanc_jan:
            o = x.get("origem") or {}
            num = str(o.get("numero") or "").strip()
            if not num.strip("0") or _eh_pedido(x) or _eh_manual(x):
                continue
            d = por_doc.setdefault(num, {"ent": 0.0, "sai": 0.0, "n": 0, "qs": [], "quando": [], "tipo": o.get("tipo") or "nota"})
            if (x.get("entrada") or 0) > 0:
                d["ent"] += x["entrada"]
                d["n"] += 1
                d["qs"].append(float(x["entrada"]))
                d["quando"].append(_dia(t))
            d["sai"] += x.get("saida") or 0
        e_dobro, e_susp = [], []
        for num, d in por_doc.items():
            liq = d["ent"] - d["sai"]
            if d["n"] < 2 or liq <= 0:
                continue
            qnf = _sessao(_qtd_na_nf_entrada, num, sku)
            if qnf is not None and liq - qnf >= 1:
                e_dobro.append((num, d, liq, qnf))
            elif qnf is None and len(set(d["qs"])) == 1:
                e_susp.append((num, d, liq))
        if e_dobro:
            q = sum(liq - qnf for _, _, liq, qnf in e_dobro)
            achados.append({"tipo": "ENTRADA_DUPLICADA", "qtd": -q, "grave": True,
                            "texto": f"{len(e_dobro)} nota(s) deram entrada a mais no Bling ({q:g} un. a mais): "
                                     + "; ".join(f"NF {num} tinha {qnf:g} e entrou {liq:g} ({', '.join(d['quando'][:4])})" for num, d, liq, qnf in e_dobro[:6])
                                     + ". O Bling conta o que nunca chegou: estornar a entrada repetida."})
        if e_susp:
            achados.append({"tipo": "ENTRADA_DUPLICADA_SUSPEITA", "qtd": -sum(liq - d["qs"][0] for _, d, liq in e_susp), "grave": False,
                            "texto": "Documento(s) que deram a MESMA entrada mais de uma vez: "
                                     + "; ".join(f"{d['tipo']} {num}: {d['n']}x {d['qs'][0]:g} ({', '.join(d['quando'][:4])})" for num, d, liq in e_susp[:6])
                                     + ". Confira no Bling se a nota entrou em dobro."})

        # 11b) estorno de pedido DEPOIS de um balanço (Plug 07/12: 2 estornos de +3000 após o balanço de 11/06 que pôs 300). O Bling
        # avisa na observação: "Entre o lançamento de estoque e o estorno (Pedido de venda N) foi inserido um balanço". A saída do
        # pedido já tinha sido absorvida pelo balanço; o estorno devolve unidades que não existem -> o Bling fica com a mais.
        RX_EST = re.compile(r"entre o lan[çc]amento de estoque e o estorno", re.I)
        est = [(t, x) for t, x in lanc_jan if (x.get("entrada") or 0) > 0 and RX_EST.search((x.get("obs") or "") + " " + str((x.get("origem") or {}).get("titulo") or ""))]
        if est:
            for _, x in est:
                usados.add(x["id"])
            q = sum(float(x["entrada"]) for _, x in est)

            def _ped(x):
                m = re.search(r"pedido de venda\s*(\d+)", x.get("obs") or "", re.I)
                return m.group(1) if m else "?"
            achados.append({"tipo": "ESTORNO_APOS_BALANCO", "qtd": -q, "grave": True,
                            "texto": f"{len(est)} estorno(s) de pedido feitos DEPOIS de um balanço ({q:g} un. devolvidas ao Bling): "
                                     + "; ".join(f"{_dia(t)} pedido {_ped(x)} +{float(x['entrada']):g}" for t, x in est[:8])
                                     + ". O próprio Bling avisa que um balanço entrou entre a baixa e o estorno: a saída já estava no balanço, "
                                       "então o estorno devolveu unidades que não existem. O Bling tem isso a mais que o galpão."})

        # 12a) transferência entre depósitos (guincho 07/12: "Transferência (o produto está na devolução)"): o Bling tirou do Local e pôs
        # em outro depósito. Se o produto continua na prateleira, a contagem dá a mais exatamente isso.
        def _eh_transf(x):
            return bool(re.search(r"transfer", (x.get("obs") or "") + " " + str((x.get("origem") or {}).get("tipo") or "") + " "
                                  + str((x.get("origem") or {}).get("titulo") or ""), re.I))
        trf = [(t, x) for t, x in lanc_jan if _eh_transf(x) and x["id"] not in usados and ((x.get("entrada") or 0) > 0 or (x.get("saida") or 0) > 0)]
        if trf:
            ef = sum(float(x.get("entrada") or 0) - float(x.get("saida") or 0) for _, x in trf)
            achados.append({"tipo": "TRANSFERENCIA", "qtd": ef, "grave": False,
                            "texto": f"{len(trf)} transferência(s) do Local para outro depósito do Bling depois do último balanço (efeito no Local {ef:+g}): "
                                     + "; ".join(_linha_lanc(t, x, tirar=r"^Transfer[êe]ncia\s*") for t, x in trf[:8])
                                     + ". Se esses produtos estão de volta na prateleira (ou nunca saíram), a contagem dá a mais esse tanto: transferir de volta pro Local."})

        # 12b) lançamento manual (sem documento) depois do último balanço: alguém mexeu na mão — pista, com quem e quando
        man = [(t, x) for t, x in lanc_jan if _eh_manual(x) and not _eh_transf(x) and x["id"] not in usados and ((x.get("entrada") or 0) > 0 or (x.get("saida") or 0) > 0)]
        if man:
            ef = sum(float(x.get("entrada") or 0) - float(x.get("saida") or 0) for _, x in man)
            achados.append({"tipo": "LANCAMENTO_MANUAL", "qtd": ef, "grave": False,
                            "texto": f"{len(man)} lançamento(s) manual(is) sem documento depois do último balanço (efeito no Bling {ef:+g}): "
                                     + "; ".join(_linha_lanc(t, x) for t, x in man[:8])
                                     + ". Pergunte a quem lançou: saída na mão que não aconteceu (ou entrada sem mercadoria) dá exatamente esse tipo de diferença."})

        # 13) pedido cancelado no WMS que baixou o Bling e não estornou (o produto nunca saiu) / pedido que baixou e o WMS não conhece
        vendas_bling = {}
        for t, x in lanc_jan:
            if _eh_pedido(x):
                num = str((x.get("origem") or {}).get("numero") or "")
                d = vendas_bling.setdefault(num, {"liq": 0.0, "t": t})
                d["liq"] += float(x.get("saida") or 0) - float(x.get("entrada") or 0)
        vendas_bling = {k: v for k, v in vendas_bling.items() if k and v["liq"] > 0}
        st_wms = _sessao(_wms_status_por_pv, list(vendas_bling), padrao={}) if vendas_bling else {}
        canc = [(k, v, "WMS") for k, v in vendas_bling.items() if "CANCEL" in str(st_wms.get(k) or "").upper()]
        # 07/12 ("de cabo a rabo"): situação do pedido NO BLING — cancelado/devolvido lá com a baixa ainda de pé
        if not leve:
            ja = {k for k, _, _ in canc}
            for k, v in sorted(vendas_bling.items(), key=lambda kv: -kv[1]["t"])[:40]:
                if k in ja:
                    continue
                nome_st = _bling_situacao_pv(bs, k)
                if nome_st and re.search(r"cancel|devol", nome_st, re.I):
                    canc.append((k, v, f"Bling: {nome_st}"))
        if canc:
            q = sum(v["liq"] for _, v, _ in canc)
            achados.append({"tipo": "PEDIDO_CANCELADO_COM_BAIXA", "qtd": q, "grave": True,
                            "texto": f"{len(canc)} pedido(s) CANCELADO(s)/DEVOLVIDO(s) que baixaram o estoque no Bling e não estornaram ({q:g} un.): "
                                     + ", ".join(f"PV {k} ({_dia(v['t'])}, {v['liq']:g}, {fonte})" for k, v, fonte in canc[:8])
                                     + ". O produto não saiu ou voltou: estornar a saída desses pedidos no Bling (ou lançar a devolução)."})
        ini_wms = _sessao(_wms_pedidos_inicio)
        nao_conhece = [(k, v) for k, v in vendas_bling.items() if k not in st_wms and ini_wms and v["t"] >= ini_wms + 86400]
        if nao_conhece and dif is not None and dif > 0:
            q = sum(v["liq"] for _, v in nao_conhece)
            achados.append({"tipo": "BAIXA_SEM_EXPEDICAO", "qtd": q, "grave": False,
                            "texto": f"{len(nao_conhece)} pedido(s) baixaram o estoque no Bling ({q:g} un.) e não existem no WMS: "
                                     + ", ".join(f"PV {k} ({_dia(v['t'])}, {v['liq']:g})" for k, v in sorted(nao_conhece, key=lambda kv: -kv[1]["t"])[:8])
                                     + ". Se não saíram pelo galpão (venda direta, pedido de teste, cancelado no canal), o produto pode estar na prateleira."})

        # 14) nota que entrou INTEIRA no Bling mas chegou menos na conferência do Recebimento; entrada de nota que não passou pela conferência
        ent_doc = {}
        for t, x in lanc_jan:
            if (x.get("entrada") or 0) > 0 and not _eh_pedido(x) and not _eh_manual(x):
                num = str((x.get("origem") or {}).get("numero") or "").lstrip("0")
                d = ent_doc.setdefault(num, {"q": 0.0, "t": t, "tipo": (x.get("origem") or {}).get("tipo") or "nota"})
                d["q"] += float(x["entrada"])
        a_menos = []
        for r in ent["recebimento"]:
            nf = str(r.get("nf") or "").lstrip("0")
            e_ = ent_doc.get(nf)
            if e_ and r["entrada_feita"] and r["conferida"] + 0.5 < e_["q"] and na_jan(r.get("ts")):
                a_menos.append((r, e_["q"] - r["conferida"], e_["q"]))
        if a_menos:
            q = sum(z for _, z, _ in a_menos)
            achados.append({"tipo": "RECEBIMENTO_A_MENOS", "qtd": -q, "grave": True,
                            "texto": f"{len(a_menos)} nota(s) entraram no Bling com mais do que o galpão conferiu ({q:g} un. a mais): "
                                     + "; ".join(f"NF {r['nf']} {r['fornecedor']}: entrou {eq:g}, conferido {r['conferida']:g}" for r, _, eq in a_menos[:6])
                                     + ". O Bling conta o que não chegou: acertar a entrada (e cobrar o fornecedor)."})
        if dif is not None and dif < 0:
            rec = _sessao(_receb_numeros, padrao=(set(), None))
            nums_rec, ini_rec = rec
            nums_rec |= {str(d.get("nf") or "").lstrip("0") for d in ent["devolucoes"] if d.get("nf")}
            # pedido de COMPRA leva o nº do pedido, não o da NF: não dá pra cruzar com o Recebimento (fica de fora pra não acusar à toa)
            sem_conf = [(k, v) for k, v in ent_doc.items() if k and k not in nums_rec and ini_rec and v["t"] >= ini_rec and "compra" not in str(v["tipo"]).lower()]
            if sem_conf:
                q = sum(v["q"] for _, v in sem_conf)
                achados.append({"tipo": "ENTRADA_SEM_CONFERENCIA", "qtd": -q, "grave": False,
                                "texto": f"{len(sem_conf)} entrada(s) de nota no Bling ({q:g} un.) que não passaram pela conferência do Recebimento: "
                                         + ", ".join(f"{v['tipo']} {k} ({_dia(v['t'])}, +{v['q']:g})" for k, v in sem_conf[:8])
                                         + ". Ninguém contou o que chegou: se veio menos, a falta é daí."})

        if sem:
            q = sum(p["qtd"] for p in sem)
            achados.append({"tipo": "VENDA_SEM_BAIXA", "qtd": -q, "grave": True,
                            "texto": f"{len(sem)} pedido(s) expedido(s) pelo WMS ({q:g} un.) sem saída desse pedido nos lançamentos do Bling: "
                                     + ", ".join(f"PV {p['pv']} / {p['pedido']} ({p['origem']}, {p['qtd']:g})" for p in sem[:10]) + (" …" if len(sem) > 10 else "")
                                     + ". Confira no Bling se o pedido lançou estoque."})
    fontes["wms_saidas"] = {"pedidos_n": len(saidas["pedidos"]), "remessas_full": remessas[:20]}

    # 13) entradas no galpão que podem não estar no Bling (só dentro da janela)
    fontes["wms_entradas"] = ent

    def _na_prateleira(d):
        # Biel 04/12 (Seladora): 'armazem_ml' foi pro Full, 'esperada' não chegou, 'assistencia' saiu; volta_estoque=0 não volta
        st = str(d.get("status") or "")
        if st in ("cancelada", "esperada", "armazem_ml", "assistencia"):
            return False
        return d.get("volta_estoque") in (None, 1, True, "1")

    def _jan(lst, chave):
        dentro = [d for d in lst if na_jan(d.get("ts"))]
        fora[chave] += len(lst) - len(dentro)
        return dentro
    # Biel 07/12 (guincho, venda 2000019161894380): devolução registrada que NUNCA chegou ("Devolução não entregue" no ML) não
    # está na prateleira. Só conta como causa a devolução que o galpão CONFERIU (bipou na prancheta). A não conferida vira
    # pista, com o status do envio de volta no ML (entregue / não entregue / a caminho).
    cand = _jan([d for d in ent["devolucoes"] if d["sem_nf"] and _na_prateleira(d)], "devolucoes")
    dev_sem_nf = [d for d in cand if d.get("bipado")]
    nao_conf = [d for d in cand if not d.get("bipado")]
    if nao_conf and not leve:
        ml_ = _ml()
        for d in nao_conf:
            st = None
            if ml_ and d.get("claim"):
                try:
                    rt = _ml_retorno(ml_, str(d["claim"]))
                    st = (rt or {}).get("status")
                except _CotaML:
                    pass
            d["envio_ml"] = st or d.get("ml_envio")
    if nao_conf:
        nunca = [d for d in nao_conf if str(d.get("envio_ml") or "") in ("not_delivered", "cancelled", "failed", "returned_to_sender", "lost", "stolen")]
        chegou = [d for d in nao_conf if str(d.get("envio_ml") or "") == "delivered"]
        caminho = [d for d in nao_conf if d not in nunca and d not in chegou]
        partes = []
        if chegou:
            partes.append("o ML diz que CHEGOU, mas ninguém conferiu na prancheta: " + ", ".join(f"venda {d['venda']} ({d['qtd']:g})" for d in chegou[:6])
                          + " — procurar a caixa, conferir e aí o robô gera a NF")
        if nunca:
            partes.append("o ML diz que NÃO FOI ENTREGUE (não está no galpão, não conta): " + ", ".join(f"venda {d['venda']} ({d['qtd']:g}, {d['envio_ml']})" for d in nunca[:6])
                          + " — fechar essa devolução no WMS e resolver com o ML")
        if caminho:
            partes.append("sem confirmação de chegada (envio " + ", ".join(f"venda {d['venda']}: {d.get('envio_ml') or '?'}" for d in caminho[:6]) + ")")
        achados.append({"tipo": "DEVOLUCAO_NAO_CONFERIDA", "qtd": sum(d["qtd"] for d in chegou), "grave": bool(chegou),
                        "texto": f"{len(nao_conf)} devolução(ões) registrada(s) no WMS e nunca conferida(s) no galpão: " + "; ".join(partes) + "."})
        fontes["devolucoes_nao_conferidas"] = nao_conf
    dev_full = [d for d in ent["devolucoes"] if str(d.get("status") or "") == "armazem_ml"]
    if dev_full:
        fontes["devolucoes_no_full"] = dev_full
    # devolução que o MERCADO LIVRE tem e o WMS não (Biel 07/12: "primeira coisa é ver se tem devolução no Meli sem nota")
    ml_sem_reg, aviso_ml = [], None
    if not leve:
        ml_sem_reg, aviso_ml = _devolucoes_ml(_ml(), sku, saidas["pedidos"], ent)
        if aviso_ml:
            avisos.append(aviso_ml)
    fontes["devolucoes_ml_sem_registro"] = ml_sem_reg
    if ml_sem_reg:
        q = sum(d["qtd"] for d in ml_sem_reg)
        achados.append({"tipo": "DEVOLUCAO_ML_SEM_REGISTRO", "qtd": q, "grave": True,
                        "texto": f"{len(ml_sem_reg)} devolução(ões) no Mercado Livre que voltaram pro galpão ({q:g} un.) e o WMS NÃO registrou: "
                                 + ", ".join(f"venda {d['venda']} ({d['em']}, {d['qtd']:g}, envio {d.get('status_envio') or '?'})" for d in ml_sem_reg[:8])
                                 + ". Sem registro não tem prancheta nem NF de devolução: o Bling nunca recebeu essas unidades de volta."})
    if dev_sem_nf:
        q = sum(d["qtd"] for d in dev_sem_nf)
        achados.append({"tipo": "DEVOLUCAO_SEM_NF", "qtd": q, "grave": True,
                        "texto": f"{len(dev_sem_nf)} devolução(ões) chegaram no galpão ({q:g} un.) sem nota de devolução no Bling: "
                                 + ", ".join(f"venda {d['venda']} ({d['loja'] or '?'}, {d['qtd']:g}, {d.get('recebida_em') or 'sem data'})" for d in dev_sem_nf[:8])
                                 + ". O produto está na prateleira e o Bling não sabe: gerar a NF de devolução (tela Devoluções) ou lançar a entrada."})
    # a correção
    acoes = []
    if (ml_sem_reg or dev_sem_nf) and not leve:
        acoes = _corrigir_devolucoes(sku, ml_sem_reg, dev_sem_nf)
        for a in achados:
            if a["tipo"] in ("DEVOLUCAO_SEM_NF", "DEVOLUCAO_ML_SEM_REGISTRO"):
                minhas = [x for x in acoes if (x["o_que"].startswith("gerar") if a["tipo"] == "DEVOLUCAO_SEM_NF" else x["o_que"].startswith("registrar"))]
                ok_ = [x for x in minhas if x["ok"]]
                if ok_:
                    a["texto"] += " ROBÔ CORRIGIU: " + "; ".join(
                        (f"NF {x.get('nf')} gerada (devolução #{x.get('devolucao')})" if x["o_que"].startswith("gerar")
                         else f"devolução #{x.get('devolucao')} registrada no WMS (venda {x['venda']}) — falta conferir na prancheta") for x in ok_)
                    if a["tipo"] == "DEVOLUCAO_SEM_NF":
                        a["corrigido"] = True            # registrar no WMS é meio caminho: a NF só sai depois da prancheta
                falt = [x for x in minhas if not x["ok"]]
                if falt:
                    a["texto"] += " PARA O OPERADOR: " + "; ".join(f"venda {x['venda']}: {x['msg']}" for x in falt[:4])
    fontes["historico_devolucoes"] = _sessao(_historico_devolucoes, sku, padrao=[])
    rec_sem = _jan([r for r in ent["recebimento"] if r["conferida"] > 0 and not r["entrada_feita"]], "recebimento")
    if rec_sem:
        q = sum(r["conferida"] for r in rec_sem)
        achados.append({"tipo": "RECEBIMENTO_SEM_ENTRADA", "qtd": q, "grave": True,
                        "texto": f"{len(rec_sem)} nota(s) de entrada conferida(s) no galpão ({q:g} un.) e a entrada ainda não foi lançada no Bling: "
                                 + ", ".join(f"NF {r['nf']} {r['fornecedor']} ({r['conferida']:g}, status {r['status']})" for r in rec_sem[:6])
                                 + ". Terminar a entrada no Recebimento resolve."})
    na_zerado = _jan([x for x in ent["nao_achado"] if str(x.get("status") or "") not in ("achei", "restaurado", "cancelado")], "nao_achado")
    if na_zerado:
        q = sum(x["qtd"] for x in na_zerado)
        achados.append({"tipo": "NAO_ACHADO", "qtd": q, "grave": True,
                        "texto": f"{len(na_zerado)} relato(s) de 'não encontrei' ({q:g} un.) zeraram o Bling: "
                                 + ", ".join(f"{x['em']} {x['por']} pedido {x['pedido']} (Bling era {x['bling_antes']})" for x in na_zerado[:6])
                                 + ". Se agora contaram o produto, ele foi achado: o Bling tem que voltar (botão 'Achei' em Não achados ou pôr a contagem)."})
    if any(fora.values()):
        fontes["fora_da_janela"] = {k: v for k, v in fora.items() if v}

    # 13b) Biel 07/12: "tudo que for sensível ao estoque ele tem que pegar registros" e MOSTRAR no histórico — mesmo quando não
    # virou achado. Resumo por fonte (quantos registros o robô leu na janela, inclusive zero) + linha do tempo única.
    try:
        lanc_todos = [(t, x) for t, x in lanc_ts if t and t <= t_fim and not _eh_balanco(x)]
        fontes["conferido"] = _resumo_conferido(lanc_todos, saidas, remessas, ent, fora, na_jan, fontes, jan_ini, desde)
        # pendência de ANTES do balanço: o balanço já pôs o estoque no lugar, mas o papel (NF) ficou faltando. Não entra na conta.
        pend = [f"devolução #{d['id']} venda {d.get('venda')} conferida sem NF ({_dia(d['ts'])})"
                for d in ent["devolucoes"] if d.get("bipado") and d["sem_nf"] and _na_prateleira(d) and d.get("ts") and d["ts"] <= jan_ini]
        pend += [f"NF {r['nf']} {r.get('fornecedor') or ''} conferida ({r['conferida']:g}) sem entrada no Bling ({_dia(r['ts'])})".replace("  ", " ")
                 for r in ent["recebimento"] if r["conferida"] > 0 and not r["entrada_feita"] and r.get("ts") and r["ts"] <= jan_ini]
        if pend:
            achados.append({"tipo": "PENDENCIA_ANTES_BALANCO", "qtd": 0, "grave": False,
                            "texto": f"{len(pend)} pendência(s) de antes do último balanço ({_dia(jan_ini)}): " + "; ".join(pend[:6])
                                     + ". O balanço já acertou o estoque; falta só o documento. Não mexa no saldo por causa disso."})
    except Exception as e:
        fontes["conferido"] = {"erro": f"{type(e).__name__}: {e}"[:150]}

    # 14) o que sobrou
    explicado, bruto = 0.0, 0.0
    if dif is not None:
        for a in achados:
            if a["tipo"] in (ORIGEM | DOBRO) - {"NAO_ACHADO"}:
                bruto += a["qtd"]
            elif a["tipo"] == "NAO_ACHADO" and dif > 0:
                bruto += min(a["qtd"], max(0.0, dif - bruto))
        explicado = bruto
        if bruto and dif and (bruto > 0) != (dif > 0):
            # 07/12 (Sonda Aspiração Nº10: dif -48, causas +1200): causa no sentido CONTRÁRIO não explica a diferença
            achados.append({"tipo": "CAUSAS_CONTRARIAS", "qtd": bruto, "grave": False,
                            "texto": f"As causas encontradas ({bruto:+g}) vão no sentido CONTRÁRIO da diferença ({dif:+g}): não explicam a contagem. "
                                     "Confira cada uma, mas a diferença continua sem explicação."})
            explicado = 0.0
        elif bruto and dif and abs(bruto) > 2 * abs(dif) + 5:
            # 07/12 (Sonda Asp. Nº8: dif +200, 'baixa em dobro' +8000): causa muito maior que a diferença não é confiável
            achados.append({"tipo": "CAUSAS_A_MAIS", "qtd": bruto - dif, "grave": False, "desproporcional": True,
                            "texto": f"As causas encontradas somam {bruto:+g}, muito mais que a diferença ({dif:+g}): provavelmente não são a causa "
                                     "(ex.: venda de kit contada como baixa em dobro). A diferença fica sem explicação até conferir."})
            explicado = 0.0
        elif bruto and dif and (bruto > 0) == (dif > 0) and abs(bruto) > abs(dif) + 0.5:
            # 07/12: as causas somam MAIS que a diferença -> parte já foi corrigida (ou algo compensou). Não inventa sobra ao contrário.
            achados.append({"tipo": "CAUSAS_A_MAIS", "qtd": bruto - dif, "grave": False,
                            "texto": f"As causas encontradas somam {bruto:+g}, mais que a diferença ({dif:+g}): parte delas já foi corrigida ou outra coisa "
                                     "compensou. Confira uma a uma antes de corrigir todas."})
            explicado = dif
        resto = dif - explicado
        if abs(resto) >= 1:
            neg = next((a for a in achados if a["tipo"] == "BLING_NEGATIVO"), None)
            if neg and resto > 0 and abs(float(neg["qtd"]) - resto) < 0.5:
                achados.append({"tipo": "SEM_EXPLICACAO", "qtd": resto, "grave": True, "bate_pista": True,
                                "texto": f"{resto:g} unidade(s) a mais no galpão que nenhum registro explica direto, mas BATE com a pista do Bling negativo abaixo "
                                         "(o Bling ficou abaixo do real desde então). Muito provável que a contagem esteja certa."})
            else:
                achados.append({"tipo": "SEM_EXPLICACAO", "qtd": resto, "grave": True,
                                "texto": f"{abs(resto):g} unidade(s) {'a mais no galpão' if resto > 0 else 'a menos no galpão'} sem explicação nos registros "
                                         f"(desde {fontes['janela']['de'][:10]}): pode ser saída sem bip (retirada manual, amostra, quebra) ou contagem errada."})
    # Principal = a causa da diferença do galpão; pistas e o Full (separado) vão pro fim.
    LOCAL = ORIGEM | DOBRO | {"SEM_EXPLICACAO"}
    ORDEM_FIM = {"DEVOLUCAO_NAO_CONFERIDA": -8, "UNIDADE_ERRADA": -7, "RECONTAGEM": -6, "CAUSAS_A_MAIS": -5, "BLING_NEGATIVO": -4, "CAUSAS_CONTRARIAS": -5, "BAIXA_SEM_EXPEDICAO": -4, "ENTRADA_SEM_CONFERENCIA": -4, "TRANSFERENCIA": -3, "LANCAMENTO_MANUAL": -2, "BALANCO": -1,
                 "BAIXA_DUPLICADA_SUSPEITA": 0, "ENTRADA_DUPLICADA_SUSPEITA": 0, "LOTES_X_SALDO": 1, "KIT": 2, "FULL_ML": 3, "FULL_NEGATIVO": 4}
    achados.sort(key=lambda a: (0, 0 if a["tipo"].startswith("DEVOLUCAO") else 1, -abs(float(a.get("qtd") or 0))) if a["tipo"] in ORIGEM | DOBRO
                 else (1, 0) if a["tipo"] == "SEM_EXPLICACAO" else (2, ORDEM_FIM.get(a["tipo"], 0)))
    if full_neg and real_full is not None:
        for a in achados:
            if a["tipo"] == "FULL_NEGATIVO":
                a["texto"] += f" Estoque real no Full pelo Mercado Livre: {real_full:g}."
    graves = [a for a in achados if a["tipo"] in LOCAL]
    ruim = any(a["tipo"] == "CAUSAS_CONTRARIAS" or a.get("desproporcional") for a in achados)
    bling_certo = (bling_local + sum(float(a.get("qtd") or 0) for a in achados if a["tipo"] in ORIGEM | DOBRO)) if dif is not None and not ruim else None
    ver = _veredito(dif, explicado, achados, recont, bling_certo)
    if dif is None:
        resumo = f"{len(achados)} achado(s)" + (f"; principal: {graves[0]['tipo']}" if graves else "")
    else:
        resumo = (f"{ver['rotulo']}: diferença {dif:+g} (contado {contado:g}+{separados:g} x Bling {bling_local:g}); explicado {explicado:+g}"
                  + (f"; principal: {graves[0]['tipo']}" if graves else "") + (f"; {len(avisos)} aviso(s)" if avisos else ""))
    return {"sku": sku, "nome": nome, "produto_id": pid, "dias": DIAS, "em": datetime.now(BRT).isoformat(),
            "dif": dif, "explicado": explicado if dif is not None else None, "resumo": resumo, "veredito": ver,
            "achados": achados, "avisos": avisos, "fontes": fontes, "acoes": acoes,
            "sugestao": _sugestao(achados, real_full, full_neg)}


ROTULO_ACAO = {"BATEU": "Bateu", "CORRIGIDO": "Corrigido pelo robô", "CORRIGIR_NA_ORIGEM": "Corrigir na origem", "AJUSTAR_BLING": "Ajustar no Bling",
               "RECONTAR": "Recontar", "RECONTAR_UNIDADE": "Recontar em unidades", "VER": "Ver achados"}


def _veredito(dif, explicado, achados, recont, bling_certo=None):
    """Uma ação só, com a confiança, pro gestor não ter que ler o laudo inteiro (Biel 07/12: 'deixar ele foda')."""
    def v(acao, nivel, texto):
        return {"acao": acao, "rotulo": ROTULO_ACAO[acao], "nivel": nivel, "texto": texto}
    if dif is None:
        return v("VER", "-", "Investigação de SKU sem contagem: veja os achados.")
    if abs(dif) < 1:
        return v("BATEU", "alta", "A contagem bate com o Bling na hora da contagem: nada a fazer.")
    t = {a["tipo"]: a for a in achados}
    un = t.get("UNIDADE_ERRADA")
    if un and un.get("forte"):
        return v("RECONTAR_UNIDADE", "alta", un["curto"])
    causas = [a for a in achados if a["tipo"] in ORIGEM | DOBRO]
    if "CAUSAS_CONTRARIAS" in t or (t.get("CAUSAS_A_MAIS") or {}).get("desproporcional"):
        causas = []              # 07/12: causa contrária ou desproporcional não é causa — não manda "corrigir pela origem"
    lista = ", ".join(f"{CURTO[a['tipo']]} {float(a['qtd']):+g}" for a in causas)
    resto = dif - (explicado or 0)
    # 07/12 (Plug 293 x 3200): contagens que não batem entre si vêm antes de tudo — mas dizendo que número esperar
    a0 = float((recont or {}).get("antes") or 0)
    d0 = float((recont or {}).get("depois") or 0) if recont else None
    if recont is not None and a0 > 0 and abs(d0 - a0) >= 1:
        esp = (f" Pelo que o robô achou ({lista}), o Bling certo seria uns {bling_certo:g}: se a recontagem der perto disso, 'Ajustar no Bling'."
               if causas and bling_certo is not None else "")
        return v("RECONTAR", "baixa", f"As duas contagens não bateram entre si ({a0:g} e {d0:g}): conte de novo com calma (caixa fechada conta as unidades de dentro).{esp}")
    if causas and abs(resto) < 1 and all(a.get("corrigido") for a in causas):
        return v("CORRIGIDO", "alta", f"Explicado e corrigido pelo robô: {lista}. O Bling recebe as unidades pela NF; a divergência fecha sozinha na próxima conferência.")
    if causas and abs(resto) < 1:
        extra = " (as causas somam mais que a diferença: confira cada uma)" if "CAUSAS_A_MAIS" in t else ""
        if all(a["tipo"] in DOBRO for a in causas):
            return v("AJUSTAR_BLING", "alta" if not extra else "média", f"Explicado: {lista}{extra}. O Bling lançou a mais: 'Ajustar no Bling' resolve.")
        op = any("PARA O OPERADOR" in (a.get("texto") or "") for a in causas)
        fez = any("ROBÔ CORRIGIU" in (a.get("texto") or "") for a in causas)
        return v("CORRIGIR_NA_ORIGEM", "alta" if not extra else "média",
                 f"Explicado: {lista}{extra}. " + ("O robô já fez a parte dele; " if fez else "")
                 + ("o que falta está marcado em PARA O OPERADOR no achado. " if op else "Corrija pela origem. ")
                 + "Não use 'Ajustar no Bling' nessas unidades (contaria 2x).")
    antes = f" Primeiro corrija pela origem: {lista}." if causas else ""
    # 07/12: pista que bate certinho com o que sobrou -> o veredito aponta pra ela (efeito no galpão: o contrário do efeito no Bling)
    bate = []
    for a in achados:
        q = float(a.get("qtd") or 0)
        if a["tipo"] == "BAIXA_SEM_EXPEDICAO" and abs(q - resto) < 0.5:
            bate.append("pedido que baixou o Bling e o WMS não conhece")
        elif a["tipo"] in ("TRANSFERENCIA", "LANCAMENTO_MANUAL") and q and abs(-q - resto) < 0.5:
            bate.append("transferência pra outro depósito" if a["tipo"] == "TRANSFERENCIA" else "lançamento manual")
        elif a["tipo"] == "ENTRADA_SEM_CONFERENCIA" and resto < 0 and q <= resto + 0.5:
            bate.append("entrada de nota que ninguém conferiu")
    dica = f" O que sobrou ({resto:+g}) bate com: {', '.join(bate)} — confira isso primeiro." if bate else ""
    fim = " Depois, 'Ajustar no Bling'." if causas else " 'Ajustar no Bling'."
    a_ = float((recont or {}).get("antes") or 0)
    d_ = float((recont or {}).get("depois") or 0) if recont else None
    confirmou = recont is not None and a_ > 0 and abs(d_ - a_) < 1
    sem = t.get("SEM_EXPLICACAO")
    if sem and sem.get("bate_pista"):
        return v("AJUSTAR_BLING", "alta", f"A sobra de {resto:+g} bate com o Bling que ficou negativo (entrada que nunca foi lançada): a contagem está certa.{antes}{fim}")
    if confirmou:
        man = " Veja também os lançamentos manuais/transferências listados." if ("LANCAMENTO_MANUAL" in t or "TRANSFERENCIA" in t) else ""
        return v("AJUSTAR_BLING", "média", f"Recontado e deu o mesmo ({d_:g}); nenhum registro explica {resto:+g}: a diferença é real.{antes}{fim}{man}{dica}")
    if recont is not None and a_ > 0:
        return v("RECONTAR", "baixa", f"As duas contagens não bateram entre si ({a_:g} e {d_:g}): conte de novo com calma antes de mexer no Bling.")
    if un:
        return v("RECONTAR_UNIDADE", "média", un["curto"])
    if abs(resto) <= 2:
        return v("RECONTAR", "baixa", f"Diferença pequena ({resto:+g}) sem registro.{antes} Reconte; se der o mesmo, 'Ajustar no Bling'.{dica}")
    return v("RECONTAR", "média", f"Nenhum registro explica {resto:+g}.{antes} Reconte antes de mexer no Bling (e procure saída sem bip ou produto em outro canto).{dica}")


# ─────────────────────────── balanço automático: laudo "não achei nada" -> a contagem é o número final ───────────────────────────
# Biel 07/12: "os produtos que ele já rodou e está com status de que não achou nada no histórico pode fazer balanço e o
# último número é o final e já era". Só entra quem o laudo mandou 'Ajustar no Bling' e cujos achados são apenas estes
# (nenhuma causa concreta pra corrigir na origem, nada pra conferir antes):
BALANCO_PERMITIDOS = {"SEM_EXPLICACAO", "BALANCO", "RECONTAGEM", "BLING_NEGATIVO", "FULL_ML", "FULL_NEGATIVO", "PENDENCIA_ANTES_BALANCO",
                      "LOTES_X_SALDO", "KIT",   # lotes do Bling fora do saldo e 'é componente de kit' não são movimento de estoque: não seguram
                      "BAIXA_SEM_EXPEDICAO"}    # Biel 07/12: "a maioria do comercial foi assim" (baixa pela NF, sem passar pelo WMS): não segura
# Explicação curta, em português de galpão, de cada achado (pro gerente de estoque entender o motivo sem decifrar código)
EXPLICA = {
    "BAIXA_SEM_EXPEDICAO": "o Bling baixou estoque de pedido que o WMS não expediu",
    "BAIXA_DUPLICADA": "um pedido baixou o estoque duas vezes no Bling",
    "BAIXA_DUPLICADA_SUSPEITA": "parece que um pedido baixou mais de uma vez (conferir)",
    "VENDA_SEM_BAIXA": "pedido expedido pelo WMS que não baixou no Bling",
    "LANCAMENTO_MANUAL": "alguém lançou estoque na mão no Bling (sem documento)",
    "TRANSFERENCIA": "estoque transferido para outro depósito do Bling",
    "ENTRADA_SEM_CONFERENCIA": "nota entrou no Bling sem passar pela conferência do Recebimento",
    "ENTRADA_DUPLICADA": "a mesma nota de entrada foi lançada duas vezes",
    "ENTRADA_DUPLICADA_SUSPEITA": "parece que uma nota entrou mais de uma vez (conferir)",
    "RECEBIMENTO_SEM_ENTRADA": "o galpão conferiu a nota e a entrada ainda não foi lançada no Bling",
    "RECEBIMENTO_A_MENOS": "a nota entrou inteira no Bling mas chegou menos",
    "ESTORNO_APOS_BALANCO": "pedido estornado depois do balanço (voltou estoque que talvez não devia)",
    "PEDIDO_CANCELADO_COM_BAIXA": "pedido cancelado que mesmo assim baixou o estoque",
    "DEVOLUCAO_SEM_NF": "devolução conferida no galpão sem NF de devolução no Bling",
    "DEVOLUCAO_NAO_CONFERIDA": "devolução que o ML diz que chegou e ninguém conferiu",
    "DEVOLUCAO_ML_SEM_REGISTRO": "devolução no Mercado Livre que não existe no WMS",
    "REMESSA_FULL_SEM_NF": "remessa pro Full saiu do galpão sem NF no Bling",
    "NAO_ACHADO": "relato de 'não achei' zerou o Bling",
    "UNIDADE_ERRADA": "parece que contaram caixa/pacote em vez de unidade",
    "CAUSAS_A_MAIS": "as causas somam mais que a diferença (parte já foi corrigida)",
    "CAUSAS_CONTRARIAS": "o que o robô achou vai no sentido contrário da diferença",
    "LOTES_X_SALDO": "os lotes do Bling não batem com o saldo",
    "KIT": "é componente de kit",
    "BLING_NEGATIVO": "o Bling chegou a ficar negativo",
    "BALANCO": "houve balanço manual no período",
    "RECONTAGEM": "foi recontado",
    "SEM_EXPLICACAO": "nenhum registro explica",
    "PENDENCIA_ANTES_BALANCO": "pendência de documento de antes do balanço",
}


def _explica(achados):
    """[(tipo, qtd, texto)] -> 'o Bling baixou ... (-12); alguém lançou na mão (+3)'."""
    partes = []
    for t, q, _ in achados:
        if t in BALANCO_PERMITIDOS or t == "SEM_EXPLICACAO":
            continue
        partes.append(EXPLICA.get(t, t) + (f" ({q:+g})" if q else ""))
    return "; ".join(partes)
# Biel 07/12: "se for 10 pra menos do que a gente contou não faz; se a gente contou 10 pra cima pode tacar pau": segura só
# quando a contagem TIRA mais de BALANCO_MAX do Bling (falta no galpão). Sobra (contou mais) aplica em qualquer tamanho.
BALANCO_MAX = float(os.environ.get("INV_BALANCO_MAX", "10") or 10)


def _candidatos_balanco(c, confiar=False):
    """Divergências abertas cujo último laudo (pronto, com veredito) diz AJUSTAR_BLING e não achou registro nenhum.
    -> [{did, sku, nome, contado, bling, laudo_id, motivo}] — 'motivo' preenchido = NÃO entra (e por quê)."""
    rows = c.execute("""SELECT d.id, d.sku, d.sku_key, d.nome, d.contado, d.separados, d.bling, d.criado_em, d.bling_msg,
                               l.id AS lid, l.status AS lst, l.laudo, l.terminou_em
                          FROM inv_divergencia d
                          LEFT JOIN inv_laudo l ON l.id = (SELECT MAX(id) FROM inv_laudo x WHERE x.divergencia_id = d.id AND x.status = 'pronto')
                         WHERE d.status = 'aberta' ORDER BY d.id""").fetchall()
    # 07/12: o lote '--todas --completo' ainda está na fila -> o laudo MAIS NOVO da divergência é 'fila'; usa o último PRONTO
    fila = {r["divergencia_id"] for r in c.execute("SELECT DISTINCT divergencia_id FROM inv_laudo WHERE status IN ('fila','rodando')").fetchall()}
    out = []
    for r in rows:
        r = dict(r)
        it = {"did": r["id"], "sku": r["sku"], "nome": r["nome"] or r["sku"], "contado": float(r["contado"] or 0), "separados": float(r["separados"] or 0),
              "bling": r["bling"], "laudo_id": r["lid"], "motivo": None}
        j = {}
        try:
            j = json.loads(r["laudo"]) if r["laudo"] else {}
        except Exception:
            pass
        ver = (j.get("veredito") or {})
        tipos = {a.get("tipo") for a in (j.get("achados") or [])}
        ult = c.execute("SELECT MAX(em) AS em FROM inv_scan WHERE LTRIM(LOWER(sku_key),'0')=? AND COALESCE(descartado,0)=0",
                        (str(r["sku_key"] or r["sku"]).strip().lower().lstrip("0"),)).fetchone()
        ult = float(ult["em"] or 0) if ult else 0
        it["na_fila"] = r["id"] in fila
        if r["lst"] != "pronto" or not j:
            it["motivo"] = "sem laudo pronto" + (" (ainda na fila do lote)" if it["na_fila"] else "")
        elif not ver:
            it["motivo"] = "laudo antigo (sem veredito): rode de novo"
        elif ver.get("acao") != "AJUSTAR_BLING" and not (confiar and ver.get("acao") == "RECONTAR"):
            it["motivo"] = f"veredito é {ver.get('rotulo') or ver.get('acao')}: {(ver.get('texto') or '')[:150]}" + (" (entra com --confiar)" if ver.get("acao") == "RECONTAR" else "")
        elif tipos - BALANCO_PERMITIDOS:
            it["motivo"] = "tem registro pra olhar: " + _explica([(a.get("tipo"), float(a.get("qtd") or 0), "") for a in (j.get("achados") or [])])
        elif r["bling"] is None:
            it["motivo"] = "divergência sem o Bling da hora da contagem"
        elif ult and r["terminou_em"] and ult > float(r["terminou_em"]):
            it["motivo"] = "contaram de novo depois do laudo: rode o laudo de novo"
        elif str(r.get("bling_msg") or "").startswith("ROBO: balanço em andamento"):
            it["motivo"] = "balanço do robô ficou pela metade: confira o Bling e decida na tela"
        elif c.execute("SELECT 1 FROM inv_divergencia WHERE LTRIM(LOWER(sku_key),'0')=? AND status='substituida' AND decidido_em >= ? AND id <> ? LIMIT 1",
                       (str(r["sku_key"] or r["sku"]).strip().lower().lstrip("0"), int(ult or 0), r["id"])).fetchone():
            it["motivo"] = "já teve balanço depois da última contagem (divergência reaberta à toa): fechar, não balancear de novo"
        it["veredito"] = (ver.get("texto") or "")[:160]
        it["veredito_acao"] = ver.get("acao")
        it["erro"] = it["contado"] - float(r["bling"] or 0) if r["bling"] is not None else None
        it["achados"] = [(a.get("tipo"), float(a.get("qtd") or 0), (a.get("texto") or "")) for a in (j.get("achados") or [])]
        conf = ((j.get("fontes") or {}).get("conferido") or {})
        it["conferido"] = conf.get("fontes") or []
        it["janela"] = (j.get("fontes") or {}).get("janela") or {}
        it["laudo_em"] = str(j.get("em") or "")[:16].replace("T", " ")
        if not it["motivo"] and it["erro"] is not None and it["erro"] < -BALANCO_MAX and not it.get("forcar"):
            it["segurar"] = True
        out.append(it)
    return out


def _mostrar_historico(it):
    """Resumo da investigação de um produto segurado: o que o robô olhou e o que achou."""
    jan = it.get("janela") or {}
    print(f"     laudo #{it['laudo_id']} de {it['laudo_em']}" + (f" · conta de {jan.get('de', '')[:10]} a {jan.get('ate', '')[:10]}" if jan else "")
          + (f" · leu registros desde {jan['leu_desde']}" if jan.get("leu_desde") else ""))
    print(f"     veredito: {it.get('veredito') or '-'}")
    if it.get("conferido"):
        lidos = [f"{f['fonte']} {int(f.get('n') or 0)}" + (f" (+{f['antes']} antes do balanço)" if f.get("antes") else "") for f in it["conferido"]]
        print("     olhou: " + "; ".join(lidos))
    else:
        print("     olhou: (laudo feito antes do histórico por fonte — rode 'robo_laudo.py " + str(it["sku"]) + " --novo' para ver tudo)")
    for t, q, txt in it.get("achados") or []:
        print(f"     - {t} {q:+g}: {txt}")
    print(f"     ver completo: venv/bin/python robo_laudo.py {it['sku']}")


def _balancar(it, fazer):
    """Mesma conta do botão 'Ajustar no Bling' (tarefas_routes): erro = contado - Bling NA HORA DA CONTAGEM; fica = Bling AGORA + erro
    (venda feita depois da contagem continua valendo). -> dict com antes/fica/depois/ok/msg."""
    import naoachado_routes as NA
    bs = _bling()
    dep = NA._deposito()
    pid = NA._produto_id(bs, it["sku"])
    antes = NA._saldo_no_deposito(bs, pid, dep)
    erro = it["contado"] - float(it["bling"])
    fica = antes + erro
    res = {"antes": antes, "erro": erro, "fica": fica, "ok": False, "msg": ""}
    if abs(erro) < 1e-6:
        res["msg"] = "contagem já bate com o Bling"
        return res
    if fica < 0:
        res["msg"] = f"ficaria negativo ({fica:g}): Bling agora {antes:g}, erro da contagem {erro:+g}"
        return res
    if not fazer:
        res["ok"] = True
        res["msg"] = "simulação"
        return res
    if (os.environ.get("INV_BLING_ESCREVER", "1") or "1").strip().lower() in ("0", "false", "nao", "não", "off"):
        res["msg"] = "escrever no Bling está desligado (INV_BLING_ESCREVER=0)"
        return res
    # trava antes de escrever no Bling: se o UPDATE final falhar, a divergência fica marcada e não entra de novo (não dobra)
    try:
        with db_session() as c:
            c.execute("UPDATE inv_divergencia SET bling_msg=? WHERE id=? AND status='aberta'", (f"ROBO: balanço em andamento (laudo #{it['laudo_id']})", it["did"]))
    except Exception as e:
        res["msg"] = f"não consegui travar a divergência no banco ({type(e).__name__}): não escrevi no Bling"
        return res
    # Biel 07/12: "com o balanço na descrição explicando" — a observação do Bling conta o que o robô olhou e achou
    achou = _explica(it.get("achados") or [])
    pistas = "; ".join(EXPLICA.get(t, t) + (f" ({q:+g})" if q else "") for t, q, _ in (it.get("achados") or [])
                       if t in ("LOTES_X_SALDO", "KIT", "BAIXA_SEM_EXPEDICAO", "BALANCO", "RECONTAGEM", "BLING_NEGATIVO"))
    obs = (f"Inventario WMS {datetime.now(BRT).strftime('%d/%m')} ({'balanco forcado pelo gestor' if it.get('motivo_forcado') else 'robo'}, laudo #{it['laudo_id']}): contado {it['contado']:g}, Bling {float(it['bling']):g} na contagem, "
           f"erro {erro:+g}; Bling agora {antes:g} -> {fica:g}. Olhou lancamentos, pedidos, Full, NF de entrada, devolucoes WMS/ML: "
           + (achou or "nenhum registro explica a diferenca") + (f" (pistas: {pistas})" if pistas else "") + ".")
    corpo = {"produto": {"id": pid}, "deposito": {"id": int(dep)}, "operacao": "B", "quantidade": fica, "observacoes": obs[:250]}
    w = NA._bling_req(bs._post, "/estoques", json=corpo)
    if w.status_code not in (200, 201):
        res["msg"] = f"Bling recusou: HTTP {w.status_code} {w.text[:160]}" + (" (controle de lote: ajustar no Bling lote a lote)" if "lote" in w.text.lower() else "")
        _sessao(lambda c: c.execute("UPDATE inv_divergencia SET bling_msg=? WHERE id=?", (res["msg"][:400], it["did"])))
        return res
    depois = NA._saldo_no_deposito(bs, pid, dep)
    res["depois"] = depois
    res["ok"] = abs(depois - fica) < 1e-6
    res["msg"] = f"Bling {antes:g} -> {depois:g}" + ("" if res["ok"] else " (não ficou no valor pedido: confira no Bling)")
    agora = _agora()
    try:
        with db_session() as c:
            c.execute("UPDATE inv_divergencia SET status=?, valor=?, decidido_por='ROBO', decidido_em=?, bling_msg=? WHERE id=?",
                      ("substituida" if res["ok"] else "aberta", fica, agora, res["msg"][:400], it["did"]))
            if res["ok"]:   # 07/12: saldo guardado nas contagens = novo Bling (a conferência do WMS reabria a divergência com o velho)
                c.execute("UPDATE inv_scan SET bling=? WHERE COALESCE(descartado,0)=0 AND LTRIM(LOWER(sku_key),'0')=? AND bling IS NOT NULL",
                          (depois, str(it["sku"]).strip().lower().lstrip("0")))
    except Exception as e:
        res["msg"] += f" — ATENÇÃO: Bling já mudou mas não marquei a divergência #{it['did']} ({type(e).__name__}); marque na tela, NÃO rode de novo pra ela"
    return res


NUNCA_FORCAR = ("já teve balanço", "balanço do robô ficou pela metade", "divergência sem o Bling")


def balancar_tudo(fazer=False, so_sku=None, confiar=False, forcar=False, forcar_todos=False):
    """CLI --balancar [--fazer] [--confiar] [--sku X]: lista (ou aplica) o balanço nos laudos que não acharam nada.
    --confiar (Biel 07/12: "o último número é o final e já era"): entra também o veredito 'Recontar' sem registro nenhum —
    a última contagem vale, mesmo sem recontagem ou com as duas contagens diferentes. 'Recontar em unidades' (caixa x unidade)
    continua de fora."""
    cands = _sessao(_candidatos_balanco, confiar, padrao=[])
    if so_sku:
        cands = [x for x in cands if _key(x["sku"]) == _key(so_sku)]
    if forcar and so_sku:
        for x in cands:
            x["segurar"] = False
    if forcar_todos:
        # Biel 07/12 19:03: "balanço nesses itens agora" — a última contagem vale pra TUDO que tem motivo, segurado ou não.
        # Só não entra o que dobraria (já teve balanço depois da contagem / ficou pela metade) e o que não tem Bling da contagem.
        for x in cands:
            if x["motivo"] and not any(x["motivo"].startswith(n) for n in NUNCA_FORCAR):
                x["motivo_forcado"] = x["motivo"]
                x["motivo"] = None
            x["segurar"] = False
    entram = [x for x in cands if not x["motivo"] and not x.get("segurar")]
    seguros = [x for x in cands if not x["motivo"] and x.get("segurar")]
    ficam = [x for x in cands if x["motivo"]]
    nf = sum(1 for x in cands if x.get("na_fila"))
    print(f"\n{'APLICANDO' if fazer else 'SIMULAÇÃO (nada escrito)'}: balanço {'FORÇADO (tudo pela última contagem)' if forcar_todos else 'automático'} — {len(entram)} entram, {len(seguros)} segurados (tiram mais de {BALANCO_MAX:g} do Bling), {len(ficam)} ficam de fora"
          + (f" ({nf} ainda com laudo novo na fila do lote: rode de novo quando o lote acabar)" if nf else "") + "\n", flush=True)
    feitos, erros = 0, 0
    for it in entram:
        if not fazer:   # simulação não consulta o Bling (lento, e o número de agora só importa na hora de aplicar)
            print(f"  [  ok  ] #{it['did']:<5} {it['sku']:<16} {it['nome'][:40]:<40} contado {it['contado']:g} / Bling na contagem {float(it['bling']):g} / erro {it['erro']:+g}", flush=True)
            continue
        try:
            r = _balancar(it, fazer)
        except Exception as e:
            r = {"ok": False, "msg": f"{type(e).__name__}: {e}"[:160], "antes": None, "fica": None}
        tag = "FEITO " if (fazer and r["ok"]) else ("  ok  " if r["ok"] else " NÃO  ")
        feitos += 1 if (fazer and r["ok"]) else 0
        erros += 0 if r["ok"] else 1
        print(f"  [{tag}] #{it['did']:<5} {it['sku']:<16} {it['nome'][:40]:<40} contado {it['contado']:g} / Bling na contagem {float(it['bling']):g}"
              + (f" / agora {r['antes']:g} -> fica {r['fica']:g}" if r.get("antes") is not None else "") + f"   {r['msg']}", flush=True)
    if seguros:
        print(f"\nSEGURADOS — a contagem tira mais de {BALANCO_MAX:g} do Bling, o robô NÃO mexe; decidam vocês ({len(seguros)}):")
        for it in sorted(seguros, key=lambda x: -abs(x["erro"] or 0)):
            print(f"\n  #{it['did']:<5} {it['sku']:<16} {it['nome'][:50]}   contado {it['contado']:g} / Bling na contagem {float(it['bling']):g} / diferença {it['erro']:+g}")
            _mostrar_historico(it)
        print(f"\n  Para aplicar um deles mesmo assim: venv/bin/python investigar_routes.py --balancar --fazer --sku <SKU> --forcar" + (" --confiar" if confiar else ""))
    if ficam:
        print(f"\nFicam de fora ({len(ficam)}):")
        for it in ficam:
            dif = f"contado {it['contado']:g} / Bling {float(it['bling']):g} / dif {it['erro']:+g}" if it.get("erro") is not None else ""
            print(f"  #{it['did']:<5} {it['sku']:<16} {it['nome'][:44]:<44} {dif}")
            print(f"         -> {it['motivo']}")
    print()
    if fazer:
        print(f"Balanços feitos no Bling: {feitos}" + (f" · não deu em {erros}" if erros else "") + ". As divergências ficaram 'substituída' (decidido por ROBO).")
    else:
        print(f"Para aplicar de verdade: venv/bin/python investigar_routes.py --balancar --fazer" + (" --confiar" if confiar else "") + (f" --sku {so_sku}" if so_sku else ""))
    return feitos


def pendentes(confiar=True):
    """CLI --pendentes: relatório pro gerente de estoque do que o robô NÃO balanceou sozinho, agrupado pelo que tem que ser
    feito, em português claro. Grava um .txt em downloads/investigar."""
    cands = _sessao(_candidatos_balanco, confiar, padrao=[])
    grupos = {"corrigir": [], "olhar": [], "segurado": [], "unidade": [], "fila": [], "outros": []}
    ACAO_TXT = {"corrigir": "CORRIGIR NA ORIGEM (tem causa concreta: nota, pedido, devolução)",
                "olhar": "OLHAR O REGISTRO ANTES DE MEXER (o Bling tem lançamento que o galpão não conhece)",
                "segurado": f"CONTAGEM TIRA MAIS DE {BALANCO_MAX:g} DO BLING (o robô não achou nada, mas é muita coisa: conferir a prateleira e decidir)",
                "unidade": "RECONTAR EM UNIDADES (parece que contaram caixa/pacote)",
                "fila": "AINDA SEM LAUDO (o robô não terminou de investigar)",
                "outros": "OUTROS"}
    for it in cands:
        if not it["motivo"] and not it.get("segurar"):
            continue   # vai no balanço automático
        tipos = {t for t, _, _ in it.get("achados") or []}
        acao = (it.get("veredito_acao") or "")
        if it.get("segurar"):
            g = "segurado"
        elif "sem laudo" in (it["motivo"] or "") or "laudo antigo" in (it["motivo"] or "") or "contaram de novo" in (it["motivo"] or ""):
            g = "fila"
        elif "Recontar em unidades" in (it["motivo"] or "") or "UNIDADE_ERRADA" in tipos:
            g = "unidade"
        elif tipos & (CAUSAS_CONCRETAS | {"DEVOLUCAO_NAO_CONFERIDA"}) or "Corrigir na origem" in (it["motivo"] or ""):
            g = "corrigir"
        elif tipos - BALANCO_PERMITIDOS:
            g = "olhar"
        else:
            g = "outros"
        grupos[g].append(it)
    linhas = [f"DIVERGÊNCIAS DO INVENTÁRIO QUE O ROBÔ NÃO FECHOU SOZINHO — {datetime.now(BRT).strftime('%d/%m/%Y %H:%M')}", ""]
    xl_linhas = []
    for g in ("corrigir", "olhar", "segurado", "unidade", "fila", "outros"):
        lst = grupos[g]
        if not lst:
            continue
        linhas += [f"=== {ACAO_TXT[g]} — {len(lst)} produto(s)", ""]
        for it in sorted(lst, key=lambda x: -abs(x.get("erro") or 0)):
            dif = f"contado {it['contado']:g} × Bling {float(it['bling']):g} = {it['erro']:+g}" if it.get("erro") is not None else "sem Bling da contagem"
            linhas.append(f"- {it['nome'][:60]}  [{it['sku']}]  {dif}")
            exp = _explica(it.get("achados") or [])
            if exp:
                linhas.append(f"    o que o robô achou: {exp}")
            dets = [txt for t, q, txt in it.get("achados") or []
                    if t in CAUSAS_CONCRETAS or t in ("DEVOLUCAO_NAO_CONFERIDA", "BAIXA_SEM_EXPEDICAO", "TRANSFERENCIA", "LANCAMENTO_MANUAL", "ESTORNO_APOS_BALANCO", "UNIDADE_ERRADA", "ENTRADA_SEM_CONFERENCIA")]
            for txt in dets:
                linhas.append(f"    · {txt[:140]}")
            xl_linhas.append({"grupo": g, "grupo_txt": ACAO_TXT[g].split(" (")[0].capitalize(), "nome": it["nome"], "sku": it["sku"], "contado": it["contado"],
                              "bling": float(it["bling"]) if it.get("bling") is not None else None, "dif": it.get("erro") or 0.0, "achou": exp,
                              "detalhes": dets, "robo": it.get("veredito") or ""})
            if it.get("veredito"):
                linhas.append(f"    robô diz: {it['veredito']}")
            linhas.append("")
    txt = "\n".join(linhas)
    print(txt)
    pasta = os.path.join(BASE_DIR, "downloads", "investigar")
    os.makedirs(pasta, exist_ok=True)
    arq = os.path.join(pasta, f"pendentes_{datetime.now(BRT).strftime('%Y%m%d_%H%M')}.txt")
    with open(arq, "w", encoding="utf-8") as f:
        f.write(txt)
    print(f"\nArquivo pro gerente: {arq}")
    try:   # Biel 07/12: "monta um excel" — mesma coisa em planilha (abas Resumo / Ações / Produtos)
        import pendentes_xlsx
        xl = os.path.join(pasta, f"Divergencias pendentes {datetime.now(BRT).strftime('%d-%m-%Y %H%M')}.xlsx")
        pendentes_xlsx.gerar(xl_linhas, xl)
        print(f"Planilha: {xl}")
    except ImportError as e:
        print(f"(sem planilha: falta a biblioteca openpyxl — venv/bin/pip install openpyxl — {e})")
    except Exception as e:
        print(f"(planilha não saiu: {type(e).__name__}: {e})")


# ─────────────────────────── não contados: zerar no Bling (Biel 08/12) ───────────────────────────
# "esses produtos que faltam ainda, precisa zerar o estoque deles porque não encontramos. Se tinha 10 no Bling não zera,
#  de resto taca pau": tudo que o inventário geral lista como 'falta contar' (saldo no Bling, ninguém bipou) com saldo de
#  AGORA no Bling até INV_ZERAR_MAX (10) vira balanço 0 com justificativa; acima disso fica numa lista pra conferir.
ZERAR_MAX = float(os.environ.get("INV_ZERAR_MAX", "10") or 10)


def zerar_nao_contados(fazer=False, maximo=None, so_sku=None):
    import naoachado_routes as NA
    maximo = ZERAR_MAX if maximo is None else float(maximo)
    with db_session() as c:
        g = c.execute("SELECT * FROM inv_geral WHERE status IN ('contando','buscando','procurando') ORDER BY id DESC LIMIT 1").fetchone()
        if not g:
            print("Não tem inventário geral aberto.")
            return 0
        gid = int(g["id"])
        rows = [dict(r) for r in c.execute("SELECT sku_key, sku, nome, status, bling FROM inv_geral_sku WHERE geral_id=? AND status='nao_contado' ORDER BY nome", (gid,)).fetchall()]
        kits = set()
        if rows:
            for r in c.execute("SELECT codigo, sku FROM inv_scan_cod WHERE kit=1").fetchall():
                for v in (r["codigo"], r["sku"]):
                    if v:
                        kits.add(str(v).strip().lower().lstrip("0"))
    if so_sku:
        rows = [r for r in rows if _key(r["sku"]) == _key(so_sku)]
    print(f"\n{'APLICANDO' if fazer else 'SIMULAÇÃO (nada escrito)'}: zerar não contados do inventário geral #{gid} — {len(rows)} produto(s) sem contagem, limite {maximo:g}\n", flush=True)
    dia = datetime.now(BRT).strftime("%Y-%m-%d")
    zerados, segurados, ja_zero, erros = [], [], [], []
    bs = None
    dep = None
    for r in rows:
        kz = str(r["sku_key"]).strip().lower().lstrip("0")
        nome = (r["nome"] or r["sku"])[:46]
        if kz in kits:
            print(f"  [ kit  ] {r['sku']:<16} {nome:<46} é kit/estrutura: não se zera (os componentes é que contam)")
            continue
        try:
            if bs is None:
                bs = _bling()
                dep = NA._deposito()
            pid = NA._produto_id(bs, r["sku"])
            saldo = NA._saldo_no_deposito(bs, pid, dep)
        except Exception as e:
            erros.append(r)
            print(f"  [ erro ] {r['sku']:<16} {nome:<46} Bling: {type(e).__name__}: {str(e)[:80]}")
            continue
        if saldo <= 0:
            ja_zero.append(r)
            print(f"  [ zero ] {r['sku']:<16} {nome:<46} Bling já está em {saldo:g}: só registra contagem 0")
        elif saldo > maximo:
            segurados.append((r, saldo))
            print(f"  [SEGURA] {r['sku']:<16} {nome:<46} Bling {saldo:g} > {maximo:g}: conferir a prateleira antes de zerar")
            continue
        else:
            zerados.append((r, saldo))
            print(f"  [{'FEITO ' if fazer else ' zera '}] {r['sku']:<16} {nome:<46} Bling {saldo:g} -> 0", flush=True)
        if not fazer:
            continue
        uid = f"zerado-{dia}-{kz}"
        try:
            if saldo > 0:
                obs = (f"Inventario WMS {datetime.now(BRT).strftime('%d/%m')}: produto nao encontrado no galpao (ninguem bipou no inventario geral); "
                       f"Bling tinha {saldo:g}, zerado pelo gestor (limite {maximo:g}).")[:250]
                w = NA._bling_req(bs._post, "/estoques", json={"produto": {"id": pid}, "deposito": {"id": int(dep)}, "operacao": "B", "quantidade": 0, "observacoes": obs})
                if w.status_code not in (200, 201):
                    erros.append(r)
                    print(f"      Bling recusou: HTTP {w.status_code} {w.text[:120]}")
                    continue
            with db_session() as c:
                c.execute("INSERT INTO inv_scan (dia, sku, sku_key, nome, qtd, bling, bate, por, em, rodada, sem_etq, uid) VALUES (?,?,?,?,0,0,1,'ROBO',?,1,0,?) ON CONFLICT (uid) DO NOTHING",
                          (dia, r["sku"], r["sku_key"], r["nome"], _agora(), uid))
                c.execute("UPDATE inv_geral_sku SET status='ok', contado=0, bling=0, separados=0, msg=?, por='ROBO', em=? WHERE geral_id=? AND sku_key=?",
                          (f"zerado: não encontrado (Bling tinha {saldo:g})", _agora(), gid, r["sku_key"]))
        except Exception as e:
            erros.append(r)
            print(f"      ATENÇÃO: Bling zerado mas não gravei no WMS ({type(e).__name__}: {e}); conte 0 na tela")
    print()
    if segurados:
        print(f"SEGURADOS (Bling acima de {maximo:g}, conferir a prateleira) — {len(segurados)}:")
        for r, saldo in sorted(segurados, key=lambda x: -x[1]):
            print(f"  {r['sku']:<16} {(r['nome'] or '')[:60]:<60} Bling {saldo:g}")
        print(f"  Para zerar um deles mesmo assim: venv/bin/python investigar_routes.py --zerar-nao-contados --fazer --sku <SKU> --max 999999")
    print(f"\n{'Zerados no Bling' if fazer else 'Entrariam'}: {len(zerados)} · já estavam em zero: {len(ja_zero)} · segurados: {len(segurados)}" + (f" · erros: {len(erros)}" if erros else ""))
    if not fazer:
        print("Para aplicar: venv/bin/python investigar_routes.py --zerar-nao-contados --fazer")
    return len(zerados)


# ─────────────────────────── acertar um produto na mão (Biel 09/12: "ajusta o estoque desses produtos") ───────────────────────────
def _achar_produto(c, termo):
    """SKU exato ou pedaço do nome -> [(sku, nome)]. Pelo SKU retorna 1; pelo nome pode retornar vários (aí o CLI pede pra escolher)."""
    t = str(termo or "").strip()
    kz = _key(t).lstrip("0")
    achou = {}
    ki = t.lower().lstrip("0")          # 11/12: chave do inventário (minúsculo, COM traço/parêntese): HU506-1A não achava
    for sql, arg in (("SELECT sku, nome FROM produtos WHERE UPPER(sku)=UPPER(?)", t),
                     ("SELECT sku, nome FROM inv_scan WHERE LTRIM(LOWER(sku_key),'0')=? AND nome IS NOT NULL ORDER BY id DESC", ki),
                     ("SELECT sku, nome FROM inv_geral_sku WHERE LTRIM(LOWER(sku_key),'0')=? ORDER BY geral_id DESC", ki),
                     ("SELECT sku_key AS sku, nome FROM mapa_produto_cache WHERE LTRIM(sku_key,'0')=?", kz),
                     ("SELECT sku, nome FROM inv_geral_sku WHERE LTRIM(sku_key,'0')=? ORDER BY geral_id DESC", kz),
                     ("SELECT sku, nome FROM inv_scan WHERE LTRIM(sku_key,'0')=? ORDER BY id DESC", kz)):
        try:
            for r in c.execute(sql, (arg,)).fetchall():
                if r["sku"]:
                    achou.setdefault(_key(r["sku"]), (r["sku"], r["nome"]))
                    break
        except Exception:
            pass
        if achou:
            return list(achou.values())
    if re.fullmatch(r"[A-Za-z0-9().\-]{4,}", t):     # parece SKU e o WMS não conhece: pergunta pro Bling
        try:
            _pid, det = _produto(_bling(), t)
            return [(str(det.get("codigo") or t), det.get("nome") or t)]
        except Exception:
            pass
    like = "%" + "%".join(t.lower().split()) + "%"
    for sql in ("SELECT sku, nome FROM produtos WHERE LOWER(nome) LIKE ?",
                "SELECT sku, nome FROM inv_geral_sku WHERE LOWER(nome) LIKE ?",
                "SELECT sku_key AS sku, nome FROM mapa_produto_cache WHERE LOWER(nome) LIKE ?"):
        try:
            for r in c.execute(sql, (like,)).fetchall():
                if r["sku"] and r["nome"]:
                    achou.setdefault(_key(r["sku"]), (r["sku"], r["nome"]))
        except Exception:
            pass
    return list(achou.values())


def acertar(termo, qtd, motivo="", fazer=False):
    """CLI --acertar <SKU ou nome> <QTD> [--motivo "..."] [--fazer]: põe o Local do Bling em QTD (balanço com justificativa),
    registra contagem no WMS pra bater, e fecha divergência aberta do produto."""
    import naoachado_routes as NA
    qtd = float(qtd)
    with db_session() as c:
        opcoes = _achar_produto(c, termo)
    if not opcoes:
        print(f"Não achei produto por '{termo}'. Passe o SKU.")
        return False
    if len(opcoes) > 1:
        print(f"'{termo}' bate com {len(opcoes)} produtos; passe o SKU de um deles:")
        for sku, nome in opcoes[:15]:
            print(f"  {sku:<16} {nome}")
        return False
    sku, nome = opcoes[0]
    bs = _bling()
    dep = NA._deposito()
    pid = NA._produto_id(bs, sku)
    antes = NA._saldo_no_deposito(bs, pid, dep)
    print(f"{nome} [{sku}]: Bling (Local) agora {antes:g} -> {qtd:g}" + ("" if fazer else "   (simulação: use --fazer)"))
    if not fazer:
        return True
    if abs(antes - qtd) > 1e-6:
        obs = (f"Acerto de estoque {datetime.now(BRT).strftime('%d/%m')} pelo WMS: {antes:g} -> {qtd:g}. " + (motivo or "Contagem fisica confirmada pelo galpao."))[:250]
        w = NA._bling_req(bs._post, "/estoques", json={"produto": {"id": pid}, "deposito": {"id": int(dep)}, "operacao": "B", "quantidade": qtd, "observacoes": obs})
        if w.status_code not in (200, 201):
            print(f"Bling recusou: HTTP {w.status_code} {w.text[:200]}")
            return False
        depois = NA._saldo_no_deposito(bs, pid, dep)
        print(f"Bling: {antes:g} -> {depois:g}")
    # 11/12: a chave do inventário (tarefas_routes) é o SKU minúsculo COM traço/parêntese ("hu500-d5n(4)"); _key daqui tira tudo
    # ("HU500D5N4") e o acerto de SKU com traço só mexia no Bling, não achava contagem/divergência/recontagem.
    kk = str(sku).strip()[:64].lower()
    kz = kk.lstrip("0")
    dia = datetime.now(BRT).strftime("%Y-%m-%d")
    uid = f"acerto-{dia}-{_key(sku).lstrip('0')}-{int(qtd)}"
    with db_session() as c:
        g = c.execute("SELECT id FROM inv_geral WHERE status IN ('contando','buscando','procurando') ORDER BY id DESC LIMIT 1").fetchone()
        # 11/12: o acerto VALE SOZINHO — anula toda contagem do inventário (desde o começo do último inventário geral, aberto ou
        # não) e grava uma linha com a quantidade. Antes só olhava as bipagens de hoje com o geral fechado e as de dias
        # anteriores continuavam somando (HU500-D5N(2): acerto 50 + contagem de 07/12 94 = 144).
        ug = c.execute("SELECT criado_em FROM inv_geral ORDER BY id DESC LIMIT 1").fetchone()
        desde = datetime.fromtimestamp(int(ug["criado_em"]), BRT).strftime("%Y-%m-%d") if ug and ug["criado_em"] else dia[:8] + "01"
        desde = min(desde, dia[:8] + "01")
        c.execute("UPDATE inv_scan SET descartado=1 WHERE dia>=? AND COALESCE(descartado,0)=0 AND LTRIM(LOWER(sku_key),'0')=?", (desde, kz))
        c.execute("INSERT INTO inv_scan (dia, sku, sku_key, nome, qtd, bling, bate, por, em, rodada, sem_etq, uid) VALUES (?,?,?,?,?,?,1,'AJUSTE',?,1,0,?) ON CONFLICT (uid) DO NOTHING",
                  (dia, sku, kk, nome, qtd, qtd, _agora(), f"{uid}-{time.time_ns()}"))
        c.execute("UPDATE inv_scan SET bling=?, bate=1 WHERE dia>=? AND LTRIM(LOWER(sku_key),'0')=? AND COALESCE(descartado,0)=0", (qtd, dia[:4] + "-01-01", kz))
        c.execute("UPDATE inv_divergencia SET status='resolvida', decidido_por='gestor', decidido_em=?, valor=?, bling_msg=? WHERE status='aberta' AND LTRIM(LOWER(sku_key),'0')=?",
                  (_agora(), qtd, f"Acerto manual: Bling {antes:g} -> {qtd:g}. {motivo}"[:400], kz))
        c.execute("UPDATE inv_recontar SET status='cancelada', terminou_em=? WHERE status IN ('pendente','recontando') AND LTRIM(LOWER(sku_key),'0')=?", (_agora(), kz))
        if g:
            c.execute("UPDATE inv_geral_sku SET status='ok', contado=?, bling=?, msg=?, em=? WHERE geral_id=? AND LTRIM(LOWER(sku_key),'0')=?",
                      (qtd, qtd, f"acerto manual: {antes:g} -> {qtd:g}", _agora(), g["id"], kz))
    print(f"WMS: contagem ajustada pra {qtd:g}, divergência/recontagem fechadas.")
    return True


def _resumo_conferido(lanc_jan, saidas, remessas, ent, fora, na_jan, fontes, jan_ini=0, desde=None):
    """Tudo que o robô LEU na janela, fonte por fonte, com quantidade (zero aparece como zero) e uma linha do tempo única.
    Entra no laudo pro operador ver que ele olhou nota de entrada, Full, devolução, pedido, lançamento — não só o que virou achado."""
    def hm(ts):
        return datetime.fromtimestamp(int(ts), BRT).strftime("%d/%m %H:%M") if ts else "?"
    linha, fts = [], []

    def antes(ts):
        return bool(ts) and ts <= jan_ini

    # Bling: lançamentos (sem balanço) — entradas e saídas
    e_ = sum(float(x.get("entrada") or 0) for t, x in lanc_jan if not antes(t))
    s_ = sum(float(x.get("saida") or 0) for t, x in lanc_jan if not antes(t))
    tipos = {}
    for t, x in lanc_jan:
        if antes(t):
            continue
        o = x.get("origem") or {}
        tp = "manual" if _eh_manual(x) else str(o.get("tipo") or "?").lower()
        tipos[tp] = tipos.get(tp, 0) + 1
        q = float(x.get("entrada") or 0) - float(x.get("saida") or 0)
        linha.append({"ts": t, "em": hm(t), "fonte": "bling", "o_que": (tp + (f" {o.get('numero')}" if o.get("numero") and tp != "manual" else "")
                                                                        + ((" " + x["usuario"]) if x.get("usuario") else "")).strip(),
                      "qtd": q, "obs": (x.get("obs") or "")[:60]})
    for t, x in lanc_jan:
        if antes(t):
            o = x.get("origem") or {}
            tp = "manual" if _eh_manual(x) else str(o.get("tipo") or "?").lower()
            linha.append({"ts": t, "em": hm(t), "fonte": "bling", "antes": True, "qtd": float(x.get("entrada") or 0) - float(x.get("saida") or 0),
                          "o_que": (tp + (f" {o.get('numero')}" if o.get("numero") and tp != "manual" else "") + ((" " + x["usuario"]) if x.get("usuario") else "")).strip(),
                          "obs": (x.get("obs") or "")[:60]})
    n_ant = sum(1 for t, _ in lanc_jan if antes(t))
    fts.append({"fonte": "Lançamentos do Bling", "n": len(lanc_jan) - n_ant, "antes": n_ant, "entrou": e_, "saiu": s_,
                "detalhe": ", ".join(f"{v} {k}" for k, v in sorted(tipos.items(), key=lambda kv: -kv[1])) or None})

    # WMS: pedidos expedidos
    ped_t = [p for p in saidas.get("pedidos") or [] if na_jan(_ts(p.get("em"))) or antes(_ts(p.get("em")))]
    full_ped = [p for p in ped_t if str(p.get("logistica") or "").lower() == "fulfillment"]
    galp_t = [p for p in ped_t if p not in full_ped]
    galp = [p for p in galp_t if not antes(_ts(p.get("em")))]
    for p in galp_t:
        t = _ts(p.get("em"))
        linha.append({"ts": t, "em": hm(t), "fonte": "wms_pedido", "antes": antes(t), "o_que": f"pedido {p.get('origem')} {p.get('pedido')}" + (f" (PV {p['pv']})" if p.get("pv") else ""),
                      "qtd": -float(p.get("qtd") or 0)})
    fts.append({"fonte": "Pedidos expedidos (WMS)", "n": len(galp), "antes": len(galp_t) - len(galp), "saiu": sum(float(p.get("qtd") or 0) for p in galp),
                "detalhe": (f"{len(full_ped)} do Full (não saem do galpão)" if full_ped else None)})

    # WMS: remessas Full
    rem_t = [r for r in remessas or [] if na_jan(r.get("ts")) or antes(r.get("ts"))]
    rem = [r for r in rem_t if not antes(r.get("ts"))]
    for r in rem_t:
        linha.append({"ts": r.get("ts"), "em": hm(r.get("ts")), "fonte": "wms_full", "antes": antes(r.get("ts")),
                      "o_que": f"remessa Full #{r['remessa']} {r.get('nome') or ''} ({r.get('status')})".strip(), "qtd": -float(r.get("unid") or 0)})
    rf = fontes.get("remessas_full") or {}
    fts.append({"fonte": "Remessas Full (WMS)", "n": len(rem), "antes": len(rem_t) - len(rem), "saiu": sum(float(r.get("unid") or 0) for r in rem),
                "detalhe": (f"{len(rf.get('sem_saida_no_bling') or [])} sem NF de saída no Bling" if rf.get("sem_saida_no_bling") else
                            ("todas com saída no Bling" if rem else None))})

    # WMS: notas de entrada (Recebimento)
    rec_t = [r for r in ent.get("recebimento") or [] if na_jan(r.get("ts")) or antes(r.get("ts"))]
    rec = [r for r in rec_t if not antes(r.get("ts"))]
    for r in rec_t:
        linha.append({"ts": r.get("ts"), "em": hm(r.get("ts")), "fonte": "wms_nf_entrada", "antes": antes(r.get("ts")),
                      "o_que": f"NF {r['nf']} {r.get('fornecedor') or ''} (NF {r['qtd_nf']:g}, conferido {r['conferida']:g}, {r.get('status')})".strip(),
                      "qtd": float(r.get("conferida") or 0)})
    fts.append({"fonte": "Notas de entrada (Recebimento)", "n": len(rec), "antes": len(rec_t) - len(rec), "entrou": sum(float(r.get("conferida") or 0) for r in rec),
                "detalhe": (f"{sum(1 for r in rec if not r['entrada_feita'])} ainda sem entrada no Bling" if any(not r["entrada_feita"] for r in rec) else None)})

    # WMS: devoluções
    dev_t = [d for d in ent.get("devolucoes") or [] if na_jan(d.get("ts")) or antes(d.get("ts"))]
    dev = [d for d in dev_t if not antes(d.get("ts"))]
    for d in dev_t:
        st = f"{d.get('status')}" + (", bipada" if d.get("bipado") else ", não conferida") + (", sem NF" if d.get("sem_nf") else f", NF {d.get('nf')}")
        linha.append({"ts": d.get("ts"), "em": hm(d.get("ts")), "fonte": "wms_devolucao", "antes": antes(d.get("ts")),
                      "o_que": f"devolução #{d['id']} venda {d.get('venda')} {d.get('loja') or ''} ({st})".strip(),
                      "qtd": float(d.get("qtd") or 0) if d.get("bipado") else 0.0})
    fts.append({"fonte": "Devoluções (WMS)", "n": len(dev), "antes": len(dev_t) - len(dev), "entrou": sum(float(d.get("qtd") or 0) for d in dev if d.get("bipado")),
                "detalhe": ", ".join(x for x in (
                    f"{sum(1 for d in dev if d.get('bipado'))} conferida(s)" if dev else "",
                    f"{sum(1 for d in dev if d.get('bipado') and d.get('sem_nf'))} sem NF" if any(d.get("bipado") and d.get("sem_nf") for d in dev) else "",
                    f"{sum(1 for d in dev if not d.get('bipado'))} não conferida(s)" if any(not d.get("bipado") for d in dev) else "") if x) or None})

    # ML: devoluções/reclamações que o WMS não tem
    ml_sem = fontes.get("devolucoes_ml_sem_registro") or []
    ml_nc = fontes.get("devolucoes_nao_conferidas") or []
    fts.append({"fonte": "Devoluções no Mercado Livre", "n": len(ml_sem),
                "detalhe": ("nenhuma fora do WMS" if not ml_sem else f"{len(ml_sem)} sem registro no WMS")
                           + (f"; {len(ml_nc)} que o ML diz que chegou e ninguém conferiu" if ml_nc else "")})
    for d in ml_sem:
        t = _ts(d.get("em")) if d.get("em") else None
        linha.append({"ts": t, "em": hm(t), "fonte": "ml_devolucao", "o_que": f"devolução no ML venda {d.get('venda') or d.get('order')} sem registro no WMS", "qtd": 0.0})

    # WMS: não achado
    na_t = [x for x in ent.get("nao_achado") or [] if na_jan(x.get("ts")) or antes(x.get("ts"))]
    na = [x for x in na_t if not antes(x.get("ts"))]
    for x in na_t:
        linha.append({"ts": x.get("ts"), "em": hm(x.get("ts")), "fonte": "wms_nao_achado", "antes": antes(x.get("ts")),
                      "o_que": f"não achado {x.get('por')} pedido {x.get('pedido')} ({x.get('status')})", "qtd": -float(x.get("qtd") or 0)})
    fts.append({"fonte": "Relatos de 'não achei' (WMS)", "n": len(na), "antes": len(na_t) - len(na), "saiu": sum(float(x.get("qtd") or 0) for x in na), "detalhe": None})

    mlf = fontes.get("ml") or {}
    if mlf:
        fl = mlf.get("full")
        try:
            tot = sum(float((v or {}).get("total") or 0) for v in fl.values()) if isinstance(fl, dict) else float(fl or 0)
            det = f"saldo no Full agora {tot:g}" if fl is not None else None
        except Exception:
            det = None
        fts.append({"fonte": "Depósito Full (API do ML)", "n": int(mlf.get("operacoes_n") or 0), "detalhe": det or mlf.get("erro")})

    linha = sorted((l for l in linha if l.get("ts")), key=lambda l: l["ts"])
    return {"fontes": fts, "linha_do_tempo": linha[-150:], "linha_n": len(linha), "antes_n": sum(1 for l in linha if l.get("antes")),
            "leu_desde": desde.strftime("%d/%m/%Y") if desde else None, "balanco_em": _dia(jan_ini) if jan_ini else None,
            "fora_da_janela": {k: v for k, v in (fora or {}).items() if v}}


def _sugestao(achados, real_full, full_neg):
    """O que fazer, na ordem: primeiro o que corrige o galpão (Local), por último o Full (separado)."""
    s = []
    tipos = {a["tipo"] for a in achados}
    corrige_na_origem = False
    if "UNIDADE_ERRADA" in tipos:
        s.append("Reconte em UNIDADES (parece caixa x unidade) antes de qualquer ajuste.")
    if "REMESSA_FULL_SEM_NF" in tipos:
        s.append("Emitir a NF de remessa pro Full das remessas listadas (o Local baixa sozinho).")
        corrige_na_origem = True
    if "DEVOLUCAO_ML_SEM_REGISTRO" in tipos:
        s.append("Devolução do ML que o WMS não tinha: o robô registra; o galpão confere na prancheta e aí sai a NF de devolução.")
        corrige_na_origem = True
    if "DEVOLUCAO_SEM_NF" in tipos:
        corrigida = any(a["tipo"] == "DEVOLUCAO_SEM_NF" and a.get("corrigido") for a in achados)
        s.append("NF de devolução gerada pelo robô: confira no Bling e deixe a divergência fechar sozinha na próxima conferência." if corrigida
                 else "Gerar a NF de devolução no Bling pela tela Devoluções (o estoque volta sozinho).")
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
    if "ESTORNO_APOS_BALANCO" in tipos:
        s.append("Estorno de pedido depois do balanço devolveu unidades que não existem: 'Ajustar no Bling' tira essas unidades (depois de recontar, se as contagens não bateram).")
    if "ENTRADA_DUPLICADA" in tipos:
        s.append("Nota entrou em dobro: estornar a entrada repetida no Bling (ou 'Ajustar no Bling' só para essas unidades).")
    if "PEDIDO_CANCELADO_COM_BAIXA" in tipos:
        s.append("Pedido cancelado que baixou o Bling: estornar a saída desses pedidos no Bling.")
        corrige_na_origem = True
    if "RECEBIMENTO_A_MENOS" in tipos:
        s.append("Nota entrou inteira e chegou menos: acertar a entrada no Bling e cobrar o fornecedor.")
    if "TRANSFERENCIA" in tipos:
        s.append("Transferências pra outro depósito: se o produto está na prateleira, transferir de volta pro Local.")
    if "LANCAMENTO_MANUAL" in tipos:
        s.append("Perguntar a quem fez os lançamentos manuais listados o que foi.")
    if "BALANCO" in tipos:
        s.append("Olhar os balanços manuais listados: quem fez e por quê.")
    if any(a["tipo"] == "SEM_EXPLICACAO" and a.get("bate_pista") for a in achados):
        s.append("A sobra bate com a pista do Bling negativo: 'Ajustar no Bling'.")
    elif "SEM_EXPLICACAO" in tipos:
        s.append("O que sobrou sem explicação: Recontar; se confirmar, 'Ajustar no Bling'.")
    if corrige_na_origem:
        s.append("ATENÇÃO: se corrigir pela origem (nota, entrada, 'Achei', saída do pedido), essas unidades já entram no Bling por lá — "
                 "não use 'Ajustar no Bling' para elas também, senão conta duas vezes. Depois, 'Manter o Bling' ou Recontar.")
    if "LOTES_X_SALDO" in tipos:
        s.append("Lotes: baixas sem lote deixam o FEFO errado (não muda a quantidade total).")
    if "FULL_NEGATIVO" in tipos and real_full is not None:
        s.append(f"Full (separado do galpão): balanço do depósito FULL do Bling para {real_full:g}, que é o estoque real no Mercado Livre. Não mexe no Local.")
    return s


# ─────────────────────────── varredura só de DEVOLUÇÕES (Biel 07/12: "foca em buscar devolução, o resto é balanço") ───────────────────────────
NAO_PRATELEIRA = ("cancelada", "esperada", "armazem_ml", "assistencia")
NUNCA_CHEGOU = ("not_delivered", "cancelled", "failed", "returned_to_sender", "lost", "stolen")


def varrer_devolucoes(corrigir=True, so_sku=None):
    """Passa em TODAS as divergências abertas olhando só devolução (rápido: sem histórico do Bling, sem Full):
      - devolução do ML que voltou pro galpão e o WMS não registrou -> registra
      - devolução conferida (bipada), produto bom, sem NF -> gera a NF de devolução
      - devolução registrada e não conferida -> status do envio no ML (chegou / não chegou)
    -> lista [{sku, nome, dif, ml_sem_registro, sem_nf, nao_conferidas, acoes}] só dos produtos com alguma devolução pendente."""
    ml = _ml()
    desde = int(_desde().timestamp())
    with db_session() as c:
        q = "SELECT id, sku, nome, contado, bling, separados FROM inv_divergencia WHERE status='aberta'"
        divs = [dict(r) for r in c.execute(q).fetchall()]
    if so_sku:
        divs = [d for d in divs if _kz(d["sku"]) == _kz(so_sku)]
    if ml:
        print("  montando o mapa das devoluções do ML (abre cada pedido com reclamação; da 2ª vez em diante é rápido)…", flush=True)
        _mapa, _ok = _ml_mapa_devolucoes(ml, esperar=True)
        print(f"  mapa pronto: {sum(len(v) for v in _mapa.values())} item(ns) devolvido(s)/reclamado(s) em {len(_mapa)} SKU(s)", flush=True)
    out = []
    for i, d in enumerate(divs, 1):
        sku = d["sku"]
        dif = float(d["contado"] or 0) + float(d["separados"] or 0) - float(d["bling"] or 0) if d.get("bling") is not None else None
        saidas = _sessao(_wms_saidas, sku, desde, padrao={"pedidos": []})
        ent = _sessao(_wms_entradas, sku, desde, padrao={"devolucoes": [], "recebimento": [], "nao_achado": []})
        ml_sem, aviso = _devolucoes_ml(ml, sku, saidas["pedidos"], ent, esperar=True)
        cand = [x for x in ent["devolucoes"] if x["sem_nf"] and str(x.get("status") or "") not in NAO_PRATELEIRA
                and x.get("volta_estoque") in (None, 1, True, "1")]
        sem_nf = [x for x in cand if x.get("bipado")]
        nao_conf = [x for x in cand if not x.get("bipado")]
        for x in nao_conf:
            st = None
            while ml and x.get("claim"):
                try:
                    st = (_ml_retorno(ml, str(x["claim"])) or {}).get("status")
                    break
                except _CotaML:
                    _esperar_cota()
            x["envio_ml"] = st or x.get("ml_envio")
        if not (ml_sem or sem_nf or nao_conf):
            continue
        acoes = _corrigir_devolucoes(sku, ml_sem, sem_nf) if corrigir and (ml_sem or sem_nf) else []
        out.append({"sku": sku, "nome": d["nome"], "div": d["id"], "dif": dif, "aviso": aviso,
                    "ml_sem_registro": ml_sem, "sem_nf": sem_nf, "nao_conferidas": nao_conf, "acoes": acoes})
        print(f"  [{i}/{len(divs)}] {sku}: {len(ml_sem)} do ML fora do WMS, {len(sem_nf)} conferida(s) sem NF, {len(nao_conf)} não conferida(s)", flush=True)
    return out, len(divs)


def _mostrar_devolucoes(achou, total, corrigir):
    def q(lst):
        return sum(float(x.get("qtd") or 0) for x in lst)
    print("")
    print(f"DEVOLUÇÕES — {total} divergência(s) olhada(s), {len(achou)} com devolução pendente" + ("" if corrigir else " (só olhando, sem corrigir)"))
    print("=" * 100)
    nf_ok = reg_ok = 0
    para_op = []
    for a in sorted(achou, key=lambda x: -abs(x["dif"] or 0)):
        print(f"\n{str(a['nome'])[:60]}  (SKU {a['sku']}, diferença {a['dif']:+g})" if a["dif"] is not None else f"\n{a['nome']} (SKU {a['sku']})")
        for x in a["ml_sem_registro"]:
            print(f"   ML fora do WMS : venda {x['venda']} ({x['em']}, {x['qtd']:g} un.) — a caixa voltou e ninguém registrou"
                  + (" (pedido que o WMS nunca viu)" if x.get("fonte") == "ML" else ""))
        for x in a["sem_nf"]:
            print(f"   Sem NF         : devolução #{x['id']} venda {x['venda']} ({x['qtd']:g} un., conferida)")
        for x in a["nao_conferidas"]:
            st = str(x.get("envio_ml") or "")
            msg = ("o ML diz que CHEGOU: procurar a caixa e conferir" if st == "delivered" else
                   "o ML diz que NÃO CHEGOU: não está no galpão (fechar no WMS)" if st in NUNCA_CHEGOU else f"envio {st or '?'}")
            print(f"   Não conferida  : devolução #{x['id']} venda {x['venda']} ({x['qtd']:g} un.) — {msg}")
            if st == "delivered":
                para_op.append(f"{a['sku']} venda {x['venda']}: procurar a caixa e conferir na prancheta")
        for ac in a["acoes"]:
            print(f"   {'FEITO' if ac['ok'] else 'NÃO DEU'}: {ac['o_que']}" + (f" — NF {ac['nf']}" if ac.get("nf") else "")
                  + (f" — {ac['msg']}" if ac["msg"] and not ac["ok"] else ""))
            if ac["ok"]:
                nf_ok += ac["o_que"].startswith("gerar")
                reg_ok += ac["o_que"].startswith("registrar")
            else:
                para_op.append(f"{a['sku']} venda {ac.get('venda')}: {ac['msg']}")
        if a.get("aviso"):
            print(f"   aviso: {a['aviso']}")
    print("\n" + "=" * 100)
    print(f"Resumo: {sum(len(a['ml_sem_registro']) for a in achou)} devolução(ões) do ML fora do WMS ({q([x for a in achou for x in a['ml_sem_registro']]):g} un.) | "
          f"{sum(len(a['sem_nf']) for a in achou)} conferida(s) sem NF | {sum(len(a['nao_conferidas']) for a in achou)} não conferida(s)")
    if corrigir:
        print(f"O robô fez: {nf_ok} NF(s) de devolução gerada(s), {reg_ok} devolução(ões) registrada(s) no WMS.")
    if para_op:
        print("\nPARA O OPERADOR:")
        for x in para_op:
            print(f"  - {x}")
    print("\nO resto das divergências (sem devolução pendente) é balanço.")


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
    elif len(sys.argv) >= 3 and sys.argv[1] == "--lanc":   # mostra 3 lançamentos crus do Bling (ver os campos que ele manda)
        sys.path.insert(0, BASE_DIR)
        _bs = _bling()
        _pid, _det = _produto(_bs, sys.argv[2])
        _l = _lancamentos_bling(_pid, _deposito_local(), _desde(), bruto=True)
        print(f"{len(_l)} lançamento(s) de {_det.get('nome')}. Os 3 mais recentes, como o Bling manda:")
        print(json.dumps([x.get("_bruto") for x in _l[:3]], ensure_ascii=False, indent=1, default=str))
    elif len(sys.argv) >= 3 and sys.argv[1] == "--sku":    # investiga um SKU agora, sem fila (teste)
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        with db_session() as c:
            _kk = str(sys.argv[2]).strip().lower().lstrip("0")
            _div_cli = c.execute("SELECT id, contado, bling FROM inv_divergencia WHERE LTRIM(LOWER(sku),'0')=? AND status IN ('aberta','recontar') "
                            "ORDER BY id DESC LIMIT 1", (_kk,)).fetchone()
            print(f"[INVESTIGA] divergência {_div_cli['id']} (contado {_div_cli['contado']:g} x Bling {_div_cli['bling'] if _div_cli['bling'] is not None else '?'})" if _div_cli
                  else "[INVESTIGA] sem divergência aberta desse produto: investiga sem contagem", flush=True)
            lid = pedir(c, sys.argv[2], None, _div_cli["id"] if _div_cli else None, "cli")
            row = dict(c.execute("SELECT * FROM inv_laudo WHERE id=?", (lid,)).fetchone())
        _rodar(row)
        with db_session() as c:
            r = c.execute("SELECT status, erro, resumo, laudo FROM inv_laudo WHERE id=?", (lid,)).fetchone()
        j = json.loads(r["laudo"]) if r and r["laudo"] else {}
        j.pop("fontes", None)
        print(json.dumps({"status": r["status"] if r else None, "erro": r["erro"] if r else None, **j}, ensure_ascii=False, indent=1, default=str))
    elif len(sys.argv) >= 2 and sys.argv[1] == "--devolucoes":
        # Biel 07/12: só devolução em todas as divergências; corrige o que der. --ver = só olha, não corrige. --sku X = um produto só
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        corr = "--ver" not in sys.argv
        so = sys.argv[sys.argv.index("--sku") + 1] if "--sku" in sys.argv else None
        print("[DEVOLUÇÕES] olhando todas as divergências abertas (ML + devoluções do WMS)" + ("" if corr else ", sem corrigir") + "…", flush=True)
        _achou, _tot = varrer_devolucoes(corrigir=corr, so_sku=so)
        _mostrar_devolucoes(_achou, _tot, corr)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--balancar":
        # Biel 07/12: laudo que não achou nada -> a contagem é o número final: balanço no Bling (só com --fazer)
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        so = sys.argv[sys.argv.index("--sku") + 1] if "--sku" in sys.argv else None
        balancar_tudo(fazer="--fazer" in sys.argv, so_sku=so, confiar="--confiar" in sys.argv, forcar="--forcar" in sys.argv, forcar_todos="--forcar-todos" in sys.argv)
    elif len(sys.argv) >= 4 and sys.argv[1] == "--acertar":
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        mot = sys.argv[sys.argv.index("--motivo") + 1] if "--motivo" in sys.argv else ""
        acertar(sys.argv[2], sys.argv[3], motivo=mot, fazer="--fazer" in sys.argv)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--zerar-nao-contados":
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        mx = sys.argv[sys.argv.index("--max") + 1] if "--max" in sys.argv else None
        so = sys.argv[sys.argv.index("--sku") + 1] if "--sku" in sys.argv else None
        zerar_nao_contados(fazer="--fazer" in sys.argv, maximo=mx, so_sku=so)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--pendentes":
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        pendentes(confiar="--sem-confiar" not in sys.argv)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--todas":
        # Biel 07/12: "--todas --completo" = investigação COMPLETA em todos (devoluções no ML, histórico do Full e correção
        # automática), maior diferença primeiro. Sem --completo: rodada leve (só aponta, sem ML), como antes.
        completo = "--completo" in sys.argv
        marca = "LOTE_COMPLETO" if completo else "LOTE"
        # Biel 04/12: "põe pra rodar todos os produtos". Enfileira um laudo para cada divergência aberta (o worker do WMS roda um
        # atrás do outro, cada um num processo separado). Em lote: sem histórico de operações do Full (cota do ML).
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        n = pulou = 0
        with db_session() as c:
            zerado = 0
            if completo:   # o que ainda estava na fila da rodada leve vira completo
                c.execute("UPDATE inv_laudo SET pedido_por='LOTE_COMPLETO' WHERE status='fila' AND pedido_por='LOTE'")
            ordem = "DESC" if completo else "ASC"
            for r in c.execute("SELECT id, sku, nome, contado FROM inv_divergencia WHERE status='aberta' "
                               f"ORDER BY ABS(contado - COALESCE(bling, contado)) {ordem}").fetchall():
                if c.execute("SELECT 1 FROM inv_laudo WHERE divergencia_id=? AND status IN ('fila','rodando')", (r["id"],)).fetchone():
                    pulou += 1
                    continue
                # contagem zerada esperando a recontagem (bandagens/Gustavo 04/12): investigar agora daria laudo de contado 0
                if not float(r["contado"] or 0) and not c.execute("SELECT 1 FROM inv_scan WHERE LTRIM(LOWER(sku_key),'0')=? AND COALESCE(descartado,0)=0 LIMIT 1",
                                                                  (str(r["sku"]).strip().lower().lstrip("0"),)).fetchone():
                    zerado += 1
                    continue
                _ins(c, "INSERT INTO inv_laudo (divergencia_id, sku, sku_key, nome, status, pedido_por, criado_em) VALUES (?,?,?,?,?,?,?)",
                     (r["id"], r["sku"], _key(r["sku"]), r["nome"], "fila", marca, _agora()))
                n += 1
        print(f"[INVESTIGA] {n} divergência(s) na fila ({pulou} já estavam; {zerado} esperando recontagem, ficaram de fora). "
              + ("COMPLETO: devoluções no ML, Full e correção automática; maior diferença primeiro (~1 a 2 min cada)." if completo
                 else "Leve: só aponta, sem ML (~15 s cada)."), flush=True)
        print(f"            Ver o andamento / a lista: venv/bin/python investigar_routes.py --relatorio", flush=True)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--relatorio":
        sys.path.insert(0, BASE_DIR)
        _tabelas()
        import csv
        with db_session() as c:
            st = {r["status"]: int(r["n"]) for r in c.execute(
                "SELECT status, COUNT(*) AS n FROM inv_laudo WHERE pedido_por IN ('LOTE','LOTE_COMPLETO') AND criado_em >= ? GROUP BY status", (_agora() - 2 * 86400,)).fetchall()}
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
            pistas = "; ".join(f"{a['tipo']} {float(a.get('qtd') or 0):+g}" for a in ach if a.get("tipo") in ("BLING_NEGATIVO", "BALANCO", "BAIXA_DUPLICADA_SUSPEITA", "ENTRADA_DUPLICADA_SUSPEITA", "LANCAMENTO_MANUAL", "TRANSFERENCIA", "UNIDADE_ERRADA", "CAUSAS_A_MAIS", "BAIXA_SEM_EXPEDICAO", "ENTRADA_SEM_CONFERENCIA"))
            ver = j.get("veredito") or {}
            linha = {"grupo": g, "acao": ver.get("rotulo") or "", "confianca": ver.get("nivel") or "",
                     "divergencia": r["id"], "sku": r["sku"], "produto": (r["nome"] or "")[:80], "contado": r["contado"],
                     "separados": r["separados"] or 0, "bling_na_contagem": r["bling"], "diferenca": dif,
                     "explicado": j.get("explicado"), "sem_explicacao": float(sem.get("qtd") or 0) if sem else 0,
                     "causas_achadas": causas, "pistas": pistas, "contou": r["contado_por"] or "",
                     "situacao_laudo": r["lst"] or "sem laudo", "erro": (r["erro"] or "")[:150],
                     "veredito": (ver.get("texto") or "")[:300], "robo_fez": " | ".join(f"{a['o_que']} {'OK' if a['ok'] else 'NÃO'}: {a['msg']}" for a in (j.get("acoes") or []))[:400],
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
        acoes = {}
        for x in linhas:
            if x["acao"]:
                acoes[x["acao"]] = acoes.get(x["acao"], 0) + 1
        if acoes:
            print("Veredito do robô: " + "  |  ".join(f"{k}: {v}" for k, v in sorted(acoes.items(), key=lambda kv: -kv[1])))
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
