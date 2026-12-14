#!/usr/bin/env bash
# 14/12: o Bling passou a mandar Content-Security-Policy sem 'unsafe-eval'. Os robôs (emissão de NF, entrada, estrutura...)
# usam page.wait_for_function / evaluate com texto e quebram com "EvalError: Refused to evaluate a string as JavaScript".
# Liga bypass_csp=True em todo new_context / launch_persistent_context dos .py desta pasta (fora do venv).
# Faz backup de cada arquivo, confere a sintaxe, reinicia o serviço da pasta e volta tudo sozinho se não subir.
# Uso, dentro da pasta do backend: bash ligar_bypass_csp.sh
set -e
[ -f app.py ] || { echo "rode dentro da pasta do backend"; exit 1; }
case "$PWD" in *RussianL*) SVC=wms-russia.service;; *EuropaD*) SVC=wms-europa.service;; *) echo "pasta desconhecida"; exit 1;; esac
PY=venv/bin/python; [ -x "$PY" ] || PY=python3
TS=$(date +%Y%m%d%H%M%S)
BK="bak_csp_$TS"; mkdir -p "$BK"
"$PY" - "$BK" <<'EOF'
import os, re, sys, shutil, py_compile
bk = sys.argv[1]
mudou = []
for raiz, dirs, arqs in os.walk("."):
    dirs[:] = [d for d in dirs if d not in ("venv", ".venv", "node_modules", ".git", "__pycache__") and not d.startswith("bak_")]
    for a in arqs:
        if not a.endswith(".py"):
            continue
        p = os.path.join(raiz, a)
        try:
            s = open(p, encoding="utf-8").read()
        except Exception:
            continue
        if "new_context(" not in s and "launch_persistent_context(" not in s:
            continue
        n = re.sub(r"\.(new_context|launch_persistent_context)\(\s*\)", r".\1(bypass_csp=True)", s)
        n = re.sub(r"\.new_context\((?!\s*bypass_csp)(?=\s*[^\s)])", ".new_context(bypass_csp=True, ", n)
        n = re.sub(r"\.launch_persistent_context\((?!\s*bypass_csp)([^,()]+),", r".launch_persistent_context(\1, bypass_csp=True,", n)
        if n == s:
            continue
        dest = os.path.join(bk, p.lstrip("./").replace("/", "__"))
        shutil.copy2(p, dest)
        open(p, "w", encoding="utf-8").write(n)
        try:
            py_compile.compile(p, doraise=True)
        except Exception as e:
            shutil.copy2(dest, p)
            print(f"  pulei {p} (sintaxe): {e}")
            continue
        mudou.append((p, dest))
        print(f"  bypass_csp ligado: {p} ({n.count('bypass_csp=True') - s.count('bypass_csp=True')} lugar(es))")
open(os.path.join(bk, "lista.txt"), "w").write("\n".join(f"{p}\t{d}" for p, d in mudou))
print(f"{len(mudou)} arquivo(s) alterado(s)")
EOF
volta() { while IFS=$'\t' read -r p d; do [ -n "$p" ] && cp -p "$d" "$p"; done < "$BK/lista.txt"; }
[ -s "$BK/lista.txt" ] || { echo "nada a mudar (já estava ligado?)"; exit 0; }
sudo systemctl restart "$SVC" || true; sleep 4
if ! systemctl is-active --quiet "$SVC"; then volta; sudo systemctl restart "$SVC" || true; echo "NÃO SUBIU: voltei o backup"; exit 1; fi
echo "OK ($SVC no ar). Desfazer: (cd $PWD && while IFS=\$'\\t' read -r p d; do cp -p \"\$d\" \"\$p\"; done < $BK/lista.txt && sudo systemctl restart $SVC)"
