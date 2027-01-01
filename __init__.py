"""保留从仓库根目录安装的 Hermes 旧入口。目录插件使用 plugin/ 下的 SDK 入口。"""
import importlib.util
import logging
from pathlib import Path

# 老加载器和测试可能直接执行这个文件，此时没有父包，也无需预装 Hermes。
_spec = importlib.util.spec_from_file_location(
    "_openinvest_hermes_brief", Path(__file__).resolve().parent / "plugin" / "_brief.py"
)
_brief = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_brief)


def register(ctx):
    for name, path in _brief.skills():
        ctx.register_skill(name, path)

    if hasattr(ctx, "register_system_prompt_section"):
        try:
            ctx.register_system_prompt_section("openinvest.routing", _brief.ROUTING_RULE)
        except (TypeError, ValueError) as exc:
            logging.getLogger(__name__).info("[openinvest] system prompt section not registered: %s", exc)

    get_setting = getattr(ctx, "get_config", None)
    if hasattr(ctx, "register_hook") and _brief.digest_enabled(get_setting):
        ctx.register_hook("pre_llm_call", _brief.make_pre_llm_call(get_setting))
    _brief.log_connection(get_setting)
