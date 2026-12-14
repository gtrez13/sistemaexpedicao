"""Entra no Bling SEM tela (pelo terminal, via SSH) e salva a sessão em bling_state.json desta pasta.
O robô da entrada (manifestar/importar NF) reaproveita esse arquivo e não precisa logar sozinho.
Mostra o que o Bling respondeu: senha errada, código de verificação, captcha, conta bloqueada.

Uso, na pasta do backend da empresa (LHVMed ou MedicalD):
    venv/bin/python bling_login_terminal.py              usa BLING_USER / BLING_PASS do .env desta pasta
    venv/bin/python bling_login_terminal.py --perguntar  digita usuário e senha agora (a senha não aparece)
Se o Bling pedir código (e-mail / WhatsApp / novo dispositivo), ele pergunta aqui no terminal."""
from __future__ import annotations

import getpass
import os
import re
import sys
import time

PASTA = os.path.dirname(os.path.abspath(__file__))
ESTADO = os.path.join(PASTA, "bling_state.json")
FOTOS = os.path.join(PASTA, "downloads", "robo_entrada")
URL = os.environ.get("BLING_ENTRADAS_URL", "https://www.bling.com.br/notas.entrada.php")
UA = os.environ.get("BLING_ROBO_UA", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
RX_COD = re.compile(r"c[oó]digo de (verifica|seguran|acesso)|verifica[cç][aã]o em (duas|2)|novo dispositivo|confirme (seu|o) acesso|"
                    r"enviamos um c[oó]digo|digite o c[oó]digo|informe o c[oó]digo|receber (o c[oó]digo|por)|autentica[cç][aã]o", re.I)
RX_ERRO = re.compile(r"[^.]{0,45}(incorret|inv[aá]lid|bloquead|muitas tentativas|expirad)[^.]{0,80}", re.I)


def ler_env() -> dict:
    d = {}
    try:
        for linha in open(os.path.join(PASTA, ".env"), encoding="utf-8"):
            linha = linha.strip()
            if not linha or linha.startswith("#") or "=" not in linha:
                continue
            k, v = linha.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            d[k] = v
    except FileNotFoundError:
        pass
    return d


def texto(page, n=1500) -> str:
    try:
        return re.sub(r"\s+", " ", page.inner_text("body", timeout=5000))[:n]
    except Exception:
        return ""


def foto(page, nome) -> str:
    try:
        os.makedirs(FOTOS, exist_ok=True)
        cam = os.path.join(FOTOS, f"{time.strftime('%Y%m%d_%H%M%S')}_{nome}.png")
        page.screenshot(path=cam)
        return cam
    except Exception:
        return "(sem foto)"


def tela_login(page) -> bool:
    try:
        return page.locator("#username").first.is_visible()
    except Exception:
        return False


def tem_captcha(page) -> bool:
    return any(re.search(r"captcha|turnstile|challenges\.cloudflare", f.url or "", re.I) for f in page.frames[1:])


def botoes(page) -> list:
    loc = page.locator("button:visible, a:visible, [role='button']:visible, label:visible")
    out = []
    for i in range(min(loc.count(), 40)):
        try:
            t = re.sub(r"\s+", " ", loc.nth(i).inner_text(timeout=1000)).strip()
        except Exception:
            continue
        if t and len(t) < 80:
            out.append((loc.nth(i), t))
    return out


def tratar_codigo(page) -> None:
    """Tela de verificação: escolher por onde receber (se for o caso) e digitar o código que chegou."""
    print("\nO Bling pediu verificação. Tela:\n  " + texto(page, 600))
    campos = page.locator("input:visible:not([type=hidden]):not([type=password]):not([type=checkbox]):not([type=radio])")
    if campos.count() == 0:
        bs = botoes(page)
        if not bs:
            raise SystemExit("Não achei campo nem botão nessa tela. Foto: " + foto(page, "login_verificacao"))
        print("\nOpções na tela:")
        for i, (_, t) in enumerate(bs, 1):
            print(f"  {i}. {t}")
        esc = input("Número da opção para clicar (ex.: a de receber o código por e-mail): ").strip()
        if not esc.isdigit() or not 1 <= int(esc) <= len(bs):
            raise SystemExit("Nada escolhido. Foto: " + foto(page, "login_verificacao"))
        bs[int(esc) - 1][0].click(timeout=10000)
        page.wait_for_timeout(3000)
        return
    cod = re.sub(r"\s+", "", input("Código que o Bling mandou: "))
    if not cod:
        raise SystemExit("Sem código. Foto: " + foto(page, "login_verificacao"))
    primeiro = campos.first
    primeiro.click()
    if campos.count() >= 4:                     # um quadradinho por dígito: digitar no primeiro anda sozinho
        page.keyboard.type(cod, delay=150)
    else:
        primeiro.fill("")
        primeiro.press_sequentially(cod, delay=60)
    page.wait_for_timeout(500)
    page.keyboard.press("Enter")
    page.wait_for_timeout(3000)
    if RX_COD.search(texto(page)) and not tela_login(page):
        for b, t in botoes(page):
            if re.search(r"confirm|verific|validar|continuar|enviar|entrar|acessar", t, re.I):
                b.click(timeout=5000)
                page.wait_for_timeout(3000)
                break


def main() -> int:
    from playwright.sync_api import sync_playwright

    env = ler_env()
    user = os.environ.get("BLING_USER") or env.get("BLING_USER") or ""
    pwd = os.environ.get("BLING_PASS") or env.get("BLING_PASS") or ""
    print(f"Pasta: {PASTA}")
    print(f"BLING_USER no .env: {user or '(vazio)'} | BLING_PASS no .env: {f'sim ({len(pwd)} caracteres)' if pwd else 'NÃO TEM'}")
    if os.path.exists(ESTADO):
        print(f"Sessão salva: bling_state.json de {time.strftime('%d/%m %H:%M', time.localtime(os.path.getmtime(ESTADO)))}")
    else:
        print("Sessão salva: não existe bling_state.json nesta pasta")
    if "--perguntar" in sys.argv or not user or not pwd:
        user = input(f"Usuário do Bling [{user}]: ").strip() or user
        pwd = getpass.getpass("Senha do Bling (não aparece): ") or pwd
        if not user or not pwd:
            print("Sem usuário/senha.")
            return 1

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"],
                                    ignore_default_args=["--enable-automation"])
        ctx = browser.new_context(bypass_csp=True, storage_state=ESTADO if os.path.exists(ESTADO) else None, user_agent=UA, locale="pt-BR",
                                  timezone_id="America/Sao_Paulo", viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(3000)
        if "login" not in (page.url or "") and not tela_login(page):
            ctx.storage_state(path=ESTADO)
            print("\nA sessão salva AINDA VALE: o Bling abriu sem pedir login.")
            print("Tela: " + texto(page, 300))
            return 0

        print("\nSessão expirada: entrando com usuário e senha...")
        try:
            page.wait_for_selector("#username", state="visible", timeout=30000)
        except Exception:
            print("Não apareceu o campo de usuário. Tela: " + texto(page, 400))
            print("Foto: " + foto(page, "login_terminal"))
            return 2
        page.wait_for_timeout(1200)
        usu = page.locator("#username").first
        sen = page.locator("#login-password, input[type='password']").first
        usu.click(); usu.fill(""); usu.press_sequentially(user, delay=35)
        page.wait_for_timeout(300)
        sen.click(); sen.fill(""); sen.press_sequentially(pwd, delay=35)
        page.wait_for_timeout(400)
        if usu.input_value() != user or len(sen.input_value()) != len(pwd):
            print("Os campos não ficaram preenchidos. Foto: " + foto(page, "login_terminal"))
            return 2
        sen.press("Enter")

        fim, pedidos = time.time() + 240, 0
        while time.time() < fim:
            page.wait_for_timeout(1500)
            t = texto(page)
            if tem_captcha(page):
                print("\nO Bling mostrou CAPTCHA: pelo terminal não dá. Faça o login com tela uma vez (bling_login_once.py) "
                      "ou aguarde algumas horas e tente de novo.\nFoto: " + foto(page, "login_captcha"))
                return 3
            m = RX_ERRO.search(t)
            if m and (tela_login(page) or RX_COD.search(t) or pedidos):
                print("\nO Bling recusou: \"" + m.group(0).strip() + "\"")
                print("Foto: " + foto(page, "login_recusado"))
                if tela_login(page):
                    print("Se a senha mudou: rode com --perguntar e depois corrija BLING_PASS no .env e reinicie o serviço.\n"
                          "Enquanto não corrigir, o robô tenta a cada 10 min com a senha velha: o Bling pode BLOQUEAR a conta.")
                return 4
            if not tela_login(page) and RX_COD.search(t):
                pedidos += 1
                if pedidos > 4:
                    print("Verificação não passou. Foto: " + foto(page, "login_verificacao"))
                    return 5
                tratar_codigo(page)
                fim = max(fim, time.time() + 120)
                continue
            if "login" not in (page.url or "") and not tela_login(page):
                break
        else:
            print("\nDepois de 4 min ainda na tela de login. Tela: " + texto(page, 500))
            print("Foto: " + foto(page, "login_terminal"))
            return 6

        page.goto(URL, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(4000)
        if "login" in (page.url or "") or tela_login(page):
            print("\nEntrou, mas ao abrir as notas de entrada o Bling pediu login de novo. Tela: " + texto(page, 400))
            print("Foto: " + foto(page, "login_terminal"))
            return 7
        ctx.storage_state(path=ESTADO)
        print("\nENTROU. Sessão salva em " + ESTADO)
        print("Confira se é a conta certa desta empresa. Tela: " + texto(page, 300))
        print("Foto: " + foto(page, "login_ok"))
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
