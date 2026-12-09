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


def _ultimo_custo_nf():
    """sku -> (valor_unit, numero NF, data) da última NF conferida no WMS."""
    out = {}
    try:
        with db_session() as c:
            rows = c.execute("""SELECT i.sku, i.valor_unit, n.numero, n.criado_em
                                  FROM receb_itens i JOIN receb_notas n ON n.id = i.nota_id
                                 WHERE i.sku IS NOT NULL AND i.sku <> '' AND i.valor_unit IS NOT NULL
                                 ORDER BY n.criado_em DESC, i.id DESC""").fetchall()
        for r in rows:
            k = str(r["sku"]).strip().upper()
            if k not in out:
                out[k] = (float(r["valor_unit"] or 0), r["numero"], r["criado_em"])
    except Exception as e:
        print(f"   (sem custo das NFs do WMS: {e})", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--so-com-saldo", action="store_true")
    ap.add_argument("--total", action="store_true", help="estoque = todos os depósitos (padrão: só o Local)")
    ap.add_argument("--sem-detalhe", action="store_true", help="não busca o custo no detalhe do produto (muito mais rápido)")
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

    # 3) custo: detalhe do produto (só quem ainda não tem)
    if not a.sem_detalhe:
        falta = [p for p in produtos if not p["custo"] and (est(p) or 0) > 0]   # sem saldo não pesa: não gasta chamada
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

    produtos.sort(key=lambda p: (p["nome"] or "").lower())
    print(f">> {len(produtos)} produtos, {sum(1 for p in produtos if p['custo'])} com custo, {b.chamadas} chamadas, {int(time.time() - ini)} s", flush=True)

    # 5) arquivos
    pasta = os.path.join(BASE_DIR, "downloads", "investigar")
    os.makedirs(pasta, exist_ok=True)
    stamp = datetime.now().strftime("%d-%m-%Y %H%M")
    csv_path = os.path.join(pasta, f"Estoque e custo {stamp}.csv")
    with open(csv_path, "w", encoding="utf-8-sig") as f:
        f.write("NOME DO PRODUTO;SKU;ESTOQUE;CUSTO DE NOTA DO PRODUTO;ORIGEM DO CUSTO;CUSTO ULTIMA NF WMS;NF WMS\n")
        for p in produtos:
            f.write(";".join([
                (p["nome"] or "").replace(";", ","), p["sku"], f"{(est(p) or 0):g}".replace(".", ","),
                (f"{p['custo']:.2f}".replace(".", ",") if p["custo"] else ""), p["custo_origem"] or "",
                (f"{p['custo_nf_wms']:.2f}".replace(".", ",") if p["custo_nf_wms"] else ""), str(p["nf_wms"] or "")]) + "\n")
    print(f"CSV: {csv_path}")
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.table import Table, TableStyleInfo
        wb = Workbook()
        ws = wb.active
        ws.title = "Estoque"
        cab = ["NOME DO PRODUTO", "SKU", "ESTOQUE", "CUSTO DE NOTA DO PRODUTO", "VALOR EM ESTOQUE", "ORIGEM DO CUSTO", "CUSTO ÚLTIMA NF (WMS)", "NF (WMS)"]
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
            ws.cell(row=r, column=7, value=p["custo_nf_wms"])
            ws.cell(row=r, column=8, value=p["nf_wms"])
            ws.cell(row=r, column=3).number_format = "#,##0"
            for col in (4, 5, 7):
                ws.cell(row=r, column=col).number_format = 'R$ #,##0.00'
            for col in range(1, 9):
                ws.cell(row=r, column=col).font = Font(name="Arial", size=10)
        n = len(produtos) + 1
        tot = n + 1
        ws.cell(row=tot, column=1, value="TOTAL").font = Font(name="Arial", bold=True)
        ws.cell(row=tot, column=3, value=f"=SUM(C2:C{n})").font = Font(name="Arial", bold=True)
        ws.cell(row=tot, column=5, value=f"=SUM(E2:E{n})").font = Font(name="Arial", bold=True)
        ws.cell(row=tot, column=3).number_format = "#,##0"
        ws.cell(row=tot, column=5).number_format = 'R$ #,##0.00'
        for col, w in zip("ABCDEFGH", (60, 18, 11, 16, 16, 26, 16, 10)):
            ws.column_dimensions[col].width = w
        if produtos:
            tab = Table(displayName="Estoque", ref=f"A1:H{n}")
            tab.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
            ws.add_table(tab)
        ws.freeze_panes = "A2"
        ws.cell(row=tot + 2, column=1, value=f"Gerado em {datetime.now().strftime('%d/%m/%Y %H:%M')} · estoque = {'todos os depósitos' if a.total else 'depósito Local (' + dep + ')'} · custo = cadastro do produto no Bling; quando não tem, a última NF conferida no WMS").font = Font(name="Arial", size=9, color="666666")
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
