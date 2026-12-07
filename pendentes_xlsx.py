"""Planilha das divergências que o robô não fechou sozinho (pro gerente de estoque).
Biel 07/12: "monta um excel lindo". Usado por `investigar_routes.py --pendentes` (gera junto com o .txt).

gerar(linhas, arq) — linhas: [{grupo, grupo_txt, nome, sku, contado, bling, dif, achou, detalhes:[str], robo}]
"""
import re
from collections import OrderedDict
from datetime import datetime

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

AZUL = "1F3864"
CINZA = "F2F2F2"
VERDE = "E2EFDA"
VERM = "FCE4D6"
AMAR = "FFF2CC"
FONTE = "Arial"
COR_GRUPO = {"corrigir": "FCE4D6", "olhar": "FFF2CC", "segurado": "F8CBAD", "unidade": "DDEBF7", "fila": "EDEDED", "outros": "EDEDED"}
ORDEM = ["corrigir", "olhar", "segurado", "unidade", "fila", "outros"]
ACAO = {
    "corrigir": "Corrigir no Bling pela origem (estornar baixa dupla, lançar saída/entrada, gerar NF). A divergência fecha sozinha.",
    "olhar": "Perguntar a quem lançou/transferiu. Se a contagem vale: --balancar --fazer --sku <SKU> --forcar",
    "segurado": "Conferir a prateleira. Confirmado: --balancar --fazer --sku <SKU> --forcar",
    "unidade": "Recontar em UNIDADES (abrir a caixa). Depois o robô fecha.",
    "fila": "Aguardar o laudo do robô.",
    "outros": "Ver na tela de Divergências.",
}


def _fonte(b=False, cor="000000", tam=10):
    return Font(name=FONTE, bold=b, color=cor, size=tam)


def _cab(ws, row, cols, fill=AZUL):
    for i, t in enumerate(cols, 1):
        c = ws.cell(row=row, column=i, value=t)
        c.font = Font(name=FONTE, bold=True, color="FFFFFF", size=10)
        c.fill = PatternFill("solid", fgColor=fill)
        c.alignment = Alignment(vertical="center", wrap_text=True)
        c.border = Border(bottom=Side(style="thin", color="999999"))


def _acoes(linhas):
    """Agrupa os documentos citados nos detalhes: 1 pedido/NF -> N produtos. É o que o gerente ataca primeiro."""
    acoes = OrderedDict()

    def add(chave, tipo, o_que, l):
        a = acoes.setdefault(chave, {"tipo": tipo, "doc": chave, "o_que": o_que, "produtos": []})
        if l["nome"] not in [p[0] for p in a["produtos"]]:
            a["produtos"].append((l["nome"], l["sku"], l["dif"]))

    for l in linhas:
        for d in l.get("detalhes") or []:
            s = d
            if "baixaram o estoque a mais" in s:
                for m in re.finditer(r"pedido (\d+) tinha (\d+) e baixou (\d+)", s):
                    add(f"Pedido {m.group(1)}", "Baixa em dobro", f"tinha {m.group(2)} e baixou {m.group(3)}: estornar a baixa repetida", l)
            elif "expedido(s) pelo WMS" in s and "sem saída" in s:
                for m in re.finditer(r"PV (\d+) / (\S+) \(([^,]+), (\d+)\)", s):
                    add(f"PV {m.group(1)}", "Venda sem baixa", f"{m.group(3)}: lançar a saída do pedido no Bling", l)
            elif "conferida(s) no galpão" in s and "entrada ainda não foi lançada" in s:
                for m in re.finditer(r"NF (\d+) ([^(]+?) \(", s):
                    add(f"NF {m.group(1)}", "Entrada não lançada", f"{m.group(2).strip()}: terminar a entrada no Recebimento", l)
            elif "não passaram pela conferência" in s:
                for m in re.finditer(r"Nota fiscal (\d+) \(([\d/]+), \+(\d+)\)", s):
                    add(f"NF {m.group(1)}", "Entrada sem conferência", f"entrou no Bling em {m.group(2)} sem passar pelo Recebimento", l)
            elif "estorno(s) de pedido feitos DEPOIS" in s:
                for m in re.finditer(r"(\d\d/\d\d) pedido (\d+) \+(\d+)", s):
                    add(f"Pedido {m.group(2)}", "Estorno depois do balanço", f"estornado em {m.group(1)} (+{m.group(3)}): conferir se devia voltar estoque", l)
            elif "lançamento(s) manual(is)" in s:
                for m in re.finditer(r"(\d\d/\d\d) ([+-]\d+)(?: \(([^)]{0,60})\))?", s.split(":", 1)[-1]):
                    add(f"Lançamento manual {m.group(1)}", "Lançamento manual", (m.group(3) or "sem observação").strip(), l)
            elif "transferência(s) do Local" in s:
                add("Transferências entre depósitos", "Transferência", "conferir se o produto está no outro depósito do Bling", l)
            elif "CANCELADO" in s:
                for m in re.finditer(r"PV (\d+) \(([\d/]+), (\d+)", s):
                    add(f"PV {m.group(1)}", "Pedido cancelado com baixa", f"cancelado e não estornou ({m.group(3)} un.)", l)
            elif "sem nota de devolução" in s:
                for m in re.finditer(r"venda (\d{12,})", s):
                    add(f"Devolução venda {m.group(1)}", "Devolução sem NF", "gerar a NF de devolução (robô faz: --devolucoes)", l)
            elif "nunca conferida(s) no galpão" in s:
                for m in re.finditer(r"venda (\d{12,})", s):
                    add(f"Devolução venda {m.group(1)}", "Devolução não conferida", "achar a caixa e conferir na prancheta", l)
    return sorted(acoes.values(), key=lambda a: -len(a["produtos"]))


def gerar(linhas, arq, titulo="Divergências do inventário que o robô não fechou sozinho"):
    wb = Workbook()
    agora = datetime.now().strftime("%d/%m/%Y %H:%M")

    # ── Resumo ──
    ws = wb.active
    ws.title = "Resumo"
    ws["A1"] = titulo
    ws["A1"].font = _fonte(True, AZUL, 14)
    ws["A2"] = f"Gerado em {agora} pelo robô investigador do WMS"
    ws["A2"].font = _fonte(False, "666666", 9)
    _cab(ws, 4, ["Grupo", "Produtos", "O que fazer"])
    r = 5
    por_grupo = {g: [l for l in linhas if l["grupo"] == g] for g in ORDEM}
    for g in ORDEM:
        if not por_grupo[g]:
            continue
        nome = por_grupo[g][0].get("grupo_txt") or g
        ws.cell(row=r, column=1, value=nome).font = _fonte(True)
        ws.cell(row=r, column=1).fill = PatternFill("solid", fgColor=COR_GRUPO[g])
        ws.cell(row=r, column=2, value=len(por_grupo[g])).font = _fonte()
        ws.cell(row=r, column=2).alignment = Alignment(horizontal="center")
        ws.cell(row=r, column=3, value=ACAO[g]).font = _fonte()
        ws.cell(row=r, column=3).alignment = Alignment(wrap_text=True, vertical="top")
        r += 1
    ws.cell(row=r, column=1, value="Total").font = _fonte(True)
    ws.cell(row=r, column=2, value=f"=SUM(B5:B{r - 1})").font = _fonte(True)
    ws.cell(row=r, column=2).alignment = Alignment(horizontal="center")
    r += 2
    ws.cell(row=r, column=1, value="Como ler as abas").font = _fonte(True, AZUL, 11)
    r += 1
    for t in ("Ações: um documento (pedido, NF, lançamento) e todos os produtos que ele afeta. Corrigir um pedido fecha vários produtos de uma vez.",
              "Produtos: um por linha, com contado, Bling na hora da contagem, diferença, o que o robô achou e o que ele sugere. Filtre pela coluna Grupo.",
              "Diferença positiva = sobra no galpão (contou mais que o Bling). Negativa = falta.",
              "Nenhum número desta planilha mexe no Bling. Quem decide é o gerente; o robô só aponta."):
        ws.cell(row=r, column=1, value="• " + t).font = _fonte()
        ws.cell(row=r, column=1).alignment = Alignment(wrap_text=True, vertical="top")
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        ws.row_dimensions[r].height = 30
        r += 1
    ws.column_dimensions["A"].width = 44
    ws.column_dimensions["B"].width = 11
    ws.column_dimensions["C"].width = 90
    ws.freeze_panes = "A5"

    # ── Ações ──
    wa = wb.create_sheet("Ações")
    cols = ["Documento", "Tipo", "O que aconteceu", "Produtos afetados", "Nº produtos", "Soma das diferenças", "Feito?"]
    _cab(wa, 1, cols)
    acoes = _acoes(linhas)
    for i, a in enumerate(acoes, 2):
        wa.cell(row=i, column=1, value=a["doc"]).font = _fonte(True)
        wa.cell(row=i, column=2, value=a["tipo"]).font = _fonte()
        wa.cell(row=i, column=3, value=a["o_que"]).font = _fonte()
        wa.cell(row=i, column=4, value="\n".join(f"{n} [{s}] ({d:+g})" for n, s, d in a["produtos"])).font = _fonte()
        wa.cell(row=i, column=5, value=len(a["produtos"])).font = _fonte()
        wa.cell(row=i, column=6, value=sum(d for _, _, d in a["produtos"])).font = _fonte()
        wa.cell(row=i, column=6).number_format = "+#,##0;-#,##0;0"
        for c in range(1, 8):
            wa.cell(row=i, column=c).alignment = Alignment(wrap_text=True, vertical="top")
            wa.cell(row=i, column=c).border = Border(bottom=Side(style="hair", color="BBBBBB"))
    for col, w in zip("ABCDEFG", (26, 24, 52, 70, 11, 14, 10)):
        wa.column_dimensions[col].width = w
    if acoes:
        tab = Table(displayName="Acoes", ref=f"A1:G{len(acoes) + 1}")
        tab.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        wa.add_table(tab)
    wa.freeze_panes = "A2"

    # ── Produtos ──
    wp = wb.create_sheet("Produtos")
    cols = ["Grupo", "Produto", "SKU", "Contado", "Bling na contagem", "Diferença", "O que o robô achou", "Detalhes", "Robô diz", "O que fazer", "Decisão do gerente"]
    _cab(wp, 1, cols)
    ordem = {g: i for i, g in enumerate(ORDEM)}
    linhas_ord = sorted(linhas, key=lambda l: (ordem.get(l["grupo"], 9), -abs(l.get("dif") or 0)))
    for i, l in enumerate(linhas_ord, 2):
        vals = [l.get("grupo_txt") or l["grupo"], l["nome"], l["sku"], l.get("contado"), l.get("bling"), l.get("dif"),
                l.get("achou") or "", "\n".join(l.get("detalhes") or []), l.get("robo") or "", ACAO.get(l["grupo"], ""), ""]
        for c, v in enumerate(vals, 1):
            cell = wp.cell(row=i, column=c, value=v)
            cell.font = _fonte(c == 2)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=Side(style="hair", color="BBBBBB"))
        wp.cell(row=i, column=1).fill = PatternFill("solid", fgColor=COR_GRUPO.get(l["grupo"], CINZA))
        for c in (4, 5, 6):
            wp.cell(row=i, column=c).number_format = "#,##0;-#,##0;0" if c != 6 else "+#,##0;-#,##0;0"
            wp.cell(row=i, column=c).alignment = Alignment(horizontal="center", vertical="top")
        wp.cell(row=i, column=11).fill = PatternFill("solid", fgColor="FFFFE0")
    n = len(linhas_ord) + 1
    for col, w in zip("ABCDEFGHIJK", (22, 46, 16, 9, 11, 10, 48, 70, 48, 44, 26)):
        wp.column_dimensions[col].width = w
    if linhas_ord:
        tab = Table(displayName="Produtos", ref=f"A1:K{n}")
        tab.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=False)
        wp.add_table(tab)
        wp.conditional_formatting.add(f"F2:F{n}", CellIsRule(operator="lessThan", formula=["0"], fill=PatternFill("solid", fgColor=VERM), font=Font(name=FONTE, color="9C0006", bold=True)))
        wp.conditional_formatting.add(f"F2:F{n}", CellIsRule(operator="greaterThan", formula=["0"], fill=PatternFill("solid", fgColor=VERDE), font=Font(name=FONTE, color="006100", bold=True)))
    wp.freeze_panes = "D2"
    wp.sheet_properties.tabColor = AZUL

    wb.save(arq)
    return arq
