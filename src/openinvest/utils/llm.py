"""LLM 配置 helper —— 支持任意 OpenAI 兼容 API（DeepSeek / 千问 / 智谱 / Kimi 等）

# 背景
原项目硬编码 `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL` / `DEEPSEEK_BASE_URL`，导致 fork
用户把 base_url 改成 dashscope（千问）后，model name 还是 `deepseek-v4-flash`，
被千问 API 拒掉 400 "model not found"。

# 新 env 变量（通用）
- `LLM_API_KEY`      —— 兜底读 `DEEPSEEK_API_KEY`
- `LLM_BASE_URL`     —— 兜底读 `DEEPSEEK_BASE_URL`，再默认 `https://api.deepseek.com`
- `LLM_MODEL`        —— 兜底读 `DEEPSEEK_MODEL`，再默认 `deepseek-v4-flash`
- `LLM_PROVIDER`     —— litellm 前缀，默认 `openai`（DeepSeek / 千问 / 智谱都用 openai/* 兼容）
- `LLM_EXTRA_HEADERS` —— 可选 JSON 对象，给 OpenAI 兼容网关透传自定义请求头（如会话亲和头 `x-opencode-session`、租户头等）

# 向后兼容
所有现有 `DEEPSEEK_*` env 都保留作 fallback，已部署的用户零迁移。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Optional, Tuple

# 默认值常量（多处可能引用，集中一处方便审计）
_DEFAULT_BASE_URL = "https://api.deepseek.com"
_DEFAULT_MODEL = "deepseek-v4-flash"
_DEFAULT_PROVIDER = "openai"
_GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
_GEMINI_DEFAULT_MODEL = "gemini-3-flash-preview"

_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_HEADER_VALUE_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_RESERVED_HEADERS = frozenset({
    "authorization",
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "upgrade",
})


def _is_gemini_route(provider: str, model: str, base_url: str) -> bool:
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    b = (base_url or "").strip().lower()
    return (
        p == "gemini"
        or "gemini" in m
        or "generativelanguage.googleapis.com" in b
        or "aiplatform.googleapis.com" in b
    )


def _resolve_llm_config(
    default_model: str = _DEFAULT_MODEL,
    default_base_url: str = _DEFAULT_BASE_URL,
) -> Tuple[Optional[str], str, str, str]:
    provider_raw = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    provider = provider_raw or _DEFAULT_PROVIDER
    explicit_base = os.getenv("LLM_BASE_URL") or ""
    explicit_model = os.getenv("LLM_MODEL") or ""
    if _is_gemini_route(provider, explicit_model, explicit_base):
        api_key = (
            os.getenv("LLM_API_KEY")
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("GOOGLE_API_KEY")
        )
        base_url = (
            explicit_base
            or os.getenv("GEMINI_BASE_URL")
            or _GEMINI_DEFAULT_BASE_URL
        )
        model = (
            explicit_model
            or os.getenv("GEMINI_MODEL")
            or _GEMINI_DEFAULT_MODEL
        )
        return api_key or None, base_url, model, provider
    api_key = os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY")
    base_url = (
        explicit_base
        or os.getenv("DEEPSEEK_BASE_URL")
        or default_base_url
    )
    model = (
        explicit_model
        or os.getenv("DEEPSEEK_MODEL")
        or default_model
    )
    return api_key or None, base_url, model, provider


def get_llm_config() -> Tuple[str, str, str, str]:
    """读取 LLM 配置，返回 (api_key, base_url, model, provider)

    优先级:
        1. ``LLM_*`` 系列环境变量（通用，新代码推荐用）
        2. ``LLM_PROVIDER=gemini``（或 Gemini 模型/端点）→ 兜底 ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY``
           与 Google AI Studio OpenAI 兼容端点
        3. ``DEEPSEEK_*`` 系列（向后兼容，最常见 fork 用户）
        4. 默认 deepseek-v4-flash @ https://api.deepseek.com

    Raises:
        SystemExit: 对应路由的 API key 缺失
    """
    api_key, base_url, model, provider = _resolve_llm_config()
    if not api_key:
        raise SystemExit("❌ LLM_API_KEY / GEMINI_API_KEY / DEEPSEEK_API_KEY 未设")
    return api_key, base_url, model, provider


def get_llm_config_safe(
    default_model: str = _DEFAULT_MODEL,
    default_base_url: str = _DEFAULT_BASE_URL,
) -> Tuple[Optional[str], str, str, str]:
    """同 ``get_llm_config()`` 但 api_key 缺失时返回 None 而非抛异常。

    给 doctor / fallback 路径用 —— 它们要"key 没设就跳过"，不能让进程挂。

    Returns:
        (api_key_or_none, base_url, model, provider)
    """
    return _resolve_llm_config(default_model=default_model, default_base_url=default_base_url)


def is_gemini(
    model: Optional[str] = None,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
) -> bool:
    _, cfg_base, cfg_model, cfg_provider = get_llm_config_safe()
    return _is_gemini_route(
        provider if provider is not None else cfg_provider,
        model if model is not None else cfg_model,
        base_url if base_url is not None else cfg_base,
    )


def get_llm_extra_headers(raw: Optional[str] = None) -> Dict[str, str]:
    """解析 ``LLM_EXTRA_HEADERS`` 环境变量（JSON 对象）为 HTTP 请求头字典。

    未设置或为空白时返回空字典。非法格式、重复名称和保留头均会抛出
    ``ValueError``，错误信息不回显原始值。Authorization 统一由 API key 生成。
    """
    text = os.getenv("LLM_EXTRA_HEADERS") if raw is None else raw
    if not text or not text.strip():
        return {}
    try:
        # 保留 JSON 对象中的原始键值对，避免同名键在校验前被覆盖。
        parsed = json.loads(text, object_pairs_hook=tuple)
    except json.JSONDecodeError:
        raise ValueError(
            "LLM_EXTRA_HEADERS 不是合法 JSON（应为键值均为字符串的 JSON 对象，"
            "例如 '{\"x-opencode-session\": \"openinvest\"}'）"
        ) from None
    if not isinstance(parsed, tuple):
        raise ValueError(
            "LLM_EXTRA_HEADERS 必须是 JSON 对象（例如 '{\"x-opencode-session\": \"openinvest\"}'）"
        )
    headers: Dict[str, str] = {}
    seen = set()
    for name, value in parsed:
        if not _HEADER_NAME.fullmatch(name):
            raise ValueError("LLM_EXTRA_HEADERS 含非法 HTTP 请求头名称")
        lower_name = name.lower()
        if lower_name in seen:
            raise ValueError("LLM_EXTRA_HEADERS 含重复的 HTTP 请求头名称")
        if lower_name in _RESERVED_HEADERS:
            raise ValueError(f"LLM_EXTRA_HEADERS 不允许设置 {lower_name} 请求头")
        if not isinstance(value, str):
            raise ValueError("LLM_EXTRA_HEADERS 的 HTTP 请求头值必须是字符串")
        if value != value.strip() or _HEADER_VALUE_CONTROL.search(value):
            raise ValueError("LLM_EXTRA_HEADERS 的 HTTP 请求头值不能含首尾空白或控制字符")
        seen.add(lower_name)
        headers[name] = value
    return headers


def openai_client_kwargs(
    api_key: str,
    base_url: str,
    *,
    extra_headers: Optional[Dict[str, str]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """构造传给 ``openai.OpenAI(...)`` 的关键字参数。

    ``extra_headers`` 可传入 ``get_llm_extra_headers`` 的解析结果。
    自定义请求头只发往 ``base_url`` 的来源。请求头为空时沿用原有 SDK 参数。
    """
    params: Dict[str, Any] = {"api_key": api_key, "base_url": base_url, **kwargs}
    headers = get_llm_extra_headers() if extra_headers is None else extra_headers
    if not headers:
        return params

    from httpx import Request, URL
    from openai import DefaultHttpxClient

    existing = params.get("default_headers") or {}
    existing_names = {name.lower() for name in existing}
    params["default_headers"] = {
        **{name: value for name, value in headers.items() if name.lower() not in existing_names},
        **existing,
    }
    base = URL(base_url)
    origin = (base.scheme, base.netloc)
    protected_headers = (*headers, "Authorization")

    def strip_cross_origin_headers(request: Request) -> None:
        # HTTPX runs request hooks for the initial request and every redirect.
        if (request.url.scheme, request.url.netloc) != origin:
            for name in protected_headers:
                request.headers.pop(name, None)

    http_client = params.get("http_client")
    if http_client is None:
        http_client = DefaultHttpxClient(base_url=base_url)
    http_client.event_hooks["request"].append(strip_cross_origin_headers)
    params["http_client"] = http_client
    return params



def reasoning_by_agent() -> bool:
    """需要推理的活由宿主 Agent 做（后端不调模型）？2026-10-18 插件不持 key（P2）。

    `INVEST_REASONING_BY=agent|backend` 显式指定；不设时按有没有 LLM key 自动判：
    没 key → agent（新闻排队、触发的委员会排队，等 Agent 来取），有 key → backend（旧行为）。
    """
    mode = os.getenv("INVEST_REASONING_BY", "").strip().lower()
    if mode in ("agent", "backend"):
        return mode == "agent"
    return not get_llm_config_safe()[0]

def supports_json_output(model: Optional[str] = None, base_url: Optional[str] = None) -> bool:
    """是否【尝试】response_format={"type":"json_object"}（DeepSeek JSON Output 是 GA，
    且 json_object 本就是 OpenAI 标准参数，多数兼容 provider 都支持）。

    不做 provider == 硬判定——真不支持的由调用方【运行时优雅回退】兜底（发不出 / 不是
    合法 JSON → 退回文本 + regex，见 core.committee.debate 的 CIO 路径）。这里只给一个
    "默认尝试 + 可关" 的旋钮：INVEST_FORCE_JSON_OUTPUT=0 全关（确认自家 provider 不支持
    又不想吃一次回退的双调用成本时）、=1 强开。缺省尝试。
    """
    # model / base_url: reserved for future provider-specific gating（真不支持 json_object 的
    # provider 一旦确认，可在此按 model/base_url 关掉，省一次回退的双调用成本）。当前只读全局旋钮。
    _ = (model, base_url)
    force = os.getenv("INVEST_FORCE_JSON_OUTPUT")
    if force is not None:
        return force == "1"
    return True


def get_dspy_lm(temperature: float = 0.2, max_tokens: int = 1500):
    """返回配置好的 ``dspy.LM`` 实例（DSPy 训练 / sandbox 用）

    litellm 期待 ``provider/model`` 格式。base_url 自动补 ``/v1`` 后缀。
    """
    import dspy
    api_key, base_url, model, provider = get_llm_config()
    clean_base = base_url.rstrip("/")
    api_base = clean_base if clean_base.endswith(("/v1", "/openai")) else clean_base + "/v1"
    extra_headers = get_llm_extra_headers()
    lm_kwargs: Dict[str, Any] = {
        "api_key": api_key,
        "api_base": api_base,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if extra_headers:
        lm_kwargs["extra_headers"] = extra_headers
    return dspy.LM(
        f"{provider}/{model}",
        **lm_kwargs,
    )


def needs_thinking_disabled(model: Optional[str] = None) -> bool:
    """DeepSeek v4 系列 / MiMo v2.5 系列默认 thinking 模式，
    在 invest committee 这种"已有 4 worker 思考"场景下应 disable。

    背景：
    - DeepSeek-v4-flash / deepseek-chat：thinking enabled by default
    - mimo-v2.5-pro / mimo-v2-pro / mimo-v2-omni：thinking enabled by default
    - mimo-v2-flash：thinking disabled by default（不需要再 disable）
    - 千问 / 智谱 / OpenAI：不支持 thinking extra_body，传了可能报错

    MiMo 的 CIO 等 long-prompt 任务 thinking 会吃完 max_tokens
    导致 content 为空（reasoning_tokens 大头 / content 空字符串）。
    所以对 thinking model 一律 disable 走 fast path。
    """
    m = (model or get_llm_config_safe()[2]).lower()
    deepseek_thinking = ("deepseek" in m and "v4" in m) or m.rsplit("/",1)[-1] in {"deepseek-chat","deepseek-flash"}
    mimo_thinking = m.startswith("mimo") and "flash" not in m
    return deepseek_thinking or mimo_thinking


def get_thinking_disable_kwargs(model: Optional[str] = None) -> dict:
    """返回 disable thinking 需要塞到 chat.completions.create 的 kwargs。

    不同 provider extra_body 格式不同:
    - DeepSeek: ``{"thinking": {"type": "disabled"}}``
    - MiMo:     ``{"thinking": "disabled"}``（string 不是 dict）

    返回空 dict 表示不用 disable（model 本身就不 thinking）。
    """
    m = (model or get_llm_config_safe()[2]).lower()
    if not needs_thinking_disabled(m):
        return {}
    if m.startswith("mimo"):
        return {"extra_body": {"thinking": "disabled"}}
    # DeepSeek 格式
    return {"extra_body": {"thinking": {"type": "disabled"}}}


def committee_role_thinking(role: str, model: Optional[str] = None) -> bool:
    """Explicit final-decision/review control, distinct from analyst fast calls."""
    if role == "cio" and os.getenv("INVEST_CIO_THINKING") is not None:
        value=os.environ["INVEST_CIO_THINKING"]
        if value not in ("0","1"):
            raise ValueError("INVEST_CIO_THINKING must be explicitly 0 or 1")
        return value=="1"
    return role in ("cio","reasoning_verifier") and "deepseek" in (model or get_llm_config_safe()[2]).lower()


def verifier_generation_limits(model: Optional[str] = None) -> dict:
    """Bind the actual verifier resource controls instead of provider defaults."""
    selected=(model or get_llm_config_safe()[2]).lower()
    if 'deepseek' not in selected:
        return {'max_output_tokens':None,'reasoning_effort':None}
    from openinvest.core.config import load_config
    value=load_config().verdict.reasoning_verifier_max_tokens
    if not isinstance(value,int) or isinstance(value,bool) or not 1<=value<=393216:
        raise ValueError('reasoning_verifier_max_tokens_out_of_provider_range')
    return {'max_output_tokens':value,'reasoning_effort':'high'}


def get_thinking_enable_kwargs(model: Optional[str] = None) -> dict:
    model=(model or get_llm_config_safe()[2]).lower()
    return {"extra_body":{"thinking":{"type":"enabled"}}} if "deepseek" in model else {}


def is_claude(model: Optional[str] = None) -> bool:
    # 子串判：覆盖网关前缀（anthropic/claude-…、anthropic.claude-…）。
    # ponytail: 老 Claude（≤4.6）也跟着走下面两条规则；真要钉老模型再细分
    return "claude" in (model or get_llm_config_safe()[2]).lower()


def sampling_kwargs(model: Optional[str], temperature: float) -> dict:
    """``chat.completions.create`` 的 temperature kwargs。

    Claude 4.7 起（含 Sonnet/Opus 5.x）temperature 只收默认值，传 <1 直接 400
    （OpenAI 兼容层同样），委员会每次调用都会被吞成 [WORKER_UNAVAILABLE] → 静默 HOLD。
    claude-* 一律不传；其他 provider 原样。
    """
    return {} if is_claude(model) else {"temperature": temperature}


def json_object_kwargs(model: Optional[str]) -> dict:
    """``response_format={"type": "json_object"}`` kwargs。

    Anthropic 兼容层对 json_object 直接 400（只收 json_schema，文档写的"忽略"与实测不符，
    2026-10-18）。claude-* 不传，靠 prompt 要求纯 JSON——实测 Sonnet 5.5 吐裸 JSON 可直接 loads。
    """
    return {} if is_claude(model) else {"response_format": {"type": "json_object"}}


# NOTE 2026-05-19: 之前有个 needs_reasoning_carry(model) helper 按 model 名嗅探
# 是否要 carry reasoning_content，是 hack。现在 SDKAgent 改成 response-driven：
# 上一轮 API response 含 reasoning_content 就 carry，不靠 model name —— MiMo /
# DeepSeek-R1 / 未来 reasoning model 自动 work；千问/智谱/GPT 不返回该字段则零侵入。
