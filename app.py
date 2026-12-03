"""Lumi Local - FastAPI server (127.0.0.1 only)."""
import contextlib

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

import agent
import config
import jobs
import llm
import memory
import tools
import voice


@contextlib.asynccontextmanager
async def lifespan(app):
    memory.init()
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    jobs.start()
    yield


app = FastAPI(title="Lumi Local", lifespan=lifespan)
ORIGINS = {f"http://127.0.0.1:{config.PORT}", f"http://localhost:{config.PORT}"}


@app.middleware("http")
async def guard(request: Request, call_next):
    # Blocks DNS-rebinding and cross-site requests from other pages/apps hitting the local port.
    if request.headers.get("host", "") not in {o.split("//")[1] for o in ORIGINS}:
        return JSONResponse({"error": "bad host"}, status_code=403)
    if request.method != "GET":
        origin = request.headers.get("origin")
        if (origin and origin not in ORIGINS) or "application/json" not in request.headers.get("content-type", ""):
            return JSONResponse({"error": "forbidden"}, status_code=403)
    return await call_next(request)


@app.get("/")
def index():
    return FileResponse(config.ROOT / "ui" / "index.html")


@app.post("/api/chat")
def chat(body: dict):
    text = (body.get("message") or "").strip()
    if not text:
        return {"error": "empty message"}
    res = agent.run_turn(text, mode=config.SETTINGS["mode"])
    res["spoken"] = voice.clean_for_speech(res["reply"])[0]
    res["tts_engine"] = config.SETTINGS["tts_engine"]
    if body.get("speak", True) and not res["pending"]:
        voice.speak(res["reply"])
    return res


@app.post("/api/confirm")
def confirm(body: dict):
    r = tools.run_confirmed(body.get("id", ""), bool(body.get("approve")))
    if "output" in r:
        memory.add_message("assistant", f"(ran `{r['command']}`)")
    return r


@app.post("/api/stt")
def stt(body: dict):
    try:
        return {"text": voice.listen()}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/tts")
def tts(body: dict):
    wav = voice.synth_piper(body.get("text", ""))
    if wav is None:
        return JSONResponse({"error": "piper not configured"}, status_code=404)
    return Response(wav, media_type="audio/wav")


@app.post("/api/stop")
def stop(body: dict):
    voice.stop()
    return {"ok": True}


@app.get("/api/status")
def status():
    cloud = config.cloud_config()
    return {"local_up": llm.local_up(), "online": llm.is_online(),
            "cloud": cloud["name"] + ":" + cloud["model"] if cloud else None,
            "settings": config.SETTINGS, "local_models": llm.local_models(), "local_model": config.LOCAL_MODEL}


@app.post("/api/settings")
def settings(body: dict):
    allowed = {"mode": {"auto", "local", "cloud"}, "tts_engine": {"termux", "piper", "browser"},
               "stt_engine": {"termux", "whisper"}}
    for k, ok in allowed.items():
        if body.get(k) in ok:
            config.SETTINGS[k] = body[k]
    if body.get("local_model"):
        config.LOCAL_MODEL = str(body["local_model"])
    return status()


@app.get("/api/history")
def history():
    return memory.history(40)


@app.post("/api/clear")
def clear(body: dict):
    memory.clear_history()
    return {"ok": True}


@app.get("/api/tasks")
def tasks():
    return jobs.list_tasks()


@app.post("/api/tasks")
def new_task(body: dict):
    goal = (body.get("goal") or "").strip()
    return {"id": jobs.enqueue(goal)} if goal else {"error": "empty goal"}


if __name__ == "__main__":
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning")
