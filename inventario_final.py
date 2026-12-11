#!/usr/bin/env python3
"""Fechamento do inventário (Biel 10/12): soma o que foi ACHADO depois e acerta o Bling com a contagem que ficou
mais perto — "se a primeira der mais perto joga a primeira, se a segunda der mais perto joga a segunda, faz o balanço".

    venv/bin/python inventario_final.py            # SIMULA: mostra produto por produto e grava planilha (não muda nada)
    venv/bin/python inventario_final.py --fazer    # aplica: balanço no Bling com justificativa + WMS fica batendo
    venv/bin/python inventario_final.py --sku X    # só um produto (com ou sem --fazer)
    venv/bin/python inventario_final.py --achados arquivo.txt   # lista de achados (termo ; qtd), termo = nome ou SKU
    venv/bin/python inventario_final.py --recontar [--min 5] [--fazer]   # manda pra recontagem quem ficou com divergência > min
    venv/bin/python inventario_final.py --aplicar-recontagem [--fazer]   # joga no Bling a recontagem de HOJE de quem ficou divergente

Conta de cada produto (tudo no depósito Local):
  1ª contagem  = o que foi bipado antes da 1ª recontagem          erro1 = 1ª − Bling na hora da 1ª contagem
  contagem atual = o que vale hoje no inventário (recontagem)     erro2 = o erro que já foi pro Bling + o que está em aberto
  vale a de MENOR erro (mais perto do Bling). Achados somam na contagem que valeu.
  Bling novo = Bling agora + (erro que vale + achados) − (o que os balanços do inventário já aplicaram)
  → mesmo jeito do robô: o que entrou/saiu depois da contagem continua contando.
"""
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:
    pass
from db import db_session  # noqa: E402

BRT = timezone(timedelta(hours=-3))
DESDE_PADRAO = "2026-12-01"

# planilha de divergências de 10/12 (91 produtos)
SKUS = """17898259497722 175661522164 175661522479 HU309-15CA 175661522149 175661521543 HU901-1BA 175661522318 175661522020 HU304-35CA
HU303-35CA 7898947170193 HU295-11CE HU601-1B 175661521425 7908622801189 175661521554 175661520857 HU315-22E5AE HU204-11CE HU500-D5N(4)
HU601-1A HU305-35CA HU500-D6N(3) 175661521064 V000211 HU272-21CE 175661522282 HU506-1A V000212 175661522455 HU295-21CE 175661521753
HU502-1A HU503-1B HU500-D5N(5) HU500-D6N(2) 175661522349 HU500-2Y(C)1 175661522160 7898695921143 175661521449 175661521675 71352900475
HU304-33CA 175661522317 HU500-D5N(2) HU310-23CE HU223-11DE 175661521754 HU302-25CA 175661522393 HU203-31CA HU202-11BE HU903-4BG HU301-13CA
HU901-2BA HU310-25CE 175661521450 7898947170189 HU615-1B 175661520879 175661522374 175661522394 7898947170268 175661521163 175661521526
175661522388 175661521733 7898748871654 HU638-1B 17898748872764 175661522342 175661522155 V000192 7898748871562 V000200 V000191 V000024
175661520702 175661522340 HU500-2L(2) V000307 175661522205 175661522204 175661522399 175661521709 7898748871623 175661521444 7898947170287
7898947170304""".split()

# Biel 10/12 16:13 — achados depois do inventário: (termo, quantidade, como ele falou)
ACHADOS = [   # SKUs conferidos na simulação de 10/12 16:23. Fora (sem SKU certo): bisturi BP 100, álcool Uniqmed (2 cx de 100),
              # pessário s/ membrana nº4, braçadeira 1 via adulto, kit bandagem rosa c/5, aspirador MD100, cuba ultrassônica 110
    ("175661522165", 16, "dermafreeze mini"), ("MP001", 1, "mp001"), ("175661521724", 1, "detector fetal rosa"),
    ("71352900466", 1, "mini otoscopio azul"), ("175661520917", 2, "microtubo 0,5ml"), ("175661522160", 1, "caneta otoscopio"),
    ("175661521494", 1, "seladora 25cm"), ("175661522146", 1, "colete marcha"), ("175661522164", 90, "dermafreeze 210 gramas"),
    ("175661522089", 400, "plug com membrana"),
]

SISTEMA_UID = ("acerto-", "zerado-", "recont-", "fecha-")
SETA = re.compile(r"(-?\d+(?:[.,]\d+)?)\s*->\s*(-?\d+(?:[.,]\d+)?)")
TINHA = re.compile(r"Bling tinha\s+(-?\d+(?:[.,]\d+)?)")


def _key(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _kz(s):
    """Mesma chave do inventário (tarefas_routes: sku minúsculo, com traço): maiúsculo e sem zero à esquerda pra comparar."""
    return str(s or "").strip().upper().lstrip("0")


def _f(x):
    try:
        return float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _hm(ts):
    return datetime.fromtimestamp(int(ts), BRT).strftime("%d/%m %H:%M") if ts else "-"


# ───────────────────────── achar produto pelo nome ─────────────────────────
def _norm(t):
    t = unicodedata.normalize("NFKD", str(t or "").lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r"(\d),(\d)", r"\1.\2", t)
    t = re.sub(r"(\d)\s*(ml|cm|mm|g|kg|l)\b", r"\1 \2", t)
    return [w for w in re.split(r"[^a-z0-9.]+", t) if w and w not in ("de", "da", "do", "com", "c", "sem", "para", "p", "e", "num", "n")]


def _catalogo(c):
    cat = {}
    for sql in ("SELECT sku, nome FROM inv_geral_sku WHERE sku IS NOT NULL ORDER BY geral_id DESC",
                "SELECT sku, nome FROM produtos"):
        try:
            for r in c.execute(sql).fetchall():
                if r["sku"] and r["nome"]:
                    cat.setdefault(_kz(r["sku"]), (str(r["sku"]), str(r["nome"])))
        except Exception:
            pass
    return list(cat.values())


def _achar(cat, termo):
    """-> (lista de (score, sku, nome)) do melhor pro pior. SKU exato vale 100."""
    k = _kz(termo)
    exato = [(100.0, s, n) for s, n in cat if _kz(s) == k]
    if exato:
        return exato
    q = _norm(termo)
    out = []
    for s, n in cat:
        w = _norm(n) + _norm(s)
        ws = set(w)
        hit = 0.0
        for t in q:
            if t in ws:
                hit += 1
            elif len(t) >= 4 and any(x.startswith(t) or t.startswith(x) for x in ws if len(x) >= 4):
                hit += 0.8
        nums = [t for t in q if re.fullmatch(r"[\d.]+", t)]
        if nums and not all(t in ws for t in nums):
            hit -= 1.5                       # número do termo (210, 25, 4, 0.5) tem que estar no nome
        sc = hit / max(len(q), 1)
        if sc >= 0.5:
            out.append((round(sc * 100, 1), s, n))
    out.sort(key=lambda x: (-x[0], len(x[2])))
    return out


def resolver_achados(c, achados):
    cat = _catalogo(c)
    res = []
    for termo, q, como in achados:
        cands = _achar(cat, termo)
        if not cands and re.fullmatch(r"[A-Za-z0-9().\-]{4,}", termo.strip()):
            cands = [(100.0, termo.strip(), como or termo.strip())]      # SKU direto: o Bling confere se existe
        ok = bool(cands) and (cands[0][0] >= 99 or (cands[0][0] >= 70 and (len(cands) == 1 or cands[0][0] - cands[1][0] >= 15)))
        res.append({"termo": termo, "qtd": float(q), "como": como, "cands": cands[:5], "sku": cands[0][1] if ok else None,
                    "nome": cands[0][2] if ok else None})
    return res


def ler_achados(arq):
    out = []
    for l in open(arq, encoding="utf-8"):
        if not l.strip() or l.strip().startswith("#"):
            continue
        p = [x.strip() for x in l.split(";")]
        out.append((p[0], float(p[1].replace(",", ".")), p[2] if len(p) > 2 else ""))
    return out


# ───────────────────────── a conta de um produto ─────────────────────────
def analisar(c, sku, ini_ts):
    kz = _kz(sku)
    rows = [dict(r) for r in c.execute(
        "SELECT id, qtd, bling, por, em, uid, COALESCE(descartado,0) AS desc_ FROM inv_scan WHERE LTRIM(UPPER(sku_key),'0')=? AND em>=? ORDER BY em, id",
        (kz, ini_ts)).fetchall()]
    nome = None
    r0 = c.execute("SELECT nome FROM inv_scan WHERE LTRIM(UPPER(sku_key),'0')=? AND nome IS NOT NULL ORDER BY id DESC LIMIT 1", (kz,)).fetchone()
    if r0:
        nome = r0["nome"]
    else:
        r0 = c.execute("SELECT nome FROM inv_geral_sku WHERE LTRIM(UPPER(sku_key),'0')=? ORDER BY geral_id DESC LIMIT 1", (kz,)).fetchone()
        nome = r0["nome"] if r0 else None
    reais = [r for r in rows if (r["por"] or "") not in ("AJUSTE", "ROBO") and not str(r["uid"] or "").startswith(SISTEMA_UID)]
    atual = sum(float(r["qtd"] or 0) for r in rows if r["desc_"] == 0)
    validas = [r for r in rows if r["desc_"] == 0 and r["bling"] is not None]
    bl_valid = float(validas[-1]["bling"]) if validas else None

    # balanços que o inventário já mandou pro Bling (robô, tela, acerto, zerar não contados)
    saltos = []
    for d in c.execute("""SELECT id, status, contado, bling, decidido_por, decidido_em, bling_msg FROM inv_divergencia
                           WHERE LTRIM(UPPER(sku_key),'0')=? AND COALESCE(decidido_em, criado_em, 0)>=? ORDER BY id""", (kz, ini_ts)).fetchall():
        if d["status"] in ("substituida", "resolvida") and (d["decidido_por"] or "") != "SCANNER":
            m = SETA.search(str(d["bling_msg"] or ""))
            if m:
                a, f = _f(m.group(1)), _f(m.group(2))
                if a is not None and f is not None and abs(f - a) > 1e-9:
                    saltos.append({"em": int(d["decidido_em"] or 0), "a": a, "f": f, "por": d["decidido_por"], "div": d["id"]})
    aberta = c.execute("""SELECT id, contado, bling FROM inv_divergencia WHERE LTRIM(UPPER(sku_key),'0')=? AND status IN ('aberta','recontar')
                           ORDER BY id DESC LIMIT 1""", (kz,)).fetchone()
    for r in rows:
        if str(r["uid"] or "").startswith("zerado-"):
            g = c.execute("SELECT msg FROM inv_geral_sku WHERE LTRIM(UPPER(sku_key),'0')=? AND msg IS NOT NULL ORDER BY geral_id DESC LIMIT 1", (kz,)).fetchone()
            m = TINHA.search(str(g["msg"] if g else ""))
            if m and _f(m.group(1)):
                saltos.append({"em": int(r["em"] or 0), "a": _f(m.group(1)), "f": 0.0, "por": "zerar não contados", "div": None})
    aplicado = sum(s["f"] - s["a"] for s in saltos)
    fechado = c.execute("""SELECT status, decidido_em, bling_msg FROM inv_divergencia WHERE LTRIM(UPPER(sku_key),'0')=?
                            AND decidido_por='FECHAMENTO' ORDER BY id DESC LIMIT 1""", (kz,)).fetchone()

    # contagem atual (o que vale) e o erro dela
    if aberta and aberta["contado"] is not None and aberta["bling"] is not None:
        pend = float(aberta["contado"]) - float(aberta["bling"])
    elif saltos or bl_valid is None:
        pend = 0.0
    else:
        pend = atual - bl_valid
    e_cur = aplicado + pend
    nunca = not rows

    # 1ª contagem: o que foi bipado antes da 1ª recontagem
    c1 = bl1 = t1 = None
    quem1 = ""
    rec = c.execute("""SELECT id, antes, depois, pedido_em, comecou_em FROM inv_recontar WHERE LTRIM(UPPER(sku_key),'0')=?
                        AND COALESCE(comecou_em, pedido_em, 0)>=? AND antes IS NOT NULL ORDER BY id LIMIT 1""", (kz, ini_ts)).fetchone()
    if rec and reais:
        corte = int(rec["comecou_em"] or rec["pedido_em"] or 0)
        antes_rec = [r for r in reais if int(r["em"] or 0) < corte and r["desc_"] not in (1, 3)]
        c1 = float(rec["antes"]) if rec["antes"] and float(rec["antes"]) > 0 else sum(float(r["qtd"] or 0) for r in antes_rec)
        p = antes_rec[0] if antes_rec else reais[0]
        t1, quem1 = int(p["em"] or 0), p["por"] or ""
        bl1 = float(p["bling"]) if p["bling"] is not None else None
        # bling da contagem sobrescrito por um balanço (07/12: o robô grava o saldo novo nas contagens válidas)
        dep = [s for s in saltos if s["em"] >= t1]
        if dep and (bl1 is None or bl1 < dep[0]["a"] - 2):
            bl1 = dep[0]["a"]
    e1 = (c1 - bl1) if (c1 is not None and bl1 is not None) else None
    return {"sku": sku, "kz": kz, "nome": nome or "", "c1": c1, "bl1": bl1, "t1": t1, "quem1": quem1, "e1": e1,
            "atual": atual, "e_cur": e_cur, "aplicado": aplicado, "saltos": saltos, "pend": pend, "nunca": nunca,
            "aberta": aberta["id"] if aberta else None,
            "fechado": (dict(fechado) if fechado else None)}


def decidir(a, achado):
    """-> a com escolha, contagem final, erro final e o quanto mexer no Bling (sem o 'Bling agora')."""
    if a["nunca"]:
        a.update(escolha="nunca contado", c_fim=achado, e_fim=None)
    elif a["e1"] is not None and abs(a["e1"]) < abs(a["e_cur"]) - 1e-9:
        a.update(escolha="1ª contagem", c_fim=a["c1"] + achado, e_fim=a["e1"] + achado)
    else:
        a.update(escolha="contagem atual", c_fim=a["atual"] + achado, e_fim=a["e_cur"] + achado)
    a["achado"] = achado
    return a


def aplicar_recontagem(fazer, so=None):
    """11/12: joga pro Bling o resultado da recontagem de HOJE de cada produto que ficou com divergência aberta.
    Bling novo = Bling agora + (contado − Bling na hora da contagem): o que vendeu depois da contagem continua contando.
    Quem já foi acertado/tirado à mão hoje não tem divergência aberta e fica de fora sozinho."""
    import naoachado_routes as NA
    from services.bling_service import BlingService
    hoje = datetime.now(BRT).replace(hour=0, minute=0, second=0, microsecond=0)
    with db_session() as c:
        recs = c.execute("""SELECT r.id, r.sku, r.sku_key, r.nome, r.terminou_em, r.por FROM inv_recontar r
                             WHERE r.status='feita' AND COALESCE(r.terminou_em,0)>=? ORDER BY r.terminou_em""", (int(hoje.timestamp()),)).fetchall()
        pend = c.execute("SELECT COUNT(*) AS n FROM inv_recontar WHERE status IN ('pendente','recontando')").fetchone()["n"]
    vistos, alvos, bateu = set(), [], 0
    for r in recs:
        kz = str(r["sku_key"] or r["sku"]).strip().lower().lstrip("0")
        if kz in vistos or (so and kz != str(so).strip().lower().lstrip("0")):
            continue
        vistos.add(kz)
        with db_session() as c:
            d = c.execute("""SELECT id, contado, bling FROM inv_divergencia WHERE LTRIM(LOWER(sku_key),'0')=? AND status='aberta'
                              ORDER BY id DESC LIMIT 1""", (kz,)).fetchone()
        if not d:
            bateu += 1
            continue
        alvos.append({"sku": r["sku"], "kz": kz, "nome": r["nome"] or "", "por": r["por"] or "", "quando": r["terminou_em"],
                      "div": int(d["id"]), "contado": float(d["contado"] or 0), "bl_cont": float(d["bling"] or 0)})
    print(f"Recontagens terminadas hoje: {len(vistos)} · batem com o Bling (nada a fazer): {bateu} · com diferença: {len(alvos)} · "
          f"ainda na lista sem recontar: {pend}\n")
    bs = BlingService()
    dep = NA._deposito()
    print(f"{'SKU':<16} {'PRODUTO':<40} {'CONTADO':>8} {'BL.CONT':>8} {'DIF':>7} {'BLING':>7} -> {'FICA':>7}")
    mudar = []
    for a in alvos:
        try:
            a["pid"] = NA._produto_id(bs, a["sku"])
            a["agora"] = float(NA._saldo_no_deposito(bs, a["pid"], dep) or 0)
        except Exception as e:
            print(f"{a['sku']:<16} {a['nome'][:40]:<40}  ERRO no Bling: {str(e)[:60]}")
            continue
        a["dif"] = a["contado"] - a["bl_cont"]
        a["fica"] = round(a["agora"] + a["dif"], 4)
        msg = ""
        if a["fica"] < 0:
            msg = "ficaria negativo: não mexo, reconte"
        elif abs(a["fica"] - a["agora"]) < 0.5:
            msg = "sem mudança"
        else:
            mudar.append(a)
        print(f"{a['sku']:<16} {a['nome'][:40]:<40} {a['contado']:>8g} {a['bl_cont']:>8g} {a['dif']:>+7g} {a['agora']:>7g} -> {a['fica']:>7g}  {msg}", flush=True)
        time.sleep(0.2)
    print(f"\n{len(mudar)} mudam no Bling · saldo das mudanças: {sum(a['fica'] - a['agora'] for a in mudar):+g} un")
    if not fazer:
        print("SIMULAÇÃO: nada mudou. Para aplicar: venv/bin/python inventario_final.py --aplicar-recontagem --fazer")
        return
    ok = falha = 0
    for a in mudar:
        agora_ts = int(time.time())
        with db_session() as c:     # trava: se cair no meio, rodar de novo não aplica 2x (a divergência já não está 'aberta')
            n = c.execute("UPDATE inv_divergencia SET status='fechando', decidido_por='RECONTAGEM', decidido_em=? WHERE id=? AND status='aberta'",
                          (agora_ts, a["div"]))
        obs = (f"Inventario WMS {datetime.now(BRT).strftime('%d/%m')} (3a contagem): contado {a['contado']:g}, Bling {a['bl_cont']:g} na contagem "
               f"({a['dif']:+g}); Bling {a['agora']:g} -> {a['fica']:g} (ja contando o que entrou/saiu depois da contagem).")[:250]
        w = NA._bling_req(bs._post, "/estoques", json={"produto": {"id": a["pid"]}, "deposito": {"id": int(dep)},
                                                       "operacao": "B", "quantidade": a["fica"], "observacoes": obs})
        if w.status_code not in (200, 201):
            with db_session() as c:
                c.execute("UPDATE inv_divergencia SET status='aberta', decidido_por=NULL, decidido_em=NULL WHERE id=? AND status='fechando'", (a["div"],))
            falha += 1
            print(f"  [ERRO ] {a['sku']:<16} Bling recusou: HTTP {w.status_code} {w.text[:120]}")
            continue
        depois = float(NA._saldo_no_deposito(bs, a["pid"], dep) or 0)
        with db_session() as c:
            c.execute("UPDATE inv_divergencia SET status='substituida', valor=?, bling_msg=? WHERE id=?",
                      (depois, f"3a contagem ({a['dif']:+g}): Bling {a['agora']:g} -> {depois:g}", a["div"]))
            c.execute("UPDATE inv_scan SET bling=?, bate=1 WHERE LTRIM(LOWER(sku_key),'0')=? AND COALESCE(descartado,0)=0 AND dia=?",
                      (depois, a["kz"], datetime.now(BRT).strftime("%Y-%m-%d")))
        ok += 1
        print(f"  [FEITO] {a['sku']:<16} {a['nome'][:40]:<40} Bling {a['agora']:g} -> {depois:g}", flush=True)
        time.sleep(0.3)
    print(f"\nFeitos: {ok} · recusados: {falha}")


def pedir_recontagem(minimo, fazer):
    """3ª contagem (11/12): quem ficou com divergência acima de `minimo` depois do fechamento vai pra lista de recontagem."""
    d0 = int(datetime.strptime(DESDE_PADRAO, "%Y-%m-%d").replace(tzinfo=BRT).timestamp())
    with db_session() as c:
        g = c.execute("SELECT MIN(criado_em) AS t FROM inv_geral WHERE criado_em >= ?", (d0,)).fetchone()
        ini_ts = int(g["t"]) if g and g["t"] else d0
        ach = resolver_achados(c, ACHADOS)
    soma = {}
    for x in ach:
        if x["sku"]:
            soma[_kz(x["sku"])] = soma.get(_kz(x["sku"]), 0.0) + x["qtd"]
    skus = list(SKUS) + [x["sku"] for x in ach if x["sku"] and _kz(x["sku"]) not in {_kz(s) for s in SKUS}]
    alvos, fech = [], 0
    for sku in skus:
        with db_session() as c:
            a = analisar(c, sku, ini_ts)
            ja = c.execute("SELECT 1 FROM inv_recontar WHERE LTRIM(sku_key,'0')=? AND status IN ('pendente','recontando')",
                           (str(sku).strip()[:64].lower().lstrip("0"),)).fetchone()
        if a["fechado"] and a["fechado"]["status"] != "fechando":
            fech += 1
            div, como = a["e_cur"], "fechado"              # depois do fechamento o erro aplicado já é o final (achados dentro)
        else:
            if a["nunca"]:
                continue
            decidir(a, soma.get(_kz(sku), 0.0))
            div, como = a["e_fim"], "simulado"
        if div is not None and abs(div) > minimo:
            alvos.append((sku, a["nome"], div, como, bool(ja)))
    alvos.sort(key=lambda x: x[2])
    print(f"{len(alvos)} produtos com divergência acima de {minimo:g} ({fech} dos {len(skus)} já passaram pelo fechamento):\n")
    for sku, nome, div, como, ja in alvos:
        print(f"  {sku:<16} {nome[:50]:<50} {div:>+7g}  {'(já está na lista)' if ja else ''}")
    if not fazer:
        print("\nSIMULAÇÃO: nada mudou. Para mandar pra recontagem: venv/bin/python inventario_final.py --recontar --fazer")
        return
    agora, n = int(time.time()), 0
    with db_session() as c:
        for sku, nome, div, como, ja in alvos:
            if ja:
                continue
            c.execute("INSERT INTO inv_recontar (sku, sku_key, nome, status, motivo, pedido_por, pedido_em) VALUES (?,?,?,?,?,?,?)",
                      (sku, str(sku).strip()[:64].lower(), nome, "pendente", f"3a contagem: divergencia {div:+g} no fechamento", "FECHAMENTO", agora))
            n += 1
    print(f"\nNa lista de recontagem: {n} novos ({sum(1 for x in alvos if x[4])} já estavam).")


# ───────────────────────── principal ─────────────────────────
def main():
    fazer = "--fazer" in sys.argv
    so = sys.argv[sys.argv.index("--sku") + 1] if "--sku" in sys.argv else None
    arq = sys.argv[sys.argv.index("--achados") + 1] if "--achados" in sys.argv else None
    achados = ler_achados(arq) if arq else ACHADOS
    with db_session() as c:
        g = c.execute("SELECT MIN(criado_em) AS t FROM inv_geral WHERE criado_em >= ?",
                      (int(datetime.strptime(DESDE_PADRAO, "%Y-%m-%d").replace(tzinfo=BRT).timestamp()),)).fetchone()
        ini_ts = int(g["t"]) if g and g["t"] else int(datetime.strptime(DESDE_PADRAO, "%Y-%m-%d").replace(tzinfo=BRT).timestamp())
        ach = resolver_achados(c, achados)
    print(f"Inventário desde {_hm(ini_ts)}\n")
    print("ACHADOS (somam na contagem):")
    soma, duvida = {}, []
    for x in ach:
        if x["sku"]:
            soma[_kz(x["sku"])] = soma.get(_kz(x["sku"]), 0.0) + x["qtd"]
            print(f"  + {x['qtd']:g} {x['termo']:<30} -> {x['sku']:<16} {x['nome'][:60]}" + (f"   [{x['como']}]" if x["como"] else ""))
        else:
            duvida.append(x)
    for x in duvida:
        print(f"  ?  {x['qtd']:g} {x['termo']:<29} -> NÃO SEI QUAL É (fica de fora). Opções:")
        for sc, s, n in x["cands"] or []:
            print(f"        {s:<16} {n[:70]}  ({sc:g})")
        if not x["cands"]:
            print("        nenhum produto parecido no WMS")
    skus = [s for s in SKUS]
    for x in ach:
        if x["sku"] and _kz(x["sku"]) not in {_kz(s) for s in skus}:
            skus.append(x["sku"])
    if so:
        skus = [s for s in skus if _kz(s) == _kz(so)] or [so]

    import naoachado_routes as NA
    from services.bling_service import BlingService
    bs = BlingService()
    dep = NA._deposito()
    linhas = []
    print(f"\n{'SKU':<16} {'PRODUTO':<34} {'1ª':>6} {'erro1':>6} {'ATUAL':>6} {'erro':>6} {'VALE':<15} {'+ACH':>5} {'BLING':>6} {'->':>2} {'FICA':>6}")
    for sku in skus:
        with db_session() as c:
            a = decidir(analisar(c, sku, ini_ts), soma.get(_kz(sku), 0.0))
        if a["fechado"]:
            st = a["fechado"]["status"]
            a.update(pid=None, agora=None, fica=None,
                     msg=("TRAVADO: o fechamento começou e não terminou — confira no Bling" if st == "fechando"
                          else f"já fechado em {_hm(a['fechado']['decidido_em'])} ({a['fechado']['bling_msg'] or ''})"[:120]))
            linhas.append(a)
            print(f"{sku:<16} {a['nome'][:34]:<34}  {a['msg']}")
            continue
        try:
            pid = NA._produto_id(bs, sku)
            agora = float(NA._saldo_no_deposito(bs, pid, dep) or 0)
        except Exception as e:
            a.update(pid=None, agora=None, fica=None, msg=f"Bling: {str(e)[:80]}")
            linhas.append(a)
            print(f"{sku:<16} {a['nome'][:34]:<34}  ERRO no Bling: {str(e)[:60]}")
            continue
        fica = agora + a["achado"] if a["escolha"] == "nunca contado" else agora + a["e_fim"] - a["aplicado"]
        fica = round(fica, 4)
        a.update(pid=pid, agora=agora, fica=fica, msg="")
        if fica < 0:
            a["msg"] = f"ficaria negativo ({fica:g}): não mexo, reconte"
        elif abs(fica - agora) < 0.5:
            a["msg"] = "sem mudança"
        linhas.append(a)
        f1 = "-" if a["c1"] is None else f"{a['c1']:g}"
        e1 = "-" if a["e1"] is None else f"{a['e1']:+g}"
        print(f"{sku:<16} {a['nome'][:34]:<34} {f1:>6} {e1:>6} {a['atual']:>6g} {a['e_cur']:>+6g} {a['escolha']:<15} "
              f"{(('+%g' % a['achado']) if a['achado'] else ''):>5} {agora:>6g} -> {fica:>6g}  {a['msg']}", flush=True)
        time.sleep(0.2)

    mudar = [a for a in linhas if a.get("fica") is not None and a["fica"] >= 0 and abs(a["fica"] - a["agora"]) >= 0.5]
    print(f"\n{len(linhas)} produtos · {len(mudar)} mudam no Bling · "
          f"{sum(1 for a in linhas if a['escolha'] == '1ª contagem')} pela 1ª contagem · "
          f"{sum(1 for a in linhas if a.get('msg', '').startswith('ficaria negativo'))} ficariam negativos · "
          f"{sum(1 for a in linhas if a.get('agora') is None and not a.get('fechado'))} com erro no Bling · "
          f"{sum(1 for a in linhas if a.get('fechado'))} já fechados antes")
    print(f"Unidades que entram no Bling: {sum(a['fica'] - a['agora'] for a in mudar):+g}")
    dv = [_div_final(a) for a in linhas if not a.get("fechado") and _div_final(a) is not None]
    print(f"Divergência final do inventário (contagem + achados − Bling da contagem): {sum(dv):+g} un · "
          f"{sum(1 for x in dv if abs(x) > 5)} produtos com mais de 5")
    _planilha(linhas, ach, fazer)
    if not fazer:
        print("\nSIMULAÇÃO: nada mudou. Para aplicar: venv/bin/python inventario_final.py --fazer")
        return

    dia = datetime.now(BRT).strftime("%Y-%m-%d")
    ok = falha = 0
    for a in mudar:
        base = (f"vale a 1a contagem ({a['c1']:g}, {a['quem1']} {_hm(a['t1'])})" if a["escolha"] == "1ª contagem"
                else "produto sem contagem no inventario, so soma o achado" if a["escolha"] == "nunca contado" else f"vale a contagem atual ({a['atual']:g})")
        obs = (f"Inventario WMS {datetime.now(BRT).strftime('%d/%m')} (fechamento): {base}"
               + (f" + {a['achado']:g} achados depois" if a["achado"] else "")
               + f"; Bling {a['agora']:g} -> {a['fica']:g} (ja contando o que entrou/saiu depois da contagem).")[:250]
        try:
            trava = _travar(a)
        except Exception as e:
            falha += 1
            print(f"  [ERRO ] {a['sku']:<16} não consegui travar no banco ({type(e).__name__}): não escrevi no Bling")
            continue
        w = NA._bling_req(bs._post, "/estoques", json={"produto": {"id": a["pid"]}, "deposito": {"id": int(dep)},
                                                       "operacao": "B", "quantidade": a["fica"], "observacoes": obs})
        if w.status_code not in (200, 201):
            _destravar(trava)
            falha += 1
            print(f"  [ERRO ] {a['sku']:<16} Bling recusou: HTTP {w.status_code} {w.text[:120]}"
                  + (" (controle de lote: ajustar no Bling lote a lote)" if "lote" in w.text.lower() else ""))
            continue
        depois = float(NA._saldo_no_deposito(bs, a["pid"], dep) or 0)
        ok += 1
        print(f"  [FEITO] {a['sku']:<16} {a['nome'][:40]:<40} Bling {a['agora']:g} -> {depois:g}", flush=True)
        try:
            _gravar_wms(a, depois, dia, trava)
        except Exception as e:
            print(f"      ATENÇÃO: Bling mudou mas não gravei no WMS ({type(e).__name__}: {e}) — NÃO rode de novo pra esse")
        time.sleep(0.3)
    print(f"\nFeitos: {ok} · recusados: {falha}")


def _travar(a):
    """Registro do fechamento ANTES de escrever no Bling (status 'fechando'): se cair no meio, rodar de novo não aplica 2x."""
    agora = int(time.time())
    with db_session() as c:
        c.execute("""INSERT INTO inv_divergencia (mes, sku, sku_key, nome, contado, bling, status, criado_em, decidido_por, decidido_em, valor, bling_msg)
                     VALUES (?,?,?,?,?,?, 'fechando', ?, 'FECHAMENTO', ?, ?, ?)""",
                  (datetime.now(BRT).strftime("%Y-%m"), a["sku"], str(a["sku"]).strip()[:64].lower(), a["nome"], a["c_fim"], a["agora"],
                   agora, agora, a["fica"], f"FECHAMENTO em andamento: Bling {a['agora']:g} -> {a['fica']:g}"))
        r = c.execute("SELECT MAX(id) AS id FROM inv_divergencia WHERE decidido_por='FECHAMENTO' AND status='fechando' AND LTRIM(UPPER(sku_key),'0')=?",
                      (a["kz"],)).fetchone()
    return int(r["id"])


def _destravar(did):
    with db_session() as c:
        c.execute("DELETE FROM inv_divergencia WHERE id=? AND status='fechando'", (did,))


def _gravar_wms(a, depois, dia, trava):
    """Inventário passa a somar a contagem que valeu (+ achados), fecha divergência e recontagem, saldo das contagens = Bling novo."""
    agora = int(time.time())
    if a["escolha"] == "nunca contado":          # sem contagem no inventário: só soma no Bling, não inventa contagem
        with db_session() as c:
            c.execute("UPDATE inv_divergencia SET status='substituida', decidido_em=?, valor=?, bling_msg=? WHERE id=?",
                      (agora, depois, f"Fechamento: +{a['achado']:g} achados somados no Bling: {a['agora']:g} -> {depois:g}", trava))
        return
    with db_session() as c:
        c.execute("UPDATE inv_divergencia SET status='substituida', decidido_em=?, valor=?, bling_msg=? WHERE id=?",
                  (agora, depois, f"Fechamento do inventário ({a['escolha']}"
                   + (f" + {a['achado']:g} achados" if a["achado"] else "") + f"): Bling {a['agora']:g} -> {depois:g}"[:400], trava))
        tot = float(c.execute("SELECT COALESCE(SUM(qtd),0) AS t FROM inv_scan WHERE LTRIM(UPPER(sku_key),'0')=? AND COALESCE(descartado,0)=0 AND dia>=?",
                              (a["kz"], DESDE_PADRAO)).fetchone()["t"] or 0)
        delta = a["c_fim"] - tot
        if abs(delta) > 1e-6:
            c.execute("""INSERT INTO inv_scan (dia, sku, sku_key, nome, qtd, bling, bate, por, em, rodada, sem_etq, uid)
                         VALUES (?,?,?,?,?,?,1,'AJUSTE',?,1,0,?) ON CONFLICT (uid) DO NOTHING""",
                      (dia, a["sku"], str(a["sku"]).strip()[:64].lower(), a["nome"], delta, depois, agora, f"fecha-{dia}-{a['kz']}"))
        c.execute("UPDATE inv_scan SET bling=?, bate=1 WHERE LTRIM(UPPER(sku_key),'0')=? AND COALESCE(descartado,0)=0 AND dia>=?",
                  (depois, a["kz"], DESDE_PADRAO))
        c.execute("""UPDATE inv_divergencia SET status='resolvida', decidido_por='FECHAMENTO', decidido_em=?, valor=?, bling_msg=?
                     WHERE status IN ('aberta','recontar') AND LTRIM(UPPER(sku_key),'0')=? AND id<>?""",
                  (agora, depois, f"Fechada no fechamento do inventário (registro #{trava})", a["kz"], trava))
        c.execute("UPDATE inv_recontar SET status='cancelada', terminou_em=? WHERE status IN ('pendente','recontando') AND LTRIM(UPPER(sku_key),'0')=?",
                  (agora, a["kz"]))
        c.execute("""UPDATE inv_geral_sku SET status='ok', contado=?, bling=?, msg=?, em=? WHERE LTRIM(UPPER(sku_key),'0')=?
                     AND geral_id=(SELECT MAX(geral_id) FROM inv_geral_sku WHERE LTRIM(UPPER(sku_key),'0')=?)""",
                  (a["c_fim"], depois, f"fechamento: {a['escolha']}", agora, a["kz"], a["kz"]))


def _div_final(a):
    """Divergência do inventário que fica: contagem que valeu (+ achados) − Bling na hora da contagem. Negativo = faltou."""
    if a["escolha"] == "nunca contado":
        return a["achado"] or None
    if (a.get("msg") or "").startswith("ficaria negativo"):
        return a["e_cur"]
    return a.get("e_fim")


def _planilha(linhas, ach, fazer):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        return
    wb = Workbook()
    ws = wb.active
    ws.title = "Fechamento"
    cab = ["SKU", "Produto", "1ª contagem", "Quem/quando", "Bling na 1ª", "Erro 1ª", "Contagem atual", "Erro atual",
           "Vale", "Achados", "Contagem final", "Bling agora", "Bling fica", "Muda", "Divergência final", "Obs"]
    ws.append(cab)
    for c_ in ws[1]:
        c_.font = Font(name="Arial", bold=True, color="FFFFFF")
        c_.fill = PatternFill("solid", fgColor="1F3864")
        c_.alignment = Alignment(wrap_text=True, vertical="center")
    for a in linhas:
        ws.append([a["sku"], a["nome"], a["c1"], f"{a['quem1']} {_hm(a['t1'])}" if a["t1"] else "", a["bl1"], a["e1"], a["atual"],
                   a["e_cur"], a["escolha"], a["achado"] or None, a["c_fim"], a.get("agora"), a.get("fica"),
                   (a["fica"] - a["agora"]) if a.get("fica") is not None and a.get("agora") is not None else None,
                   _div_final(a), a.get("msg", "")])
    for row in ws.iter_rows(min_row=2):
        for c_ in row:
            c_.font = Font(name="Arial", size=10)
    for col, w in zip("ABCDEFGHIJKLMNOP", (16, 46, 11, 22, 11, 9, 12, 9, 15, 9, 12, 11, 11, 9, 12, 40)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "C2"
    ws2 = wb.create_sheet("Achados")
    ws2.append(["Como você falou", "Qtd", "Obs", "Produto usado (SKU)", "Nome", "Outras opções"])
    for x in ach:
        ws2.append([x["termo"], x["qtd"], x["como"], x["sku"] or "NÃO ACHEI (ficou de fora)", x["nome"] or "",
                    " | ".join(f"{s} {n[:40]}" for _, s, n in (x["cands"] or [])[1:4])])
    pasta = os.path.join(BASE_DIR, "downloads", "investigar")
    os.makedirs(pasta, exist_ok=True)
    arq = os.path.join(pasta, f"Fechamento inventario {'APLICADO' if fazer else 'simulacao'} {datetime.now(BRT).strftime('%d-%m-%Y %H%M')}.xlsx")
    wb.save(arq)
    print(f"Planilha: {arq}")


if __name__ == "__main__":
    if "--aplicar-recontagem" in sys.argv:
        aplicar_recontagem("--fazer" in sys.argv, sys.argv[sys.argv.index("--sku") + 1] if "--sku" in sys.argv else None)
    elif "--recontar" in sys.argv:
        pedir_recontagem(float(sys.argv[sys.argv.index("--min") + 1]) if "--min" in sys.argv else 5.0, "--fazer" in sys.argv)
    else:
        main()
