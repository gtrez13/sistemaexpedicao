#!/usr/bin/env bash
# Robô de entrada: acha a NF em "Notas recebidas" mesmo com zeros à esquerda/pontuação e varre a lista se a busca não filtrar (Biel 04/12, NF 384 MedicalD).
# Uso: bash ligar_robo_busca.sh <commit> [medicald]   — reversível (backup + desfazer no fim)
set -e
REF="${1:?commit}"
if [ "${2:-}" = "medicald" ]; then L="$HOME/nexuswms/EuropaD-country/europad-wmm/sistemaexpedicao_fix"; SVC=wms-europa.service; PORTA=8001; else L="$HOME/nexuswms/RussianL-country/sistemaexpedicao_fix_patched/sistemaexpedicao_fix"; SVC=wms-russia.service; PORTA=8000; fi
cd "$L"
blob() { venv/bin/python -c "import hashlib,sys;d=open(sys.argv[1],'rb').read();print(hashlib.sha1(b'blob %d\\0'%len(d)+d).hexdigest()[:12])" "$1"; }
curl -fsSL "https://raw.githubusercontent.com/gtrez13/sistemaexpedicao/$REF/services/bling_entrada_robo.py" -o .robo_novo
venv/bin/python -m py_compile .robo_novo
A=$(blob services/bling_entrada_robo.py)
[ "$A" = "$(blob .robo_novo)" ] && { rm -f .robo_novo; echo "já instalado"; exit 0; }
if [ "$A" != "9f9c8b7ca146" ] && [ "${FORCAR:-0}" != "1" ]; then echo "bling_entrada_robo.py do servidor ($A) não é o esperado (9f9c8b7ca146): parei. Me mande esse código (ou FORCAR=1)."; rm -f .robo_novo; exit 1; fi
BK="services/bling_entrada_robo.py.bak_busca_$(date +%Y%m%d%H%M%S)"; cp -p services/bling_entrada_robo.py "$BK"; mv .robo_novo services/bling_entrada_robo.py
sudo systemctl restart "$SVC"; sleep 5
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:$PORTA/api/recebimento/notas || true)
if ! systemctl is-active --quiet "$SVC" || [ "$code" != 401 ]; then cp -p "$BK" services/bling_entrada_robo.py; sudo systemctl restart "$SVC"; echo "não subiu ($code): voltei"; exit 1; fi
echo "OK ($SVC no ar). Desfazer: cd $L && cp -p $BK services/bling_entrada_robo.py && sudo systemctl restart $SVC"
