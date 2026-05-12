"""
droid_responses_proxy.py — Translation proxy for Factory Droid CLI's BYOK.

Droid sends OpenAI Responses-API requests (POST {baseUrl}/responses). Many
OpenAI-compatible gateways (e.g. OpenCode Zen Go) only serve the older
Chat Completions API. This proxy translates Responses <-> Chat Completions
in both directions, so Droid can use any chat-completions endpoint.

  Droid  ──POST /responses──►  127.0.0.1:PORT  ──POST /chat/completions──►  upstream
         ◄──Responses SSE─────                ◄──chat.completion.chunk────

Supports:
  - POST /v1/responses (or any path ending in /responses)
  - Streaming (SSE) and non-streaming
  - Function/tool calling in both directions (tool defs, tool calls, tool results)
  - Reasoning content (delta.reasoning_content -> reasoning items)
  - Structured outputs (text.format <-> response_format)
  - Image inputs (input_image -> image_url)
  - System instructions (instructions -> system message)
  - max_output_tokens -> max_tokens, temperature, top_p, parallel_tool_calls

Run:
    UPSTREAM=https://opencode.ai/zen/go/v1/chat/completions \\
    PORT=18080 \\
    python3 /tmp/droid_responses_proxy.py

In ~/.factory/settings.json, point a customModel at the proxy:
    {
      "model": "kimi-k2.6",
      "displayName": "Kimi K2.6 (proxied)",
      "baseUrl": "http://127.0.0.1:18080",
      "apiKey": "<your upstream key>",
      "provider": "openai"
    }
"""

import http.server
import json
import os
import random
import re
import secrets
import socket
import socketserver
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from typing import Any

UPSTREAM = os.environ.get("UPSTREAM", "https://opencode.ai/zen/go/v1/chat/completions")
PORT = int(os.environ.get("PORT", "18080"))
LOG = os.environ.get("PROXY_LOG", "/tmp/droid_responses_proxy.log")
DEBUG = os.environ.get("PROXY_DEBUG", "0") == "1"

# Self-exit after N seconds with no in-flight requests AND no request received.
# Decouples proxy lifetime from individual Droid sessions: parallel sessions
# keep it alive (any request resets the timer), single-session use reaps it
# eventually. Set to 0 to disable. Default 2 hours.
IDLE_TIMEOUT_SECS = int(os.environ.get("PROXY_IDLE_TIMEOUT_SECONDS", "7200"))

_state_lock = threading.Lock()
_last_active = time.monotonic()
_in_flight = 0


def _enter_request() -> None:
    global _in_flight, _last_active
    with _state_lock:
        _in_flight += 1
        _last_active = time.monotonic()


def _exit_request() -> None:
    global _in_flight, _last_active
    with _state_lock:
        _in_flight = max(0, _in_flight - 1)
        _last_active = time.monotonic()


def _idle_watchdog() -> None:
    if IDLE_TIMEOUT_SECS <= 0:
        return
    check_every = max(30, min(120, IDLE_TIMEOUT_SECS // 12))
    while True:
        time.sleep(check_every)
        with _state_lock:
            since = time.monotonic() - _last_active
            active = _in_flight
        if active == 0 and since >= IDLE_TIMEOUT_SECS:
            _log(f"idle {since:.0f}s ≥ {IDLE_TIMEOUT_SECS}s — exiting")
            os._exit(0)


def _log(*args: Any) -> None:
    line = "[" + time.strftime("%H:%M:%S") + "] " + " ".join(str(a) for a in args)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    sys.stderr.write(line + "\n")
    sys.stderr.flush()


_PAIR_DUMP_DIR = os.environ.get("PROXY_DUMP_DIR", os.path.expanduser("~/.factory/logs/proxy-bodies"))
_PAIR_DUMP_KEEP = int(os.environ.get("PROXY_DUMP_KEEP", "40"))


# ------------------------------------------------------------------
# Per-model upstream routing.
# ------------------------------------------------------------------
# Each request is routed to an upstream based on its `model` field. Config
# lives in proxy_routes.json (path overridable via PROXY_ROUTES_FILE). If no
# file exists, a starter is written that points everything at UPSTREAM.
#
# Route entries support three matchers (first match wins):
#   "models":   ["glm-5.1", "kimi-k2.6"]   exact name match (list)
#   "prefix":   "openrouter/"              startswith match
#   "regex":    "^claude-"                 re.search match
# Each route specifies:
#   "upstream":       full chat-completions URL (required)
#   "model_rewrite":  optional rename sent to the upstream
#   "strip_prefix":   true → drop the prefix from model name (only with "prefix")
#   "headers":        optional dict merged into upstream request headers
# Falls back to top-level "default_upstream" if no route matches.

_ROUTES_FILE = os.environ.get("PROXY_ROUTES_FILE", os.path.expanduser("~/.factory/bin/proxy_routes.json"))


def _starter_routes_config() -> dict:
    return {
        "_comment": (
            "Per-model upstream routing for the Droid BYOK proxy. "
            "Each route entry can specify `models` (exact match list), `prefix`, or `regex`. "
            "First match wins; falls back to default_upstream. "
            "Edit and SIGHUP/restart the proxy to apply changes."
        ),
        "default_upstream": UPSTREAM,
        "routes": [
            {
                "models": [
                    "glm-5.1", "glm-5",
                    "kimi-k2.5", "kimi-k2.6",
                    "deepseek-v4-pro", "deepseek-v4-flash",
                    "mimo-v2.5", "mimo-v2.5-pro",
                ],
                "upstream": "https://opencode.ai/zen/go/v1/chat/completions",
            },
            # Example: route any `openrouter/<model>` request to OpenRouter.
            # Droid would send `openrouter/google/gemini-2.0-flash-001`, the
            # proxy strips the prefix and forwards the rest to OpenRouter.
            # Set the API key in the Droid customModels entry for this model.
            # {
            #     "prefix": "openrouter/",
            #     "strip_prefix": True,
            #     "upstream": "https://openrouter.ai/api/v1/chat/completions",
            #     "headers": {
            #         "HTTP-Referer": "https://factory.ai",
            #         "X-Title": "Droid CLI"
            #     }
            # }
        ],
    }


_routes_lock = threading.Lock()
_routes_cfg: dict = {"default_upstream": UPSTREAM, "routes": []}


def _load_routes() -> dict:
    """Load routes config from disk; write a starter on first run."""
    if not os.path.exists(_ROUTES_FILE):
        try:
            os.makedirs(os.path.dirname(_ROUTES_FILE), exist_ok=True)
            with open(_ROUTES_FILE, "w", encoding="utf-8") as f:
                json.dump(_starter_routes_config(), f, indent=2)
            _log(f"wrote starter routes config to {_ROUTES_FILE}")
        except Exception as e:
            _log(f"could not write starter routes config: {e}")
        return _starter_routes_config()
    try:
        with open(_ROUTES_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("config root must be an object")
        cfg.setdefault("default_upstream", UPSTREAM)
        cfg.setdefault("routes", [])
        return cfg
    except Exception as e:
        _log(f"failed to parse {_ROUTES_FILE}: {e} — using default upstream only")
        return {"default_upstream": UPSTREAM, "routes": []}


def _resolve_route(model_name: str):
    """Resolve the route for a given model name.

    Returns (upstream_url, model_name_to_send, extra_headers_dict).
    """
    name = model_name or ""
    with _routes_lock:
        cfg = _routes_cfg
    for route in cfg.get("routes") or []:
        if not isinstance(route, dict):
            continue
        upstream = route.get("upstream")
        if not upstream:
            continue
        matched = False
        rewritten = name
        if name and name in (route.get("models") or []):
            matched = True
        elif name and (prefix := route.get("prefix")) and name.startswith(prefix):
            matched = True
            if route.get("strip_prefix"):
                rewritten = name[len(prefix):]
        elif name and (pattern := route.get("regex")):
            try:
                if re.search(pattern, name):
                    matched = True
            except re.error:
                pass
        if matched:
            if (rew := route.get("model_rewrite")):
                rewritten = rew
            return upstream, rewritten, dict(route.get("headers") or {})
    return cfg.get("default_upstream", UPSTREAM), name, {}


# ------------------------------------------------------------------
# Retry / backoff for upstream POST.
# ------------------------------------------------------------------
# Only the initial urlopen is retried. Once we begin streaming the response
# body back to Droid we cannot safely retry — duplicating events would
# corrupt the Stainless SDK's state machine on the client side.

_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_RETRY_MAX_ATTEMPTS = max(1, int(os.environ.get("PROXY_RETRY_MAX_ATTEMPTS", "3")))
_RETRY_BASE_BACKOFF = float(os.environ.get("PROXY_RETRY_BASE_BACKOFF", "0.5"))
_RETRY_TIMEOUT = float(os.environ.get("PROXY_RETRY_TIMEOUT", "600"))


def _upstream_open(url: str, payload: bytes, headers: dict):
    """POST `payload` to `url` with retry on transient failures.

    Retries on HTTP 408/425/429/5xx and on network-level exceptions
    (URLError, socket.timeout, ConnectionReset, etc.). Backoff is
    exponential with jitter, capped by PROXY_RETRY_MAX_ATTEMPTS."""
    last_exc: BaseException | None = None
    for attempt in range(_RETRY_MAX_ATTEMPTS):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            return urllib.request.urlopen(req, timeout=_RETRY_TIMEOUT)
        except urllib.error.HTTPError as e:
            last_exc = e
            if e.code in _RETRY_STATUS and attempt < _RETRY_MAX_ATTEMPTS - 1:
                delay = _RETRY_BASE_BACKOFF * (2 ** attempt) + random.random() * 0.3
                _log(f"upstream HTTP {e.code} on attempt {attempt+1}/{_RETRY_MAX_ATTEMPTS}, "
                     f"retrying in {delay:.2f}s")
                time.sleep(delay)
                continue
            raise
        except (urllib.error.URLError, socket.timeout, ConnectionResetError,
                ConnectionRefusedError, TimeoutError, OSError) as e:
            last_exc = e
            if attempt < _RETRY_MAX_ATTEMPTS - 1:
                delay = _RETRY_BASE_BACKOFF * (2 ** attempt) + random.random() * 0.3
                _log(f"upstream conn error on attempt {attempt+1}/{_RETRY_MAX_ATTEMPTS} "
                     f"({type(e).__name__}: {e}), retrying in {delay:.2f}s")
                time.sleep(delay)
                continue
            raise
    # Defensive: shouldn't get here, but raise if we do.
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("retry loop exited without attempting any request")


# call_id  ->  reasoning text.
# DeepSeek/GLM/Kimi/MiMo (via Zen Go) demand the prior turn's
# reasoning_content be echoed back on assistant messages. Droid does NOT
# round-trip our Responses-format `reasoning` items, so the proxy must
# remember the reasoning text it generated for each tool_call and re-attach
# it when those call_ids reappear in subsequent turns.
_REASONING_CACHE_MAX = int(os.environ.get("PROXY_REASONING_CACHE_MAX", "4096"))
_reasoning_cache_lock = threading.Lock()
_reasoning_cache: "dict[str, str]" = {}


def _cache_reasoning_for_call_ids(reasoning_text: str, call_ids):
    """Remember the reasoning text alongside each call_id from the same turn."""
    if not reasoning_text:
        return
    with _reasoning_cache_lock:
        for cid in call_ids:
            if cid:
                _reasoning_cache[cid] = reasoning_text
        # LRU-ish trim: drop oldest insertion-order entries when capacity exceeded.
        if len(_reasoning_cache) > _REASONING_CACHE_MAX:
            excess = len(_reasoning_cache) - _REASONING_CACHE_MAX
            for k in list(_reasoning_cache.keys())[:excess]:
                _reasoning_cache.pop(k, None)


def _recover_reasoning_for_call_id(call_id: str):
    if not call_id:
        return None
    with _reasoning_cache_lock:
        return _reasoning_cache.get(call_id)


def _dump_pair(incoming: dict, outgoing: dict) -> None:
    """Persist the raw incoming Responses body and the outgoing Chat body
    side-by-side per request. Keep only the most recent N for disk hygiene."""
    try:
        os.makedirs(_PAIR_DUMP_DIR, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S") + f"-{secrets.token_hex(3)}"
        path = os.path.join(_PAIR_DUMP_DIR, f"{ts}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"incoming_responses": incoming, "outgoing_chat": outgoing}, f, indent=2)
        # Rotate
        files = sorted(
            (os.path.join(_PAIR_DUMP_DIR, fn) for fn in os.listdir(_PAIR_DUMP_DIR) if fn.endswith(".json")),
            key=lambda p: os.path.getmtime(p),
        )
        for old in files[:-_PAIR_DUMP_KEEP]:
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception as e:
        _log("dump_pair failed:", e)


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


# ============================================================
# REQUEST TRANSLATION: Responses body  ->  Chat Completions body
# ============================================================


def _extract_reasoning_text(item):
    """Pull the reasoning text out of a Responses `reasoning` item.

    Reasoning items can carry text in several shapes (summary[*].text,
    content[*].text, or a top-level `text`). We aggregate everything we
    can find. `encrypted_content` is opaque (ZDR-only) and ignored —
    Zen Go doesn't use ZDR-style encryption."""
    parts = []
    for s in item.get("summary") or []:
        if isinstance(s, dict) and isinstance(s.get("text"), str):
            parts.append(s["text"])
    for c in item.get("content") or []:
        if isinstance(c, dict) and isinstance(c.get("text"), str):
            parts.append(c["text"])
    if isinstance(item.get("text"), str):
        parts.append(item["text"])
    return "\n".join(p for p in parts if p)


def _attach_reasoning(msg, pending_reasoning):
    """Attach buffered reasoning text to an assistant message as
    `reasoning_content` (the field DeepSeek/GLM/Kimi/MiMo require to
    keep the thinking-mode KV cache consistent across turns)."""
    if not pending_reasoning:
        return
    joined = "\n".join(pending_reasoning)
    if not joined:
        return
    existing = msg.get("reasoning_content")
    msg["reasoning_content"] = (existing + "\n" + joined) if existing else joined


def _items_to_messages(items, instructions):
    """Translate Responses `input` (items) to Chat Completions `messages`.

    Pending reasoning text is held until the next assistant message is
    materialized (either a real assistant message item, or a synthetic
    assistant message created to carry a function_call). This preserves
    thinking-mode state across turns for providers that require it."""
    messages = []
    pending_reasoning: list[str] = []

    if instructions:
        messages.append({"role": "system", "content": instructions})

    if isinstance(items, str):
        messages.append({"role": "user", "content": items})
        return messages

    for item in items or []:
        if not isinstance(item, dict):
            continue
        t = item.get("type") or "message"

        if t == "message":
            role = item.get("role", "user")
            if role == "developer":
                role = "system"
            content = item.get("content")
            if isinstance(content, str):
                msg = {"role": role, "content": content}
                if role == "assistant":
                    _attach_reasoning(msg, pending_reasoning)
                    pending_reasoning = []
                messages.append(msg)
                continue
            parts, text_only = [], True
            for c in content or []:
                if not isinstance(c, dict):
                    continue
                ct = c.get("type")
                if ct in ("input_text", "output_text", "text"):
                    parts.append({"type": "text", "text": c.get("text", "")})
                elif ct == "input_image":
                    text_only = False
                    img = c.get("image_url")
                    if isinstance(img, str):
                        parts.append({
                            "type": "image_url",
                            "image_url": {"url": img, "detail": c.get("detail", "auto")},
                        })
                    elif isinstance(img, dict):
                        parts.append({"type": "image_url", "image_url": img})
                elif ct == "refusal":
                    parts.append({"type": "text", "text": f"[refusal] {c.get('refusal','')}"})
                elif ct == "input_file":
                    text_only = False
                    fname = c.get("filename") or c.get("file_id", "")
                    parts.append({"type": "text", "text": f"[file: {fname}]"})
                else:
                    parts.append({"type": "text", "text": json.dumps(c)})
            if text_only and len(parts) == 1:
                msg = {"role": role, "content": parts[0]["text"]}
            elif text_only:
                msg = {"role": role, "content": "".join(p["text"] for p in parts)}
            else:
                msg = {"role": role, "content": parts}
            if role == "assistant":
                _attach_reasoning(msg, pending_reasoning)
                pending_reasoning = []
            messages.append(msg)

        elif t == "function_call":
            # Coalesce into the most recent assistant message, else create a new one.
            if not messages or messages[-1].get("role") != "assistant" or messages[-1].get("tool_call_id"):
                messages.append({"role": "assistant", "content": None, "tool_calls": []})
            msg = messages[-1]
            msg.setdefault("tool_calls", [])
            if msg.get("content") == "":
                msg["content"] = None
            call_id = item.get("call_id") or item.get("id") or _id("call")
            msg["tool_calls"].append({
                "id": call_id,
                "type": "function",
                "function": {
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", "{}"),
                },
            })
            # If Droid didn't echo back any reasoning item but we cached
            # reasoning for this call_id in a prior response, recover it.
            # Only the first call_id in the message contributes — multiple
            # tool_calls in one turn share the same reasoning text.
            if not msg.get("reasoning_content") and not pending_reasoning:
                recovered = _recover_reasoning_for_call_id(call_id)
                if recovered:
                    pending_reasoning.append(recovered)
            _attach_reasoning(msg, pending_reasoning)
            pending_reasoning = []
            # Fallback: if upstream demands reasoning_content but the cache
            # missed (proxy restart, cache eviction, etc.), supply a minimal
            # placeholder so the validator passes. Better one degraded turn
            # than a 400 that kills the whole session. From the next turn on
            # the cache will be populated and recovery will work correctly.
            if not msg.get("reasoning_content"):
                msg["reasoning_content"] = "(prior reasoning not retained)"

        elif t == "function_call_output" or t == "custom_tool_call_output":
            # custom_tool_call_output items round-trip identically to
            # function_call_output (Chat Completions has only one shape for
            # tool results: role=tool, tool_call_id, content).
            if pending_reasoning and (not messages or messages[-1].get("role") != "assistant"):
                synth = {"role": "assistant", "content": None}
                _attach_reasoning(synth, pending_reasoning)
                pending_reasoning = []
                messages.append(synth)
            out = item.get("output", "")
            if not isinstance(out, str):
                out = json.dumps(out)
            messages.append({
                "role": "tool",
                "tool_call_id": item.get("call_id", ""),
                "content": out,
            })

        elif t == "custom_tool_call":
            # Prior turn's custom-tool invocation, echoed back to us. Wrap
            # the plain-text `input` in `{"input": "..."}` so the Chat shape
            # matches what we'd have asked the model to produce.
            if not messages or messages[-1].get("role") != "assistant" or messages[-1].get("tool_call_id"):
                messages.append({"role": "assistant", "content": None, "tool_calls": []})
            msg = messages[-1]
            msg.setdefault("tool_calls", [])
            if msg.get("content") == "":
                msg["content"] = None
            call_id = item.get("call_id") or item.get("id") or _id("call")
            input_text = item.get("input")
            if not isinstance(input_text, str):
                input_text = "" if input_text is None else json.dumps(input_text)
            msg["tool_calls"].append({
                "id": call_id,
                "type": "function",
                "function": {
                    "name": item.get("name", ""),
                    "arguments": json.dumps({"input": input_text}),
                },
            })
            if not msg.get("reasoning_content") and not pending_reasoning:
                recovered = _recover_reasoning_for_call_id(call_id)
                if recovered:
                    pending_reasoning.append(recovered)
            _attach_reasoning(msg, pending_reasoning)
            pending_reasoning = []
            if not msg.get("reasoning_content"):
                msg["reasoning_content"] = "(prior reasoning not retained)"

        elif t == "reasoning":
            text = _extract_reasoning_text(item)
            if text:
                pending_reasoning.append(text)

        else:
            messages.append({"role": "user", "content": f"[{t}] {json.dumps(item)}"})

    # If we exit with pending reasoning that never landed on an assistant
    # message, attach it to a trailing synthetic assistant message — this
    # keeps thinking-mode happy even for edge inputs.
    if pending_reasoning:
        synth = {"role": "assistant", "content": None}
        _attach_reasoning(synth, pending_reasoning)
        messages.append(synth)

    return messages


def _tools_to_chat(tools):
    """Internally-tagged Responses tools -> externally-tagged Chat tools.

    Returns (chat_tools_list_or_None, custom_tool_names_set). Custom tools
    (type=custom, free-text grammar-constrained outputs) get encoded as
    Chat functions with a single string `input` parameter; the grammar is
    embedded in the description for the model. The caller uses the returned
    name set to round-trip the response back as custom_tool_call items."""
    if not tools:
        return None, set()
    out = []
    custom_names: "set[str]" = set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        tt = t.get("type", "function")
        if tt == "function":
            out.append({
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    "strict": t.get("strict", False),
                },
            })
        elif tt == "custom":
            name = t.get("name", "")
            custom_names.add(name)
            grammar_hint = ""
            fmt = t.get("format") or {}
            if isinstance(fmt, dict) and fmt.get("type") == "grammar":
                syntax = fmt.get("syntax", "")
                defn = fmt.get("definition", "")
                grammar_hint = (
                    f"\n\nThe `input` argument MUST be plain text matching this "
                    f"{syntax} grammar:\n```\n{defn}\n```\n\n"
                    "Place the entire patch/output as a single string value in the "
                    "`input` field of the function arguments. Do not wrap the "
                    "patch in additional JSON beyond the standard "
                    '`{"input": "..."}` envelope, and escape newlines as `\\n`.'
                )
            out.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": (t.get("description", "") or "") + grammar_hint,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "input": {
                                "type": "string",
                                "description": "Plain-text input matching the grammar above.",
                            },
                        },
                        "required": ["input"],
                        "additionalProperties": False,
                    },
                    "strict": False,
                },
            })
        # else: skip OpenAI built-ins (web_search, computer_use, etc.) — upstream doesn't serve them
    return (out or None), custom_names


def _tool_choice_to_chat(tc):
    if tc is None:
        return None
    if isinstance(tc, str) and tc in ("auto", "none", "required"):
        return tc
    if isinstance(tc, dict):
        if tc.get("type") == "function":
            name = tc.get("name") or (tc.get("function") or {}).get("name")
            if name:
                return {"type": "function", "function": {"name": name}}
        if tc.get("type") == "allowed_tools":
            return "auto"
    return None


def _text_format_to_response_format(text_field):
    if not isinstance(text_field, dict):
        return None
    fmt = text_field.get("format")
    if not isinstance(fmt, dict):
        return None
    ft = fmt.get("type")
    if ft == "json_schema":
        return {
            "type": "json_schema",
            "json_schema": {
                "name": fmt.get("name", "schema"),
                "schema": fmt.get("schema", {}),
                "strict": fmt.get("strict", True),
            },
        }
    if ft == "json_object":
        return {"type": "json_object"}
    return None


def responses_request_to_chat(req):
    """Full Responses-API request body -> Chat Completions request body."""
    chat = {"model": req.get("model")}

    chat_tools, custom_names = _tools_to_chat(req.get("tools"))
    # Side-channel: the response handler (streaming + non-streaming) uses
    # this set to decide whether a tool call should be emitted back as a
    # function_call item or a custom_tool_call item.
    req["_custom_tool_names"] = custom_names

    chat["messages"] = _items_to_messages(req.get("input"), req.get("instructions"))

    if chat_tools:
        chat["tools"] = chat_tools
    tc = _tool_choice_to_chat(req.get("tool_choice"))
    if tc is not None:
        chat["tool_choice"] = tc

    rf = _text_format_to_response_format(req.get("text"))
    if rf is not None:
        chat["response_format"] = rf

    for src, dst in (("temperature", "temperature"), ("top_p", "top_p"),
                     ("max_output_tokens", "max_tokens"), ("parallel_tool_calls", "parallel_tool_calls"),
                     ("metadata", "metadata"), ("seed", "seed"), ("user", "user")):
        if src in req:
            chat[dst] = req[src]

    stream = bool(req.get("stream", False))
    chat["stream"] = stream
    if stream:
        chat["stream_options"] = {"include_usage": True}
    return chat


# ============================================================
# RESPONSE TRANSLATION (non-streaming): Chat -> Responses
# ============================================================


def _finish_to_status(finish):
    if finish in ("stop", "tool_calls", "function_call", None):
        return "completed"
    return "incomplete"


def _incomplete_details(finish):
    if finish == "length":
        return {"reason": "max_output_tokens"}
    if finish == "content_filter":
        return {"reason": "content_filter"}
    return None


def _map_usage(u):
    if not u:
        return None
    return {
        "input_tokens": u.get("prompt_tokens", 0),
        "output_tokens": u.get("completion_tokens", 0),
        "total_tokens": u.get("total_tokens", 0),
        "input_tokens_details": {
            "cached_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
        },
        "output_tokens_details": {
            "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
        },
    }


def _response_envelope(request, response_id, created_at, status, output, output_text, usage, finish):
    return {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "status": status,
        "model": request.get("model"),
        "output": output,
        "output_text": output_text,
        "error": None,
        "incomplete_details": _incomplete_details(finish),
        "instructions": request.get("instructions"),
        "max_output_tokens": request.get("max_output_tokens"),
        "parallel_tool_calls": request.get("parallel_tool_calls", True),
        "previous_response_id": request.get("previous_response_id"),
        "reasoning": request.get("reasoning") or {"effort": None, "summary": None},
        "temperature": request.get("temperature", 1.0),
        "top_p": request.get("top_p", 1.0),
        "tool_choice": request.get("tool_choice", "auto"),
        "tools": request.get("tools", []),
        "metadata": request.get("metadata") or {},
        "usage": usage,
        "user": request.get("user"),
        "text": request.get("text") or {"format": {"type": "text"}},
        "store": request.get("store", False),
    }


def _extract_custom_input(arguments_str: str) -> str:
    """Pull the `input` field out of a JSON-encoded function-arguments string.
    Returns the raw text. Falls back to the whole string if JSON parse fails
    or `input` isn't a string field — better something than nothing."""
    if not arguments_str:
        return ""
    try:
        parsed = json.loads(arguments_str)
    except Exception:
        return arguments_str
    if isinstance(parsed, dict):
        val = parsed.get("input")
        if isinstance(val, str):
            return val
        if val is not None:
            return json.dumps(val)
    return arguments_str


def chat_response_to_responses(chat_resp, request):
    choice = (chat_resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content") or ""
    reasoning_text = msg.get("reasoning_content") or msg.get("reasoning") or ""
    tool_calls = msg.get("tool_calls") or []
    finish = choice.get("finish_reason")
    custom_names: "set[str]" = request.get("_custom_tool_names") or set()

    output = []
    if reasoning_text:
        output.append({
            "id": _id("rs"),
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": reasoning_text}],
            "status": "completed",
        })
    if content:
        output.append({
            "id": _id("msg"),
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": content, "annotations": []}],
        })
    emitted_call_ids = []
    for tc in tool_calls:
        func = tc.get("function") or {}
        name = func.get("name", "")
        cid = tc.get("id") or _id("call")
        emitted_call_ids.append(cid)
        if name in custom_names:
            output.append({
                "id": _id("ctc"),
                "type": "custom_tool_call",
                "call_id": cid,
                "name": name,
                "input": _extract_custom_input(func.get("arguments", "")),
                "status": "completed",
            })
        else:
            output.append({
                "id": _id("fc"),
                "type": "function_call",
                "call_id": cid,
                "name": name,
                "arguments": func.get("arguments", ""),
                "status": "completed",
            })

    # Remember reasoning text against the call_ids it accompanied — so we can
    # re-attach it as reasoning_content in subsequent turns where Droid does
    # not round-trip reasoning items.
    if reasoning_text and emitted_call_ids:
        _cache_reasoning_for_call_ids(reasoning_text, emitted_call_ids)

    return _response_envelope(
        request=request,
        response_id=_id("resp"),
        created_at=chat_resp.get("created") or int(time.time()),
        status=_finish_to_status(finish),
        output=output,
        output_text=content,
        usage=_map_usage(chat_resp.get("usage")),
        finish=finish,
    )


# ============================================================
# STREAMING BRIDGE: Chat Completion chunks -> Responses SSE events
# ============================================================


class StreamBridge:
    """Per-request state machine that translates upstream chunks into
    the ordered Responses-API SSE event sequence."""

    def __init__(self, request, model):
        self.request = request
        self.model = model
        self.response_id = _id("resp")
        self.created_at = int(time.time())
        # Names that were registered as `type: custom` in the original request.
        self.custom_names: "set[str]" = request.get("_custom_tool_names") or set()

        self.next_output_index = 0
        self.finish_reason = None
        self.usage = None

        # Reasoning item
        self.rs_id = None
        self.rs_idx = None
        self.rs_text = ""
        self.rs_started = False
        self.rs_part_started = False
        self.rs_closed = False

        # Message item
        self.msg_id = None
        self.msg_idx = None
        self.msg_text = ""
        self.msg_started = False
        self.msg_part_started = False
        self.msg_closed = False

        # Tool calls keyed by upstream's tool_calls[].index. Each state dict:
        #   item_id, output_index, call_id, name, args, closed,
        #   added_emitted (bool), is_custom (bool)
        self.tools = {}

    # ----- initial -----

    def initial_events(self):
        snap = self._snapshot("in_progress")
        yield "response.created", {"type": "response.created", "response": snap}
        yield "response.in_progress", {"type": "response.in_progress", "response": snap}

    # ----- per-chunk -----

    def process(self, chunk):
        events = []
        choices = chunk.get("choices") or []
        if not choices:
            if chunk.get("usage"):
                self.usage = chunk["usage"]
            return events

        choice = choices[0]
        delta = choice.get("delta") or {}
        finish = choice.get("finish_reason")

        rc = delta.get("reasoning_content")
        if rc is None:
            rc = delta.get("reasoning")
        if isinstance(rc, str) and rc:
            events.extend(self._reasoning_delta(rc))

        c = delta.get("content")
        if isinstance(c, str) and c:
            events.extend(self._message_delta(c))

        for tc in delta.get("tool_calls") or []:
            events.extend(self._tool_call_delta(tc))

        if finish:
            self.finish_reason = finish
            events.extend(self._finalize_open_items())

        if chunk.get("usage"):
            self.usage = chunk["usage"]
        return events

    # ----- final -----

    def final_events(self):
        if self.finish_reason is None:
            for ev in self._finalize_open_items():
                yield ev
            self.finish_reason = "stop"
        # Cache reasoning text against the call_ids emitted in this turn —
        # we'll re-attach it as reasoning_content when those call_ids come
        # back in subsequent turns (since Droid doesn't echo reasoning items).
        if self.rs_text and self.tools:
            _cache_reasoning_for_call_ids(
                self.rs_text,
                [self.tools[idx]["call_id"] for idx in sorted(self.tools)],
            )
        snap = self._snapshot(_finish_to_status(self.finish_reason))
        yield "response.completed", {"type": "response.completed", "response": snap}

    # ----- reasoning item -----

    def _reasoning_delta(self, text):
        events = []
        if self.rs_closed:
            # If reasoning was already closed (message or tool call came in first),
            # downgrade further reasoning chunks to message text so they're not lost.
            return self._message_delta(text)
        if not self.rs_started:
            self.rs_id = _id("rs")
            self.rs_idx = self.next_output_index
            self.next_output_index += 1
            self.rs_started = True
            events.append(("response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": self.rs_idx,
                "item": {
                    "id": self.rs_id,
                    "type": "reasoning",
                    "summary": [],
                },
            }))
        if not self.rs_part_started:
            self.rs_part_started = True
            events.append(("response.reasoning_summary_part.added", {
                "type": "response.reasoning_summary_part.added",
                "item_id": self.rs_id,
                "output_index": self.rs_idx,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": ""},
            }))
        self.rs_text += text
        events.append(("response.reasoning_summary_text.delta", {
            "type": "response.reasoning_summary_text.delta",
            "item_id": self.rs_id,
            "output_index": self.rs_idx,
            "summary_index": 0,
            "delta": text,
        }))
        return events

    def _close_reasoning(self):
        if not self.rs_started or self.rs_closed:
            return []
        events = []
        if self.rs_part_started:
            events.append(("response.reasoning_summary_text.done", {
                "type": "response.reasoning_summary_text.done",
                "item_id": self.rs_id,
                "output_index": self.rs_idx,
                "summary_index": 0,
                "text": self.rs_text,
            }))
            events.append(("response.reasoning_summary_part.done", {
                "type": "response.reasoning_summary_part.done",
                "item_id": self.rs_id,
                "output_index": self.rs_idx,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": self.rs_text},
            }))
        events.append(("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": self.rs_idx,
            "item": {
                "id": self.rs_id,
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": self.rs_text}] if self.rs_text else [],
                "status": "completed",
            },
        }))
        self.rs_closed = True
        return events

    # ----- message item -----

    def _message_delta(self, text):
        events = self._close_reasoning()
        if self.msg_closed:
            return events  # shouldn't happen if upstream is well-behaved
        if not self.msg_started:
            self.msg_id = _id("msg")
            self.msg_idx = self.next_output_index
            self.next_output_index += 1
            self.msg_started = True
            events.append(("response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": self.msg_idx,
                "item": {
                    "id": self.msg_id,
                    "type": "message",
                    "role": "assistant",
                    "status": "in_progress",
                    "content": [],
                },
            }))
        if not self.msg_part_started:
            self.msg_part_started = True
            events.append(("response.content_part.added", {
                "type": "response.content_part.added",
                "item_id": self.msg_id,
                "output_index": self.msg_idx,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            }))
        self.msg_text += text
        events.append(("response.output_text.delta", {
            "type": "response.output_text.delta",
            "item_id": self.msg_id,
            "output_index": self.msg_idx,
            "content_index": 0,
            "delta": text,
        }))
        return events

    def _close_message(self):
        if not self.msg_started or self.msg_closed:
            return []
        events = []
        if self.msg_part_started:
            events.append(("response.output_text.done", {
                "type": "response.output_text.done",
                "item_id": self.msg_id,
                "output_index": self.msg_idx,
                "content_index": 0,
                "text": self.msg_text,
            }))
            events.append(("response.content_part.done", {
                "type": "response.content_part.done",
                "item_id": self.msg_id,
                "output_index": self.msg_idx,
                "content_index": 0,
                "part": {"type": "output_text", "text": self.msg_text, "annotations": []},
            }))
        events.append(("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": self.msg_idx,
            "item": {
                "id": self.msg_id,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": self.msg_text, "annotations": []}] if self.msg_text else [],
            },
        }))
        self.msg_closed = True
        return events

    # ----- tool call items -----

    def _tool_call_delta(self, tc):
        events = self._close_reasoning() + self._close_message()
        idx = tc.get("index", 0)
        state = self.tools.get(idx)
        if state is None:
            state = {
                "item_id": None,
                "output_index": None,
                "call_id": tc.get("id") or _id("call"),
                "name": ((tc.get("function") or {}).get("name") or ""),
                "args": "",
                "closed": False,
                "added_emitted": False,
                "is_custom": False,
            }
            self.tools[idx] = state

        if tc.get("id"):
            state["call_id"] = tc["id"]
        func = tc.get("function") or {}
        if func.get("name"):
            state["name"] = func["name"]

        # Emit output_item.added as soon as we know the tool name (so we can
        # pick the right item type: function_call vs custom_tool_call).
        if not state["added_emitted"] and state["name"]:
            state["is_custom"] = state["name"] in self.custom_names
            state["output_index"] = self.next_output_index
            self.next_output_index += 1
            if state["is_custom"]:
                state["item_id"] = _id("ctc")
                events.append(("response.output_item.added", {
                    "type": "response.output_item.added",
                    "output_index": state["output_index"],
                    "item": {
                        "id": state["item_id"],
                        "type": "custom_tool_call",
                        "call_id": state["call_id"],
                        "name": state["name"],
                        "input": "",
                        "status": "in_progress",
                    },
                }))
            else:
                state["item_id"] = _id("fc")
                events.append(("response.output_item.added", {
                    "type": "response.output_item.added",
                    "output_index": state["output_index"],
                    "item": {
                        "id": state["item_id"],
                        "type": "function_call",
                        "call_id": state["call_id"],
                        "name": state["name"],
                        "arguments": "",
                        "status": "in_progress",
                    },
                }))
            state["added_emitted"] = True

        # Accumulate arguments; stream per-chunk deltas only for regular
        # function_calls. Custom-tool inputs need the full JSON to extract
        # the `input` field, so we emit them at finalization instead.
        args = func.get("arguments")
        if isinstance(args, str) and args:
            state["args"] += args
            if state["added_emitted"] and not state["is_custom"]:
                events.append(("response.function_call_arguments.delta", {
                    "type": "response.function_call_arguments.delta",
                    "item_id": state["item_id"],
                    "output_index": state["output_index"],
                    "delta": args,
                }))
        return events

    def _close_tools(self):
        events = []
        for idx in sorted(self.tools):
            s = self.tools[idx]
            if s["closed"]:
                continue
            # Edge case: upstream sent only arguments deltas and never a
            # name. Fall back to a function_call item with whatever name
            # we have (possibly empty).
            if not s["added_emitted"]:
                s["is_custom"] = s["name"] in self.custom_names
                s["output_index"] = self.next_output_index
                self.next_output_index += 1
                s["item_id"] = _id("ctc" if s["is_custom"] else "fc")
                events.append(("response.output_item.added", {
                    "type": "response.output_item.added",
                    "output_index": s["output_index"],
                    "item": ({
                        "id": s["item_id"],
                        "type": "custom_tool_call",
                        "call_id": s["call_id"],
                        "name": s["name"],
                        "input": "",
                        "status": "in_progress",
                    } if s["is_custom"] else {
                        "id": s["item_id"],
                        "type": "function_call",
                        "call_id": s["call_id"],
                        "name": s["name"],
                        "arguments": "",
                        "status": "in_progress",
                    }),
                }))
                s["added_emitted"] = True

            if s["is_custom"]:
                input_text = _extract_custom_input(s["args"])
                if input_text:
                    events.append(("response.custom_tool_call_input.delta", {
                        "type": "response.custom_tool_call_input.delta",
                        "item_id": s["item_id"],
                        "output_index": s["output_index"],
                        "delta": input_text,
                    }))
                events.append(("response.custom_tool_call_input.done", {
                    "type": "response.custom_tool_call_input.done",
                    "item_id": s["item_id"],
                    "output_index": s["output_index"],
                    "input": input_text,
                }))
                events.append(("response.output_item.done", {
                    "type": "response.output_item.done",
                    "output_index": s["output_index"],
                    "item": {
                        "id": s["item_id"],
                        "type": "custom_tool_call",
                        "call_id": s["call_id"],
                        "name": s["name"],
                        "input": input_text,
                        "status": "completed",
                    },
                }))
            else:
                events.append(("response.function_call_arguments.done", {
                    "type": "response.function_call_arguments.done",
                    "item_id": s["item_id"],
                    "output_index": s["output_index"],
                    "arguments": s["args"],
                }))
                events.append(("response.output_item.done", {
                    "type": "response.output_item.done",
                    "output_index": s["output_index"],
                    "item": {
                        "id": s["item_id"],
                        "type": "function_call",
                        "call_id": s["call_id"],
                        "name": s["name"],
                        "arguments": s["args"],
                        "status": "completed",
                    },
                }))
            s["closed"] = True
        return events

    def _finalize_open_items(self):
        return self._close_reasoning() + self._close_message() + self._close_tools()

    # ----- snapshot used in response.created / response.completed -----

    def _snapshot(self, status):
        output = []
        if self.rs_started:
            output.append({
                "id": self.rs_id,
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": self.rs_text}] if self.rs_text else [],
                "status": "completed" if status in ("completed", "incomplete") else "in_progress",
            })
        if self.msg_started:
            output.append({
                "id": self.msg_id,
                "type": "message",
                "role": "assistant",
                "status": "completed" if status in ("completed", "incomplete") else "in_progress",
                "content": [{"type": "output_text", "text": self.msg_text, "annotations": []}] if self.msg_text else [],
            })
        for idx in sorted(self.tools):
            s = self.tools[idx]
            done = status in ("completed", "incomplete")
            if s.get("is_custom"):
                output.append({
                    "id": s["item_id"] or _id("ctc"),
                    "type": "custom_tool_call",
                    "call_id": s["call_id"],
                    "name": s["name"],
                    "input": _extract_custom_input(s["args"]),
                    "status": "completed" if done else "in_progress",
                })
            else:
                output.append({
                    "id": s["item_id"] or _id("fc"),
                    "type": "function_call",
                    "call_id": s["call_id"],
                    "name": s["name"],
                    "arguments": s["args"],
                    "status": "completed" if done else "in_progress",
                })
        return _response_envelope(
            request=self.request,
            response_id=self.response_id,
            created_at=self.created_at,
            status=status,
            output=output,
            output_text=self.msg_text,
            usage=_map_usage(self.usage),
            finish=self.finish_reason,
        )


# ============================================================
# HTTP handler
# ============================================================


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    # --- public endpoints ---

    def do_GET(self):
        if self.path in ("/health", "/_health"):
            with _routes_lock:
                rc = _routes_cfg
            self._json(200, {
                "ok": True,
                "default_upstream": rc.get("default_upstream"),
                "routes": len(rc.get("routes") or []),
                "idle_timeout_secs": IDLE_TIMEOUT_SECS,
                "retry_max_attempts": _RETRY_MAX_ATTEMPTS,
            })
            return
        if self.path in ("/routes", "/_routes"):
            with _routes_lock:
                rc = _routes_cfg
            self._json(200, rc)
            return
        self._json(404, {"error": {"message": "Only POST /responses is supported", "type": "proxy_error"}})

    def do_POST(self):
        _enter_request()
        try:
            self._do_post_inner()
        finally:
            _exit_request()

    def _do_post_inner(self):
        try:
            if not self.path.endswith("/responses"):
                self._json(404, {"error": {"message": f"Unknown path: {self.path}", "type": "proxy_error"}})
                return

            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b""
            try:
                req = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception as e:
                self._json(400, {"error": {"message": f"Invalid JSON: {e}", "type": "proxy_error"}})
                return

            stream = bool(req.get("stream", False))
            chat_req = responses_request_to_chat(req)

            # Per-model routing: pick upstream + rewrite model name if asked.
            requested_model = chat_req.get("model") or req.get("model") or ""
            upstream_url, sent_model, route_headers = _resolve_route(requested_model)
            if sent_model != requested_model:
                chat_req["model"] = sent_model

            _dump_pair(req, chat_req)  # ground-truth capture for debugging
            if DEBUG:
                _log("→ chat req:", json.dumps(chat_req)[:600])
            _log(f"POST {self.path}  model={requested_model!r}"
                 + (f" → {sent_model!r}" if sent_model != requested_model else "")
                 + f"  upstream={upstream_url}  stream={stream}  "
                 f"msgs={len(chat_req.get('messages') or [])}  "
                 f"tools={len(chat_req.get('tools') or [])}  "
                 f"input_items={len(req.get('input') or []) if isinstance(req.get('input'), list) else '(str)'}")

            up_headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if stream else "application/json",
                "User-Agent": "factory-cli/0.123.0",
            }
            for h in ("Authorization", "OpenAI-Organization", "OpenAI-Project", "X-Api-Key"):
                if v := self.headers.get(h):
                    up_headers[h] = v
            # Per-route extra headers override request defaults (gives the
            # operator full control over what reaches the upstream).
            up_headers.update(route_headers)

            payload = json.dumps(chat_req).encode("utf-8")
            try:
                up = _upstream_open(upstream_url, payload, up_headers)
            except urllib.error.HTTPError as e:
                body = e.read()
                _log(f"← upstream HTTP {e.code}: {body[:300]!r}")
                self._forward_error(e.code, body)
                return
            except Exception as e:
                _log("← upstream connection error:", e)
                self._forward_error(502, json.dumps({"error": {"message": str(e), "type": "upstream_error"}}).encode())
                return

            up_ct = (up.headers.get("Content-Type") or "").lower()
            if stream and "text/event-stream" in up_ct:
                self._stream_proxy(up, req, chat_req.get("model"))
            else:
                # Either non-streaming request or upstream returned a buffered body anyway.
                self._buffered_proxy(up, req, stream=stream, model=chat_req.get("model"))

        except BrokenPipeError:
            pass
        except Exception:
            _log("FATAL:", traceback.format_exc())
            try:
                self._json(500, {"error": {"message": "proxy internal error", "type": "proxy_error"}})
            except Exception:
                pass

    # --- non-streaming ---

    def _buffered_proxy(self, up, req, stream, model):
        body = up.read()
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception as e:
            self._forward_error(502, json.dumps({"error": {"message": f"non-JSON upstream: {e}", "type": "upstream_error"}}).encode())
            return
        if "error" in data and "choices" not in data:
            self._forward_error(400, body)
            return

        if not stream:
            out = chat_response_to_responses(data, req)
            self._json(200, out)
            return

        # Stream requested, upstream sent buffered JSON. Replay it as a single Responses SSE.
        bridge = StreamBridge(req, model)
        self._begin_stream()
        try:
            for ev in bridge.initial_events():
                self._write_sse(*ev)
            # Synthesize chat-style deltas from the buffered response.
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            rc = msg.get("reasoning_content") or msg.get("reasoning")
            if isinstance(rc, str) and rc:
                for ev in bridge.process({"choices": [{"index": 0, "delta": {"reasoning_content": rc}, "finish_reason": None}]}):
                    self._write_sse(*ev)
            c = msg.get("content")
            if isinstance(c, str) and c:
                for ev in bridge.process({"choices": [{"index": 0, "delta": {"content": c}, "finish_reason": None}]}):
                    self._write_sse(*ev)
            for tc in (msg.get("tool_calls") or []):
                func = tc.get("function") or {}
                for ev in bridge.process({"choices": [{"index": 0, "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": tc.get("id"),
                        "type": "function",
                        "function": {"name": func.get("name", ""), "arguments": func.get("arguments", "")},
                    }]
                }, "finish_reason": None}]}):
                    self._write_sse(*ev)
            for ev in bridge.process({"choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}], "usage": data.get("usage")}):
                self._write_sse(*ev)
            for ev in bridge.final_events():
                self._write_sse(*ev)
        finally:
            self._end_stream()

    # --- streaming ---

    def _stream_proxy(self, up, req, model):
        bridge = StreamBridge(req, model)
        self._begin_stream()
        try:
            for ev in bridge.initial_events():
                self._write_sse(*ev)

            buffer = b""
            while True:
                chunk = up.read1(8192) if hasattr(up, "read1") else up.read(8192)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    if not line.startswith(b"data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == b"[DONE]":
                        buffer = b""
                        break
                    try:
                        obj = json.loads(payload.decode("utf-8"))
                    except Exception:
                        continue
                    if obj.get("error"):
                        snap = bridge._snapshot("failed")
                        snap["error"] = obj["error"]
                        self._write_sse("response.failed", {"type": "response.failed", "response": snap})
                        return
                    for ev in bridge.process(obj):
                        self._write_sse(*ev)

            for ev in bridge.final_events():
                self._write_sse(*ev)
        finally:
            self._end_stream()

    # --- SSE / chunked plumbing ---

    def _begin_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _write_sse(self, event_name, data_obj):
        payload = f"event: {event_name}\ndata: {json.dumps(data_obj)}\n\n".encode("utf-8")
        self._chunk(payload)

    def _chunk(self, data):
        try:
            self.wfile.write(f"{len(data):x}\r\n".encode("ascii"))
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
        except BrokenPipeError:
            raise

    def _end_stream(self):
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            pass

    # --- simple JSON response ---

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _forward_error(self, code, raw_body):
        try:
            obj = json.loads(raw_body.decode("utf-8"))
        except Exception:
            obj = {"error": {"message": raw_body.decode("utf-8", errors="replace")[:1000], "type": "upstream_error"}}
        if "error" not in obj:
            obj = {"error": {"message": json.dumps(obj)[:1000], "type": "upstream_error"}}
        self._json(code, obj)


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    try:
        open(LOG, "w").close()
    except Exception:
        pass
    global _routes_cfg
    _routes_cfg = _load_routes()
    n_routes = len(_routes_cfg.get("routes") or [])
    _log(f"droid_responses_proxy listening on http://127.0.0.1:{PORT}")
    _log(f"routes config: {_ROUTES_FILE}  ({n_routes} route{'s' if n_routes != 1 else ''}, "
         f"default → {_routes_cfg.get('default_upstream')})")
    _log(f"retry policy: up to {_RETRY_MAX_ATTEMPTS} attempts, "
         f"backoff base {_RETRY_BASE_BACKOFF}s, statuses {sorted(_RETRY_STATUS)}")
    if IDLE_TIMEOUT_SECS > 0:
        _log(f"idle timeout: self-exit after {IDLE_TIMEOUT_SECS}s with no activity")
        t = threading.Thread(target=_idle_watchdog, name="idle-watchdog", daemon=True)
        t.start()
    else:
        _log("idle timeout disabled (PROXY_IDLE_TIMEOUT_SECONDS=0)")
    server = ThreadingServer(("127.0.0.1", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log("shutting down")


if __name__ == "__main__":
    main()
