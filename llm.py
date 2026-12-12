"""Model backends (local OpenAI-compatible, cloud OpenAI-compatible, Anthropic) + smart router."""
import contextlib
import fcntl
import json
import re
import socket
import time
import uuid

import requests

import config

_online = {"t": 0, "v": False}


def is_online():
    if time.time() - _online["t"] > 20:
        try:
            socket.create_connection(("1.1.1.1", 443), 1.5).close()
            _online["v"] = True
        except OSError:
            _online["v"] = False
        _online["t"] = time.time()
    return _online["v"]


def local_up():
    try:
        base = config.LOCAL_URL.rsplit("/v1", 1)[0]
        for path in ("/health", "/api/tags", "/v1/models"):
            r = requests.get(base + path, timeout=1.5)
            if r.ok:
                return True
    except requests.RequestException:
        pass
    return False


def local_models():
    """Model names offered by the local server (Ollama / llama-server)."""
    try:
        r = requests.get(config.LOCAL_URL + "/models", timeout=2)
        return [m["id"] for m in r.json().get("data", [])]
    except Exception:
        return []


_TC_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>|```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _text_tool_calls(content):
    """Fallback for small models that print tool calls as JSON text."""
    calls = []
    for m in _TC_RE.finditer(content or ""):
        try:
            d = json.loads(m.group(1) or m.group(2))
        except ValueError:
            continue
        name = d.get("name") or d.get("tool")
        args = d.get("arguments", d.get("args", d.get("parameters", {})))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if name:
            calls.append({"id": "t" + uuid.uuid4().hex[:8], "name": name, "args": args or {}})
    if calls:
        content = _TC_RE.sub("", content).strip()
    return content, calls


def _openai_tools(tools):
    """Drop empty parameter objects. Gemini 400s on `"properties": {}`."""
    if not tools:
        return None
    out = []
    for t in tools:
        fn = dict(t.get("function") or {})
        params = fn.get("parameters")
        if isinstance(params, dict) and not params.get("properties"):
            fn.pop("parameters", None)
        out.append({"type": t.get("type", "function"), "function": fn})
    return out or None


def _anthropic_tools(tools):
    """Anthropic requires an object schema even when a tool takes no arguments."""
    out = []
    for t in tools or []:
        fn = t.get("function") or {}
        params = fn.get("parameters")
        if not isinstance(params, dict) or not params.get("properties"):
            params = {"type": "object", "properties": {}}
        out.append({"name": fn["name"], "description": fn.get("description") or "", "input_schema": params})
    return out


def _raise_http(r):
    text = r.text or ""
    low = text.lower()
    # Gemini's useful text ("properties: should be non-empty", model name) sits past a short slice.
    full = r.status_code in (400, 404) and any(s in low for s in ("tool", "model", "properties"))
    detail = text.strip() if full else text[:300]
    raise RuntimeError(f"{r.status_code}: {detail}")


def _openai(base, key, model, messages, tools, timeout, extra_headers=None):
    body = {"model": model, "messages": messages, "temperature": 0.5, "max_tokens": 1500}
    cleaned = _openai_tools(tools)
    if cleaned:
        body["tools"] = cleaned
    headers = {"Authorization": f"Bearer {key}" if key else "Bearer none", **(extra_headers or {})}
    r = requests.post(base + "/chat/completions", json=body, headers=headers, timeout=timeout)
    if not r.ok:
        _raise_http(r)
    msg = r.json()["choices"][0]["message"]
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc["function"]
        a = fn.get("arguments") or {}
        if isinstance(a, str):
            try:
                a = json.loads(a or "{}")
            except ValueError:
                a = {}
        calls.append({"id": tc.get("id") or "t" + uuid.uuid4().hex[:8], "name": fn["name"], "args": a})
    content = msg.get("content") or ""
    if not calls and tools:
        content, calls = _text_tool_calls(content)
    return {"content": content, "tool_calls": calls}


def _split_data_url(url):
    if url.startswith("data:"):
        head, _, b64 = url.partition(",")
        return (head[5:].split(";")[0] or "image/jpeg"), b64
    return "image/jpeg", url


def _as_blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content or "(empty)"}]
    blocks = []
    for part in content or []:
        if isinstance(part, str):
            blocks.append({"type": "text", "text": part})
        elif part.get("type") == "text":
            blocks.append({"type": "text", "text": part.get("text") or ""})
        elif part.get("type") == "image_url":
            mime, b64 = _split_data_url((part.get("image_url") or {}).get("url") or "")
            if b64:
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
    return blocks or [{"type": "text", "text": "(empty)"}]


def _anthropic(cfg, messages, tools, timeout, model=None):
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    out = []

    def push(role, blocks):
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for m in messages:
        r = m["role"]
        if r == "user":
            push("user", _as_blocks(m.get("content")))
        elif r == "assistant":
            b = [{"type": "text", "text": m["content"]}] if m.get("content") else []
            for tc in m.get("tool_calls") or []:
                b.append({"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                          "input": json.loads(tc["function"]["arguments"] or "{}")})
            push("assistant", b)
        elif r == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}])
    body = {"model": model or cfg["model"], "system": system, "messages": out, "max_tokens": 2000, "temperature": 0.5}
    anth_tools = _anthropic_tools(tools)
    if anth_tools:
        body["tools"] = anth_tools
    r = requests.post(cfg["base"] + "/messages", json=body, timeout=timeout,
                      headers={"x-api-key": cfg["key"], "anthropic-version": "2023-06-01"})
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {(r.text or '')[:300]}")
    text, calls = "", []
    for b in r.json()["content"]:
        if b["type"] == "text":
            text += b["text"]
        elif b["type"] == "tool_use":
            calls.append({"id": b["id"], "name": b["name"], "args": b["input"]})
    return {"content": text, "tool_calls": calls}


@contextlib.contextmanager
def local_slot():
    """One local completion at a time. llama-server is started with -np 1."""
    try:
        path = config.ROOT / "logs" / "inference.lock"
        path.parent.mkdir(exist_ok=True)
        fh = open(path, "a+")
    except OSError:
        yield
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def chat(backend, messages, tools=None, model=None):
    """backend: 'local' or 'cloud'. Returns {'content', 'tool_calls': [{id,name,args}]}."""
    if backend == "local":
        with local_slot():
            return _openai(config.LOCAL_URL, "", model or config.LOCAL_MODEL, messages, tools, timeout=300)
    if backend == "private_server":
        if not config.PRIVATE_SERVER_URL:
            raise RuntimeError("private server URL is not configured")
        return _openai(config.PRIVATE_SERVER_URL, config.PRIVATE_SERVER_KEY, model or config.LOCAL_MODEL, messages, tools, timeout=180)
    if not config.ALLOW_THIRD_PARTY_CLOUD:
        raise RuntimeError("third-party cloud is disabled; configure PRIVATE_SERVER_URL or explicitly enable LUMI_ALLOW_THIRD_PARTY_CLOUD")
    cfg = config.cloud_config()
    if not cfg:
        raise RuntimeError("no cloud API key configured")
    if cfg["style"] == "anthropic":
        return _anthropic(cfg, messages, tools, timeout=120, model=model)
    extra = {"X-Title": "Lumi Local"} if cfg["name"] == "openrouter" else None
    return _openai(cfg["base"], cfg["key"], model or cfg["model"], messages, tools, 120, extra)


VISION_HELP = (
    "I can't see screenshots with a text-only local model. Add a vision-capable cloud key in .env "
    "(OpenAI, Gemini, Anthropic, or OpenRouter) and optional VISION_MODEL, or set LOCAL_VISION=1 "
    "if your local GGUF is multimodal."
)


def _on(name):
    return config.env(name).strip().lower() in {"1", "true", "yes", "on"}


def vision_backend():
    """Return (backend or None, note) for a screen frame."""
    cfg = config.cloud_config()
    forced = bool(config.env("VISION_MODEL").strip())
    local = _on("LOCAL_VISION")
    if cfg:
        name = cfg["name"]
        cloud_ok = name in {"openai", "gemini", "anthropic", "openrouter"} or forced or _on("VISION_ENABLED")
        if name == "groq" and not forced:
            cloud_ok = False
        if cloud_ok:
            return "cloud", f"cloud:{name} vision"
        if name == "groq" and not local:
            return None, ("Groq's default model is text-only. Set VISION_MODEL, or switch CLOUD_PROVIDER "
                          "to OpenAI, Gemini, Anthropic, or OpenRouter.")
    if local:
        return "local", "local vision"
    return None, VISION_HELP


def normalize_image(image):
    image = (image or "").strip()
    if not image:
        raise ValueError("missing image")
    if len(image) > 6_000_000:
        raise ValueError("That screenshot is too large. Try a smaller one.")
    if image.startswith("data:"):
        head, _, b64 = image.partition(",")
        if not head.startswith("data:image/") or "base64" not in head or not b64:
            raise ValueError("Send a base64 image.")
        return image
    return "data:image/jpeg;base64," + image


# ---------------- smart router ----------------
_COMPLEX = re.compile(
    r"\b(research|investigate|compare|analy[sz]e|deep dive|draft|write (me )?(a|an|the)? ?(report|essay|document|"
    r"email|letter|article|proposal|script|program|app|plan)|build|implement|refactor|debug|code|"
    r"step[- ]by[- ]step|multi[- ]step|itinerary|strategy|roadmap|pdf|summari[sz]e (this|the) (article|page|paper|site)|"
    r"pros and cons|business plan|fill (out )?(the )?form|plan (my|a|the))\b", re.I)


def is_complex(text):
    words = len(text.split())
    if words > 60:
        return True
    score = 1 if _COMPLEX.search(text) else 0
    score += len(re.findall(r"\b(then|after that|and also|first|finally|next)\b", text, re.I)) >= 2
    return score >= 1 and words > 6 or score >= 2


def route(text, mode):
    """Return (backend, complex, note); auto prefers local then owner's private server."""
    mode = config.normalize_mode(mode)
    cx = is_complex(text)
    if mode == "local":
        return "local", cx, "local (forced)"
    if mode == "private_server":
        if config.PRIVATE_SERVER_URL:
            return "private_server", cx, "private server (forced)"
        if config.ALLOW_THIRD_PARTY_CLOUD and config.cloud_config() and is_online():
            cfg = config.cloud_config()
            return "cloud", cx, "third-party cloud:" + cfg["name"] + " (explicitly enabled)"
        return "local", cx, "local (private server unavailable)"
    if local_up():
        return "local", cx, "local (auto: preferred)"
    if config.PRIVATE_SERVER_URL:
        return "private_server", cx, "private server (auto fallback)"
    if config.ALLOW_THIRD_PARTY_CLOUD and config.cloud_config() and is_online():
        cfg = config.cloud_config()
        return "cloud", cx, "third-party cloud:" + cfg["name"] + " (owner enabled)"
    return "local", cx, "local (no approved fallback)"
