"""Agente 1 - Monitor: sessao de usuario do Telegram (Telethon), uma por conta.

Cada conta tem seu proprio client, sessao e grupos monitorados. O
`TelegramManager` mantem um agente por conta cadastrada na tabela `accounts`.
"""
import asyncio
import json
import re
import time
from urllib.parse import urlparse

import httpx
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.tl.types import MessageEntityTextUrl

from . import db, security

URL_RE = re.compile(r"https?://[^\s\]\)>\"']+")

# Encurtadores/redirecionadores da propria loja. Um link assim e legitimo na
# ENTRADA (e o formato que as pessoas colam no grupo) e some depois do
# `_resolve`, que segue os redirects ate a pagina real. Se ele CONTINUA ali
# depois da resolucao, a resolucao falhou — e mandar o Chromium logado seguir
# essa cadeia e entregar a sessao da loja para onde o redirecionador apontar.
REDIRECIONADORES = {"rover.ebay.com", "ebay.to"}
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def _json_list(value):
    try:
        return json.loads(value or "[]")
    except (json.JSONDecodeError, TypeError):
        return []


class TelegramAgent:
    def __init__(self, account_id):
        self.account_id = account_id
        self.client = None
        self.monitoring = False
        # sem_credenciais | desconectado | aguardando_codigo | aguardando_senha | conectado
        self.stage = "sem_credenciais"
        self._handler_registered = False

    def _account(self):
        return db.get_account(self.account_id) or {}

    # ---------- conexao / login ----------

    async def _ensure_client(self):
        acc = self._account()
        api_id = acc.get("api_id")
        api_hash = acc.get("api_hash")
        if not api_id or not api_hash:
            self.stage = "sem_credenciais"
            raise RuntimeError("Configure api_id e api_hash desta conta primeiro")
        if self.client is None:
            session = acc.get("session") or f"telegram_acc{self.account_id}"
            self.client = TelegramClient(str(db.DATA_DIR / session), int(api_id), api_hash)
        if not self.client.is_connected():
            await self.client.connect()
        return self.client

    async def status(self):
        acc = self._account()
        info = {"stage": self.stage, "authorized": False, "user": None, "monitoring": self.monitoring}
        if not acc.get("api_id") or not acc.get("api_hash"):
            info["stage"] = "sem_credenciais"
            return info
        try:
            client = await self._ensure_client()
            if await client.is_user_authorized():
                me = await client.get_me()
                self.stage = "conectado"
                info.update(
                    stage="conectado",
                    authorized=True,
                    user=(me.username or f"{me.first_name or ''} {me.last_name or ''}".strip()),
                )
            elif self.stage not in ("aguardando_codigo", "aguardando_senha"):
                self.stage = "desconectado"
                info["stage"] = "desconectado"
            else:
                info["stage"] = self.stage
        except Exception as exc:
            info["stage"] = f"erro: {exc}"
        return info

    async def send_code(self):
        client = await self._ensure_client()
        phone = self._account().get("phone")
        if not phone:
            raise RuntimeError("Configure o telefone desta conta primeiro")
        await client.send_code_request(phone)
        self.stage = "aguardando_codigo"
        db.log("info", "telegram", f"Conta {self.account_id}: codigo de login enviado para {phone}")

    async def sign_in(self, code=None, password=None):
        client = await self._ensure_client()
        phone = self._account().get("phone")
        try:
            if password and self.stage == "aguardando_senha":
                await client.sign_in(password=password)
            else:
                await client.sign_in(phone=phone, code=code)
        except SessionPasswordNeededError:
            if password:
                await client.sign_in(password=password)
            else:
                self.stage = "aguardando_senha"
                return {"stage": self.stage}
        self.stage = "conectado"
        me = await client.get_me()
        db.log("info", "telegram", f"Conta {self.account_id} conectada como {me.username or me.first_name}")
        await self.start()
        return {"stage": self.stage}

    async def logout(self):
        if self.client:
            try:
                await self.client.log_out()
            except Exception:
                pass
            self.client = None
        self.monitoring = False
        self._handler_registered = False
        self.stage = "desconectado"

    # ---------- monitoramento ----------

    async def start(self):
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            raise RuntimeError("Conta nao autorizada ainda - faca login")
        if not self._handler_registered:
            client.add_event_handler(self._on_message, events.NewMessage())
            self._handler_registered = True
        self.monitoring = True
        db.log("info", "telegram", f"Conta {self.account_id}: monitoramento ativo")

    async def stop(self):
        self.monitoring = False
        db.log("info", "telegram", f"Conta {self.account_id}: monitoramento pausado")

    async def _on_message(self, event):
        if not self.monitoring:
            return
        monitored = _json_list(self._account().get("monitored_chats"))
        if monitored and event.chat_id not in monitored:
            return

        urls = self._extract_urls(event.message)
        if not urls:
            return

        chat = await event.get_chat()
        chat_title = getattr(chat, "title", None) or "chat"
        for url in urls:
            # A allowlist vale ANTES da requisicao: `_resolve` faz um GET real
            # a partir da maquina do usuario, e quem escolhe a URL e quem
            # postou no grupo. Checar so o destino final deixava qualquer
            # pessoa do grupo disparar requisicoes para a LAN ou para o
            # endpoint de metadados da nuvem.
            if not self._entrada_aceitavel(url):
                continue
            final = await self._resolve(url)
            if not self._allowed(final):
                continue
            if db.recent_task_with_url(final):
                db.log("info", "telegram", f"Link repetido ignorado: {final[:80]}")
                continue
            store = "ebay" if "ebay." in urlparse(final).netloc.lower() else "generic"
            task_id = db.create_task(
                url=url,
                final_url=final,
                chat_id=event.chat_id,
                chat_title=chat_title,
                message_id=event.message.id,
                store=store,
                account_id=self.account_id,
            )
            db.log("info", "telegram", f"Tarefa {task_id} criada de '{chat_title}' (conta {self.account_id}): {final[:100]}")

    def _extract_urls(self, message):
        urls = []
        text = message.raw_text or ""
        urls.extend(URL_RE.findall(text))
        try:
            for ent, _txt in message.get_entities_text():
                if isinstance(ent, MessageEntityTextUrl) and ent.url:
                    urls.append(ent.url)
        except Exception:
            pass
        seen, out = set(), []
        for u in urls:
            u = u.rstrip(".,;")
            if u not in seen:
                seen.add(u)
                out.append(u)
        return out

    async def _resolve(self, url):
        try:
            async with httpx.AsyncClient(
                follow_redirects=True, timeout=15, headers={"User-Agent": UA}
            ) as client:
                resp = await client.get(url)
                return str(resp.url)
        except Exception:
            return url

    def _entrada_aceitavel(self, url):
        """Vale a pena gastar uma requisicao neste link?"""
        try:
            security.validar_url_externa(url, db.allowed_domains())
            return True
        except security.UrlRejeitada as exc:
            db.log("info", "telegram", f"Link ignorado ({exc}): {url[:80]}")
            return False

    def _allowed(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if host in REDIRECIONADORES:
            db.log(
                "warn",
                "telegram",
                f"Link continua em redirecionador apos a resolucao, ignorado: {url[:80]}",
            )
            return False
        try:
            security.validar_url_externa(url, db.allowed_domains())
            return True
        except security.UrlRejeitada as exc:
            db.log("info", "telegram", f"Destino final recusado ({exc}): {url[:80]}")
            return False

    # ---------- envio ----------

    async def send_result(self, task_id):
        task = db.get_task(task_id)
        if not task:
            raise RuntimeError(f"Tarefa {task_id} nao existe")
        if not task.get("screenshot"):
            raise RuntimeError(f"Tarefa {task_id} nao tem screenshot")
        if not task.get("chat_id"):
            raise RuntimeError("Tarefa de teste nao tem grupo de destino")
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            raise RuntimeError("Conta nao autorizada")
        reply_to = task["message_id"] if db.get_setting("reply_to_message") == "1" else None
        caption = db.get_setting("caption") or None
        await client.send_file(
            task["chat_id"], task["screenshot"], caption=caption, reply_to=reply_to
        )
        db.update_task(task_id, status="sent", sent_at=time.time())
        db.log("info", "telegram", f"Screenshot da tarefa {task_id} enviado (conta {self.account_id})")
        # copia para outras conversas configuradas nesta conta
        cc_caption = f"{caption} (copia)" if caption else "(copia)"
        for target in _json_list(self._account().get("cc_targets")):
            entity = int(target) if isinstance(target, str) and target.lstrip("-").isdigit() else target
            try:
                await client.send_file(entity, task["screenshot"], caption=cc_caption)
                db.log("info", "telegram", f"Copia da tarefa {task_id} enviada para {target}")
            except Exception as exc:
                db.log("warn", "telegram", f"Copia da tarefa {task_id} para {target} falhou: {exc}")

    async def notify_self(self, text):
        """Envia um aviso para as 'Mensagens Salvas' desta conta."""
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            raise RuntimeError("Conta nao autorizada")
        await client.send_message("me", text)
        db.log("info", "telegram", f"Notificacao enviada (conta {self.account_id})")

    async def list_dialogs(self):
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            return []
        out = []
        async for d in client.iter_dialogs(limit=200):
            if d.is_group or d.is_channel:
                out.append({"id": d.id, "title": d.title})
        return out


class TelegramManager:
    """Mantem um TelegramAgent por conta cadastrada."""

    def __init__(self):
        self.agents = {}  # account_id -> TelegramAgent

    def sync(self):
        ids = {a["id"] for a in db.list_accounts()}
        for aid in list(self.agents):
            if aid not in ids:
                self.agents.pop(aid, None)
        for aid in ids:
            self.agents.setdefault(aid, TelegramAgent(aid))
        return self.agents

    def get(self, account_id):
        self.sync()
        return self.agents.get(account_id)

    async def start_all(self):
        self.sync()
        for aid, agent in self.agents.items():
            acc = db.get_account(aid)
            if not acc or not acc.get("enabled"):
                continue
            try:
                await agent.start()
            except Exception as exc:
                db.log("warn", "telegram", f"Conta {aid} nao iniciada: {exc}")

    async def stop_all(self):
        for agent in self.agents.values():
            try:
                await agent.stop()
            except Exception:
                pass

    async def status_all(self):
        self.sync()
        out = []
        for acc in db.list_accounts():
            agent = self.agents.get(acc["id"])
            st = await agent.status() if agent else {"stage": "sem_credenciais", "authorized": False, "user": None, "monitoring": False}
            out.append(
                {
                    "id": acc["id"],
                    "label": acc["label"],
                    "phone": acc["phone"],
                    "is_primary": bool(acc["is_primary"]),
                    "enabled": bool(acc["enabled"]),
                    "monitored_chats": _json_list(acc["monitored_chats"]),
                    "monitored_count": len(_json_list(acc["monitored_chats"])),
                    "cc_targets": _json_list(acc["cc_targets"]),
                    **st,
                }
            )
        return out

    async def send_result(self, task_id):
        task = db.get_task(task_id)
        if not task:
            raise RuntimeError(f"Tarefa {task_id} nao existe")
        agent = self.get(task.get("account_id"))
        if not agent:
            raise RuntimeError("Tarefa sem conta de origem valida")
        await agent.send_result(task_id)

    async def notify_task(self, task_id, text):
        task = db.get_task(task_id) or {}
        agent = self.get(task.get("account_id"))
        if agent:
            await agent.notify_self(text)

    async def notify_primary(self, text):
        acc = db.primary_account()
        if not acc:
            raise RuntimeError("Nenhuma conta disponivel para notificar")
        agent = self.get(acc["id"])
        await agent.notify_self(text)
