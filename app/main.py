"""Console de gerenciamento (FastAPI) - http://localhost:9000"""
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import db
from .executor_agent import ExecutorAgent
from .telegram_agent import TelegramAgent

STATIC_DIR = Path(__file__).resolve().parent / "static"

tg = TelegramAgent()


async def on_task_ready(task_id):
    if db.get_setting("auto_send") == "1":
        try:
            await tg.send_result(task_id)
        except Exception as exc:
            db.log("error", "sender", f"Envio automatico da tarefa {task_id} falhou: {exc}")
    elif db.get_setting("notify_on_approval") == "1":
        task = db.get_task(task_id) or {}
        link = task.get("final_url") or task.get("url") or ""
        grupo = task.get("chat_title") or "teste manual"
        try:
            await tg.notify_self(
                f"Teladgen: tarefa #{task_id} pronta para revisar.\nGrupo: {grupo}\n{link}"
            )
        except Exception as exc:
            db.log("warn", "sender", f"Notificacao da tarefa {task_id} falhou: {exc}")


async def on_store_needs_login(task_id):
    try:
        await tg.notify_self(
            "Teladgen: a loja (eBay) parece deslogada. As tarefas ficam pausadas ate voce "
            "entrar de novo pela Configuracao (Entrar na loja com Google)."
        )
    except Exception as exc:
        db.log("warn", "sender", f"Notificacao de login da loja falhou: {exc}")


executor = ExecutorAgent(on_ready=on_task_ready, on_needs_login=on_store_needs_login)


@asynccontextmanager
async def lifespan(app):
    db.init()
    db.log("info", "app", "Console iniciado em http://127.0.0.1:9000")
    await executor.start()
    try:
        await tg.start()
    except Exception as exc:
        db.log("warn", "telegram", f"Monitor nao iniciado automaticamente: {exc}")
    yield
    await executor.stop()


app = FastAPI(title="Teladgen", lifespan=lifespan)


class SettingsBody(BaseModel):
    settings: dict


class SignInBody(BaseModel):
    code: Optional[str] = None
    password: Optional[str] = None


class TestBody(BaseModel):
    url: str


class BrowserBody(BaseModel):
    url: Optional[str] = None


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/status")
async def status():
    return {
        "telegram": await tg.status(),
        "executor": {"running": executor.running},
        "store": {"needs_login": db.get_setting("store_needs_login", "0") == "1"},
    }


@app.get("/api/stats")
async def stats():
    return db.task_stats()


@app.get("/api/settings")
async def get_settings():
    settings = db.all_settings()
    if settings.get("store_password"):
        settings["store_password"] = "*****"
    return settings


@app.post("/api/settings")
async def save_settings(body: SettingsBody):
    for key, value in body.settings.items():
        if key not in db.SETTING_KEYS:
            continue
        if key == "store_password" and value == "*****":
            continue  # placeholder, nao sobrescrever
        db.set_setting(key, value)
    db.log("info", "app", "Configuracoes salvas")
    return {"ok": True}


@app.post("/api/telegram/send_code")
async def send_code():
    try:
        await tg.send_code()
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/telegram/sign_in")
async def sign_in(body: SignInBody):
    try:
        result = await tg.sign_in(code=body.code, password=body.password)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return result


@app.post("/api/telegram/logout")
async def logout():
    await tg.logout()
    return {"ok": True}


@app.get("/api/telegram/dialogs")
async def dialogs():
    try:
        return await tg.list_dialogs()
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/monitor/start")
async def monitor_start():
    try:
        await tg.start()
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/monitor/stop")
async def monitor_stop():
    await tg.stop()
    return {"ok": True}


@app.get("/api/tasks")
async def tasks(limit: int = 100):
    return db.list_tasks(limit)


@app.post("/api/tasks/test")
async def test_task(body: TestBody):
    task_id = db.create_task(url=body.url, final_url=body.url, store=None)
    db.log("info", "app", f"Tarefa de teste {task_id} criada: {body.url[:100]}")
    return {"id": task_id}


@app.post("/api/tasks/{task_id}/approve")
async def approve(task_id: int):
    try:
        await tg.send_result(task_id)
    except Exception as exc:
        raise HTTPException(400, str(exc))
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
    try:
        await executor.open_login_page(body.url or "https://www.ebay.com/signin/")
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/store/retry_login_tasks")
async def retry_login_tasks():
    n = db.reset_needs_login_tasks()
    db.log("info", "app", f"{n} tarefa(s) travadas em login reenfileiradas")
    return {"ok": True, "count": n}
