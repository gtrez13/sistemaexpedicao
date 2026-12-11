#!/usr/bin/env bash
# Leva pra MedicalD os módulos do WMS como estão HOJE na LHVMed (as versões que já rodam e foram testadas em produção):
# Recebimento (pacote/caixa em unidades, nota abaixo do pedido, arredondamento, "Atualizar do Bling" relê o pedido),
# Inventário/recontagem (recontagem vazia pergunta antes de zerar, recontagem pedida aparece na tela, acerto que vale sozinho)
# e o robô investigador (laudo, balanço, pendentes, --acertar, --zerar-nao-contados). Biel 11/12.
#
# Uso (de qualquer pasta):  bash ligar_medicald_modulos.sh
# - só mexe na MedicalD (pasta EuropaD, wms-europa.service, porta 8001); a LHVMed é só LIDA
# - confere que o .env da MedicalD tem o depósito dela (o código usa o da LHVMed se faltar)
# - testa os módulos numa CÓPIA fora do ar antes; backup dos arquivos de antes; se a MedicalD não subir, volta sozinho
# Desfazer: o comando aparece no fim.
set -eo pipefail
L="$HOME/nexuswms/RussianL-country/sistemaexpedicao_fix_patched/sistemaexpedicao_fix"
M="$HOME/nexuswms/EuropaD-country/europad-wmm/sistemaexpedicao_fix"
SVC=wms-europa.service
PORTA=8001
PY="$M/venv/bin/python"
ARQS="recebimento_routes.py tarefas_routes.py investigar_routes.py robo_laudo.py pendentes_xlsx.py"
TS=$(date +%Y%m%d%H%M%S)
BK="$M/bak_modulos_$TS"

[ -f "$L/app.py" ] && [ -f "$M/app.py" ] && [ -x "$PY" ] || { echo "não achei as pastas do WMS da LHVMed e da MedicalD"; exit 1; }
UNIT=$(systemctl show -p FragmentPath "$SVC" | cut -d= -f2)
if [ -z "$UNIT" ] || ! grep -q "127.0.0.1:$PORTA" "$UNIT" || ! grep -q "WorkingDirectory=$M" "$UNIT"; then
  echo "a unidade $SVC não é a da MedicalD ($M, porta $PORTA): parei, nada mudou"; exit 1
fi
DEP=$(grep -E '^[[:space:]]*BLING_DEPOSITO_ID[[:space:]]*=' "$M/.env" | tail -1 | cut -d= -f2- | tr -d " \"'")
if [ -z "$DEP" ] || [ "$DEP" = "10488672491" ]; then
  echo "PAREI: o .env da MedicalD não tem o depósito Local dela (BLING_DEPOSITO_ID=${DEP:-vazio})."
  echo "Sem isso o robô e o acerto mexeriam no depósito da LHVMed. Nada mudou."; exit 1
fi
echo "MedicalD: $M  [$SVC, porta $PORTA, depósito Local $DEP]"
echo "LHVMed (só leitura): $L"

TROCAR=""
for f in $ARQS; do
  [ -f "$L/$f" ] || { echo "falta $f na LHVMed: parei, nada mudou"; exit 1; }
  if [ -f "$M/$f" ] && cmp -s "$L/$f" "$M/$f"; then
    echo "  igual        $f"
  else
    echo "  vai atualizar $f$([ -f "$M/$f" ] || echo ' (novo na MedicalD)')"
    TROCAR="$TROCAR $f"
  fi
done
[ -n "$TROCAR" ] || { echo "A MedicalD já está igual à LHVMed nesses módulos. Nada a fazer."; exit 0; }
sudo -v

echo; echo "== 1/3 Testando numa cópia fora do ar (a MedicalD segue rodando como está)"
STG=$(mktemp -d /tmp/medicald_mod.XXXXXX)
trap 'rm -rf "$STG"' EXIT
tar -C "$M" --exclude=./venv --exclude='*.log' --exclude='__pycache__' --exclude=./.bling_robot_profile --exclude=./downloads \
    --exclude='./bak_*' -cf - . | tar -C "$STG" -xf -
ln -s "$M/venv" "$STG/venv"
for f in $TROCAR; do cp -p "$L/$f" "$STG/$f"; done
"$PY" -m py_compile $(for f in $TROCAR; do echo "$STG/$f"; done)
if ! (cd "$STG" && timeout 120 venv/bin/python -c "
from dotenv import load_dotenv; load_dotenv('.env')
import recebimento_routes, tarefas_routes, investigar_routes, robo_laudo, pendentes_xlsx
import naoachado_routes as NA
assert NA._deposito() == '$DEP', 'depósito errado: ' + NA._deposito()
assert investigar_routes._deposito_local() == '$DEP', 'depósito do robô errado'
print('módulos carregam com a MedicalD; depósito', NA._deposito())
" 2>&1 | grep -v -i "warn"); then
  echo "PAREI: os módulos novos não carregam na MedicalD (acima). Nada mudou. Manda esta saída pro Claude."; exit 1
fi

echo; echo "== 2/3 Aplicando (backup em $BK)"
mkdir -p "$BK"
for f in $TROCAR; do
  [ -f "$M/$f" ] && cp -p "$M/$f" "$BK/$f"
  cp -p "$L/$f" "$M/$f"
done
DESFAZER="cd $M && for f in $TROCAR; do if [ -f bak_modulos_$TS/\$f ]; then cp -p bak_modulos_$TS/\$f \$f; else rm -f \$f; fi; done && sudo systemctl restart $SVC"
voltar() {
  echo "a MedicalD não subiu direito: voltando os arquivos de antes"
  (cd "$M" && for f in $TROCAR; do if [ -f "$BK/$f" ]; then cp -p "$BK/$f" "$f"; else rm -f "$f"; fi; done)
  sudo systemctl restart "$SVC"; sleep 6
  echo "voltou: $(systemctl is-active $SVC), /api/auth/me $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:$PORTA/api/auth/me)"
  exit 1
}

echo; echo "== 3/3 Reiniciando a MedicalD"
sudo systemctl restart "$SVC"
sleep 8
CODE=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORTA/api/auth/me" || true)
if ! systemctl is-active --quiet "$SVC" || ! { [ "$CODE" = 200 ] || [ "$CODE" = 401 ]; }; then
  sudo journalctl -u "$SVC" --since "-60 s" --no-pager | tail -20
  voltar
fi
echo "MedicalD no ar: /api/auth/me $CODE"
RUIM=0
for r in recebimento/resumo inventario/recontagem inventario/recontar tarefas; do
  c=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORTA/api/$r")
  printf '  /api/%-24s %s\n' "$r" "$c"
  case "$c" in 404|500|000) RUIM=1;; esac
done
echo "  (401 = a rota existe e pede login)"
sudo journalctl -u "$SVC" --since "-60 s" --no-pager | grep -iE "Traceback|Error|não carregou" | tail -6 || true
[ "$RUIM" = 0 ] || voltar
echo "LHVMed (não mexi): $(systemctl is-active wms-russia.service), /api/auth/me $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/api/auth/me)"
echo
echo "PRONTO. Atualizados:$TROCAR"
echo "Desfazer:  $DESFAZER"
