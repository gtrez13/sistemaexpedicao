# services/bling_entrada_robo.py
"""Robô (tela do Bling) SÓ para o que a API do Bling não faz: MANIFESTAR e IMPORTAR a nota do fornecedor.
Todo o resto da entrada (vincular ao pedido de compra, pedido Atendido, estoque, lotes, contas) é pela API, no WMS.

Caminho mapeado em 12/11/2026 (NF 204203):
  Estoque > Notas fiscais de entrada (notas.entrada.php) > aba "Notas recebidas"
  linha da nota: <select id="operacao{ID}" class="notas-recebidas-select"> (0 Não informada, 210210 Ciente,
  210200 Confirmo a operação, ...) + <input id="btn_manifestar{ID}"> -> modal "Nota(s) manifestada(s) com sucesso!"
  depois a linha fica "Op realizada" com <span id="btn_editar{ID}"> (Editar NF-e) que abre outra aba
  notas.entrada.php#edit/{id da nota}: formulário já preenchido pelo XML -> "Salvar" importa (vira "Registrada" em
  Notas de compra, SEM lançar estoque nem contas).
Fotos de cada passo em downloads/robo_entrada/ (para ver onde parou).

Teste à mão:  venv/bin/python -u -m services.bling_entrada_robo <nº da NF> [chave]
              venv/bin/python -u -m services.bling_entrada_robo conciliar <nº da NF> <nº do pedido de compra>"""
from __future__ import annotations

import os
import re
import sys
import threading
import time

URL_ENTRADAS = os.environ.get("BLING_ENTRADAS_URL", "https://www.bling.com.br/notas.entrada.php")
EVENTO_CONFIRMO = "210200"
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOTOS = os.path.join(BASE_DIR, "downloads", "robo_entrada")
_lock = threading.Lock()          # um robô por vez
UA = os.environ.get("BLING_ROBO_UA", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class RoboErro(Exception):
    pass


def _foto(page, nome):
    try:
        os.makedirs(FOTOS, exist_ok=True)
        cam = os.path.join(FOTOS, f"{time.strftime('%Y%m%d_%H%M%S')}_{nome}.png")
        page.screenshot(path=cam, full_page=False)
        return cam
    except Exception:
        return None


def _dig(v):
    return re.sub(r"\D", "", str(v or ""))


def _msg_login(page, motivo):
    """Login automático não deu: diz o que a tela mostrava e como resolver (login à mão uma vez, que o robô reaproveita)."""
    try:
        trecho = re.sub(r"\s+", " ", page.inner_text("body", timeout=3000))[:160]
    except Exception:
        trecho = ""
    return (f"Login automático no Bling não deu: {motivo}. Tela: \"{trecho}\". Resolva entrando uma vez no servidor: "
            f"venv/bin/python bling_login_once.py (abre o navegador; entre no Bling e aperte ENTER no terminal) e toque em Continuar "
            f"(foto: {_foto(page, 'login_bling')})")


# ───────── login e espera da tela, aqui mesmo (Biel 18/11: "'BlingRPA' object has no attribute 'garantir_logado'") ─────────
# O services/bling_nfe_rpa.py do servidor é outra versão (sem garantir_logado): o robô da entrada não depende mais dele.
class _Tela:
    def garantir_logado(self, page):
        page.wait_for_load_state("domcontentloaded", timeout=60000)
        page.wait_for_timeout(400)
        if "login" not in (page.url or ""):
            return
        print("🔐 [ROBO ENTRADA] sessão do Bling expirada: entrando de novo...", flush=True)
        user, pwd = os.getenv("BLING_USER"), os.getenv("BLING_PASS")
        if not user or not pwd:
            raise RoboErro(_msg_login(page, "a sessão expirou e BLING_USER / BLING_PASS não estão no .env"))
        # tela de login de 18/11: input#username, input#login-password (PrimeVue), button[type=submit] "Entrar" no form#login.
        # Digita tecla por tecla e entra com Enter, como uma pessoa (o fill direto deixava o campo da senha vazio pro Vue:
        # "O nome de usuário ou a senha estão incorretos" com a senha certa no .env)
        try:
            page.wait_for_selector("#username", state="visible", timeout=30000)
            page.wait_for_timeout(1200)
            usu = page.locator("#username").first
            sen = page.locator("#login-password, input[type='password']").first
            usu.click(); usu.fill(""); usu.press_sequentially(user, delay=35)
            page.wait_for_timeout(300)
            sen.click(); sen.fill(""); sen.press_sequentially(pwd, delay=35)
            page.wait_for_timeout(400)
            if usu.input_value() != user or len(sen.input_value()) != len(pwd):
                raise RuntimeError("campo não ficou preenchido")
        except Exception:
            raise RoboErro(_msg_login(page, "não consegui preencher usuário e senha na tela de login"))
        sen.press("Enter")
        # 14/12: com o Bling lento o login passava de 60 s e o robô desistia ("continuou na tela de login") sendo que a senha
        # está certa (bling_login_terminal.py entrou com os mesmos dados). Espera até 4 min e, se ainda estiver no login
        # sem erro de senha, recarrega e entra de novo uma vez.
        for tentativa in (1, 2):
            try:
                page.wait_for_function("() => !location.href.includes('login') || /incorret|inv[aá]lid|bloquead|muitas tentativas/i.test(document.body.innerText)", timeout=240000)
            except Exception:
                pass
            if "login" not in (page.url or ""):
                break
            try:
                corpo = page.inner_text("body", timeout=3000) or ""
            except Exception:
                corpo = ""
            if re.search(r"incorret|inv[aá]lid|bloquead|muitas tentativas", corpo, re.I):
                raise RoboErro(_msg_login(page, "o Bling recusou o usuário/senha do .env (confira BLING_USER / BLING_PASS)"))
            if any(re.search(r"captcha|turnstile|challenges\.cloudflare", f.url or "", re.I) for f in page.frames[1:]):
                raise RoboErro(_msg_login(page, "o Bling pediu CAPTCHA no login: entre uma vez com bling_login_terminal.py ou com tela"))
            if tentativa == 2:
                raise RoboErro(_msg_login(page, "depois de Entrar (2 tentativas, 4 min cada) continuou na tela de login"))
            print("🔐 [ROBO ENTRADA] login demorou: recarregando e tentando de novo...", flush=True)
            try:
                page.goto(page.url, wait_until="domcontentloaded", timeout=90000)
                page.wait_for_selector("#username", state="visible", timeout=60000)
                page.wait_for_timeout(1200)
                usu = page.locator("#username").first
                sen = page.locator("#login-password, input[type='password']").first
                usu.click(); usu.fill(""); usu.press_sequentially(user, delay=35)
                sen.click(); sen.fill(""); sen.press_sequentially(pwd, delay=35)
                page.wait_for_timeout(400)
                sen.press("Enter")
            except Exception:
                raise RoboErro(_msg_login(page, "não consegui refazer o login depois da demora"))
        try:
            page.wait_for_load_state("domcontentloaded", timeout=60000)
        except Exception:
            pass
        page.wait_for_timeout(2500)
        try:
            txt = page.inner_text("body", timeout=5000)[:1500]
        except Exception:
            txt = ""
        if re.search(r"c[oó]digo de (verifica|seguran|acesso)|verifica[cç][aã]o em (duas|2)|novo dispositivo|confirme (seu|o) acesso|"
                     r"enviamos um c[oó]digo|digite o c[oó]digo|receber (o c[oó]digo|por)|whatsapp", txt, re.I) or "mfa" in (page.url or "").lower():
            raise RoboErro(_msg_login(page, "o Bling pediu código de verificação no login"))
        # NÃO esperar "networkidle": o Bling fica consultando o servidor e a rede nunca para (Timeout 30000ms, 18/11 17:41)
        try:                                               # guarda a sessão nova: o próximo robô já entra logado
            page.context.storage_state(path=os.path.join(BASE_DIR, "bling_state.json"))
        except Exception:
            pass
        print("🔐 [ROBO ENTRADA] entrou no Bling.", flush=True)

    def wait_no_overlay(self, page, timeout_ms: int = 180000):
        """Espera o overlay (blockUI) do Bling sumir de verdade."""
        try:
            page.wait_for_function(
                """() => { const o = document.querySelector('.blockUI.blockOverlay'); if (!o) return true;
                           const st = window.getComputedStyle(o); return st.display === 'none' || st.visibility === 'hidden' || o.offsetHeight === 0; }""",
                timeout=timeout_ms)
        except Exception:
            pass


def manifestar_e_importar(numero: str, chave: str = "", valor: float | None = None, evento: str = EVENTO_CONFIRMO,
                          headless: bool = True, log=print) -> dict:
    """-> {"ok": True, "nf_id": "...", "passos": [...]} ou levanta RoboErro com a mensagem e a foto."""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    numero = str(numero).lstrip("0") or str(numero)
    passos = []

    def passo(t):
        passos.append(t)
        log(f"[ROBO ENTRADA] NF {numero}: {t}")

    if not _lock.acquire(timeout=600):
        raise RoboErro("outro robô do Bling está rodando há mais de 10 min")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless, args=["--disable-blink-features=AutomationControlled"],
                                        ignore_default_args=["--enable-automation"])
            estado = os.path.join(BASE_DIR, "bling_state.json")
            context = browser.new_context(bypass_csp=True, storage_state=estado if os.path.exists(estado) else None, user_agent=UA, locale="pt-BR",
                                          timezone_id="America/Sao_Paulo",
                                          viewport={"width": 1440, "height": 900})
            page = context.new_page()
            rpa = _Tela()
            try:
                page.goto(URL_ENTRADAS, wait_until="domcontentloaded", timeout=120000)
                rpa.garantir_logado(page)
                if "notas.entrada" not in page.url:
                    page.goto(URL_ENTRADAS, wait_until="domcontentloaded", timeout=120000)
                rpa.wait_no_overlay(page, 60000)
                passo("entrou no Bling (Notas fiscais de entrada)")

                # aba Notas recebidas
                page.get_by_text("Notas recebidas", exact=True).first.click(timeout=30000)
                page.wait_for_timeout(1500)
                rpa.wait_no_overlay(page, 60000); _esperar_sefaz(page, passo)
                # situação: Todas (a nota pode já ter sido manifestada e sair de "Com pendência")
                filtro = page.locator("select:has(option[value='comPend'])").first
                try:
                    filtro.select_option(index=0, timeout=10000)          # "Todas"
                    page.get_by_text("Filtrar", exact=True).first.click(timeout=10000)
                    page.wait_for_timeout(1500)
                except Exception:
                    pass
                # 27/11: o Bling passou a pedir "Selecione uma loja no filtro para iniciarmos" antes de listar
                _escolher_loja(page, passo)
                _esperar_sefaz(page, passo)
                # 27/11: NUNCA a busca global do menu (digitava 18400 lá e procurava módulos): só o campo da lista
                busca = _campo_busca(page, numero)
                busca.fill(numero, timeout=20000)
                busca.press("Enter")
                page.wait_for_timeout(2500)
                rpa.wait_no_overlay(page, 60000); _esperar_sefaz(page, passo)
                if "Selecione uma loja" in (page.inner_text("body") or ""):
                    _escolher_loja(page, passo, forcar=True)
                    busca = _campo_busca(page, numero); busca.fill(numero, timeout=20000); busca.press("Enter")
                    page.wait_for_timeout(2500); rpa.wait_no_overlay(page, 60000); _esperar_sefaz(page, passo)

                def _achar_linha():
                    """Linha da nota: número comparado só por dígitos sem zeros à esquerda ("000384", "384", "0.384" = 384);
                    valor (se dado) confere no texto da linha; a chave de acesso também vale quando aparece."""
                    linhas = page.locator("tr", has=page.locator("select.notas-recebidas-select"))
                    alvo_num = _dig(numero).lstrip("0")
                    v = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") if valor is not None else None
                    for k in range(linhas.count()):
                        tr = linhas.nth(k)
                        txt = tr.inner_text(timeout=5000)
                        cols = re.findall(r"\S+", txt)
                        bate = (chave and _dig(chave) in _dig(txt)) or any(_dig(c).lstrip("0") == alvo_num for c in cols if _dig(c))
                        if not bate:
                            continue
                        if v is not None and v not in txt and not (chave and _dig(chave) in _dig(txt)):
                            continue
                        return tr
                    return None
                alvo = _achar_linha()
                if alvo is None:
                    # a busca pode não filtrar por número nessa conta: limpa e varre a lista inteira (período padrão do Bling)
                    passo("não achei pela busca; varrendo a lista sem filtro")
                    try:
                        busca.fill("", timeout=10000)
                        busca.press("Enter")
                        page.wait_for_timeout(2500)
                        rpa.wait_no_overlay(page, 60000)
                    except Exception:
                        pass
                    _esperar_sefaz(page, passo)
                    alvo = _achar_linha()
                if alvo is None:
                    raise RoboErro(f"não achei a NF {numero} em Notas recebidas (foto: {_foto(page, f'{numero}_nao_achou')})")
                sel = alvo.locator("select.notas-recebidas-select").first
                sid = (sel.get_attribute("id") or "").replace("operacao", "")
                atual = sel.input_value()
                passo(f"achei a nota em Notas recebidas (id interno {sid}, manifestação atual {atual})")

                # manifestar (Confirmo a operação)
                if atual in ("0", "", "210210"):
                    sel.select_option(evento)
                    page.locator(f"#btn_manifestar{sid}").click(timeout=15000)
                    try:
                        page.get_by_text("manifestada(s) com sucesso", exact=False).first.wait_for(timeout=90000)
                    except PWTimeout:
                        raise RoboErro(f"o Bling não confirmou a manifestação (foto: {_foto(page, f'{numero}_manifestar')})")
                    passo("manifestada: Confirmo a operação")
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(800)
                    try:
                        page.locator(".ui-dialog-titlebar-close, button:has-text('×')").first.click(timeout=3000)
                    except Exception:
                        pass
                    # relista para a linha mostrar "Op realizada" com o botão de editar
                    busca.fill(numero)
                    busca.press("Enter")
                    page.wait_for_timeout(2500)
                elif atual in ("210220", "210240", "1"):
                    raise RoboErro(f"a nota está como '{atual}' (desconhecida / não realizada / ignorada) no Bling: não importo")
                else:
                    passo("já estava manifestada")

                # importar: Editar NF-e abre o formulário pronto em outra aba -> Salvar
                bot = page.locator(f"#btn_editar{sid}")
                try:
                    bot.wait_for(state="attached", timeout=30000)
                except PWTimeout:
                    raise RoboErro(f"depois de manifestar não apareceu o botão de importar (foto: {_foto(page, f'{numero}_sem_editar')})")
                with context.expect_page(timeout=60000) as nova:
                    bot.click(timeout=15000, force=True)
                form = nova.value
                form.wait_for_load_state("domcontentloaded", timeout=120000)
                form.wait_for_timeout(2500)
                rpa.wait_no_overlay(form, 60000)
                m = re.search(r"#edit/(\d+)", form.url)
                nf_id = m.group(1) if m else ""
                salvar = form.get_by_role("button", name="Salvar").first
                salvar.wait_for(timeout=60000)
                # confere que o formulário é dessa nota (número)
                try:
                    valores = form.locator("input").evaluate_all("els => els.map(e => (e.value || '').trim())")
                except Exception:
                    valores = None
                if valores is not None and numero not in [v.lstrip("0") for v in valores]:
                    raise RoboErro(f"o formulário aberto não é da NF {numero} (foto: {_foto(form, f'{numero}_form_errado')})")
                _foto(form, f"{numero}_form")
                salvar.click(timeout=15000)
                try:
                    form.wait_for_function("() => location.hash.indexOf('#edit') === -1", timeout=90000)
                except PWTimeout:
                    raise RoboErro(f"o Bling não salvou a nota (foto: {_foto(form, f'{numero}_salvar')})")
                passo(f"importada: Salvar (nota {nf_id or '?'} agora em Notas de compra)")
                try:
                    context.storage_state(path=estado)
                except Exception:
                    pass
                return {"ok": True, "nf_id": nf_id, "passos": passos}
            except RoboErro:
                raise
            except Exception as e:
                raise RoboErro(f"{type(e).__name__}: {str(e)[:300]} (foto: {_foto(page, f'{numero}_erro')})")
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    finally:
        _lock.release()


def _brl_num(v):
    try:
        return float(str(v or "0").replace(".", "").replace(",", "."))
    except ValueError:
        return 0.0




def _clicar(page, sel, nome, numero, timeout=8000):
    """Clica num botão do Bling. Se o clique normal não passar (botão coberto por uma lista aberta, fora da área visível
    do painel...: Biel 19/11 15:00, "Locator.click: Timeout 15000ms ... #btn-salvar-pedido-compra"), confere o botão e
    clica por JS (o mesmo que o clique na tela dispara). Botão desabilitado: para com o motivo. -> como clicou."""
    from playwright.sync_api import TimeoutError as PWTimeout
    try:
        page.locator(sel).first.click(timeout=timeout)
        return "clique"
    except PWTimeout:
        pass
    info = page.evaluate("""s => { const e = document.querySelector(s); if (!e) return null;
        const r = e.getBoundingClientRect(); const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return { desabilitado: !!e.disabled || e.classList.contains('ui-state-disabled'), visivel: !!e.offsetParent,
                 x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height),
                 por_cima: t && t !== e && !e.contains(t) ? (t.tagName + (t.id ? '#' + t.id : '') + '.' + String(t.className || '').slice(0, 50)) : null } }""", sel)
    if not info:
        raise RoboErro(f"o botão {nome} sumiu da tela (foto: {_foto(page, f'{numero}_{nome}')})")
    if info.get("desabilitado"):
        raise RoboErro(f"o botão {nome} está desabilitado no Bling ({info}) (foto: {_foto(page, f'{numero}_{nome}')})")
    page.evaluate("s => document.querySelector(s).click()", sel)
    return f"clique por JS ({info})"

_RX_MOTIVO = [r"n[aã]o (consta|est[aá]|faz parte|pertence|tem).{0,25}pedido", r"fora do pedido", r"sem pedido", r"brinde|bonifica",
              r"embalagem|uso e consumo|consumo", r"outro"]


def _motivo_ignorar(page, painel, k, numero):
    """16/12: "Ignorar conciliação" exige "Selecione uma das opções" (motivo). Escolhe o que diz que o item não é do pedido
    (ou brinde/embalagem/uso e consumo/outro). Serve para <select> e para o dropdown do Bling. Devolve o texto escolhido."""
    from playwright.sync_api import TimeoutError as PWTimeout

    def melhor(textos):
        limpos = [(i, re.sub(r"\s+", " ", t).strip()) for i, t in enumerate(textos)]
        limpos = [(i, t) for i, t in limpos if t and not re.search(r"selecione", t, re.I)]
        for rx in _RX_MOTIVO:
            for i, t in limpos:
                if re.search(rx, t, re.I):
                    return i, t
        return limpos[0] if limpos else (None, None)

    sel = painel.locator("select:visible")
    if sel.count():
        ops = sel.first.locator("option")
        textos = [ops.nth(i).inner_text() for i in range(ops.count())]
        i, t = melhor(textos)
        if i is None:
            raise RoboErro(f"item {k + 1}: o Bling pediu o motivo para ignorar e a lista veio vazia (foto: {_foto(page, f'{numero}_conc_item{k + 1}_motivo')})")
        sel.first.select_option(index=i)
        return t
    gatilho = painel.get_by_text("Selecione uma opção", exact=False).last
    try:
        gatilho.click(timeout=10000)
    except PWTimeout:
        raise RoboErro(f"item {k + 1}: não achei onde escolher o motivo para ignorar (foto: {_foto(page, f'{numero}_conc_item{k + 1}_motivo')})")
    ops = page.locator("ul.Dropdown:visible li.Dropdown-item, [role='option']:visible, [role='listbox']:visible li")
    try:
        ops.first.wait_for(state="visible", timeout=10000)
    except PWTimeout:
        raise RoboErro(f"item {k + 1}: abri o motivo para ignorar e não apareceu opção (foto: {_foto(page, f'{numero}_conc_item{k + 1}_motivo')})")
    textos = [ops.nth(i).inner_text(timeout=3000) for i in range(min(ops.count(), 20))]
    i, t = melhor(textos)
    if i is None:
        raise RoboErro(f"item {k + 1}: as opções de motivo vieram vazias (foto: {_foto(page, f'{numero}_conc_item{k + 1}_motivo')})")
    ops.nth(i).click(timeout=10000)
    page.wait_for_timeout(600)
    return t


def _ligar_sku(page, card, sku, k, numero, passo=print, max_opcoes=10):
    """Card "Novo produto" -> produto do SKU do WMS. A busca "Pesquisar produtos no sistema" acha por código E por nome, e a
    lista só mostra o nome: digitando "105" a 1ª opção era "Combo2 Toner ... Hp 105a" (NF 301 MedicalD, doppler 105, 11/12).
    Testa uma opção por vez: escolhe, confere no card se ficou "105 - ..." (código exato) e, se não, desfaz e tenta a próxima."""
    from playwright.sync_api import TimeoutError as PWTimeout
    rx = re.compile(r"(?<![0-9A-Za-z])" + re.escape(sku) + r"\s*-\s", re.I)

    def abrir_busca():
        card.locator(".unlink-card").first.evaluate("e => e.click()")
        b = card.locator("input[id^='produtoConciliacaoSearch']:visible").first
        b.wait_for(state="visible", timeout=15000)
        b.click()
        b.fill("")
        b.type(sku, delay=60)
        ops = page.locator("ul.Dropdown:visible li.Dropdown-item")
        try:
            ops.first.wait_for(state="visible", timeout=20000)
        except PWTimeout:
            raise RoboErro(f"item {k + 1}: o Bling não achou produto com o código {sku} para ligar ao item "
                           f"(foto: {_foto(page, f'{numero}_conc_item{k + 1}_sku')})")
        page.wait_for_timeout(1500)                 # a lista se refaz enquanto digita: espera assentar
        return ops

    def textos(ops):
        out = []
        for i in range(min(ops.count(), max_opcoes)):
            try:
                out.append(re.sub(r"\s+", " ", ops.nth(i).inner_text(timeout=3000)).strip())
            except Exception:
                out.append("")
        return out

    ops = abrir_busca()
    nomes = textos(ops)
    chaves = [(n, nomes[:i].count(n)) for i, n in enumerate(nomes)]     # mesmo nome 2x: a 2ª ocorrência é outra opção
    tentados = []
    for t, (nome, ordem) in enumerate(chaves):
        if t:
            ops = abrir_busca()
            agora = textos(ops)
            idx = [i for i, n in enumerate(agora) if n == nome]
            if len(idx) <= ordem:
                continue
            alvo = ops.nth(idx[ordem])
        else:
            alvo = ops.nth(t)
        alvo.click(timeout=10000)
        page.wait_for_timeout(2000)
        if rx.search(card.inner_text(timeout=5000)):
            if tentados:
                passo(f"item {k + 1}: '{sku}' não era a 1ª opção da busca do Bling; pulei {len(tentados)}")
            return nome
        tentados.append(nome)
    raise RoboErro(f"item {k + 1}: nenhuma das {len(chaves)} opções que o Bling trouxe buscando '{sku}' ficou com o código {sku} "
                   f"(tentei: {'; '.join(x[:40] for x in tentados[:5])}) (foto: {_foto(page, f'{numero}_conc_item{k + 1}_sku')})")


def _esperar_sefaz(page, passo=print, max_s=300):
    """Notas recebidas: antes de mostrar a lista o Bling busca as notas na SEFAZ ("Buscando notas na SEFAZ, aguarde...
    Notas encontradas: 7"). Com a SEFAZ lenta (NF 301 MedicalD, 11/12) o robô procurava a nota antes de a lista chegar."""
    t0, avisou = time.time(), False
    while time.time() - t0 < max_s:
        try:
            corpo = page.inner_text("body", timeout=5000) or ""
        except Exception:
            corpo = ""
        if not re.search(r"buscando notas", corpo, re.I):
            if avisou:
                passo(f"SEFAZ respondeu em {int(time.time() - t0)} s")
            return
        if not avisou:
            passo("Bling buscando as notas na SEFAZ: esperando a lista")
            avisou = True
        page.wait_for_timeout(2000)
    raise RoboErro(f"o Bling ficou {max_s // 60} min buscando as notas na SEFAZ e a lista não chegou (SEFAZ lenta) "
                   f"(foto: {_foto(page, 'sefaz_lenta')})")


def _escolher_loja(page, passo=print, forcar=False):
    """Notas recebidas (Bling 27/11): a lista só aparece depois de escolher uma loja/unidade no filtro ("Selecione uma loja
    no filtro para iniciarmos"). Tenta o seletor "Todas as lojas" do topo e, se não, o filtro Unidade de negócio.
    Escolhe a loja que tem o nome da empresa (LHV / MEDICAL) ou, senão, a primeira que não é 'Todas/Nenhuma'."""
    try:
        corpo = page.inner_text("body") or ""
    except Exception:
        corpo = ""
    if not forcar and "Selecione uma loja" not in corpo:
        return
    alvo_nome = (os.environ.get("BLING_LOJA_NOME") or "").strip().upper()
    marcas = [alvo_nome] if alvo_nome else ["LHV", "MEDICAL"]
    def escolher_opcao():
        ops = page.locator("[role='option']:visible, li:visible, label:visible, .dropdown-item:visible")
        n = min(ops.count(), 40)
        textos = []
        for i in range(n):
            try:
                t = (ops.nth(i).inner_text(timeout=1000) or "").strip()
            except Exception:
                continue
            textos.append((i, t))
        # nome exato primeiro, depois "começa com", depois "contém" (BLING_LOJA_NOME=MEDICAL DANTAS não pode cair em
        # "FULL MERCADO LIVRE MEDICAL DANTAS")
        for teste in (lambda t, m: t.upper().strip() == m, lambda t, m: t.upper().strip().startswith(m), lambda t, m: m in t.upper()):
            for m in marcas:
                for i, t in textos:
                    if m and teste(t, m) and "TODAS" not in t.upper():
                        ops.nth(i).click(timeout=5000); return t
        for i, t in textos:
            tu = t.upper()
            if t and len(t) < 60 and "TODAS" not in tu and "NENHUM" not in tu and "FILTRAR" not in tu and "LIMPAR" not in tu:
                ops.nth(i).click(timeout=5000); return t
        return None
    escolhido = None
    for gatilho in ("text=Todas as lojas", "text=Nenhuma unidade", "text=Unidade de negócio"):
        try:
            g = page.locator(gatilho).first
            if not g.count():
                continue
            g.click(timeout=5000)
            page.wait_for_timeout(800)
            escolhido = escolher_opcao()
            if escolhido:
                break
            page.keyboard.press("Escape")
        except Exception:
            continue
    if escolhido:
        page.wait_for_timeout(1000)
        try:
            page.get_by_text("Filtrar", exact=True).first.click(timeout=3000)
            page.wait_for_timeout(1500)
        except Exception:
            pass
        passo(f"loja escolhida no filtro de Notas recebidas: {escolhido}")
    else:
        passo(f"não consegui escolher a loja no filtro de Notas recebidas (foto: {_foto(page, 'loja_filtro')})")


def _campo_busca(page, numero, timeout=20000):
    """Campo de busca da lista que está NA TELA (Notas de compra). O Bling tem outros campos escondidos com "da nota" no
    placeholder (ex.: #edChaveAcessoRefItem, chave da nota referenciada, Biel 19/11): o .first pegava esse e travava 20 s."""
    # na ordem: a busca da lista (#pesquisa-mini "Pesquisar por nome, CPF/CNPJ ou n° da nota"); NUNCA a busca do menu
    # do Bling ("Pesquisar", .AdvancedInputSearch-input), que vem antes na página (Biel 19/11 14:56: digitava lá)
    candidatos = ["#pesquisa-mini:visible",
                  "input[placeholder*='da nota']:visible:not(#edChaveAcessoRefItem):not(.AdvancedInputSearch-input)",
                  "input[placeholder*='Pesquisar por']:visible:not(.AdvancedInputSearch-input)"]
    for _ in range(max(1, int(timeout / 500))):
        for sel in candidatos:
            loc = page.locator(sel)
            if loc.count():
                return loc.first
        page.wait_for_timeout(500)
    try:
        vis = page.evaluate("() => [...document.querySelectorAll('input')].filter(i => i.offsetParent && i.type !== 'hidden')"
                            ".map(i => (i.id || i.name || '?') + '=' + (i.placeholder || '')).slice(0, 15)")
    except Exception:
        vis = []
    raise RoboErro(f"não achei o campo de busca da lista de notas (campos na tela: {vis}) (foto: {_foto(page, f'{numero}_busca')})")

def conciliar_pedido(numero: str, pc_numero: str, valor: float | None = None, n_itens: int | None = None,
                     headless: bool = True, log=print, skus: list | None = None) -> dict:
    """CONCILIA a nota de entrada (já importada) com o pedido de compra, item a item, NA TELA do Bling.
    A API v3 não grava esse vínculo (PUT itens[].notaFiscal volta 200 e não salva, testado 12/11) e o Bling TRAVA a conciliação
    depois que a nota lança estoque ou contas ("Conciliação bloqueada devido a lançamentos realizados previamente"):
    por isso roda antes do estoque.
    Caminho (mapeado 13/11 na NF 204203):
      Notas de compra > marcar a nota (#marcadodatatable{id}) > menu "Vincular à pedido de compra" (li#vincularPedidoCompra)
      > tela "Conciliação dos itens": por item (tr.linha-conciliacao) botão "Pedido de compra" > painel #slideIn-pedido-compra
      > "Conciliar pedido" > campo purchaseOrderNumberSearch (o Bling SUGERE o pedido mais antigo com saldo, que pode ser outro:
      sempre digita o nosso) > item "{pc} | data" > Salvar (#btn-salvar-pedido-compra)
      > "Conciliar Produtos" (#botaoSalvarConciliacao) > Salvar a nota (#botaoSalvar).
    -> {"ok": True, "itens": n, "passos": [...]} ou RoboErro (mensagem começa com TRAVADA: quando o Bling não deixa mais)."""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    numero = str(numero).lstrip("0") or str(numero)
    pc_numero = str(pc_numero).strip()
    passos = []

    def passo(t):
        passos.append(t)
        log(f"[ROBO CONCILIAR] NF {numero} x pedido {pc_numero}: {t}")

    if not _lock.acquire(timeout=600):
        raise RoboErro("outro robô do Bling está rodando há mais de 10 min")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless, args=["--disable-blink-features=AutomationControlled"],
                                        ignore_default_args=["--enable-automation"])
            estado = os.path.join(BASE_DIR, "bling_state.json")
            context = browser.new_context(bypass_csp=True, storage_state=estado if os.path.exists(estado) else None, user_agent=UA, locale="pt-BR",
                                          timezone_id="America/Sao_Paulo",
                                          viewport={"width": 1600, "height": 900})
            page = context.new_page()
            rpa = _Tela()
            try:
                page.goto(URL_ENTRADAS, wait_until="domcontentloaded", timeout=120000)
                rpa.garantir_logado(page)
                if "notas.entrada" not in page.url:
                    page.goto(URL_ENTRADAS, wait_until="domcontentloaded", timeout=120000)
                rpa.wait_no_overlay(page, 60000)
                page.locator("li.tab-notasCompra a").first.click(timeout=30000)      # aba "Notas de compra"
                page.wait_for_timeout(1200)
                rpa.wait_no_overlay(page, 60000)
                busca = _campo_busca(page, numero)
                busca.fill(numero, timeout=20000)
                busca.press("Enter")
                page.wait_for_timeout(2500)
                rpa.wait_no_overlay(page, 60000)

                alvo = None
                linhas = page.locator("tr[numero]")                 # o Bling guarda o número com zeros: numero="013003"
                for k in range(linhas.count()):
                    tr = linhas.nth(k)
                    if (tr.get_attribute("numero") or "").lstrip("0") != str(numero).lstrip("0"):
                        continue
                    if valor is not None and abs(float(tr.get_attribute("valor") or 0) - float(valor)) > 0.05:
                        continue
                    alvo = tr
                    break
                if alvo is None:
                    raise RoboErro(f"não achei a NF {numero} em Notas de compra (foto: {_foto(page, f'{numero}_conc_nao_achou')})")
                nid = alvo.get_attribute("idnota")
                if (alvo.get_attribute("estoque") or "") == "S" or (alvo.get_attribute("contas") or "") == "S":
                    raise RoboErro("TRAVADA: a nota já lançou estoque ou contas no Bling e ele não deixa mais conciliar com o pedido")
                passo(f"achei a nota (id {nid}, conciliação atual: {alvo.get_attribute('situacaoconciliacao')})")

                # o checkbox e o item do menu lateral são estilizados: clique por JS (igual a um clique na tela)
                page.evaluate("id => { const c = document.getElementById(id); if (c && !c.checked) c.click() }", f"marcadodatatable{nid}")
                page.wait_for_timeout(800)
                if not page.evaluate("id => !!(document.getElementById(id) || {}).checked", f"marcadodatatable{nid}"):
                    raise RoboErro(f"não consegui marcar a nota na lista (foto: {_foto(page, f'{numero}_conc_marcar')})")
                page.evaluate("() => document.getElementById('vincularPedidoCompra').click()")
                cards = page.locator("tr.linha-conciliacao")
                cards.first.wait_for(state="visible", timeout=90000)
                try:
                    page.get_by_text("Obtendo os dados de conciliação", exact=False).first.wait_for(state="hidden", timeout=90000)
                except PWTimeout:
                    pass
                page.wait_for_timeout(1500)
                total = cards.count()
                if n_itens and total != n_itens:
                    raise RoboErro(f"a tela de conciliação mostrou {total} itens e a nota tem {n_itens} (foto: {_foto(page, f'{numero}_conc_itens')})")
                passo(f"tela de conciliação aberta ({total} itens)")

                painel = page.locator("#slideIn-pedido-compra")
                for k in range(total):
                    card = cards.nth(k)
                    card.scroll_into_view_if_needed(timeout=10000)
                    # item sem vínculo com o cadastro ("Novo produto": o Bling criaria um produto novo) -> liga ao SKU do WMS
                    # (conferido na tela 19/11 15:13: desfaz o "Novo produto", busca o SKU em "Pesquisar produtos no sistema",
                    # escolhe na lista; o card passa a mostrar "SKU - NOME" e o botão Pedido de compra)
                    sku_k = (skus[k] if skus and k < len(skus) else "") or ""
                    if sku_k == "__IGNORAR__":
                        # 15/12-16/12: 'não é produto' no WMS (caixa de embalagem, separador): no painel do pedido escolhe
                        # "Ignorar conciliação" e salva (deixar sem nada travava no fim: "N item(ns) ficaram sem conciliar")
                        card.locator("button", has_text="Pedido de compra").first.click(timeout=15000)
                        painel.wait_for(state="visible", timeout=30000)
                        page.wait_for_timeout(800)
                        for tent in range(3):
                            if tent == 0:
                                painel.locator("label.Checkbox-card", has_text="Ignorar concilia").first.click(timeout=15000)
                            else:
                                page.evaluate("""() => { const p = document.getElementById('slideIn-pedido-compra');
                                    const l = [...p.querySelectorAll('label.Checkbox-card')].find(x => /Ignorar concilia/i.test(x.innerText));
                                    if (l) { const r = l.querySelector('input') || document.getElementById(l.htmlFor); if (r && !r.checked) r.click(); else if (!r) l.click(); } }""")
                            page.wait_for_timeout(700)
                            marcado = page.evaluate("""() => { const p = document.getElementById('slideIn-pedido-compra');
                                const l = [...p.querySelectorAll('label.Checkbox-card')].find(x => /Ignorar concilia/i.test(x.innerText));
                                if (!l) return false; const r = l.querySelector('input') || document.getElementById(l.htmlFor);
                                return r ? !!r.checked : /active|selected|checked/.test(l.className); }""")
                            if marcado:
                                break
                        page.wait_for_timeout(800)
                        motivo = _motivo_ignorar(page, painel, k, numero)       # 16/12: o Bling exige o motivo
                        como = _clicar(page, "#btn-salvar-pedido-compra", "salvar_pedido", numero)
                        try:
                            painel.wait_for(state="hidden", timeout=30000)
                        except PWTimeout:
                            alerta = page.locator("button:visible", has_text=re.compile(r"^\s*Ok\s*$", re.I))
                            if alerta.count():
                                alerta.first.click(timeout=5000)
                            raise RoboErro(f"item {k + 1} (não é produto): o Bling não fechou o painel depois de 'Ignorar conciliação' "
                                           f"(motivo '{motivo}') + Salvar ({como}) (foto: {_foto(page, f'{numero}_conc_item{k + 1}_ignorar')})")
                        page.wait_for_timeout(600)
                        passo(f"item {k + 1}: não é produto (marcado no WMS): 'Ignorar conciliação' no Bling, motivo '{motivo}'")
                        continue
                    txt_card = card.inner_text(timeout=5000)
                    # 16/12 (MedicalD NF 1476, pedido 965): o Bling liga o item da nota a um produto pelo vínculo antigo do
                    # fornecedor; se for OUTRO produto (127V x 220V...), o pedido não aparece pra ele. O SKU conferido no WMS
                    # manda: se o card não está com ele, troca antes de conciliar.
                    if sku_k and "Novo produto" not in txt_card and not re.search(r"(?<![0-9A-Za-z])" + re.escape(sku_k) + r"\s*-\s", txt_card, re.I):
                        atual = re.sub(r"\s+", " ", txt_card).strip()[:70]
                        if card.locator(".unlink-card").count() == 0:
                            raise RoboErro(f"item {k + 1}: no Bling a nota está ligada a outro produto ({atual}) e o WMS conferiu {sku_k}; "
                                           f"não achei como trocar na tela: troque o produto do item no Bling e clique Continuar "
                                           f"(foto: {_foto(page, f'{numero}_conc_item{k + 1}_outro')})")
                        nome_opc = _ligar_sku(page, card, sku_k, k, numero, passo)
                        passo(f"item {k + 1}: estava ligado a outro produto no Bling ({atual}); troquei para {sku_k} ({nome_opc})")
                        txt_card = card.inner_text(timeout=5000)
                    if "Novo produto" in txt_card:
                        if not sku_k:
                            raise RoboErro(f"item {k + 1}: a nota traz um produto que não existe no cadastro do Bling ('Novo produto') e o WMS "
                                           f"não sabe o SKU dele (foto: {_foto(page, f'{numero}_conc_item{k + 1}_novo')})")
                        nome_opc = _ligar_sku(page, card, sku_k, k, numero, passo)
                        passo(f"item {k + 1}: era 'Novo produto', liguei ao {sku_k} ({nome_opc})")
                    card.locator("button", has_text="Pedido de compra").first.click(timeout=15000)
                    painel.wait_for(state="visible", timeout=30000)
                    page.wait_for_timeout(800)
                    # "Conciliar pedido" abre o campo do número do pedido. Conferido na tela (19/11 15:05): o painel abre com
                    # "Deseja conciliar o pedido de compra?" e o campo só aparece depois do clique; se o clique cair durante a
                    # animação do painel, nada acontece -> tenta de novo (por JS na 2ª e 3ª vez).
                    # :visible — no 2º item o painel ainda guarda o campo do 1º escondido e o .first pegava ele (19/11 15:09)
                    campo = painel.locator("input[name='purchaseOrderNumberSearch']:visible").first
                    for tent in range(3):
                        if tent == 0:
                            painel.locator("label.Checkbox-card", has_text="Conciliar pedido").first.click(timeout=15000)
                        else:
                            page.evaluate("""() => { const p = document.getElementById('slideIn-pedido-compra');
                                const l = [...p.querySelectorAll('label.Checkbox-card')].find(x => x.innerText.includes('Conciliar pedido'));
                                const r = p.querySelector("input[name='conciliacao_pedido_compra']");
                                if (r && !r.checked) { r.click(); if (!r.checked) l && l.click(); } else if (l && !r) l.click(); }""")
                        try:
                            campo.wait_for(state="visible", timeout=8000)
                            break
                        except PWTimeout:
                            if tent == 2:
                                txt = painel.inner_text(timeout=5000).replace("\n", " ")[:200]
                                raise RoboErro(f"item {k + 1}: marquei 'Conciliar pedido' 3 vezes e o campo do pedido não apareceu "
                                               f"(painel: {txt}) (foto: {_foto(page, f'{numero}_conc_item{k + 1}_painel')})")
                    page.wait_for_timeout(1200)
                    campo.click()
                    campo.press("Control+A")
                    campo.type(pc_numero, delay=80)
                    opc = page.locator("ul.Dropdown:visible li.Dropdown-item", has_text=f"{pc_numero} |").first
                    try:
                        opc.wait_for(state="visible", timeout=30000)
                    except PWTimeout:
                        lst = re.sub(r"\s+", " ", page.locator("ul.Dropdown:visible").first.inner_text(timeout=2000) if page.locator("ul.Dropdown:visible").count() else "").strip()[:120]
                        raise RoboErro(f"item {k + 1} ({re.sub(chr(10), ' ', txt_card).strip()[:60]}): o pedido {pc_numero} não aparece para esse "
                                       f"produto no Bling (o pedido não tem esse produto com saldo){'; a lista mostrou: ' + lst if lst else ''} "
                                       f"(foto: {_foto(page, f'{numero}_conc_item{k + 1}')})")
                    opc.click(timeout=10000)
                    page.wait_for_timeout(1200)
                    escolhido = campo.input_value()
                    saldo = painel.locator("input[id^='purchaseOrderItemLastBalance_']:visible").first.input_value()
                    if not escolhido.startswith(f"{pc_numero} |") or _brl_num(saldo) <= 0:
                        raise RoboErro(f"item {k + 1}: não ficou o pedido {pc_numero} com saldo (campo '{escolhido}', saldo {saldo}) "
                                       f"(foto: {_foto(page, f'{numero}_conc_item{k + 1}')})")
                    como = _clicar(page, "#btn-salvar-pedido-compra", "salvar_pedido", numero)
                    try:
                        painel.wait_for(state="hidden", timeout=30000)
                    except PWTimeout:
                        raise RoboErro(f"item {k + 1}: o Bling não fechou o painel do pedido depois de Salvar ({como}) "
                                       f"(foto: {_foto(page, f'{numero}_conc_item{k + 1}_salvar')})")
                    if como != "clique":
                        passo(f"item {k + 1}: Salvar do painel {como}")
                    page.wait_for_timeout(600)
                    passo(f"item {k + 1}: pedido {pc_numero} (saldo {saldo})")

                # só conta os itens que são produto: o "não é produto" pode continuar com o aviso, de propósito
                nao = 0
                for k in range(total):
                    if skus and k < len(skus) and skus[k] == "__IGNORAR__":
                        continue
                    try:
                        if "Pedido não conciliado" in cards.nth(k).inner_text(timeout=5000):
                            nao += 1
                    except Exception:
                        pass
                if nao:
                    raise RoboErro(f"{nao} item(ns) ficaram sem conciliar (foto: {_foto(page, f'{numero}_conc_faltou')})")
                botao = page.locator("#botaoSalvarConciliacao")
                if botao.is_disabled():
                    raise RoboErro("TRAVADA: o Bling não liberou 'Conciliar Produtos' (nota com lançamentos)")
                _foto(page, f"{numero}_conc_pronta")
                como = _clicar(page, "#botaoSalvarConciliacao", "conciliar_produtos", numero)
                if como != "clique":
                    passo(f"Conciliar Produtos: {como}")
                salvar = page.locator("#botaoSalvar")
                salvar.wait_for(state="visible", timeout=60000)
                page.wait_for_timeout(1500)
                como = _clicar(page, "#botaoSalvar", "salvar_nota", numero)
                if como != "clique":
                    passo(f"Salvar a nota: {como}")
                try:
                    page.wait_for_function("() => location.hash.indexOf('#edit') === -1", timeout=90000)
                except PWTimeout:
                    raise RoboErro(f"o Bling não salvou a nota depois de conciliar (foto: {_foto(page, f'{numero}_conc_salvar')})")
                passo("conciliada e nota salva")

                # confere na lista: a coluna Vinculação da nota
                page.wait_for_timeout(2000)
                busca = _campo_busca(page, numero)
                busca.fill(numero)
                busca.press("Enter")
                page.wait_for_timeout(2500)
                sit = page.locator(f"tr[idnota='{nid}']").first.get_attribute("situacaoconciliacao") if page.locator(f"tr[idnota='{nid}']").count() else None
                passo(f"conciliação no Bling agora: {sit}")
                try:
                    context.storage_state(path=estado)
                except Exception:
                    pass
                return {"ok": True, "itens": total, "situacao": sit, "passos": passos}
            except RoboErro:
                raise
            except Exception as e:
                raise RoboErro(f"{type(e).__name__}: {str(e)[:300]} (foto: {_foto(page, f'{numero}_conc_erro')})")
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    finally:
        _lock.release()


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv; load_dotenv(".env")
    except Exception:
        pass
    if len(sys.argv) < 2:
        sys.exit("uso: venv/bin/python -u -m services.bling_entrada_robo <nº da NF> [chave]  |  conciliar <nº da NF> <nº do pedido>")
    try:
        if sys.argv[1] == "conciliar":
            print(conciliar_pedido(sys.argv[2], sys.argv[3]))
        else:
            print(manifestar_e_importar(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""))
    except RoboErro as e:
        sys.exit(f"ROBÔ PAROU: {e}")
