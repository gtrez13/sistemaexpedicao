#!/usr/bin/env python3
"""Mostra o laudo do robô investigador bonito no terminal (pra mostrar pra alguém sem abrir o sistema).

  venv/bin/python robo_laudo.py <SKU>          último laudo desse produto (não chama Bling nem ML: só lê o banco)
  venv/bin/python robo_laudo.py <SKU> --novo   investiga agora (igual ao --sku) e mostra
  venv/bin/python robo_laudo.py --lista        resumo de todos os laudos prontos (um por linha)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.chdir(BASE)
import warnings
warnings.filterwarnings("ignore")
try:                       # sem isso o banco cai no SQLite local em vez do Postgres do WMS (07/12: "nenhum laudo")
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE, ".env"))
except Exception:
    pass

COR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
W = max(60, min(110, shutil.get_terminal_size((100, 30)).columns - 2))


def c(txt, *cod):
    return f"\033[{';'.join(map(str, cod))}m{txt}\033[0m" if COR else str(txt)


VERM, VERDE, AMAR, AZUL, CINZA, BRANCO, LARANJA = 31, 32, 33, 34, 90, 97, "38;5;208"
NEG = 1

ACAO_COR = {"CORRIGIDO": VERDE, "BATEU": VERDE, "AJUSTAR_BLING": VERDE, "CORRIGIR_NA_ORIGEM": AZUL,
            "RECONTAR": LARANJA, "RECONTAR_UNIDADE": LARANJA, "VER": CINZA}
ROTULO = {
    "DEVOLUCAO_ML_SEM_REGISTRO": "Devolução do ML fora do WMS", "DEVOLUCAO_NAO_CONFERIDA": "Devolução não conferida no galpão", "DEVOLUCAO_SEM_NF": "Devolução sem NF no Bling",
    "VENDA_SEM_BAIXA": "Venda sem baixa", "REMESSA_FULL_SEM_NF": "Remessa Full sem NF", "RECEBIMENTO_SEM_ENTRADA": "Recebimento sem entrada",
    "NAO_ACHADO": "Não achado (Bling zerado)", "PEDIDO_CANCELADO_COM_BAIXA": "Pedido cancelado que baixou o Bling",
    "BAIXA_DUPLICADA": "Pedido baixou em dobro", "ENTRADA_DUPLICADA": "Nota entrou em dobro", "RECEBIMENTO_A_MENOS": "Nota entrou inteira e chegou menos", "ESTORNO_APOS_BALANCO": "Estorno de pedido depois do balanço",
    "SEM_EXPLICACAO": "Sem explicação", "UNIDADE_ERRADA": "Caixa x unidade", "RECONTAGEM": "Recontagem", "CAUSAS_A_MAIS": "Causas somam mais que a diferença", "CAUSAS_CONTRARIAS": "Causas no sentido contrário",
    "BLING_NEGATIVO": "Bling ficou negativo (pista)", "BALANCO": "Balanço manual (pista)", "LANCAMENTO_MANUAL": "Lançamento manual (pista)",
    "TRANSFERENCIA": "Transferência entre depósitos (pista)", "BAIXA_SEM_EXPEDICAO": "Baixa que o WMS não conhece (pista)",
    "ENTRADA_SEM_CONFERENCIA": "Entrada sem conferência (pista)", "BAIXA_DUPLICADA_SUSPEITA": "Pedido baixou mais de uma vez (conferir)",
    "ENTRADA_DUPLICADA_SUSPEITA": "Nota entrou mais de uma vez (conferir)", "LOTES_X_SALDO": "Lotes x saldo", "KIT": "Componente de kit",
    "FULL_ML": "Full: ML x Bling", "FULL_NEGATIVO": "Full negativo no Bling", "PENDENCIA_ANTES_BALANCO": "Pendência de antes do balanço (só documento)",
}
CAUSA = {"DEVOLUCAO_ML_SEM_REGISTRO", "DEVOLUCAO_SEM_NF", "VENDA_SEM_BAIXA", "REMESSA_FULL_SEM_NF", "RECEBIMENTO_SEM_ENTRADA", "NAO_ACHADO",
         "PEDIDO_CANCELADO_COM_BAIXA", "BAIXA_DUPLICADA", "ENTRADA_DUPLICADA", "RECEBIMENTO_A_MENOS", "ESTORNO_APOS_BALANCO"}
FULL = {"FULL_ML", "FULL_NEGATIVO"}


def n(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "?"
    return f"{v:+g}" if v else "0"


def quebra(txt, ini="  ", resto="    "):
    return "\n".join(textwrap.wrap(str(txt), W - 2, initial_indent=ini, subsequent_indent=resto)) or ini


def linha(ch="─"):
    print(c(ch * W, CINZA))


def caixa(titulo, cor, corpo):
    print(c("┌" + "─" * (W - 2) + "┐", cor))
    for l in titulo:
        print(c("│ ", cor) + l)
    print(c("└" + "─" * (W - 2) + "┘", cor))
    for l in corpo:
        print(l)


def secao(t):
    print()
    print(c(f" {t} ", NEG, BRANCO) + c(" " + "─" * (W - len(t) - 3), CINZA))


def mostrar(row):
    j = json.loads(row["laudo"]) if row.get("laudo") else {}
    ver = j.get("veredito") or {}
    fo = j.get("fontes") or {}
    ct = fo.get("contagem") or {}
    acao = ver.get("acao") or "VER"
    cor = ACAO_COR.get(acao, CINZA)

    print()
    linha("═")
    print(c(" ROBÔ INVESTIGADOR DE ESTOQUE", NEG, BRANCO) + c(f"   laudo #{row['id']} · {str(j.get('em') or '')[:16].replace('T', ' ')}", CINZA))
    linha("═")
    print(c(f" {j.get('nome') or row.get('nome') or ''}", NEG) + c(f"   SKU {j.get('sku') or row.get('sku')}", CINZA))
    if j.get("dif") is not None:
        dif = float(j["dif"])
        cont, blg = float(ct.get("contado") or 0), float(ct.get("bling_na_contagem") or 0)
        print(f" Contado {c(f'{cont:g}', NEG)}"
              + (f" + {ct.get('separados'):g} separados" if ct.get("separados") else "")
              + f"   ·   Bling na hora da contagem {c(f'{blg:g}', NEG)}"
              + (c(f" (contado em {ct['contado_em']})", CINZA) if ct.get("contado_em") else ""))
        cor_dif = VERDE if abs(dif) < 1 else (VERM if dif < 0 else AMAR)
        txt = "bateu" if abs(dif) < 1 else ("falta no galpão" if dif < 0 else "sobra no galpão")
        print(f" Diferença {c(n(dif), NEG, cor_dif)} ({txt})   ·   explicado pelo robô {c(n(j.get('explicado')), NEG)}")
    jan = fo.get("janela") or {}
    if jan:
        print(c(f" Conta de {jan.get('de', '')[:10]} até {jan.get('ate', '')[:10]} (corte: {jan.get('corte')})"
                + (f" · leu registros desde {jan['leu_desde']}" if jan.get("leu_desde") else ""), CINZA))

    print()
    caixa([c(f"VEREDITO: {ver.get('rotulo', '—').upper()}", NEG, cor) + c(f"   confiança {ver.get('nivel', '-')}", CINZA)],
          cor, [quebra(ver.get("texto") or "", "  ", "  ")])

    ach = j.get("achados") or []
    causas = [a for a in ach if a["tipo"] in CAUSA or a["tipo"] == "SEM_EXPLICACAO"]
    pistas = [a for a in ach if a not in causas and a["tipo"] not in FULL]
    full = [a for a in ach if a["tipo"] in FULL]
    for titulo, lst in (("O QUE EXPLICA A DIFERENÇA", causas), ("PISTAS (não entram na conta)", pistas), ("FULL (separado do galpão)", full)):
        if not lst:
            continue
        secao(titulo)
        for a in lst:
            t = a["tipo"]
            ic, ccor = (("✔", VERDE) if a.get("corrigido") else ("✖", VERM)) if t in CAUSA else \
                (("?", LARANJA) if t == "SEM_EXPLICACAO" else ("•", AMAR if a.get("grave") else CINZA))
            q = f"  {n(a.get('qtd'))}" if a.get("qtd") else ""
            print(" " + c(ic, NEG, ccor) + " " + c(ROTULO.get(t, t), NEG) + c(q, NEG, ccor))
            txt = a.get("texto") or ""
            principal, _, resto = txt.partition(" PARA O OPERADOR: ")
            principal, _, corr = principal.partition(" ROBÔ CORRIGIU: ")
            print(c(quebra(principal, "   ", "   "), CINZA if t not in CAUSA else 0))
            if corr:
                print(c(quebra("Robô corrigiu: " + corr, "   → ", "     "), VERDE))
            if resto:
                print(c(quebra("Para o operador: " + resto, "   → ", "     "), LARANJA))

    acoes = j.get("acoes") or []
    if acoes:
        secao("O QUE O ROBÔ FEZ")
        for a in acoes:
            ok = a.get("ok")
            alvo = f" · venda {a['venda']}" if a.get("venda") else ""
            alvo += f" · devolução #{a['devolucao']}" if a.get("devolucao") else ""
            print(" " + c("✔ feito  " if ok else "✖ não deu", NEG, VERDE if ok else LARANJA) + f" {a.get('o_que')}{c(alvo, CINZA)}"
                  + (c(f"  NF {a['nf']}", NEG, VERDE) if a.get("nf") else ""))
            if a.get("msg"):
                print(c(quebra(a["msg"], "     ", "     "), CINZA))

    conf = fo.get("conferido") or {}
    if conf.get("fontes"):
        secao("O QUE O ROBÔ CONFERIU (registros lidos na janela)")
        for f in conf["fontes"]:
            nn = int(f.get("n") or 0)
            mov = ""
            if f.get("entrou"):
                mov += c(f"  +{float(f['entrou']):g}", VERDE)
            if f.get("saiu"):
                mov += c(f"  -{float(f['saiu']):g}", VERM)
            det = c(f"  · {f['detalhe']}", CINZA) if f.get("detalhe") else ""
            ant = c(f"  (+{f['antes']} antes do balanço)", CINZA) if f.get("antes") else ""
            print(f"   {c('•' if nn else '○', NEG, BRANCO if nn else CINZA)} {f['fonte']:<34} " + (c(f"{nn:>3} registro(s)", NEG) if nn else c("  0 (nenhum registro)", CINZA)) + mov + ant + det)
        fj = conf.get("fora_da_janela") or {}
        if fj:
            print(c("   fora da janela (antes do balanço, não entram): " + ", ".join(f"{v} {k}" for k, v in fj.items()), CINZA))
        lt = conf.get("linha_do_tempo") or []
        if lt:
            secao(f"LINHA DO TEMPO ({conf.get('linha_n', len(lt))} movimentos" + (f", {conf['antes_n']} antes do balanço" if conf.get("antes_n") else "") + ")")
            FONTE = {"bling": "Bling", "wms_pedido": "Pedido", "wms_full": "Full", "wms_nf_entrada": "NF entrada", "wms_devolucao": "Devolução",
                     "ml_devolucao": "ML", "wms_nao_achado": "Não achei"}
            dentro = False
            for l in lt:
                if not l.get("antes") and not dentro:
                    dentro = True
                    if conf.get("antes_n"):
                        print(c(f"   ── balanço do Bling em {conf.get('balanco_em') or '?'}: daqui pra baixo entra na conta ──", AMAR))
                q = float(l.get("qtd") or 0)
                if l.get("antes"):
                    print(c(f"   {l.get('em', ''):<12} {FONTE.get(l.get('fonte'), l.get('fonte')):<11} {(f'{q:+g}' if q else '·'):>5}  {l.get('o_que', '')}" + (f"  {l['obs']}" if l.get("obs") else ""), CINZA))
                    continue
                qs = c(f"{q:+g}", NEG, VERDE if q > 0 else VERM) if q else c("  ·", CINZA)
                print(f"   {l.get('em', ''):<12} {FONTE.get(l.get('fonte'), l.get('fonte')):<11} {qs:>14}  {l.get('o_que', '')}" + (c(f"  {l['obs']}", CINZA) if l.get("obs") else ""))

    hist = fo.get("historico_devolucoes") or []
    if hist:
        secao(f"DEVOLUÇÕES DESTE PRODUTO ({len(hist)})")
        print(c(f"   {'#':>5}  {'venda':<18} {'qtd':>4}  {'status':<18} {'bipado':<6}  NF devolução", CINZA))
        for h in hist[:12]:
            nf = f"{h['nf']} ({h.get('nf_situacao') or '?'}{', robô' if h.get('nf_por') == 'ROBO' else ''})" if h.get("nf") else c("sem NF", LARANJA)
            print(f"   {h['id']:>5}  {str(h.get('venda') or '')[:18]:<18} {float(h.get('qtd') or 0):>4g}  {str(h.get('status') or '')[:18]:<18} "
                  + ("sim   " if h.get("bipado") else c("não   ", LARANJA)) + f"  {nf}")

    sug = j.get("sugestao") or []
    if sug:
        secao("O QUE FAZER")
        for i, s_ in enumerate(sug, 1):
            print(quebra(s_, f"  {i}. ", "     "))
    if j.get("avisos"):
        print()
        for a in j["avisos"]:
            print(c(quebra("aviso: " + a, "  ! ", "    "), AMAR))
    print()
    linha("═")
    print()


def main():
    from db import db_session
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--lista" in sys.argv:
        with db_session() as cx:
            rows = cx.execute("""SELECT l.id, l.sku, l.nome, l.resumo, l.laudo FROM inv_laudo l
                                  WHERE l.status='pronto' AND l.id IN (SELECT MAX(id) FROM inv_laudo WHERE status='pronto' GROUP BY sku)
                                  ORDER BY l.id DESC LIMIT 300""").fetchall()
        print()
        antigos = 0
        print(c(f" {'veredito':<22} {'dif':>7} {'expl':>6}  produto", NEG))
        linha()
        for r in rows:
            j = json.loads(r["laudo"] or "{}")
            v = j.get("veredito") or {}
            if not v:
                antigos += 1
                if "--antigos" not in sys.argv:
                    continue
            print(" " + c(f"{(v.get('rotulo') or 'laudo antigo')[:22]:<22}", ACAO_COR.get(v.get("acao"), CINZA)) +
                  f" {n(j.get('dif')):>7} {n(j.get('explicado')):>6}  {str(j.get('nome') or r['nome'] or r['sku'])[:W - 42]}")
        if antigos and "--antigos" not in sys.argv:
            print(c(f"\n {antigos} produto(s) só com laudo antigo (lógica de antes de 07/12): somem daqui quando o lote novo passar por eles.", CINZA))
        with db_session() as cx:
            st = {x["status"]: int(x["n"]) for x in cx.execute("SELECT status, COUNT(*) AS n FROM inv_laudo WHERE pedido_por IN ('LOTE','LOTE_COMPLETO') AND status IN ('fila','rodando') GROUP BY status").fetchall()}
        if st.get("fila") or st.get("rodando"):
            print(c(f" Lote em andamento: {st.get('fila', 0)} na fila, {st.get('rodando', 0)} rodando.", AMAR))
        print()
        return
    if not args:
        print(__doc__)
        return
    sku = args[0]
    if "--novo" in sys.argv:
        print(c("Investigando agora (Bling + Mercado Livre + WMS), leva 1 a 2 minutos…", CINZA), flush=True)
        py = os.path.join(BASE, "venv", "bin", "python")
        subprocess.run([py if os.path.exists(py) else sys.executable, "investigar_routes.py", "--sku", sku],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    kz = re.sub(r"[^A-Z0-9]", "", sku.upper())
    with db_session() as cx:
        r = cx.execute("SELECT * FROM inv_laudo WHERE (sku_key=? OR UPPER(sku)=?) AND status IN ('pronto','erro') ORDER BY id DESC LIMIT 1",
                       (kz, sku.upper())).fetchone()
    if not r:
        print(c(f"Nenhum laudo do SKU {sku}. Rode com --novo para investigar agora.", AMAR))
        return
    r = dict(r)
    if r["status"] == "erro":
        print(c(f"O último laudo de {sku} deu erro: {r.get('erro')}", VERM))
        return
    mostrar(r)


if __name__ == "__main__":
    main()
