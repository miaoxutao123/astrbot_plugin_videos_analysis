"""
模型后端。统一接口：`await llm.complete(prompt, system=None, purpose="")` → 文本（失败返回 ""）。

- AnthropicLLM（默认）：官方 anthropic SDK，模型默认 claude-opus-5-5；开启服务端拒答回退（fallbacks="default"），
  并检查 stop_reason == "refusal"
- OpenAICompatLLM：任何 OpenAI 兼容的 /chat/completions（DeepSeek、硅基流动、本地 vLLM/Ollama 等）
- 每次调用记录用途、耗时与 token，评测时用来统计成本
"""

import logging
import os
import time
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("bili_scholar")


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    failures: int = 0
    by_purpose: dict = field(default_factory=dict)
    models: dict = field(default_factory=dict)  # 实际提供服务的模型（服务端回退时会和请求的不同）→ 调用次数

    def add(self, purpose: str, tin: int, tout: int, secs: float, ok: bool = True, model: str = ""):
        self.calls += 1
        self.input_tokens += tin
        self.output_tokens += tout
        self.seconds += secs
        self.failures += 0 if ok else 1
        p = self.by_purpose.setdefault(purpose or "other", {"calls": 0, "input_tokens": 0, "output_tokens": 0})
        p["calls"] += 1
        p["input_tokens"] += tin
        p["output_tokens"] += tout
        if model:
            self.models[model] = self.models.get(model, 0) + 1

    def snapshot(self) -> dict:
        return {"calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "llm_seconds": round(self.seconds, 1), "failures": self.failures, "by_purpose": dict(self.by_purpose),
                "models": dict(self.models)}


class BaseLLM:
    name = "base"

    def __init__(self):
        self.usage = Usage()

    async def complete(self, prompt: str, system: str | None = None, purpose: str = "", max_tokens: int = 16000) -> str:
        raise NotImplementedError


class AnthropicLLM(BaseLLM):
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", fallbacks: bool = True):
        super().__init__()
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.AsyncAnthropic()  # 读取 ANTHROPIC_API_KEY 或 `ant auth login` 的凭据
        self.model, self.effort, self.fallbacks = model, effort, fallbacks
        self.name = f"anthropic:{model}"

    async def complete(self, prompt: str, system: str | None = None, purpose: str = "", max_tokens: int = 16000) -> str:
        a = self._anthropic
        kwargs = {"model": self.model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}],
                  "output_config": {"effort": self.effort}}
        if system:
            kwargs["system"] = system
        t0 = time.monotonic()
        try:
            if self.fallbacks:
                resp = await self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
            else:
                resp = await self.client.messages.create(**kwargs)
        except a.BadRequestError as e:
            log.warning("[llm] 请求无效（%s）: %s", purpose, e.message)
            self.usage.add(purpose, 0, 0, time.monotonic() - t0, ok=False)
            return ""
        except a.AuthenticationError:
            raise RuntimeError("Anthropic 认证失败：运行 `ant auth login` 或设置 ANTHROPIC_API_KEY") from None
        except a.RateLimitError:
            log.warning("[llm] 限流，重试后仍失败（%s）", purpose)
            self.usage.add(purpose, 0, 0, time.monotonic() - t0, ok=False)
            return ""
        except a.APIStatusError as e:
            log.warning("[llm] API 错误 %s（%s）: %s", e.status_code, purpose, e.message)
            self.usage.add(purpose, 0, 0, time.monotonic() - t0, ok=False)
            return ""
        except a.APIConnectionError as e:
            log.warning("[llm] 网络错误（%s）: %s", purpose, e)
            self.usage.add(purpose, 0, 0, time.monotonic() - t0, ok=False)
            return ""
        u = resp.usage
        ok = resp.stop_reason != "refusal"
        self.usage.add(purpose, u.input_tokens or 0, u.output_tokens or 0, time.monotonic() - t0, ok=ok,
                       model=getattr(resp, "model", "") or self.model)
        if not ok:
            cat = getattr(resp.stop_details, "category", None) if resp.stop_details else None
            log.warning("[llm] 模型拒答（%s，类别 %s）", purpose, cat)
            return ""
        return "".join(b.text for b in resp.content if b.type == "text").strip()


class OpenAICompatLLM(BaseLLM):
    """非 Claude 模型（DeepSeek、硅基流动、本地模型等）的 OpenAI 兼容 /chat/completions 接口。"""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 180):
        super().__init__()
        self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model
        self.name = f"openai-compat:{model}"
        self._http = httpx.AsyncClient(timeout=timeout)

    async def complete(self, prompt: str, system: str | None = None, purpose: str = "", max_tokens: int = 8000) -> str:
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        t0 = time.monotonic()
        try:
            r = await self._http.post(f"{self.base_url}/chat/completions",
                                      headers={"Authorization": f"Bearer {self.api_key}"},
                                      json={"model": self.model, "messages": msgs, "max_tokens": max_tokens})
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            log.warning("[llm] %s 调用失败（%s）: %s", self.model, purpose, e)
            self.usage.add(purpose, 0, 0, time.monotonic() - t0, ok=False)
            return ""
        u = data.get("usage") or {}
        self.usage.add(purpose, u.get("prompt_tokens", 0), u.get("completion_tokens", 0), time.monotonic() - t0,
                       model=data.get("model") or self.model)
        try:
            return (data["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError):
            return ""


def make_llm(spec: str | None = None) -> BaseLLM:
    """
    spec 例子：
      anthropic:claude-opus-5-5         （默认；可加 @low / @high 指定 effort，如 anthropic:claude-opus-5-5@high）
      openai:deepseek-chat              （读 OPENAI_BASE_URL / OPENAI_API_KEY，如 https://api.deepseek.com）
    """
    spec = spec or os.environ.get("BILI_SCHOLAR_LLM", "anthropic:claude-opus-5-5")
    kind, _, rest = spec.partition(":")
    model, _, effort = rest.partition("@")
    if kind == "anthropic":
        return AnthropicLLM(model or "claude-opus-5-5", effort or "medium")
    if kind == "openai":
        base, key = os.environ.get("OPENAI_BASE_URL", ""), os.environ.get("OPENAI_API_KEY", "")
        if not (base and key):
            raise RuntimeError("openai: 后端需要 OPENAI_BASE_URL 和 OPENAI_API_KEY")
        return OpenAICompatLLM(base, key, model)
    raise ValueError(f"不认识的模型配置: {spec}")
