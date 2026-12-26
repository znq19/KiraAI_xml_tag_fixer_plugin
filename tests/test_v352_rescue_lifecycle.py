# -*- coding: utf-8 -*-
"""v1.6.0 / KiraAI v3.5.2 适配回归：工具搭救包装的生命周期。

覆盖 issue #11 验收：
  · 长期持有 / 框架缓存客户端：插件卸载后不再翻译；重载后由新实例接管；
  · 重复启停不叠加包装、不重复翻译；
  · 代理穿透（__slots__ 代理）仍生效，卸载安全还原；
  · 旧版布尔标记升级后不会让新实例跳过包装；
  · 不删除框架缓存、不重建 Provider。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ── 最小框架桩（tool_rescue 只用到 core.plugin.logger + ProviderManager）──
core = types.ModuleType("core")
core_plugin = types.ModuleType("core.plugin")


class _Logger:
    def __init__(self):
        self.records = []

    def info(self, *a, **k):
        self.records.append(("info", a))

    def warning(self, *a, **k):
        self.records.append(("warning", a))

    def error(self, *a, **k):
        self.records.append(("error", a))

    def debug(self, *a, **k):
        pass

    def exception(self, *a, **k):
        self.records.append(("exception", a))


core_plugin.logger = _Logger()
core.plugin = core_plugin
sys.modules["core"] = core
sys.modules["core.plugin"] = core_plugin

from tool_rescue import ToolRescue  # noqa: E402

results = []


def check(label, cond, detail=""):
    results.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" — " + str(detail)) if detail else ""))


class FakeTool:
    def __init__(self, name, schema):
        self.name = name
        self._schema = schema

    def get_schema(self):
        return {"name": self.name, "description": "", "parameters": self._schema}


class FakeToolSet(dict):
    pass


OPS_SCHEMA = {
    "type": "object",
    "properties": {"domain": {"type": "string"}, "target": {"type": "string"},
                   "patch": {"type": "object"}},
    "required": ["domain", "target", "patch"],
}
OPS = FakeTool("ops_config", OPS_SCHEMA)
TREQ = types.SimpleNamespace(tools=[{"type": "function"}], tool_set=None)


class FakeResp:
    def __init__(self, text, tool_calls=None):
        self.text_response = text
        self.tool_calls = tool_calls or []


class FakePlugin:
    def __init__(self, enabled=True, deny=(), notes=None):
        self.ctx = types.SimpleNamespace(
            tool_mgr=types.SimpleNamespace(tool_set=FakeToolSet({"ops_config": OPS}))
        )
        self._registered_msg_tags = set()
        self._registered_root_tags = set()
        self.rescue_deny = list(deny)
        # 1.7.0：细项已并入总开关（main.py 里恒为 True），这里保持同构
        self.tool_tag_rescue = True
        self.rescue_dsml = True
        self.rescue_xml_tooltag = True
        self.rescue_feedback = False
        self.enabled = enabled
        self.notes = notes if notes is not None else []

    def _note_rescued(self, calls):
        self.notes.append([c["name"] for c in calls])


RESP_TEXT = (
    '<msg><text>好</text></msg>\n'
    '<ops_config><domain>plugin</domain><target>j</target>'
    '<patch>{"a":1}</patch></ops_config>'
)


class FakeClient:
    def __init__(self):
        self.calls = 0
        self.guard_calls = 0

    async def chat(self, request, *args, **kwargs):
        self.calls += 1
        return FakeResp(RESP_TEXT)


def install_fake_pm(client_holder):
    """Install a fresh fake ProviderManager module and return the class."""
    pm_mod = types.ModuleType("core.provider.provider_manager")
    provider_pkg = types.ModuleType("core.provider")
    provider_pkg.__path__ = []

    class ProviderManager:
        def get_model_client(self, provider_id, model_id, model_type=None):
            return client_holder["client"]

    pm_mod.ProviderManager = ProviderManager
    sys.modules["core.provider"] = provider_pkg
    sys.modules["core.provider.provider_manager"] = pm_mod
    return ProviderManager


def simulate_guard(client):
    """Simulate framework guard capturing the bound chat method."""
    captured = client.chat

    async def guarded(request, *args, **kwargs):
        client.guard_calls += 1
        return await captured(request, *args, **kwargs)

    client.chat = guarded
    return guarded


def test_cached_client_and_uninstall():
    print("\n## 1) 长期持有客户端：启用 → 翻译 → 卸载 → 不再翻译")
    client = FakeClient()
    simulate_guard(client)
    holder = {"client": client}
    ProviderManager = install_fake_pm(holder)

    plugin = FakePlugin()
    r = ToolRescue(plugin)
    check("install 成功", r.install() is True)
    pm = ProviderManager()
    got = pm.get_model_client("p", "m")
    check("工厂返回同一客户端（未替换缓存对象）", got is client)
    check("客户端已包装", bool(getattr(client, "_xtf_rescue_wrapped", False)))

    resp = asyncio.run(client.chat(TREQ))
    check("带工具请求被搭救", len(resp.tool_calls) == 1, resp.tool_calls)
    check("guard 仍被调用", client.guard_calls == 1, client.guard_calls)

    r.uninstall()
    check("卸载后客户端包装已还原", client.chat.__name__ == "guarded",
          client.chat.__name__)
    check("卸载后标记已清理", not getattr(client, "_xtf_rescue_wrapped", None))
    resp2 = asyncio.run(client.chat(TREQ))
    check("卸载后不再翻译", not resp2.tool_calls)
    check("卸载后 guard 仍工作", client.guard_calls == 2, client.guard_calls)
    check("卸载后工厂已还原",
          not getattr(ProviderManager.get_model_client, "_xtf_rescue_patch", False))


def test_uninstall_when_wrapped_on_top():
    print("\n## 2) 被第三方包装压在上面：卸载后旧闭包不得继续翻译")
    client = FakeClient()
    simulate_guard(client)
    holder = {"client": client}
    install_fake_pm(holder)
    plugin = FakePlugin()
    r = ToolRescue(plugin)
    r.install()
    r._wrap_client(client)
    our_wrapper = client.chat

    top_calls = []

    async def third_party(request, *args, **kwargs):
        top_calls.append(1)
        return await our_wrapper(request, *args, **kwargs)

    client.chat = third_party
    r.uninstall()
    check("卸载不拆别人的顶层包装", client.chat is third_party)
    resp = asyncio.run(client.chat(TREQ))
    check("经第三方包装调用不再翻译", not resp.tool_calls)
    check("第三方包装仍被调用", top_calls == [1], top_calls)


def test_reload_takeover_and_no_double():
    print("\n## 3) 重载：新实例接管旧包装，只翻译一次")
    client = FakeClient()
    simulate_guard(client)
    holder = {"client": client}
    ProviderManager = install_fake_pm(holder)

    plugin1 = FakePlugin()
    r1 = ToolRescue(plugin1)
    r1.install()
    r1._wrap_client(client)
    old_wrapper = client.chat

    # Simulate reload where old uninstall could not restore (third-party on top).
    top_calls = []

    async def third_party(request, *args, **kwargs):
        top_calls.append(1)
        return await old_wrapper(request, *args, **kwargs)

    client.chat = third_party
    r1.uninstall()

    plugin2 = FakePlugin()
    r2 = ToolRescue(plugin2)
    r2.install()
    check("认领接管点并转移所有权",
          getattr(ProviderManager.get_model_client, "_xtf_rescue_owner", None) is r2)
    r2._wrap_client(client)
    check("旧包装仍在链上时不重复叠加", client.chat is third_party)

    resp = asyncio.run(client.chat(TREQ))
    check("旧包装分派到新实例并翻译一次", len(resp.tool_calls) == 1, resp.tool_calls)
    check("新实例反馈记录一次", plugin2.notes == [["ops_config"]], plugin2.notes)
    check("旧实例不再收到反馈", plugin1.notes == [], plugin1.notes)
    check("第三方包装仍被调用", top_calls == [1], top_calls)
    r2.uninstall()
    check("新实例卸载后工厂还原",
          not getattr(ProviderManager.get_model_client, "_xtf_rescue_patch", False))


def test_repeated_toggle():
    print("\n## 4) 重复启停 ×3：每轮翻译一次、无残留")
    client = FakeClient()
    simulate_guard(client)
    holder = {"client": client}
    ProviderManager = install_fake_pm(holder)
    for i in range(3):
        plugin = FakePlugin()
        r = ToolRescue(plugin)
        r.install()
        pm = ProviderManager()
        pm.get_model_client("p", "m")
        resp = asyncio.run(client.chat(TREQ))
        ok = len(resp.tool_calls) == 1 and plugin.notes == [["ops_config"]]
        r.uninstall()
        check(f"第 {i + 1} 轮：翻译一次", ok, (len(resp.tool_calls), plugin.notes))
        check(f"第 {i + 1} 轮：卸载干净",
              not getattr(ProviderManager.get_model_client, "_xtf_rescue_patch", False)
              and not getattr(client, "_xtf_rescue_wrapped", None))


def test_proxy_penetration():
    print("\n## 5) __slots__ 代理穿透与卸载还原")

    class SlottedProxy:
        __slots__ = ("_wrapped",)

        def __init__(self, wrapped):
            object.__setattr__(self, "_wrapped", wrapped)

        def __getattr__(self, name):
            return getattr(object.__getattribute__(self, "_wrapped"), name)

        async def chat(self, request, *args, **kwargs):
            return await object.__getattribute__(self, "_wrapped").chat(request, *args, **kwargs)

    inner = FakeClient()
    simulate_guard(inner)
    proxy = SlottedProxy(inner)
    plugin = FakePlugin()
    r = ToolRescue(plugin)
    r.install()
    returned = r._wrap_client(proxy)
    check("返回外层代理对象", returned is proxy)
    check("内层真客户端被包装", bool(getattr(inner, "_xtf_rescue_wrapped", False)))
    resp = asyncio.run(proxy.chat(TREQ))
    check("经代理调用被搭救", len(resp.tool_calls) == 1)
    r.uninstall()
    check("卸载还原内层 chat", inner.chat.__name__ == "guarded", inner.chat.__name__)
    check("代理仍可用且不再翻译", not asyncio.run(proxy.chat(TREQ)).tool_calls)


def test_legacy_marker_upgrade():
    print("\n## 6) 旧版布尔标记升级：新实例不会跳过包装")

    class LegacyClient:
        def __init__(self):
            self.calls = 0

        async def chat(self, request, *args, **kwargs):
            self.calls += 1
            return FakeResp(RESP_TEXT)

    client = LegacyClient()
    legacy_original = client.chat

    def make_legacy(original, mgr):
        async def chat_rescued(request, *args, **kwargs):
            return await original(request, *args, **kwargs)

        return chat_rescued

    client.chat = make_legacy(legacy_original, "old-mgr")
    client._xtf_rescue_wrapped = True

    plugin = FakePlugin()
    r = ToolRescue(plugin)
    r.install()
    r._wrap_client(client)
    check("旧布尔标记不再导致跳过包装", client.chat.__name__ == "chat_rescued")
    check("新标记是包装函数（非布尔）",
          callable(getattr(client, "_xtf_rescue_wrapped", None)))
    resp = asyncio.run(client.chat(TREQ))
    check("升级后能正常翻译", len(resp.tool_calls) == 1)
    r.uninstall()


def main():
    test_cached_client_and_uninstall()
    test_uninstall_when_wrapped_on_top()
    test_reload_takeover_and_no_double()
    test_repeated_toggle()
    test_proxy_penetration()
    test_legacy_marker_upgrade()
    passed = sum(results)
    print(f"\nTOTAL {passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
