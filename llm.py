"""Model backends (local OpenAI-compatible, cloud OpenAI-compatible, Anthropic) + smart router."""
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


def _openai(base, key, model, messages, tools, timeout, extra_headers=None):
    body = {"model": model, "messages": messages, "temperature": 0.5, "max_tokens": 1500}
    if tools:
        body["tools"] = tools
    headers = {"Authorization": f"Bearer {key}" if key else "Bearer none", **(extra_headers or {})}
    r = requests.post(base + "/chat/completions", json=body, headers=headers, timeout=timeout)
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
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


def _anthropic(cfg, messages, tools, timeout):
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
            push("user", [{"type": "text", "text": m["content"] or "(empty)"}])
        elif r == "assistant":
            b = [{"type": "text", "text": m["content"]}] if m.get("content") else []
            for tc in m.get("tool_calls") or []:
                b.append({"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                          "input": json.loads(tc["function"]["arguments"] or "{}")})
            push("assistant", b)
        elif r == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}])
    body = {"model": cfg["model"], "system": system, "messages": out, "max_tokens": 2000, "temperature": 0.5}
    if tools:
        body["tools"] = [{"name": t["function"]["name"], "description": t["function"]["description"],
                          "input_schema": t["function"]["parameters"]} for t in tools]
    r = requests.post(cfg["base"] + "/messages", json=body, timeout=timeout,
                      headers={"x-api-key": cfg["key"], "anthropic-version": "2023-06-01"})
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    text, calls = "", []
    for b in r.json()["content"]:
        if b["type"] == "text":
            text += b["text"]
        elif b["type"] == "tool_use":
            calls.append({"id": b["id"], "name": b["name"], "args": b["input"]})
    return {"content": text, "tool_calls": calls}


def chat(backend, messages, tools=None):
    """backend: 'local' or 'cloud'. Returns {'content', 'tool_calls': [{id,name,args}]}."""
    if backend == "local":
        return _openai(config.LOCAL_URL, "", config.LOCAL_MODEL, messages, tools, timeout=300)
    cfg = config.cloud_config()
    if not cfg:
        raise RuntimeError("no cloud API key configured")
    if cfg["style"] == "anthropic":
        return _anthropic(cfg, messages, tools, timeout=120)
    extra = {"X-Title": "Lumi Local"} if cfg["name"] == "openrouter" else None
    return _openai(cfg["base"], cfg["key"], cfg["model"], messages, tools, 120, extra)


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
    """Return (backend, complex, note)."""
    cloud = config.cloud_config()
    cx = is_complex(text)
    if mode == "local":
        return "local", cx, "local (forced)"
    if mode == "cloud":
        if cloud and is_online():
            return "cloud", cx, f"cloud:{cloud['name']} (forced)"
        return "local", cx, "local (cloud unavailable)"
    if cx and cloud and is_online():
        return "cloud", True, f"cloud:{cloud['name']} (complex task)"
    return "local", cx, "local (quick ask)" if not cx else "local (no cloud available)"
