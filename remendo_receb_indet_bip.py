#!/usr/bin/env python3
"""Remendo 01/12 (2): item marcado 'Sem lote / não vence' NUNCA mais pede lote (nem no bip, nem no confirmar).
Backup .bak_indetbip_<ts>."""
import sys, time, shutil
p = sys.argv[1] if len(sys.argv) > 1 else "recebimento_routes.py"
s = open(p, encoding="utf-8").read()
A = '"precisa_lote": EXIGIR_LOTE and not (_tem_lote(novo) and _tem_validade(novo))'
B = '"precisa_lote": EXIGIR_LOTE and not _indeterminada(novo) and not (_tem_lote(novo) and _tem_validade(novo))'
if B in s:
    print("já remendado"); sys.exit(0)
if "_indeterminada(" not in s:
    print("rode antes o remendo_receb_semlote.py"); sys.exit(2)
n = s.count(A)
if n < 1:
    print("âncora não encontrada"); sys.exit(2)
s = s.replace(A, B)
bak = f"{p}.bak_indetbip_{time.strftime('%Y%m%d%H%M%S')}"
shutil.copy2(p, bak); open(p, "w", encoding="utf-8").write(s); compile(s, p, "exec")
print(f"OK remendado ({n} lugares). backup: {bak}")
