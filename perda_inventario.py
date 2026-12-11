#!/usr/bin/env python3
"""Perda do inventário (Biel 11/12): TODOS os balanços feitos no Bling (depósito Local) desde o começo do inventário,
produto por produto, x custo de NF. Lê o histórico do próprio Bling (lançamentos do Controle de Estoques), então pega
robô, tela, acerto, fechamento, zerados e balanço feito na mão — o que mexeu no estoque, está aqui.

    venv/bin/python perda_inventario.py                    # todos os produtos que o inventário mexeu (~10 s cada)
    venv/bin/python perda_inventario.py --desde 2026-12-02 # data de início (padrão 02/12, começo do inventário geral)
    venv/bin/python perda_inventario.py --sku X            # um produto só

Ctrl+C (ou pkill) no meio: grava a planilha com o que já leu; rodando de novo no mesmo dia, continua de onde parou.
Planilha em downloads/investigar/.
"""
import json
import os
import re
import signal
import sys
import time
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:
    pass
from db import db_session  # noqa: E402

DESDE_PADRAO = "2026-12-02"
# custo de NF da planilha de divergências de 10/12 (mesma base do relatório da manhã)
CUSTOS_PLANILHA = {
    "17898259497722": 78.9, "175661522164": 392.0, "175661522479": 1297.2, "HU309-15CA": 320.0,
    "175661522149": 12.54, "175661521543": 638.28, "HU901-1BA": 48.54, "175661522318": 152.61,
    "175661522020": 159.26, "HU304-35CA": 45.06, "HU303-35CA": 39.89, "7898947170193": 2099.0,
    "HU295-11CE": 86.29, "HU601-1B": 39.17, "175661521425": 1629.35, "7908622801189": 2862.52,
    "175661521554": 408.32, "175661520857": 2481.38, "HU315-22E5AE": 392.56, "HU204-11CE": 81.26,
    "HU500-D5N(4)": 13.66, "HU601-1A": 58.84, "HU500-D6N(3)": 13.66, "175661521064": 1148.59,
    "V000211": 1090.0, "HU272-21CE": 135.57, "175661522282": 540.22, "HU506-1A": 44.67,
    "V000212": 1009.4, "175661522455": 124.0, "HU295-21CE": 84.9, "175661521753": 217.64,
    "HU502-1A": 29.79, "HU503-1B": 39.17, "HU500-D5N(5)": 10.88, "HU500-D6N(2)": 13.66,
    "175661522349": 23.09, "HU500-2Y(C)1": 10.39, "175661522160": 10.95, "7898695921143": 139.0,
    "175661521449": 0.6, "175661521675": 480.0, "71352900475": 117.8, "HU304-33CA": 39.17,
    "175661522317": 152.61, "HU500-D5N(2)": 13.66, "HU310-23CE": 39.17, "HU223-11DE": 80.66,
    "175661521754": 227.64, "HU302-25CA": 37.54, "175661522393": 1.02, "HU203-31CA": 86.29,
    "HU903-4BG": 56.84, "HU301-13CA": 39.17, "HU901-2BA": 48.54, "HU310-25CE": 45.06,
    "175661521450": 0.62, "7898947170189": 16.7, "175661520879": 92.83, "175661522374": 36.5,
    "175661522394": 1.02, "7898947170268": 70.23, "175661521163": 69.76, "175661521526": 9.0,
    "175661522388": 0.74, "7898748871654": 10.1, "HU638-1B": 39.17, "17898748872764": 2.7,
    "175661522342": 7.19, "175661522155": 9.57, "V000192": 2.86, "7898748871562": 2.9,
    "V000200": 2.47, "V000191": 2.86, "V000024": 9.67, "175661520702": 3.1,
    "175661522340": 4.52, "HU500-2L(2)": 14.23, "V000307": 13.18, "175661522205": 6.05,
    "175661522204": 5.65, "175661522399": 1.48, "175661521709": 0.98, "7898748871623": 5.4,
    "175661521444": 2.6,
}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _ku(s):
    return str(s or "").strip().upper()


def skus_do_inventario(dia_ini, ts_ini):
    """SKUs que o inventário pode ter mexido no Bling: divergência decidida (robô, tela, acerto, fechamento) e contagem
    gravada pelo sistema (AJUSTE = acerto/fechamento, ROBO = zerado)."""
    out = {}
    with db_session() as c:
        for r in c.execute("""SELECT sku, nome FROM inv_divergencia WHERE COALESCE(decidido_em,0)>=? AND status IN ('substituida','resolvida','fechando')
                               AND COALESCE(decidido_por,'')<>'SCANNER'""", (ts_ini,)).fetchall():
            if r["sku"]:
                out.setdefault(_ku(r["sku"]), (str(r["sku"]).strip(), r["nome"] or ""))
        for r in c.execute("SELECT sku, nome FROM inv_scan WHERE dia>=? AND por IN ('AJUSTE','ROBO')", (dia_ini,)).fetchall():
            if r["sku"]:
                out.setdefault(_ku(r["sku"]), (str(r["sku"]).strip(), r["nome"] or ""))
    return out


def _custo_wms():
    try:
        import relatorio_estoque as RE
        return {k.upper(): v for k, v in (RE._ultimo_custo_nf() or {}).items()}
    except Exception as e:
        print(f"   (sem custo das notas do Recebimento: {e})", flush=True)
        return {}


def balancos(lanc, desde_dt):
    """Lançamentos do Bling -> balanços desde a data, do mais antigo pro mais novo, com antes/depois."""
    import investigar_routes as I
    out = []
    for x in lanc:
        if not I._eh_balanco(x):
            continue
        try:
            em = datetime.fromisoformat(str(x.get("em")))
        except Exception:
            continue
        if em < desde_dt:
            continue
        novo = x.get("balanco") if x.get("balanco") is not None else x.get("qtd")
        ant = x.get("saldo_anterior")
        out.append({"em": em, "antes": ant, "depois": novo, "obs": x.get("obs") or "", "usuario": x.get("usuario") or "",
                    "ajuste": (float(novo) - float(ant)) if (novo is not None and ant is not None) else None})
    out.sort(key=lambda b: b["em"])
    return out


def main():
    import investigar_routes as I
    desde = sys.argv[sys.argv.index("--desde") + 1] if "--desde" in sys.argv else DESDE_PADRAO
    so = sys.argv[sys.argv.index("--sku") + 1] if "--sku" in sys.argv else None
    desde_dt = datetime.strptime(desde, "%Y-%m-%d").replace(tzinfo=I.BRT)
    skus = skus_do_inventario(desde, int(desde_dt.timestamp()))
    if so:
        skus = {_ku(so): skus.get(_ku(so), (so, ""))}
    print(f">> {len(skus)} produtos que o inventário mexeu desde {desde_dt:%d/%m} · ~{len(skus) * 12 / 60:.0f} min (Ctrl+C grava o que já leu)", flush=True)
    pasta = os.path.join(BASE_DIR, "downloads", "investigar")
    os.makedirs(pasta, exist_ok=True)
    cache_arq = os.path.join(pasta, f".perda_{desde}_{datetime.now(I.BRT):%Y%m%d}.json")
    cache = {}
    if os.path.exists(cache_arq) and not so:
        try:
            cache = json.load(open(cache_arq, encoding="utf-8"))
            print(f"   {len(cache)} já lidos antes (cache de hoje)", flush=True)
        except Exception:
            cache = {}
    cwms = _custo_wms()
    bs = I._bling()
    dep = I._deposito_local()
    signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    t0 = time.time()
    feitos = 0
    try:
        for i, (ku, (sku, nome)) in enumerate(sorted(skus.items()), 1):
            if ku in cache:
                continue
            reg = {"sku": sku, "nome": nome}
            try:
                pid, det = I._produto(bs, sku)
                reg["nome"] = det.get("nome") or nome
                reg["agora"] = I._saldos(bs, pid).get(str(dep))
                bl = balancos(I._lancamentos_bling(pid, dep, desde_dt), desde_dt)
                reg["balancos"] = [{**b, "em": b["em"].isoformat()} for b in bl]
                c_pl = CUSTOS_PLANILHA.get(sku) or CUSTOS_PLANILHA.get(ku)
                c_wms = (cwms.get(ku) or (None,))[0]
                try:
                    import relatorio_estoque as RE
                    c_cad, _ = RE._custo_do_detalhe(det)
                except Exception:
                    c_cad = None
                if c_pl:
                    reg["custo"], reg["origem"] = c_pl, "NF (planilha 10/12)"
                elif c_wms:
                    reg["custo"], reg["origem"] = c_wms, "NF conferida no WMS"
                elif c_cad:
                    reg["custo"], reg["origem"] = c_cad, "cadastro do Bling"
                else:
                    reg["custo"], reg["origem"] = None, "sem custo"
            except KeyboardInterrupt:
                raise
            except Exception as e:
                reg["erro"] = f"{type(e).__name__}: {str(e)[:120]}"
            cache[ku] = reg
            feitos += 1
            if feitos % 5 == 0:
                json.dump(cache, open(cache_arq, "w", encoding="utf-8"), ensure_ascii=False, default=str)
            aj = sum((b["ajuste"] or 0) for b in reg.get("balancos") or [])
            falta = len(skus) - len(cache)
            eta = (time.time() - t0) / max(feitos, 1) * falta / 60
            print(f"   {len(cache):>4}/{len(skus)} {sku:<16} {str(reg.get('nome'))[:40]:<40} "
                  + (f"ERRO {reg['erro'][:60]}" if reg.get("erro") else f"{len(reg.get('balancos') or [])} balanço(s) {aj:+g}")
                  + f"   (~{eta:.0f} min)", flush=True)
    except KeyboardInterrupt:
        print("\n   PAROU: gravo a planilha com o que já li (rodando de novo hoje, continua daqui)", flush=True)
    json.dump(cache, open(cache_arq, "w", encoding="utf-8"), ensure_ascii=False, default=str)
    planilha(cache, desde_dt, pasta, len(skus))


def planilha(cache, desde_dt, pasta, total):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    regs = [r for r in cache.values() if r.get("balancos")]
    erros = [r for r in cache.values() if r.get("erro")]
    for r in regs:
        r["ajuste"] = sum((b["ajuste"] or 0) for b in r["balancos"])
        r["sem_antes"] = any(b["ajuste"] is None for b in r["balancos"])
    regs.sort(key=lambda r: (r["ajuste"] * (r.get("custo") or 0), r["ajuste"]))
    AR = "Arial"
    f, fb = Font(name=AR, size=10), Font(name=AR, size=10, bold=True)
    fh = Font(name=AR, size=10, bold=True, color="FFFFFF")
    azul = PatternFill("solid", fgColor="1F3864")
    s = Side(style="thin", color="D9D9D9")
    borda = Border(left=s, right=s, top=s, bottom=s)
    moeda = '"R$" #,##0.00;-"R$" #,##0.00;"-"'
    un = '#,##0;-#,##0;0'
    wb = Workbook()
    ws = wb.active
    ws.title = "Por produto"
    cab = ["SKU", "Produto", "Bling antes do 1º balanço", "Ajuste dos balanços (un)", "Bling agora", "Custo unit. (R$)",
           "Valor do ajuste (R$)", "Origem do custo", "Nº de balanços", "Balanços (data: antes -> depois)"]
    ws.append(cab)
    for c_ in ws[1]:
        c_.font, c_.fill, c_.border = fh, azul, borda
        c_.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 40
    for i, r in enumerate(regs, 2):
        bl = r["balancos"]
        hist = " | ".join(f"{datetime.fromisoformat(b['em']):%d/%m %H:%M}: {b['antes'] if b['antes'] is not None else '?'} -> {b['depois']}"
                          for b in bl)
        vals = [r["sku"], r["nome"], bl[0]["antes"], r["ajuste"], r.get("agora"), r.get("custo"), f'=IF(F{i}="","",D{i}*F{i})',
                r.get("origem"), len(bl), hist[:3000]]
        for col, v in enumerate(vals, 1):
            c_ = ws.cell(row=i, column=col, value=v)
            c_.font, c_.border = f, borda
        ws.cell(row=i, column=1).number_format = "@"
        for col in (3, 4, 5, 9):
            ws.cell(row=i, column=col).number_format = un
        for col in (6, 7):
            ws.cell(row=i, column=col).number_format = moeda
    ult = len(regs) + 1
    t = ult + 1
    ws.cell(row=t, column=2, value=f"TOTAL — {len(regs)} produtos com balanço").font = fb
    for col, frm, fmt in ((4, f"=SUM(D2:D{ult})", un), (7, f"=SUM(G2:G{ult})", moeda), (9, f"=SUM(I2:I{ult})", un)):
        c_ = ws.cell(row=t, column=col, value=frm)
        c_.font, c_.number_format = fb, fmt
    for col, w in zip("ABCDEFGHIJ", (16, 46, 12, 12, 10, 12, 15, 20, 9, 90)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:J{ult}"

    wb2 = wb.create_sheet("Balanços")
    wb2.append(["SKU", "Produto", "Data", "Antes", "Depois", "Ajuste", "Usuário", "Observação no Bling"])
    for c_ in wb2[1]:
        c_.font, c_.fill = fh, azul
    for r in regs:
        for b in r["balancos"]:
            wb2.append([r["sku"], r["nome"], datetime.fromisoformat(b["em"]).strftime("%d/%m/%Y %H:%M"), b["antes"], b["depois"], b["ajuste"],
                        b["usuario"], b["obs"]])
    for col, w in zip("ABCDEFGH", (16, 40, 16, 9, 9, 9, 16, 100)):
        wb2.column_dimensions[col].width = w

    rs = wb.create_sheet("Resumo", 0)
    rs["A1"] = f"Perda do inventário — balanços no Bling desde {desde_dt:%d/%m/%Y} (depósito Local)"
    rs["A1"].font = Font(name=AR, size=14, bold=True)
    rs["A2"] = f"Gerado em {datetime.now(desde_dt.tzinfo):%d/%m/%Y %H:%M}. Lido no histórico do próprio Bling: robô, tela, acertos, fechamento e zerados."
    rs["A2"].font = Font(name=AR, size=10, color="595959")
    P = "'Por produto'"
    hd = ["", "Produtos", "Unidades", "Valor (R$)"]
    for i, h in enumerate(hd, 1):
        c_ = rs.cell(row=4, column=i, value=h)
        c_.font, c_.fill = fh, azul
    lin = [("Perda (balanço tirou do estoque)", f'=COUNTIF({P}!D2:D{ult},"<0")', f'=SUMIF({P}!D2:D{ult},"<0")', f'=SUMIF({P}!G2:G{ult},"<0")'),
           ("Sobra (balanço pôs no estoque)", f'=COUNTIF({P}!D2:D{ult},">0")', f'=SUMIF({P}!D2:D{ult},">0")', f'=SUMIF({P}!G2:G{ult},">0")'),
           ("Resultado líquido", f"=B5+B6", f"=C5+C6", f"=D5+D6")]
    for r_, (a, b, c2, d) in enumerate(lin, 5):
        rs.cell(row=r_, column=1, value=a).font = fb if r_ == 7 else f
        for col, v in ((2, b), (3, c2), (4, d)):
            c_ = rs.cell(row=r_, column=col, value=v)
            c_.font = fb if r_ == 7 else f
            c_.number_format = moeda if col == 4 else un
    sem_custo = [r for r in regs if not r.get("custo")]
    notas = [f"Produtos lidos: {len(cache)} de {total}" + ("" if len(cache) >= total else " (parou no meio: rode de novo pra completar)"),
             f"Sem custo (não entram no R$): {len(sem_custo)}" + (": " + ", ".join(r["sku"] for r in sem_custo[:15]) if sem_custo else ""),
             f"Com erro na leitura do Bling: {len(erros)}" + (": " + ", ".join(r["sku"] for r in erros[:15]) if erros else ""),
             "Ajuste = soma de (depois - antes) de cada balanço. Vendas e entradas de nota NÃO entram: só o que o balanço mexeu."]
    for i, t_ in enumerate(notas, 9):
        rs.cell(row=i, column=1, value=t_).font = f
    rs.column_dimensions["A"].width = 46
    for col in "BCD":
        rs.column_dimensions[col].width = 16
    arq = os.path.join(pasta, f"Perda do inventario {datetime.now(desde_dt.tzinfo):%d-%m-%Y %H%M}.xlsx")
    wb.save(arq)
    perda = sum(r["ajuste"] * (r.get("custo") or 0) for r in regs if r["ajuste"] < 0)
    sobra = sum(r["ajuste"] * (r.get("custo") or 0) for r in regs if r["ajuste"] > 0)
    print(f"\n>> {len(regs)} produtos com balanço · perda {sum(r['ajuste'] for r in regs if r['ajuste'] < 0):+g} un (R$ {perda:,.2f}) · "
          f"sobra {sum(r['ajuste'] for r in regs if r['ajuste'] > 0):+g} un (R$ {sobra:,.2f}) · líquido R$ {perda + sobra:,.2f}")
    print(f">> sem custo: {len(sem_custo)} · erro de leitura: {len(erros)}")
    print(f"Planilha: {arq}")


if __name__ == "__main__":
    main()
