"""通过 Hermes SDK 声明技能、静态路由和仅限本地命令行的摘要。"""
from pathlib import Path
from threading import Event, RLock

from hermes_sdk import Plugin, turn
from hermes_sdk.hooks import AddContext

from . import _brief

plugin = Plugin()
for name, path in _brief.skills():
    plugin.skill(name, path.relative_to(Path(__file__).parent))
plugin.system_prompt_section("openinvest.routing", _brief.ROUTING_RULE)

# 同一进程可能同时激活多个配置。即使账本路径和会话编号相同，也不能跨配置复用摘要。
_profiles = {}
_profiles_lock = RLock()


@plugin.setup
def activate(ctx):
    services = ctx.services
    key = id(services)
    closed = Event()
    settings_get = getattr(getattr(services, "settings", None), "get", None)
    _brief.log_connection(settings_get)

    def get_setting(name, default=None):
        # 已排队的刷新可能晚于卸载执行。关闭时停止读配置和启动摘要命令。
        if closed.is_set() or settings_get is None:
            return None
        return settings_get(name, default)

    hook = _brief.make_pre_llm_call(get_setting, require_explicit_home=True)
    # Hermes v1.1.0 Activation shares one Services object between setup and hooks.
    # Keep it alive and invalidate a replaced activation before a queued refresh runs.
    activation = (services, hook, closed)
    with _profiles_lock:
        previous = _profiles.get(key)
        if previous is not None:
            previous[2].set()
        _profiles[key] = activation

    def close():
        closed.set()
        with _profiles_lock:
            if _profiles.get(key) is activation:
                _profiles.pop(key, None)

    return close


@plugin.on(turn.before_start)
def add_digest(ctx, event):
    key = id(ctx.services)
    with _profiles_lock:
        activation = _profiles.get(key)
        if activation is None or activation[0] is not ctx.services or activation[2].is_set():
            return None
    result = activation[1](session_id=event.session_id, platform=event.platform)
    # 摘要命令返回前可能已卸载插件，不能再把旧结果交给会话。
    with _profiles_lock:
        if result is None or _profiles.get(key) is not activation or activation[2].is_set():
            return None
        return AddContext(result["context"])
