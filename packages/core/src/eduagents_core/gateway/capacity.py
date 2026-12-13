"""Declared provider capacities and conservative estimates, never tokenizer claims."""

from __future__ import annotations

import json
import math

from .base import GatewayError, message_text


def estimate_messages_tokens(messages, tools=()):
    total = 0
    for message in messages:
        content = message.content if hasattr(message, "content") else message.get("content", "")
        # Count CJK characters separately from ASCII bytes. This remains an
        # estimate; image resolution/patch counts cannot be inferred from URLs.
        text = message_text(content)
        total += sum(not char.isascii() for char in text) + math.ceil(sum(char.isascii() for char in text) / 3) + 8
        if isinstance(content, list):
            total += sum(4096 for part in content if part.get("type") == "image_url")
        calls = message.tool_calls if hasattr(message, "tool_calls") else message.get("tool_calls", ())
        if calls:
            total += math.ceil(len(json.dumps(calls, ensure_ascii=False)) / 2)
        reasoning = message.reasoning_content if hasattr(message, "reasoning_content") else message.get("reasoning_content", "")
        if reasoning:
            total += sum(not char.isascii() for char in reasoning) + math.ceil(sum(char.isascii() for char in reasoning) / 3)
    if tools:
        total += math.ceil(len(json.dumps(tools, ensure_ascii=False)) / 2)
    return total


def estimate_request_tokens(request):
    return estimate_messages_tokens(request.messages, request.tools)


def declared_model_limits(settings, model, *, thinking=None):
    override = settings.gateway_model_capabilities.get(model, {})
    deepseek = model in {"deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}
    default_output = (8192 if thinking is False else 65536) if deepseek else settings.gateway_default_output_tokens
    maximum = int(override.get("max_output_tokens", settings.gateway_default_max_output_tokens))
    return {"context_window": int(override.get("context_window", 1_000_000 if deepseek else settings.harness_context_window_tokens)),
            "max_output_tokens": maximum,
            "default_output_tokens": min(maximum, int(override.get("default_output_tokens", default_output)))}


def validate_completion(settings, kwargs):
    extra = kwargs.get("extra_body", {})
    thinking = extra.get("enable_thinking")
    if isinstance(extra.get("thinking"), dict):
        thinking = extra["thinking"].get("type") != "disabled"
    limits = declared_model_limits(settings, kwargs.get("model", ""), thinking=thinking)
    estimate = estimate_messages_tokens(kwargs.get("messages", ()), kwargs.get("tools", ()))
    output = kwargs.get("max_tokens") or limits["default_output_tokens"]
    if output > limits["max_output_tokens"] or estimate + output > limits["context_window"]:
        raise GatewayError("MODEL_CONTEXT_LIMIT", "本次输入与输出预算超过目标模型容量，请缩短资料或调整模型配置")
    return estimate
