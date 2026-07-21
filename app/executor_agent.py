"""Agente 2 - Executor: automacao de navegador (Playwright).

Consome tarefas pendentes: abre o link do produto, adiciona ao carrinho,
abre o carrinho e tira um screenshot. O perfil do Chromium e persistente,
entao o login na loja fica salvo entre execucoes.
"""
import asyncio

from playwright.async_api import async_playwright

from . import db
from .adapters import NeedsStoreLogin, get_adapter

PROFILE_DIR = db.DATA_DIR / "browser_profile"
MAX_CART_RETRIES = 3  # tentativas automaticas quando o carrinho vem vazio


class ExecutorAgent:
    def __init__(self, on_ready=None, on_needs_login=None):
        self.on_ready = on_ready  # callback async (task_id) quando o screenshot fica pronto
        self.on_needs_login = on_needs_login  # callback async (task_id) quando a loja precisa de login
        self.running = False
        self._pw = None
        self._ctx = None
        self._loop_task = None
        self._to_remove = []  # task_ids cujo item deve sair do carrinho apos o envio
        self._cart_attempts = {}  # task_id -> tentativas quando o carrinho veio vazio

    async def start(self):
        if self.running:
            return
        self.running = True
        self._loop_task = asyncio.create_task(self._loop())
        db.log("info", "executor", "Executor iniciado")

    async def stop(self):
        self.running = False
        await self._close_browser()
        db.log("info", "executor", "Executor parado")

    async def _close_browser(self):
        try:
            if self._ctx:
                await self._ctx.close()
        except Exception:
            pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass
        self._ctx = None
        self._pw = None

    async def _ensure_browser(self):
        if self._ctx is not None:
            return
        PROFILE_DIR.mkdir(exist_ok=True)
        self._pw = await async_playwright().start()
        headless = db.get_setting("headless") == "1"
        self._ctx = await self._pw.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            headless=headless,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )

    def enqueue_removal(self, task_id):
        """Agenda a remocao do item do carrinho (chamado apos o envio ao grupo)."""
        if task_id not in self._to_remove:
            self._to_remove.append(task_id)

    async def _loop(self):
        while self.running:
            if self._to_remove:
                await self._remove(self._to_remove.pop(0))
                continue
            task = db.next_pending()
            if task is None:
                await asyncio.sleep(2)
                continue
            await self._process(task)

    async def _remove(self, task_id):
        task = db.get_task(task_id)
        if not task:
            return
        url = task.get("final_url") or task.get("url")
        page = None
        try:
            await self._ensure_browser()
            page = await self._ctx.new_page()
            adapter = get_adapter(url)
            await adapter.remove_from_cart(page, url)
            db.log("info", "executor", f"Tarefa {task_id}: item removido do carrinho apos o envio")
        except Exception as exc:
            db.log("warn", "executor", f"Tarefa {task_id}: nao foi possivel remover do carrinho: {str(exc)[:200]}")
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass

    async def _process(self, task):
        task_id = task["id"]
        db.update_task(task_id, status="running", error=None)
        db.log("info", "executor", f"Processando tarefa {task_id}: {task['final_url'] or task['url']}")
        page = None
        try:
            await self._ensure_browser()
            page = await self._ctx.new_page()
            url = task["final_url"] or task["url"]
            adapter = get_adapter(url)
            await adapter.ensure_login(page)
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(2000)
            await adapter.add_to_cart(page)
            await page.wait_for_timeout(2500)
            await adapter.open_cart(page)
            await page.wait_for_timeout(2500)
            shot = str(db.SCREENSHOT_DIR / f"task_{task_id}.png")
            await page.screenshot(path=shot)
            db.set_setting("store_needs_login", "0")  # abriu a loja logado
            # so envia se o produto estiver confirmado no carrinho
            if not await adapter.verify_cart(page, url):
                attempts = self._cart_attempts.get(task_id, 0) + 1
                if attempts < MAX_CART_RETRIES:
                    self._cart_attempts[task_id] = attempts
                    db.update_task(task_id, status="pending", error=None)
                    db.log("warn", "executor", f"Tarefa {task_id}: carrinho vazio, refazendo automaticamente ({attempts}/{MAX_CART_RETRIES})")
                    if page:
                        await page.close()
                        page = None
                    await asyncio.sleep(3)
                    return
                self._cart_attempts.pop(task_id, None)
                db.update_task(
                    task_id,
                    status="failed",
                    screenshot=shot,
                    store=adapter.name,
                    error=f"Produto nao confirmado no carrinho apos {MAX_CART_RETRIES} tentativas (carrinho vazio?). Use Refazer.",
                )
                db.log("warn", "executor", f"Tarefa {task_id}: carrinho vazio apos {MAX_CART_RETRIES} tentativas, envio abortado")
                return
            self._cart_attempts.pop(task_id, None)
            db.update_task(task_id, status="awaiting_approval", screenshot=shot, store=adapter.name)
            db.log("info", "executor", f"Tarefa {task_id}: screenshot do carrinho pronto")
            if self.on_ready:
                await self.on_ready(task_id)
        except NeedsStoreLogin as exc:
            msg = str(exc)[:500]
            db.update_task(task_id, status="needs_login", error=msg)
            was = db.get_setting("store_needs_login")
            db.set_setting("store_needs_login", "1")
            db.log("warn", "executor", f"Tarefa {task_id}: loja precisa de login - {msg}")
            if was != "1" and self.on_needs_login:  # notifica uma vez por interrupcao
                try:
                    await self.on_needs_login(task_id)
                except Exception:
                    pass
        except Exception as exc:
            msg = str(exc)[:500]
            db.update_task(task_id, status="failed", error=msg)
            db.log("error", "executor", f"Tarefa {task_id} falhou: {msg}")
            # se o navegador caiu/fechou, força relançamento na próxima tarefa
            if "closed" in msg.lower() or "browser" in msg.lower():
                await self._close_browser()
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass

    async def open_login_page(self, url="https://www.ebay.com/signin/"):
        """Abre uma aba no perfil persistente para login manual na loja."""
        if db.get_setting("headless") == "1":
            raise RuntimeError(
                "Desative o modo headless nas configuracoes para fazer login manual"
            )
        await self._ensure_browser()
        page = await self._ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        db.log("info", "executor", f"Aba aberta para login manual: {url}")
