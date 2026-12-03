#!/usr/bin/env bash
# Instala o inventário geral POR LISTA no servidor (tarefas_routes.py do commit $1). Backup + rollback automático.
set -u
REF="${1:?uso: bash ligar_geral_lista.sh <commit>}"
cd "$(dirname "$0")"
case "$PWD" in *RussianL*) SVC=wms-russia.service;; *EuropaD*) SVC=wms-europa.service;; *) echo "pasta desconhecida: $PWD"; exit 1;; esac
TS=$(date +%Y%m%d%H%M%S); BK="bak_gerallista_$TS"; mkdir -p "$BK"; cp -p tarefas_routes.py "$BK/"
URL="https://raw.githubusercontent.com/gabrielclementino/sistemaexpedicao/$REF/tarefas_routes.py"
curl -fsSL "$URL" -o tarefas_routes.py.new || { echo "não baixei $URL"; rm -f tarefas_routes.py.new; exit 1; }
grep -q 'modo == "lista"' tarefas_routes.py.new || { echo "arquivo baixado não tem o modo lista"; rm -f tarefas_routes.py.new; exit 1; }
# preserva o enxerto do investigador se o commit baixado não tiver
if grep -q "investigar_routes" tarefas_routes.py && ! grep -q "investigar_routes" tarefas_routes.py.new; then
  python3 - <<'PY'
s=open('tarefas_routes.py.new').read()
old=open('tarefas_routes.py').read()
import re
m=re.search(r"\n(\s*)try:\n\s*import investigar_routes.*?warning\(\"\[investiga\] não carregou: %s\", e\)\n", old, re.S)
if m and 'investigar_routes' not in s:
    bloco=m.group(0)
    # cola antes do 'return bp' final da registrar, ou no fim do registrar: usa o mesmo ancoradouro do ligar_investigar.sh
    anc=re.search(r"\n(\s*)# ─+ pedido parado na Separação ─+", s)
    pos = s.rfind("\n    @bp.get(\"/separacao/paradas\")")
    s = s[:pos] + bloco + s[pos:] if pos>0 else s + bloco
    open('tarefas_routes.py.new','w').write(s)
    print("enxerto do investigador preservado")
PY
fi
python3 -m py_compile tarefas_routes.py.new || { echo "não compila"; rm -f tarefas_routes.py.new; exit 1; }
mv tarefas_routes.py.new tarefas_routes.py
sudo systemctl restart "$SVC"; sleep 5
if systemctl is-active --quiet "$SVC" && curl -s -o /dev/null -w "%{http_code}" --max-time 5 http://localhost:8000/api/auth/me | grep -q 401; then
  echo "OK ($SVC no ar). Desfazer: cp -p $BK/tarefas_routes.py . && sudo systemctl restart $SVC"
else
  echo "DEU RUIM: voltando o backup"; cp -p "$BK/tarefas_routes.py" .; sudo systemctl restart "$SVC"; sleep 4; systemctl is-active "$SVC"; exit 1
fi
