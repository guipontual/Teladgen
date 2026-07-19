"""Agente 1 - Monitor: sessao de usuario do Telegram (Telethon).

Escuta os grupos configurados, extrai links de produto, resolve redirecionamentos
e cria tarefas para o executor. Tambem envia o screenshot de volta ao grupo.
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

from . import db

URL_RE = re.compile(r"https?://[^\s\]\)>\"']+")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


class TelegramAgent:
    def __init__(self):
        self.client = None
        self.monitoring = False
        # sem_credenciais | desconectado | aguardando_codigo | aguardando_qr | aguardando_senha | conectado
        self.stage = "sem_credenciais"
        self._handler_registered = False
        self._qr = None
        self._qr_task = None

    # ---------- conexao / login ----------

    async def _ensure_client(self):
        api_id = db.get_setting("api_id")
        api_hash = db.get_setting("api_hash")
        if not api_id or not api_hash:
            self.stage = "sem_credenciais"
            raise RuntimeError("Configure api_id e api_hash primeiro")
        if self.client is None:
            self.client = TelegramClient(str(db.DATA_DIR / "telegram"), int(api_id), api_hash)
        if not self.client.is_connected():
            await self.client.connect()
        return self.client

    async def status(self):
        info = {"stage": self.stage, "authorized": False, "user": None, "monitoring": self.monitoring}
        if not db.get_setting("api_id") or not db.get_setting("api_hash"):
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
            elif self.stage not in ("aguardando_codigo", "aguardando_qr", "aguardando_senha"):
                self.stage = "desconectado"
                info["stage"] = "desconectado"
            else:
                info["stage"] = self.stage
        except Exception as exc:
            info["stage"] = f"erro: {exc}"
        return info

    async def send_code(self):
        client = await self._ensure_client()
        phone = db.get_setting("phone")
        if not phone:
            raise RuntimeError("Configure o telefone primeiro")
        await client.send_code_request(phone)
        self.stage = "aguardando_codigo"
        db.log("info", "telegram", f"Codigo de login enviado para {phone}")

    async def sign_in(self, code=None, password=None):
        client = await self._ensure_client()
        phone = db.get_setting("phone")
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
        db.log("info", "telegram", f"Conectado como {me.username or me.first_name}")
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
            raise RuntimeError("Telegram nao autorizado ainda - faca login")
        if not self._handler_registered:
            client.add_event_handler(self._on_message, events.NewMessage())
            self._handler_registered = True
        self.monitoring = True
        db.log("info", "telegram", "Monitoramento de grupos ativo")

    async def stop(self):
        self.monitoring = False
        db.log("info", "telegram", "Monitoramento pausado")

    async def _on_message(self, event):
        if not self.monitoring:
            return
        try:
            monitored = json.loads(db.get_setting("monitored_chats") or "[]")
        except json.JSONDecodeError:
            monitored = []
        if monitored and event.chat_id not in monitored:
            return

        urls = self._extract_urls(event.message)
        if not urls:
            return

        chat = await event.get_chat()
        chat_title = getattr(chat, "title", None) or "chat"
        for url in urls:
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
            )
            db.log("info", "telegram", f"Tarefa {task_id} criada de '{chat_title}': {final[:100]}")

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
        # dedup preservando ordem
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

    def _allowed(self, url):
        try:
            domains = json.loads(db.get_setting("allowed_domains") or "[]")
        except json.JSONDecodeError:
            domains = []
        if not domains:
            return True
        host = urlparse(url).netloc.lower().removeprefix("www.")
        return any(host == d or host.endswith("." + d) for d in domains)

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
            raise RuntimeError("Telegram nao autorizado")
        reply_to = task["message_id"] if db.get_setting("reply_to_message") == "1" else None
        caption = db.get_setting("caption") or None
        await client.send_file(
            task["chat_id"], task["screenshot"], caption=caption, reply_to=reply_to
        )
        db.update_task(task_id, status="sent", sent_at=time.time())
        db.log("info", "telegram", f"Screenshot da tarefa {task_id} enviado ao grupo")

    async def notify_self(self, text):
        """Envia um aviso para as 'Mensagens Salvas' da propria conta."""
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram nao autorizado")
        await client.send_message("me", text)
        db.log("info", "telegram", "Notificacao enviada para Mensagens Salvas")

    async def list_dialogs(self):
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            return []
        out = []
        async for d in client.iter_dialogs(limit=200):
            if d.is_group or d.is_channel:
                out.append({"id": d.id, "title": d.title})
        return out
