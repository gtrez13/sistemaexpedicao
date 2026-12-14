#!/usr/bin/env bash
# 14/12: etiqueta do ML não sai: "ML etiqueta falhou: name '_rq2' is not defined". Algum .py usa _rq2 (requests com outro
# nome) sem importar. Mostra onde; se TODO uso for _rq2.<algo> (módulo) e nada define _rq2 no arquivo, põe
# "import requests as _rq2" no topo dele, com backup, confere a sintaxe, reinicia o serviço e volta sozinho se não subir.
# Uso, dentro da pasta do backend: bash consertar_rq2.sh
set -e
[ -f app.py ] || { echo "rode dentro da pasta do backend"; exit 1; }
case "$PWD" in *RussianL*) SVC=wms-russia.service;; *EuropaD*) SVC=wms-europa.service;; *) echo "pasta desconhecida"; exit 1;; esac
PY=venv/bin/python; [ -x "$PY" ] || PY=python3
TS=$(date +%Y%m%d%H%M%S)
"$PY" - "$TS" <<'EOF' > /tmp/rq2_$TS.txt
import os, re, sys, shutil, py_compile
ts = sys.argv[1]
for raiz, dirs, arqs in os.walk("."):
    dirs[:] = [d for d in dirs if d not in ("venv", ".venv", ".git", "__pycache__", "node_modules") and not d.startswith("bak")]
    for a in arqs:
        if not a.endswith(".py"):
            continue
        p = os.path.join(raiz, a)
        s = open(p, encoding="utf-8", errors="replace").read()
        if "_rq2" not in s:
            continue
        linhas = s.splitlines()
        for i, l in enumerate(linhas, 1):
            if "_rq2" in l:
                print(f"  {p}:{i}: {l.strip()[:150]}", file=sys.stderr)
        if re.search(r"^import requests as _rq2\b", s, re.M):
            print(f"  {p}: já importa _rq2 no topo: o erro é em outro arquivo", file=sys.stderr)
            continue
        # _rq2 definido como OUTRA coisa (variável, função): não é o requests, não mexe
        outro = [l for l in linhas if re.search(r"(^\s*_rq2\s*=|\bdef\s+_rq2\b|for\s+_rq2\b|,\s*_rq2\s*=|\bas\s+_rq2\b)", l)
                 and not re.search(r"import\s+requests\s+as\s+_rq2\b", l)]
        usos = re.findall(r"_rq2(.)", s.replace("as _rq2", ""))
        if outro:
            print(f"  {p}: _rq2 é definido como outra coisa ({outro[0].strip()[:80]}): não mexi", file=sys.stderr)
            continue
        if not usos or any(c != "." for c in usos):
            print(f"  {p}: _rq2 não é usado só como módulo: não mexi", file=sys.stderr)
            continue
        bk = f"{p}.bak_rq2_{ts}"
        shutil.copy2(p, bk)
        # depois do bloco inicial de imports (ou da docstring / __future__)
        pos = 0
        for i, l in enumerate(linhas[:80]):          # só o bloco de imports do começo do arquivo
            if re.match(r"(import |from \S+ import )", l) and not l.rstrip().endswith(("(", "\\")):
                pos = i + 1
        linhas.insert(pos, "import requests as _rq2  # 14/12: etiqueta ML usava _rq2 sem importar")
        open(p, "w", encoding="utf-8").write("\n".join(linhas) + ("\n" if s.endswith("\n") else ""))
        try:
            py_compile.compile(p, doraise=True)
        except Exception as e:
            shutil.copy2(bk, p)
            print(f"  {p}: sintaxe quebrou, voltei: {e}", file=sys.stderr)
            continue
        print(f"{p}\t{bk}")
        print(f"  CONSERTADO: {p} (import na linha {pos + 1})", file=sys.stderr)
EOF
if [ ! -s /tmp/rq2_$TS.txt ]; then echo "nada consertado (veja as linhas acima e me mande)"; exit 0; fi
sudo systemctl restart "$SVC" || true; sleep 4
if ! systemctl is-active --quiet "$SVC"; then
  while IFS=$'\t' read -r p b; do cp -p "$b" "$p"; done < /tmp/rq2_$TS.txt; sudo systemctl restart "$SVC" || true
  echo "NÃO SUBIU: voltei o backup"; exit 1
fi
echo "OK ($SVC no ar). Desfazer: while IFS=\$'\\t' read -r p b; do cp -p \"\$b\" \"\$p\"; done < /tmp/rq2_$TS.txt && sudo systemctl restart $SVC"
