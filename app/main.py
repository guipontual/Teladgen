"""Console de gerenciamento (FastAPI) - http://localhost:9000"""
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import db, security
from .executor_agent import ExecutorAgent
from .security import UrlRejeitada
from .telegram_agent import TelegramManager

STATIC_DIR = Path(__file__).resolve().parent / "static"

MASCARA = "*****"
MASCARADAS = ("store_password", "api_hash")

mgr = TelegramManager()


async def on_task_ready(task_id):
    if db.get_setting("auto_send") == "1":
        try:
            await mgr.send_result(task_id)
            executor.enqueue_removal(task_id)
        except Exception as exc:
            db.log("error", "sender", f"Envio automatico da tarefa {task_id} falhou: {exc}")
    elif db.get_setting("notify_on_approval") == "1":
        task = db.get_task(task_id) or {}
        link = task.get("final_url") or task.get("url") or ""
        grupo = task.get("chat_title") or "teste manual"
        try:
            await mgr.notify_task(
                task_id,
                f"Teladgen: tarefa #{task_id} pronta para revisar.\nGrupo: {grupo}\n{link}",
            )
        except Exception as exc:
            db.log("warn", "sender", f"Notificacao da tarefa {task_id} falhou: {exc}")


async def on_store_needs_login(task_id):
    try:
        await mgr.notify_primary(
            "Teladgen: a loja (eBay) parece deslogada. As tarefas ficam pausadas ate voce "
            "entrar de novo pela Configuracao (Entrar na loja com Google)."
        )
    except Exception as exc:
        db.log("warn", "sender", f"Notificacao de login da loja falhou: {exc}")


executor = ExecutorAgent(on_ready=on_task_ready, on_needs_login=on_store_needs_login)


def _account_or_404(account_id):
    acc = db.get_account(account_id)
    if not acc:
        raise HTTPException(404, "Conta nao existe")
    return acc


def _agent_or_404(account_id):
    _account_or_404(account_id)
    return mgr.get(account_id)


@asynccontextmanager
async def lifespan(app):
    db.init()
    db.log("info", "app", "Console iniciado em http://127.0.0.1:9000")
    await executor.start()
    try:
        await mgr.start_all()
    except Exception as exc:
        db.log("warn", "telegram", f"Monitores nao iniciados automaticamente: {exc}")
    yield
    await executor.stop()


app = FastAPI(title="Teladgen", lifespan=lifespan)


@app.middleware("http")
async def somente_origem_local(request: Request, call_next):
    """Recusa requisicoes cujo `Host` nao e o console local.

    O console nao tem login porque escuta so em 127.0.0.1 — mas "escutar no
    loopback" nao impede um site que o usuario visite de falar com ele: basta
    apontar o proprio dominio para 127.0.0.1 (DNS rebinding) e o navegador
    trata a API como same-origin, com acesso total ao executor e as
    credenciais. O `Host` e a unica parte do pedido que denuncia isso: uma
    aba aberta em evil.com manda `Host: evil.com`, nunca `127.0.0.1:9000`.
    """
    if not security.host_permitido(request.headers.get("host")):
        return JSONResponse(
            {"detail": "Acesso permitido apenas pelo console local (http://127.0.0.1:9000)"},
            status_code=403,
        )
    return await call_next(request)


class SettingsBody(BaseModel):
    settings: dict


class SignInBody(BaseModel):
    code: Optional[str] = None
    password: Optional[str] = None


class TestBody(BaseModel):
    url: str


class BrowserBody(BaseModel):
    url: Optional[str] = None


class AccountBody(BaseModel):
    label: Optional[str] = None
    api_id: Optional[str] = None
    api_hash: Optional[str] = None
    phone: Optional[str] = None
    enabled: Optional[bool] = None


class ChatsBody(BaseModel):
    monitored_chats: list
    cc_targets: Optional[list] = None


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/status")
async def status():
    accounts = await mgr.status_all()
    return {
        "accounts": accounts,
        "monitoring": any(a["monitoring"] for a in accounts),
        "executor": {"running": executor.running},
        "store": {"needs_login": db.get_setting("store_needs_login", "0") == "1"},
    }


@app.get("/api/stats")
async def stats():
    return db.task_stats()


@app.get("/api/settings")
async def get_settings():
    settings = db.all_settings()
    # `api_hash` e a credencial da app do Telegram e `store_password` a senha
    # da loja: nenhuma das duas precisa voltar para a tela, que so mostra
    # campos de senha. O POST trata "*****" como "nao mexer".
    for chave in ("store_password", "api_hash"):
        if settings.get(chave):
            settings[chave] = MASCARA
    return settings


@app.post("/api/settings")
async def save_settings(body: SettingsBody):
    for key, value in body.settings.items():
        if key not in db.SETTING_KEYS:
            continue
        if key in MASCARADAS and value == MASCARA:
            continue  # placeholder devolvido pelo GET, nao sobrescrever
        db.set_setting(key, value)
    db.log("info", "app", "Configuracoes salvas")
    return {"ok": True}


@app.get("/api/accounts")
async def list_accounts():
    return await mgr.status_all()


@app.post("/api/accounts")
async def create_account(body: AccountBody):
    acc_id = db.create_account(
        label=body.label or "",
        api_id=(body.api_id or "").strip(),
        api_hash=(body.api_hash or "").strip(),
        phone=(body.phone or "").strip(),
    )
    db.log("info", "app", f"Conta {acc_id} criada")
    return {"id": acc_id}


@app.patch("/api/accounts/{account_id}")
async def update_account(account_id: int, body: AccountBody):
    _account_or_404(account_id)
    fields = {}
    for key in ("label", "api_id", "api_hash", "phone"):
        val = getattr(body, key)
        if val is not None:
            fields[key] = val.strip() if key != "label" else val
    if body.enabled is not None:
        fields["enabled"] = 1 if body.enabled else 0
    db.update_account(account_id, **fields)
    if body.enabled is False:
        agent = mgr.get(account_id)
        if agent:
            await agent.stop()
    return {"ok": True}


@app.post("/api/accounts/{account_id}/primary")
async def make_primary(account_id: int):
    _account_or_404(account_id)
    db.set_primary_account(account_id)
    return {"ok": True}


@app.delete("/api/accounts/{account_id}")
async def remove_account(account_id: int):
    agent = mgr.get(account_id)
    if agent:
        await agent.logout()
    db.delete_account(account_id)
    mgr.sync()
    db.log("info", "app", f"Conta {account_id} removida")
    return {"ok": True}


@app.post("/api/accounts/{account_id}/telegram/send_code")
async def send_code(account_id: int):
    try:
        await _agent_or_404(account_id).send_code()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/accounts/{account_id}/telegram/sign_in")
async def sign_in(account_id: int, body: SignInBody):
    try:
        return await _agent_or_404(account_id).sign_in(code=body.code, password=body.password)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/accounts/{account_id}/telegram/logout")
async def logout(account_id: int):
    await _agent_or_404(account_id).logout()
    return {"ok": True}


@app.get("/api/accounts/{account_id}/telegram/dialogs")
async def dialogs(account_id: int):
    try:
        return await _agent_or_404(account_id).list_dialogs()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/accounts/{account_id}/monitored_chats")
async def set_monitored(account_id: int, body: ChatsBody):
    _account_or_404(account_id)
    fields = {"monitored_chats": json.dumps(body.monitored_chats)}
    if body.cc_targets is not None:
        fields["cc_targets"] = json.dumps(body.cc_targets)
    db.update_account(account_id, **fields)
    return {"ok": True}


@app.post("/api/accounts/{account_id}/monitor/start")
async def monitor_start(account_id: int):
    try:
        await _agent_or_404(account_id).start()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/accounts/{account_id}/monitor/stop")
async def monitor_stop(account_id: int):
    await _agent_or_404(account_id).stop()
    return {"ok": True}


@app.get("/api/tasks")
async def tasks(limit: int = 100):
    return db.list_tasks(limit)


@app.post("/api/tasks/test")
async def test_task(body: TestBody):
    # A tarefa de teste desemboca no mesmo executor que navega com o perfil
    # ja logado na loja. Sem validar aqui, `file:///...` viraria screenshot
    # de arquivo local (servido logo abaixo por /screenshot) e qualquer host
    # externo receberia os cookies de sessao da loja.
    try:
        url = security.validar_url_externa(body.url, db.allowed_domains())
    except UrlRejeitada as exc:
        raise HTTPException(400, str(exc))
    task_id = db.create_task(url=url, final_url=url, store=None)
    db.log("info", "app", f"Tarefa de teste {task_id} criada: {url[:100]}")
    return {"id": task_id}


@app.post("/api/tasks/{task_id}/approve")
async def approve(task_id: int):
    try:
        await mgr.send_result(task_id)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    executor.enqueue_removal(task_id)
    return {"ok": True}


@app.post("/api/tasks/{task_id}/retry")
async def retry(task_id: int):
    if not db.get_task(task_id):
        raise HTTPException(404, "Tarefa nao existe")
    db.update_task(task_id, status="pending", error=None)
    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
async def remove(task_id: int):
    db.delete_task(task_id)
    return {"ok": True}


@app.get("/api/tasks/{task_id}/screenshot")
async def screenshot(task_id: int):
    task = db.get_task(task_id)
    if not task or not task.get("screenshot"):
        raise HTTPException(404, "Screenshot nao disponivel")
    return FileResponse(task["screenshot"])


@app.get("/api/logs")
async def logs(limit: int = 200):
    return db.list_logs(limit)


@app.post("/api/executor/open_browser")
async def open_browser(body: BrowserBody):
    # Mesma aba, mesmo perfil logado: a URL precisa passar pela allowlist
    # antes de o navegador ir ate ela.
    try:
        url = security.validar_url_externa(
            body.url or "https://www.ebay.com/signin/", db.allowed_domains()
        )
    except UrlRejeitada as exc:
        raise HTTPException(400, str(exc))
    try:
        await executor.open_login_page(url)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/store/retry_login_tasks")
async def retry_login_tasks():
    n = db.reset_needs_login_tasks()
    db.log("info", "app", f"{n} tarefa(s) travadas em login reenfileiradas")
    return {"ok": True, "count": n}
