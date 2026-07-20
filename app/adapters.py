"""Adaptadores de loja: sabem adicionar um produto ao carrinho e abrir o carrinho."""
import re
from urllib.parse import urlparse

from . import db


class NeedsStoreLogin(RuntimeError):
    """A loja esta deslogada e requer login manual (nao e uma falha da tarefa)."""


class Adapter:
    name = "generic"

    async def ensure_login(self, page):
        """Tenta logar na loja se houver credenciais configuradas. Melhor esforco."""
        return

    async def add_to_cart(self, page):
        raise NotImplementedError

    async def open_cart(self, page):
        return

    async def remove_from_cart(self, page, url):
        """Remove o item do carrinho apos o envio. Melhor esforco."""
        return

    async def verify_cart(self, page, url):
        """Confirma que o produto esta no carrinho antes de enviar. Default: nao bloqueia."""
        return True


class EbayAdapter(Adapter):
    name = "ebay"

    ADD_SELECTORS = [
        "#atcBtn_btn_1",
        "[data-testid='x-atc-action'] a",
        "[data-testid='x-atc-action'] button",
        "a:has-text('Add to cart')",
        "button:has-text('Add to cart')",
        "a:has-text('Adicionar ao carrinho')",
        "button:has-text('Adicionar ao carrinho')",
    ]

    async def is_logged_in(self, page):
        try:
            await page.goto("https://www.ebay.com/", wait_until="domcontentloaded")
            # link "Sign in" visivel => nao logado
            sign_in = page.locator("#gh a:has-text('Sign in'), a:has-text('Entrar')").first
            return not await sign_in.is_visible(timeout=4000)
        except Exception:
            return True  # na duvida, segue o fluxo

    async def ensure_login(self, page):
        if await self.is_logged_in(page):
            return
        method = db.get_setting("store_login_method") or "google"
        if method == "google":
            raise NeedsStoreLogin(
                "Loja deslogada. Abra a Configuracao e clique em 'Entrar na loja com Google'."
            )
        user = db.get_setting("store_user")
        password = db.get_setting("store_password")
        if not user or not password:
            raise NeedsStoreLogin(
                "Loja deslogada e sem credenciais salvas. Faca o login manual na Configuracao."
            )
        db.log("info", "executor", "Tentando login no eBay com a conta configurada")
        await page.goto("https://www.ebay.com/signin/", wait_until="domcontentloaded")
        await page.fill("#userid", user)
        await page.click("#signin-continue-btn")
        await page.wait_for_timeout(2000)
        try:
            await page.fill("#pass", password, timeout=10000)
            await page.click("#sgnBt")
            await page.wait_for_timeout(4000)
        except Exception:
            raise NeedsStoreLogin(
                "Login no eBay exigiu verificacao extra (captcha/2FA). "
                "Use o botao de login na Configuracao e conclua manualmente; a sessao fica salva no perfil."
            )

    async def add_to_cart(self, page):
        for sel in self.ADD_SELECTORS:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=4000)
                await loc.click()
                return
            except Exception:
                continue
        raise RuntimeError("Botao 'Add to cart' nao encontrado na pagina do eBay")

    async def open_cart(self, page):
        await page.goto("https://cart.ebay.com/", wait_until="domcontentloaded")

    REMOVE_SELECTORS = [
        "button:has-text('Remove')",
        "a:has-text('Remove')",
        "button:has-text('Remover')",
        "a:has-text('Remover')",
        "[data-testid='cart-remove']",
    ]

    async def remove_from_cart(self, page, url):
        await page.goto("https://cart.ebay.com/", wait_until="domcontentloaded")
        await page.wait_for_timeout(2000)
        # 1) tenta remover o item exato, casando o id do produto (/itm/<id>) na linha do carrinho
        m = re.search(r"/itm/(\d+)", url or "")
        if m:
            link = page.locator(f"a[href*='/itm/{m.group(1)}']").first
            try:
                if await link.count() and await link.is_visible(timeout=3000):
                    row = link.locator("xpath=ancestor::*[.//button or .//a][1]")
                    for sel in self.REMOVE_SELECTORS[:4]:
                        try:
                            await row.locator(sel).first.click(timeout=2500)
                            await page.wait_for_timeout(1500)
                            return
                        except Exception:
                            continue
            except Exception:
                pass
        # 2) fallback seguro: so remove automaticamente se houver um unico item no carrinho
        buttons = page.locator(", ".join(self.REMOVE_SELECTORS[:4]))
        try:
            count = await buttons.count()
        except Exception:
            count = 0
        if count == 1:
            await buttons.first.click()
            await page.wait_for_timeout(1500)
            return
        raise RuntimeError(f"botao de remover nao localizado com seguranca (controles no carrinho: {count})")

    async def verify_cart(self, page, url):
        # 1) carrinho explicitamente vazio => nao confirmado
        try:
            empty = page.get_by_text(
                re.compile(r"cart is empty|shopping cart is empty|carrinho.*vazio", re.I)
            ).first
            if await empty.is_visible(timeout=1500):
                return False
        except Exception:
            pass
        # 2) o proprio produto (/itm/<id>) aparece no carrinho => confirmado
        m = re.search(r"/itm/(\d+)", url or "")
        if m:
            try:
                link = page.locator(f"a[href*='/itm/{m.group(1)}']").first
                if await link.count() and await link.is_visible(timeout=2000):
                    return True
            except Exception:
                pass
        # 3) ao menos um item no carrinho (botao de remover presente)
        try:
            controls = page.locator(", ".join(self.REMOVE_SELECTORS[:4]))
            if await controls.count() > 0:
                return True
        except Exception:
            pass
        return False


class GenericAdapter(Adapter):
    name = "generic"

    TEXT = re.compile(r"(adicionar ao carrinho|add to cart|comprar agora|buy it now)", re.I)

    async def add_to_cart(self, page):
        for role in ("button", "link"):
            loc = page.get_by_role(role, name=self.TEXT).first
            try:
                await loc.wait_for(state="visible", timeout=5000)
                await loc.click()
                return
            except Exception:
                continue
        raise RuntimeError("Nenhum botao de carrinho reconhecido nesta pagina")

    async def open_cart(self, page):
        host = urlparse(page.url).netloc
        for path in ("/cart", "/carrinho"):
            try:
                await page.goto(f"https://{host}{path}", wait_until="domcontentloaded", timeout=15000)
                return
            except Exception:
                continue
        # fica na pagina atual (screenshot mostra o estado pos-clique)


def get_adapter(url):
    host = urlparse(url).netloc.lower()
    if "ebay." in host:
        return EbayAdapter()
    return GenericAdapter()
