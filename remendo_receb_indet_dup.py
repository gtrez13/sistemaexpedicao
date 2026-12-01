#!/usr/bin/env python3
"""Remendo 01/12: série + 'Sem lote / não vence' não gravava — o UPDATE de receb_itens repetia 'validade=?' / 'lote=?'
(uma vez pelo campo da tela, outra pela _lote_serie_sets) e o Postgres recusa 'multiple assignments to same column'.
Agora a _lote_serie_sets tira a atribuição anterior da mesma coluna antes de pôr a dela. Backup .bak_indetdup_<ts>."""
import sys, time, shutil
p = sys.argv[1] if len(sys.argv) > 1 else "recebimento_routes.py"
s = open(p, encoding="utf-8").read()
if "_set_col(" in s:
    print("já remendado"); sys.exit(0)
A = '''def _lote_serie_sets(d, sets, args):
    """Campos lote/série/validade/indeterminada vindos da tela -> SETs do UPDATE. Série sem lote vira o lote (o Bling e a
    etiqueta usam o lote como identificador). Validade digitada desliga 'indeterminada' e vice-versa."""
    if d.get("serie") is not None and "serie" in d:
        sr = str(d["serie"] or "").strip()[:60] or None
        sets.append("serie=?"); args.append(sr)
        if sr and not str(d.get("lote") or "").strip():
            sets.append("lote=?"); args.append(sr)
    if d.get("validade_indet") in (1, True, "1", "true"):
        sets.append("validade_indet=?"); args.append("1")
        sets.append("validade=?"); args.append(None)
    elif d.get("validade"):
        sets.append("validade_indet=?"); args.append(None)
'''
B = '''def _set_col(sets, args, col, val):
    """Põe col=? no UPDATE trocando uma atribuição anterior da mesma coluna (Postgres recusa a coluna repetida)."""
    for i, sdef in enumerate(sets):
        if sdef.split("=", 1)[0].strip() == col:
            sets[i] = f"{col}=?"; args[i] = val
            return
    sets.append(f"{col}=?"); args.append(val)


def _lote_serie_sets(d, sets, args):
    """Campos lote/série/validade/indeterminada vindos da tela -> SETs do UPDATE. Série sem lote vira o lote (o Bling e a
    etiqueta usam o lote como identificador). Validade digitada desliga 'indeterminada' e vice-versa.
    01/12: sem repetir coluna no UPDATE (série + 'sem lote / não vence' não gravava)."""
    if d.get("serie") is not None and "serie" in d:
        sr = str(d["serie"] or "").strip()[:60] or None
        _set_col(sets, args, "serie", sr)
        if sr and not str(d.get("lote") or "").strip():
            _set_col(sets, args, "lote", sr)
    if d.get("validade_indet") in (1, True, "1", "true"):
        _set_col(sets, args, "validade_indet", "1")
        _set_col(sets, args, "validade", None)
    elif d.get("validade"):
        _set_col(sets, args, "validade_indet", None)
'''
if s.count(A) != 1:
    print("âncora não encontrada: _lote_serie_sets"); sys.exit(2)
s = s.replace(A, B)
bak = f"{p}.bak_indetdup_{time.strftime('%Y%m%d%H%M%S')}"
shutil.copy2(p, bak); open(p, "w", encoding="utf-8").write(s); compile(s, p, "exec")
print(f"OK remendado. backup: {bak}")
