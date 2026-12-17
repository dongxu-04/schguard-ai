"""Provider-agnostic multi-vendor LLM client with secure auth, reasoning-model support, and retries.

Supports:
- OpenAI-compatible Chat Completions (OpenAI incl. o1/o3/o4/gpt-5, DeepSeek, Zhipu GLM,
  StepFun Step, Alibaba Qwen, Moonshot Kimi, MiniMax, ByteDance Doubao, xAI, Ollama/vLLM)
- Native Google Gemini generateContent API (via secure x-goog-api-key header)
- Native Anthropic Messages API
- Offline MockProvider for deterministic CI unit testing (excluded from real vendor counts)
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal, TypeVar

import httpx
from pydantic import BaseModel, Field, ValidationError

T = TypeVar("T", bound=BaseModel)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_OPENAI_REASONING_RE = re.compile(r"^(?:o1|o3|o4|gpt-5)(?:$|[\-_./])", re.IGNORECASE)
_THINKING_MODEL_HINTS = ("reasoner", "-r1", "qwq", "glm-z1", "thinking")
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
# Longest wait accepted from a `Retry-After` response header.
RETRY_AFTER_MAX_S = 30.0


class ProviderError(RuntimeError):
    """Raised when an LLM vendor API call or structured parsing fails."""

    def __init__(self, message: str, vendor: str = "", status_code: int | None = None) -> None:
        super().__init__(message)
        self.vendor = vendor
        self.status_code = status_code


class ProviderConfig(BaseModel):
    """Declarative configuration for a single model vendor endpoint."""

    vendor: str
    display_name: str = ""
    protocol: Literal["openai_compat", "gemini_native", "anthropic_native", "mock"] = "openai_compat"
    model: str
    model_version: str = ""
    base_url: str = ""
    api_key_env: str = ""
    api_key: str = ""
    temperature: float = 0.1
    max_tokens: int = 2048
    timeout_s: float = 90.0
    extra_headers: dict[str, str] = Field(default_factory=dict)

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "").strip()
        return ""

    @property
    def label(self) -> str:
        return self.display_name or self.vendor

    @property
    def effective_model_version(self) -> str:
        return self.model_version or self.model


# Built-in presets for global & Chinese mainstream LLM vendors
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "openai": {
        "display_name": "OpenAI (ChatGPT)",
        "protocol": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "default_model": "gpt-4o-mini",
    },
    "gemini": {
        "display_name": "Google (Gemini)",
        "protocol": "gemini_native",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key_env": "GEMINI_API_KEY",
        "default_model": "gemini-2.5-flash",
    },
    "deepseek": {
        "display_name": "DeepSeek (深度求索)",
        "protocol": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
        "default_model": "deepseek-chat",
    },
    "zhipu": {
        "display_name": "智谱 AI (GLM)",
        "protocol": "openai_compat",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_key_env": "ZHIPU_API_KEY",
        "default_model": "glm-4-plus",
    },
    "stepfun": {
        "display_name": "阶跃星辰 (Step)",
        "protocol": "openai_compat",
        "base_url": "https://api.stepfun.com/v1",
        "api_key_env": "STEPFUN_API_KEY",
        "default_model": "step-2-mini",
    },
    "qwen": {
        "display_name": "阿里云通义千问 (Qwen)",
        "protocol": "openai_compat",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key_env": "DASHSCOPE_API_KEY",
        "default_model": "qwen-plus",
    },
    "anthropic": {
        "display_name": "Anthropic (Claude)",
        "protocol": "anthropic_native",
        "base_url": "https://api.anthropic.com/v1",
        "api_key_env": "ANTHROPIC_API_KEY",
        "default_model": "claude-sonnet-4-20250514",
    },
    "moonshot": {
        "display_name": "月之暗面 (Kimi)",
        "protocol": "openai_compat",
        "base_url": "https://api.moonshot.cn/v1",
        "api_key_env": "MOONSHOT_API_KEY",
        "default_model": "kimi-k2.6",
    },
    "minimax": {
        "display_name": "MiniMax",
        "protocol": "openai_compat",
        "base_url": "https://api.minimax.chat/v1",
        "api_key_env": "MINIMAX_API_KEY",
        "default_model": "MiniMax-M1",
    },
    "doubao": {
        "display_name": "字节豆包 (火山方舟)",
        "protocol": "openai_compat",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "api_key_env": "ARK_API_KEY",
        "default_model": "doubao-1-5-pro-32k-250115",
    },
    "xai": {
        "display_name": "xAI (Grok)",
        "protocol": "openai_compat",
        "base_url": "https://api.x.ai/v1",
        "api_key_env": "XAI_API_KEY",
        "default_model": "grok-3-mini",
    },
    "ollama": {
        "display_name": "Local Ollama (Open Weights)",
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:11434/v1",
        "api_key_env": "",
        "api_key": "ollama",
        "default_model": "qwen2.5:7b",
    },
}


def build_provider_config(
    vendor: str,
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    api_key_env: str | None = None,
    protocol: str | None = None,
) -> ProviderConfig:
    """Construct a ProviderConfig from a preset vendor key plus optional CLI/YAML overrides."""
    key = vendor.strip().lower()
    if key == "mock":
        return ProviderConfig(
            vendor="mock",
            display_name="Offline Mock Provider",
            protocol="mock",
            model=model or "mock-deterministic-v1",
        )
    preset = PROVIDER_PRESETS.get(key)
    if preset is None and not base_url:
        raise ProviderError(
            f"未知模型厂商 '{vendor}'；支持预置：{', '.join(sorted(PROVIDER_PRESETS))}，或显式传入 --base-url。",
            vendor=vendor,
        )
    base = dict(preset or {})
    return ProviderConfig(
        vendor=key,
        display_name=base.get("display_name", vendor),
        protocol=protocol or base.get("protocol", "openai_compat"),  # type: ignore[arg-type]
        model=model or base.get("default_model") or "",
        base_url=(base_url or base.get("base_url") or "").rstrip("/"),
        api_key_env=api_key_env if api_key_env is not None else base.get("api_key_env", ""),
        api_key=api_key if api_key is not None else base.get("api_key", ""),
    )


@dataclass
class LlmResponse:
    """Normalized response from any model vendor."""

    text: str
    model_reported: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Robustly extract a JSON object from LLM text (strips <think>, fences, scans all {...} blocks)."""
    cleaned = _THINK_TAG_RE.sub("", raw_text or "").strip()
    if not cleaned:
        raise ValueError("模型返回为空，无法提取 JSON。")

    # 1. Direct JSON parse
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. Markdown ```json ... ``` fence
    for match in _CODE_FENCE_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # 3. Scan ALL balanced outer `{...}` blocks sequentially (tolerates prose like "已锁定 {R10}： {...}")
    pos = 0
    n = len(cleaned)
    while pos < n:
        start = cleaned.find("{", pos)
        if start == -1:
            break
        depth = 0
        in_str = False
        escaped = False
        found_end = -1
        for idx in range(start, n):
            ch = cleaned[idx]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        found_end = idx
                        break
        if found_end == -1:
            break
        snippet = cleaned[start : found_end + 1]
        try:
            obj = json.loads(snippet)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        pos = start + 1

    raise ValueError(f"未在模型输出中找到合法 JSON 对象: {cleaned[:260]}")


def _is_openai_reasoning_model(model: str) -> bool:
    base = model.strip().split("/")[-1]
    return bool(_OPENAI_REASONING_RE.match(base))


def _is_thinking_model(model: str) -> bool:
    low = model.strip().lower()
    return any(h in low for h in _THINKING_MODEL_HINTS)


def _retry_after_seconds(value: str | None) -> float | None:
    """Seconds a `Retry-After` header asks a client to wait, or None when it is missing or unusable.

    The header carries either a number of seconds or an HTTP date; a date already passed
    means the client may retry at once.
    """
    text = (value or "").strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            asked_at = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if asked_at is None:
            return None
        if asked_at.tzinfo is None:
            asked_at = asked_at.replace(tzinfo=UTC)
        seconds = max(0.0, (asked_at - datetime.now(UTC)).total_seconds())
    else:
        if not math.isfinite(seconds) or seconds < 0:
            return None
    return seconds


class LlmClient:
    """Thin, zero-framework multi-vendor HTTP client with schema validation & resilient retries.

    One HTTP client is created on the first request and reused for every later request;
    call `close()` or use the object as a context manager to release it. A client passed in
    by the caller is used but never closed here.
    """

    def __init__(
        self,
        config: ProviderConfig,
        http_client: httpx.Client | None = None,
        *,
        max_network_retries: int = 3,
        retry_backoff_s: float = 1.0,
    ) -> None:
        self.config = config
        self._external_client = http_client
        self._owned_client: httpx.Client | None = None
        self.max_network_retries = max_network_retries
        self.retry_backoff_s = retry_backoff_s

    def _http(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.Client(timeout=self.config.timeout_s)
        return self._owned_client

    def close(self) -> None:
        """Close the HTTP client this object created; a later request creates a new one."""
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client = None

    def __enter__(self) -> LlmClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _backoff_delay(self, attempt: int, response: httpx.Response | None = None) -> float:
        """Seconds to wait before the retry after `attempt` (counted from 0).

        A `Retry-After` header is followed up to RETRY_AFTER_MAX_S. Otherwise the wait is a
        random fraction of `retry_backoff_s * 2**attempt`, so that clients that failed together
        do not retry together. A `retry_backoff_s` of 0 turns all waiting off.
        """
        if self.retry_backoff_s <= 0:
            return 0.0
        if response is not None:
            retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
            if retry_after is not None:
                return min(retry_after, RETRY_AFTER_MAX_S)
        return random.uniform(0.0, self.retry_backoff_s * (2**attempt))

    def _wait_before_retry(self, delay: float) -> None:
        if delay > 0:
            time.sleep(delay)

    def complete(self, messages: list[dict[str, str]], *, expect_json: bool = False) -> LlmResponse:
        """Send chat messages to the configured vendor and return normalized text + usage."""
        t0 = time.perf_counter()
        proto = self.config.protocol

        if proto == "mock":
            return self._complete_mock(messages, t0)

        api_key = self.config.resolve_api_key()
        if not api_key and self.config.vendor != "ollama":
            raise ProviderError(
                f"厂商 {self.config.label} 缺少 API Key（请设置环境变量 {self.config.api_key_env} 或在配置中填写）。",
                vendor=self.config.vendor,
            )

        if proto == "openai_compat":
            return self._complete_openai_compat(messages, api_key, expect_json=expect_json, t0=t0)
        if proto == "gemini_native":
            return self._complete_gemini(messages, api_key, expect_json=expect_json, t0=t0)
        if proto == "anthropic_native":
            return self._complete_anthropic(messages, api_key, t0=t0)
        raise ProviderError(f"不支持的协议类型: {proto}", vendor=self.config.vendor)

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        schema_cls: type[T],
        *,
        max_retries: int = 2,
    ) -> tuple[T, LlmResponse]:
        """Request a Pydantic-validated JSON object, auto-repairing schema errors across retries."""
        convo = list(messages)
        last_err: Exception | None = None

        for attempt in range(max_retries + 1):
            resp = self.complete(convo, expect_json=True)
            try:
                data = extract_json_object(resp.text)
                parsed = schema_cls.model_validate(data)
                return parsed, resp
            except (ValueError, ValidationError) as exc:
                last_err = exc
                if attempt >= max_retries:
                    break
                convo.append({"role": "assistant", "content": resp.text})
                convo.append(
                    {
                        "role": "user",
                        "content": (
                            f"上一次回复未通过 JSON Schema 校验：{exc}\n"
                            "请严格仅输出一个合法的 JSON 对象，不要包含多余解释文字，且字段必须完整符合要求。"
                        ),
                    }
                )

        raise ProviderError(
            f"模型 {self.config.label}/{self.config.model} 连续 {max_retries + 1} 次结构化输出校验失败: {last_err}",
            vendor=self.config.vendor,
        )

    def _post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(self.max_network_retries + 1):
            try:
                r = self._http().post(url, headers=headers, json=payload, timeout=self.config.timeout_s)

                if r.status_code in _RETRYABLE_STATUS_CODES and attempt < self.max_network_retries:
                    self._wait_before_retry(self._backoff_delay(attempt, r))
                    continue

                if r.status_code >= 400:
                    raise ProviderError(
                        f"HTTP {r.status_code} from {self.config.label}: {r.text[:400]}",
                        vendor=self.config.vendor,
                        status_code=r.status_code,
                    )
                return r.json()
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                last_exc = exc
                if attempt < self.max_network_retries:
                    self._wait_before_retry(self._backoff_delay(attempt))
                    continue
                raise ProviderError(
                    f"网络请求失败 ({self.config.label}): {exc}",
                    vendor=self.config.vendor,
                ) from exc

        raise ProviderError(
            f"网络请求重试耗尽 ({self.config.label}): {last_exc}",
            vendor=self.config.vendor,
        )

    def _complete_openai_compat(
        self,
        messages: list[dict[str, str]],
        api_key: str,
        *,
        expect_json: bool,
        t0: float,
    ) -> LlmResponse:
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            **self.config.extra_headers,
        }
        is_oai_reasoning = _is_openai_reasoning_model(self.config.model)
        is_thinking = _is_thinking_model(self.config.model)
        eff_max_tokens = max(self.config.max_tokens, 4096) if (is_oai_reasoning or is_thinking) else self.config.max_tokens

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
        }
        if is_oai_reasoning:
            payload["max_completion_tokens"] = eff_max_tokens
        else:
            payload["temperature"] = self.config.temperature
            payload["max_tokens"] = eff_max_tokens
            if expect_json and not is_thinking:
                payload["response_format"] = {"type": "json_object"}

        try:
            body = self._post_json(url, headers, payload)
        except ProviderError as exc:
            # Graceful fallback if a relay or model rejects response_format or temperature (400 / 422)
            if exc.status_code in {400, 422} and ("response_format" in payload or "temperature" in payload):
                retry_payload = dict(payload)
                retry_payload.pop("response_format", None)
                if "temperature" in str(exc).lower():
                    retry_payload.pop("temperature", None)
                body = self._post_json(url, headers, retry_payload)
            else:
                raise

        choices = body.get("choices") or []
        if not choices:
            raise ProviderError(f"Empty choices in response: {body}", vendor=self.config.vendor)
        msg = choices[0].get("message") or {}
        content = msg.get("content") or msg.get("reasoning_content") or ""
        usage = body.get("usage") or {}
        return LlmResponse(
            text=str(content),
            model_reported=str(body.get("model") or self.config.model),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    def _complete_gemini(
        self,
        messages: list[dict[str, str]],
        api_key: str,
        *,
        expect_json: bool,
        t0: float,
    ) -> LlmResponse:
        base = self.config.base_url.rstrip("/")
        # Pass API key strictly in header (never in query URL) to avoid secret leakage in logs/errors
        url = f"{base}/models/{self.config.model}:generateContent"
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role", "user")
            text = m.get("content", "")
            if role == "system":
                system_parts.append(text)
            else:
                g_role = "model" if role == "assistant" else "user"
                contents.append({"role": g_role, "parts": [{"text": text}]})

        gen_cfg: dict[str, Any] = {
            "temperature": self.config.temperature,
            "maxOutputTokens": self.config.max_tokens,
        }
        if expect_json:
            gen_cfg["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            **self.config.extra_headers,
        }
        body = self._post_json(url, headers, payload)
        cands = body.get("candidates") or []
        if not cands:
            raise ProviderError(f"Empty Gemini candidates: {body}", vendor=self.config.vendor)
        parts = (cands[0].get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text") or "") for p in parts)
        usage = body.get("usageMetadata") or {}
        return LlmResponse(
            text=text,
            model_reported=str(body.get("modelVersion") or self.config.model),
            prompt_tokens=int(usage.get("promptTokenCount") or 0),
            completion_tokens=int(usage.get("candidatesTokenCount") or 0),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    def _complete_anthropic(
        self,
        messages: list[dict[str, str]],
        api_key: str,
        *,
        t0: float,
    ) -> LlmResponse:
        url = f"{self.config.base_url.rstrip('/')}/messages"
        system_parts = [m["content"] for m in messages if m.get("role") == "system"]
        chat_msgs = [
            {"role": m["role"], "content": m["content"]}
            for m in messages
            if m.get("role") in {"user", "assistant"}
        ]
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            **self.config.extra_headers,
        }
        payload: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            "messages": chat_msgs,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)

        body = self._post_json(url, headers, payload)
        blocks = body.get("content") or []
        text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
        usage = body.get("usage") or {}
        return LlmResponse(
            text=text,
            model_reported=str(body.get("model") or self.config.model),
            prompt_tokens=int(usage.get("input_tokens") or 0),
            completion_tokens=int(usage.get("output_tokens") or 0),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    def _complete_mock(self, messages: list[dict[str, str]], t0: float) -> LlmResponse:
        """Deterministic rule-based mock response used strictly for offline CI/unit tests."""
        last_user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        # Only the datasheet request carries the excerpt; a later correction turn refers back to it.
        datasheet_turn = next(
            (
                m["content"]
                for m in reversed(messages)
                if m.get("role") == "user" and "[STAGE_DATASHEET_LEARN]" in m["content"] and '"""' in m["content"]
            ),
            "",
        )
        if "[STAGE_SYNTH_WISH_CLARIFY]" in last_user:
            force_defaults = any(
                "【收敛轮】" in str(m.get("content") or "")
                for m in messages
                if m.get("role") == "system"
            )
            has_answers = False
            m_ans = re.search(
                r"已确认的用户回答（必须遵守，禁止重复询问）：\s*(\[[\s\S]*?\])\s*已记录的默认假设",
                last_user,
            )
            if m_ans:
                try:
                    has_answers = bool(json.loads(m_ans.group(1)))
                except json.JSONDecodeError:
                    has_answers = m_ans.group(1).strip() != "[]"
            ready = bool(force_defaults or has_answers)
            blocks = [
                {
                    "block_id": "usbc_in",
                    "title": "[01] USB Type-C 5V Power Input",
                    "kind": "usbc_power_in",
                    "primary_lcsc": "C2765186",
                    "part_query": "",
                    "params": {
                        "vbus_rail": "VBUS",
                        "cc1_net": "USB_CC1",
                        "cc2_net": "USB_CC2",
                    },
                    "pin_bindings": {},
                    "extra_passives": [],
                    "no_connect": [],
                }
            ]
            selection = [
                {
                    "block_id": "usbc_in",
                    "kind": "usbc_power_in",
                    "primary_lcsc": "C2765186",
                    "part_query": "",
                    "mpn": "TYPE-C 16PIN 2MD(073)",
                    "key_params": {"vbus_rail": "VBUS"},
                    "reason": "推荐默认",
                }
            ]
            if ready:
                blocks.append(
                    {
                        "block_id": "ldo_3v3",
                        "title": "[02] AMS1117-3.3 5V -> 3.3V LDO",
                        "kind": "ldo_regulator",
                        "primary_lcsc": "C6186",
                        "part_query": "",
                        "params": {
                            "vin_rail": "VBUS",
                            "vout_rail": "3V3",
                            "vout_v": 3.3,
                            "load_current_ma": 100,
                        },
                        "pin_bindings": {},
                        "extra_passives": [],
                        "no_connect": [],
                    }
                )
                selection.append(
                    {
                        "block_id": "ldo_3v3",
                        "kind": "ldo_regulator",
                        "primary_lcsc": "C6186",
                        "part_query": "",
                        "mpn": "AMS1117-3.3",
                        "key_params": {"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3},
                        "reason": "推荐默认",
                    }
                )
            payload = {
                "understood": ["已理解：需要一块小型供电/控制板"],
                "assumptions": (
                    ["默认采用 USB Type-C 5V 输入", "默认使用 AMS1117-3.3 输出 3.3V"]
                    if ready
                    else ["暂按 USB Type-C 5V 输入假设，等待用户确认"]
                ),
                "draft_spec": {
                    "project_name": "schguard_board",
                    "description": "基于 USB Type-C 5V 与 AMS1117-3.3 LDO 的最小方案",
                    "sheet_size": "A4",
                    "multi_page_strategy": "auto",
                    "power_rails": {"VBUS": 5.0, "3V3": 3.3},
                    "ground_net": "GND",
                    "prefer_basic_parts": True,
                    "draw_zone_frames": True,
                    "blocks": blocks,
                },
                "selection": selection,
                "questions": []
                if ready
                else [
                    {
                        "id": "power.input",
                        "header": "供电输入",
                        "question": "板子准备从哪里取电？",
                        "options": [
                            {
                                "label": "USB Type-C 5V",
                                "value": "USB Type-C 5V",
                                "impact": "最简单，适合 5V 小功率场景",
                                "recommended": True,
                            },
                            {
                                "label": "DC 12V 适配器",
                                "value": "DC 12V",
                                "impact": "需要 Buck 降压到逻辑电压",
                                "recommended": False,
                            },
                        ],
                        "allow_custom": True,
                    }
                ],
                "ready": ready,
            }
            text = json.dumps(payload, ensure_ascii=False)
        elif "[STAGE_INTENT]" in last_user:
            m_prompt = re.search(r'"""([\s\S]*?)"""', last_user)
            user_only = m_prompt.group(1) if m_prompt else last_user
            locks_c = sorted(set(re.findall(r"\b(R\d+|C\d+|U\d+|J\d+)\b", user_only))) if "锁定" in user_only else []
            locks_n = sorted(set(re.findall(r"\b([A-Z][A-Z0-9_]*_NET|I2C_SDA|I2C_SCL)\b", user_only))) if "锁定" in user_only else []
            payload = {
                "objective": "执行原理图深度体检并安全修复可自动修复缺陷",
                "locked_components": locks_c,
                "locked_nets": locks_n,
                "allow_electrical_fixes": True,
                "allow_bom_optimization": "不优化BOM" not in user_only,
                "dry_run": "仅体检" in user_only or "只检查" in user_only,
            }
            text = json.dumps(payload, ensure_ascii=False)
        elif datasheet_turn:
            m_excerpt = re.search(r'"""([\s\S]*?)"""', datasheet_turn)
            body = m_excerpt.group(1) if m_excerpt else datasheet_turn
            vref_val: float | None = None
            vref_priority = 0
            vref_quote: dict[str, Any] | None = None
            vin_pair: tuple[str, str] | None = None
            vin_quote: dict[str, Any] | None = None
            page = 1
            for line in body.splitlines():
                m_page = re.match(r"---\s*\[Page (\d+)\]\s*---", line.strip())
                if m_page:
                    page = int(m_page.group(1))
                    continue
                stripped = line.strip()
                m_vref_strict = re.search(
                    r"(?:VREF|Reference Voltage|参考电压)\s*(?:\([^)]*\))?\s*(?:[:=]|is\s+nominally|typ\.?)\s*(?:typ\.?\s*)?(\d+(?:\.\d+)?)\s*V\b",
                    stripped,
                    re.IGNORECASE,
                )
                if m_vref_strict and vref_priority < 2:
                    vref_val = float(m_vref_strict.group(1))
                    vref_priority = 2
                    vref_quote = {"field": "vref_v", "source": "", "page": page, "quote": stripped[:160]}
                    continue
                m_vref_loose = re.search(
                    r"(?:VREF|VFB|Reference Voltage|参考电压)[^0-9]{0,25}(\d+(?:\.\d+)?)\s*V",
                    stripped,
                    re.IGNORECASE,
                )
                if m_vref_loose and vref_priority < 1:
                    vref_val = float(m_vref_loose.group(1))
                    vref_priority = 1
                    vref_quote = {"field": "vref_v", "source": "", "page": page, "quote": stripped[:160]}
                    continue
                m_vin = re.search(r"(\d+(?:\.\d+)?)\s*V?\s*(?:to|~|-|至)\s*(\d+(?:\.\d+)?)\s*V", stripped, re.IGNORECASE)
                if m_vin and vin_pair is None:
                    vin_pair = (m_vin.group(1), m_vin.group(2))
                    vin_quote = {"field": "vin_min_v,vin_max_v", "source": "", "page": page, "quote": stripped[:160]}
            # The reference voltage is the headline value: list its quote first.
            quotes = [q for q in (vref_quote, vin_quote) if q is not None]
            payload = {
                "vref_v": vref_val,
                "vref_formula": "VOUT = VREF * (1 + R_top / R_bot)" if vref_val else "",
                "vin_min_v": float(vin_pair[0]) if vin_pair else None,
                "vin_max_v": float(vin_pair[1]) if vin_pair else None,
                "dropout_v": None,
                "output_voltage_v": None,
                "io_5v_tolerant": None,
                "reset_pin": "",
                "reset_needs_external_pullup": None,
                "boot_pins": [],
                "special_pin_notes": [],
                "evidence": quotes,
            }
            text = json.dumps(payload, ensure_ascii=False)
        elif "[STAGE_PLAN]" in last_user:
            op_ids = re.findall(r'"op_id":\s*"(ECO-\d+)"', last_user)
            payload = {
                "approved_op_ids": op_ids,
                "rejected_ops": [],
                "engineering_diagnosis": "已完成确定性规则与规格书证据复核，批准所有合规且未锁定的自动 ECO 变更。",
                "manual_tradeoff_advice": ["对跨压域、LDO 压差及精密保护项均已拦截，建议按报告人工权衡。"],
            }
            text = json.dumps(payload, ensure_ascii=False)
        else:
            text = "已完成 SchGuard-AI 闭环审查、按需规格学习与事务级 ECO 复验，详见量化对照报告。"
        return LlmResponse(
            text=text,
            model_reported=self.config.model,
            prompt_tokens=120,
            completion_tokens=80,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
