#!/usr/bin/env bash
# 03/12: robô investigador de estoque errado. Baixa investigar_routes.py e liga no tarefas_routes.py (âncora no bloco dos
# convites; se o arquivo do servidor não tiver a âncora, para sem mexer). Backup bak_investiga_<ts>/. Uso: bash ligar_investigar.sh <REF>
set -e
[ -f app.py ] || { echo "rode dentro da pasta do backend"; exit 1; }
REF="${1:?passe o commit}"
case "$PWD" in *RussianL*) SVC=wms-russia.service;; *EuropaD*) SVC=wms-europa.service;; *) echo "pasta desconhecida"; exit 1;; esac
PY=venv/bin/python; [ -x "$PY" ] || PY=python3
TS=$(date +%Y%m%d%H%M%S); BK=bak_investiga_$TS; mkdir -p $BK; cp -p tarefas_routes.py $BK/; [ -f investigar_routes.py ] && cp -p investigar_routes.py $BK/ || true
curl -fsSL "https://raw.githubusercontent.com/gtrez13/sistemaexpedicao/$REF/investigar_routes.py" -o investigar_routes.py
"$PY" -m py_compile investigar_routes.py
"$PY" - <<'PYEOF'
p='tarefas_routes.py'; s=open(p,encoding='utf-8').read()
if 'import investigar_routes' in s:
    print('tarefas_routes.py já liga o investigador'); raise SystemExit(0)
anc='''        logging.getLogger("gunicorn.error").warning("[convites] não carregou: %s", e)
'''
if s.count(anc)!=1:
    print('âncora dos convites não encontrada no tarefas_routes.py do servidor: parei sem mexer'); raise SystemExit(2)
s=s.replace(anc, anc+'''    # robô investigador de estoque errado (03/12): laudo das divergências do inventário, em segundo plano
    try:
        import investigar_routes
        investigar_routes.registrar(bp)
    except Exception as e:
        import logging
        logging.getLogger("gunicorn.error").warning("[investiga] não carregou: %s", e)
''')
open(p,'w',encoding='utf-8').write(s); compile(s,p,'exec'); print('tarefas_routes.py remendado')
PYEOF
sudo systemctl restart "$SVC"; sleep 4
if systemctl is-active --quiet "$SVC"; then
  echo "OK ($SVC no ar). Log: journalctl -u $SVC -f | grep INVESTIGA"
  if [ -f $BK/investigar_routes.py ]; then echo "Desfazer: cp -p $BK/investigar_routes.py $BK/tarefas_routes.py . && sudo systemctl restart $SVC"
  else echo "Desfazer: cp -p $BK/tarefas_routes.py . && rm -f investigar_routes.py && sudo systemctl restart $SVC"; fi
else
  cp -p $BK/tarefas_routes.py .; [ -f $BK/investigar_routes.py ] && cp -p $BK/investigar_routes.py . ; sudo systemctl restart "$SVC"; echo "NÃO SUBIU: voltei o backup. journalctl -u $SVC -n 50"; exit 1
fi
