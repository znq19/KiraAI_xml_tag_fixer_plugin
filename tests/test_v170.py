"""1.7.0 新行为回归测试（自包含，不依赖外部 harness）。

覆盖：默认值/迁移、stray_text_policy、fix_missing_msg 语义、root 标签透传、
tag_registry 并集、Harmony/残引号/缺闭合搭救、保护区与误伤、无命中字节保真。
"""
import asyncio
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import types
import weakref
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent

# ── 最小 core 桩（包加载方式保留 main.py -> .tool_rescue 真实相对导入）──
core = types.ModuleType("core")
core_plugin = types.ModuleType("core.plugin")

class _Logger:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def error(self, *a, **k): pass
    def debug(self, *a, **k): pass
    def exception(self, *a, **k): pass

class _BasePlugin:
    def __init__(self, ctx, cfg):
        self.ctx = ctx
        self.plugin_cfg = cfg

class _On:
    def __getattr__(self, name):
        return lambda *a, **k: (lambda f: f)

core_plugin.BasePlugin = _BasePlugin
core_plugin.logger = _Logger()
core_plugin.on = _On()
core_plugin.Priority = types.SimpleNamespace(HIGH=50)
core_provider = types.ModuleType("core.provider")
core_provider.LLMResponse = types.SimpleNamespace
core_chat = types.ModuleType("core.chat")
core_chat.MessageChain = types.SimpleNamespace
core_elements = types.ModuleType("core.chat.message_elements")
core_elements.At = core_elements.Record = core_elements.Reply = types.SimpleNamespace
core_utils = types.ModuleType("core.chat.message_utils")
core_utils.KiraMessageBatchEvent = types.SimpleNamespace

class _Registry:
    def __init__(self): self.msg = []; self.root = []
    def get_all(self): return list(self.msg)
    def get_all_root(self): return list(self.root)

tag_registry = _Registry()
core_tag = types.ModuleType("core.tag")
core_tag.tag_registry = tag_registry
sys.modules.update({
    "core": core,
    "core.plugin": core_plugin,
    "core.provider": core_provider,
    "core.chat": core_chat,
    "core.chat.message_elements": core_elements,
    "core.chat.message_utils": core_utils,
    "core.tag": core_tag,
})

PKG = "_xmlfix_v170_test"
pkg = types.ModuleType(PKG)
pkg.__path__ = [str(ROOT)]
sys.modules[PKG] = pkg
spec = importlib.util.spec_from_file_location(PKG + ".main", ROOT / "main.py")
main_mod = importlib.util.module_from_spec(spec)
sys.modules[PKG + ".main"] = main_mod
spec.loader.exec_module(main_mod)
XmlTagFixerPlugin = main_mod.XmlTagFixerPlugin

rspec = importlib.util.spec_from_file_location(PKG + ".tool_rescue", ROOT / "tool_rescue.py")
rescue_mod = importlib.util.module_from_spec(rspec)
sys.modules[PKG + ".tool_rescue"] = rescue_mod
rspec.loader.exec_module(rescue_mod)
ToolRescue = rescue_mod.ToolRescue

PASS = 0
FAIL = []

def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(name)
        print(f"  FAIL {name}: {detail}")

def parseable(xml):
    try:
        ET.fromstring("<root>" + xml + "</root>")
        return True
    except Exception:
        return False

def plugin(cfg=None, ctx=None):
    c = {"enabled": True}
    if cfg:
        c.update(cfg)
    return XmlTagFixerPlugin(ctx, c)

# ── 假工具集 ──
class FakeTool:
    def __init__(self, name, schema): self.name = name; self._schema = schema
    def get_schema(self): return {"name": self.name, "parameters": self._schema}

class FakeToolSet:
    def __init__(self, tools): self.tools = {t.name: t for t in tools}
    def __contains__(self, n): return n in self.tools
    def get(self, n): return self.tools.get(n)

TOOLS = [
    FakeTool("read_media", {"type": "object", "properties": {"media_ids": {"type": "array"}},
                            "required": ["media_ids"]}),
    FakeTool("agnes_image_gen", {"type": "object", "properties": {
        "prompt": {"type": "string"}, "reference_images": {"type": "array"},
        "size": {"type": "string"}, "ratio": {"type": "string"}, "count": {"type": "integer"}},
        "required": ["prompt"]}),
    FakeTool("qzone_publish", {"type": "object", "properties": {"text": {"type": "string"}},
                               "required": ["text"]}),
    FakeTool("ops_config", {"type": "object", "properties": {
        "domain": {"type": "string"}, "target": {"type": "string"}, "patch": {"type": "object"}},
        "required": ["domain", "target", "patch"]}),
]

def mk_rescue():
    ctx = types.SimpleNamespace(tool_mgr=types.SimpleNamespace(tool_set=FakeToolSet(TOOLS)))
    p = plugin(ctx=ctx)
    p._registered_msg_tags = {"text", "at", "record", "image", "emoji"}
    p._registered_root_tags = {"ignore"}
    p._rescue = ToolRescue(p)
    return p, p._rescue

class Resp:
    def __init__(self, text, tool_calls=None):
        self.text_response = text
        self.reasoning_content = ""
        self.tool_calls = tool_calls or []

print("1.7.0 新行为回归测试")
print("=" * 72)

# ── 1. schema 与默认值 ──
schema = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))
check("fix_missing_msg 默认 false", schema["fix_missing_msg"]["default"] is False)
check("stray_text_policy 默认 keep", schema["stray_text_policy"]["default"] == "keep")
check("stray_text_policy 选项", schema["stray_text_policy"]["options"] == ["keep", "drop", "reasoning"])
check("strip_reasoning_block 默认 false", schema["strip_reasoning_block"]["default"] is False)
check("tool_tag_rescue 默认 true", schema["tool_tag_rescue"]["default"] is True)
check("已合并工具搭救细项", not any(k in schema for k in ("rescue_dsml", "rescue_xml_tooltag", "rescue_harmony")))
check("fix_missing_msg hint 说明防内心戏", "内心戏" in schema["fix_missing_msg"]["hint"]
      and "安全对齐" in schema["fix_missing_msg"]["hint"])
p = plugin()
check("插件默认 fix_missing_msg=false", p.fix_missing_msg is False)
check("插件默认 stray_text_policy=keep", p.stray_text_policy == "keep")
check("插件默认 tool_tag_rescue=true", p.tool_tag_rescue is True)

# ── 2. fix_missing_msg=false 不补任何 msg ──
p = plugin()
p._registered_msg_tags = {"text", "at", "record"}
p._registered_root_tags = {"ignore"}
for raw in ("裸文本", "<text>你好</text>", '<record url="a.silk"/>', "好的<at>1</at>",
            "<ignore>all|duration:60</ignore>"):
    out = p.fix_xml(raw)
    check(f"关闭补msg不自动包：{raw[:16]!r}", "<msg" not in out or raw.startswith("<msg"), out)
    check(f"关闭补msg输出可解析：{raw[:16]!r}", parseable(out), out)

# 开启后恢复 1.6.0 旧行为（补包已注册 msg 标签 / 末尾散段）
p_on = plugin({"fix_missing_msg": True})
p_on._registered_msg_tags = {"text", "at", "record"}
p_on._registered_root_tags = {"ignore"}
out = p_on.fix_xml("<text>你好</text>")
check("开启补msg：text 补包", "<msg><text>你好</text></msg>" in out, out)
out = p_on.fix_xml("开场白<msg><text>hi</text></msg>")
check("开启补msg：非末尾开场白仍被丢（1.6.0 旧行为）", "开场白" not in out, out)
out = p_on.fix_xml("<msg><text>A</text></msg>尾巴")
check("开启补msg：末尾散段救回", "尾巴" in out and "<msg>" in out, out)
out = p_on.fix_xml("<ignore>all|duration:60</ignore>")
check("root 标签始终留 root（不包 msg）", out.strip() == "<ignore>all|duration:60</ignore>", out)

# ── 3. stray_text_policy ──
raw = "<msg><text>hi</text></msg>\n记忆里的内心戏"
out = plugin().fix_xml(raw)
check("keep：裸文本原样保留", out == raw, repr(out))
check("keep：不新增 msg 包装", out.count("<msg") == 1, repr(out))

out = plugin({"stray_text_policy": "drop"}).fix_xml(raw)
check("drop：裸文本被移除", "内心戏" not in out and "<msg><text>hi</text></msg>" in out, repr(out))
check("drop：仍可解析", parseable(out), repr(out))

p_r = plugin({"stray_text_policy": "reasoning"})
fixed, meta = p_r.fix_xml_with_meta(raw)
check("reasoning：meta 收集裸文本", meta == ["记忆里的内心戏"], repr(meta))
check("reasoning：text 移除裸文本", "内心戏" not in fixed, repr(fixed))

async def _reasoning_hook():
    p2 = plugin({"stray_text_policy": "reasoning"})
    resp = Resp(raw)
    await p2.on_llm_response(types.SimpleNamespace(sid="s1"), resp)
    return resp
resp = asyncio.run(_reasoning_hook())
check("reasoning：on_llm_response 写入 reasoning_content",
      "内心戏" in resp.reasoning_content and "内心戏" not in resp.text_response,
      repr((resp.text_response, resp.reasoning_content)))

# 非法 XML 的裸文本在 keep 下做最小转义，保证可解析
out = plugin().fix_xml('想一想\n\n<read_media">\n<media_ids>["i48531d96"]</media_ids>')
check("keep：非法裸文本最小转义后可解析", parseable(out) and "<msg" not in out, repr(out))

# ── 4. tag_registry 并集（框架 v3.5.2+ tag_set 为空时序）──
class FakeTag:
    def __init__(self, name): self.name = name

tag_registry.msg = [FakeTag("plus1"), FakeTag("text")]
tag_registry.root = [FakeTag("ignore")]

class FakeTagSet:
    def get_all(self): return []
    def get_all_root(self): return []

async def _cache_hook():
    p3 = plugin()
    await p3.cache_registered_tags(types.SimpleNamespace(sid="sidA"), types.SimpleNamespace(system_prompt=[]), FakeTagSet())
    return p3
p3 = asyncio.run(_cache_hook())
check("tag_registry 并集：msg 标签未丢", {"plus1", "text"} <= p3._registered_msg_tags, p3._registered_msg_tags)
check("tag_registry 并集：root 标签未丢", "ignore" in p3._registered_root_tags, p3._registered_root_tags)

# ── 5. 1.7.0 迁移 ──
def sandbox(cfg=None, raw=None):
    d = tempfile.mkdtemp(prefix="xmlfix_v170_")
    path = os.path.join(d, "xml_tag_fixer.json")
    if raw is not None:
        open(path, "w", encoding="utf-8").write(raw)
    elif cfg is not None:
        json.dump(cfg, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    return d, path

d, path = sandbox({"enabled": True, "fix_missing_msg": True, "tool_tag_rescue": False,
                   "wrap_mode": "blacklist", "strip_reasoning_block": False})
act = main_mod.migrate_config_v170(path)
cfg = json.load(open(path, encoding="utf-8"))
check("迁移 1.7.0 返回动作", act is not None, act)
check("迁移 fix_missing_msg true→false", cfg["fix_missing_msg"] is False, cfg)
check("迁移 tool_tag_rescue false→true", cfg["tool_tag_rescue"] is True, cfg)
check("迁移保留其它键", cfg["wrap_mode"] == "blacklist" and cfg["strip_reasoning_block"] is False, cfg)
check("迁移写入 marker", cfg.get(main_mod._MIGRATION_KEY_170) == "1.7.0", cfg)
check("迁移幂等", main_mod.migrate_config_v170(path) is None, "second call")
cfg["fix_missing_msg"] = True
json.dump(cfg, open(path, "w", encoding="utf-8"), ensure_ascii=False)
check("迁移只做一次（用户改回不被覆盖）", main_mod.migrate_config_v170(path) is None
      and json.load(open(path, encoding="utf-8"))["fix_missing_msg"] is True, "re-enable")
d2, path2 = sandbox(raw="{bad json")
check("损坏配置不迁移不覆盖", main_mod.migrate_config_v170(path2) is None
      and open(path2, encoding="utf-8").read() == "{bad json", "corrupt")
check("文件不存在不创建", main_mod.migrate_config_v170(os.path.join(d2, "nope.json")) is None)

# ── 6. 工具搭救新形态 ──
p, r = mk_rescue()

harmony = ('<|channel|>commentary to=functions.agnes_image_gen <|constrain|>json\n'
           '{"prompt":"Anime illustration","reference_images":["selfie"],"size":"2K","ratio":"3:4","count":1}\n'
           '<|channel|>commentary to=functions.qzone_publish <|constrain|>json\n'
           '{"text":"平安夜 有人许愿"}')
resp = Resp(harmony)
ok = r.translate(resp)
calls = {c["function"]["name"]: json.loads(c["function"]["arguments"]) for c in resp.tool_calls}
check("Harmony 多调用搭救", ok and set(calls) == {"agnes_image_gen", "qzone_publish"}, calls)
check("Harmony 参数正确", calls["agnes_image_gen"]["count"] == 1 and calls["qzone_publish"]["text"].startswith("平安夜"), calls)
check("Harmony 控制块已剪", "<|channel|>" not in resp.text_response, repr(resp.text_response))

fig2 = ('萧洋发了张图，说头发好眼熟，我先看看这张图再说，可能值得接一句。\n\n'
        '<read_media">\n<media_ids" string="false">["i48531d96"]</media_ids>')
resp = Resp(fig2)
ok = r.translate(resp)
args = json.loads(resp.tool_calls[0]["function"]["arguments"]) if resp.tool_calls else {}
check("残引号 XML 搭救", ok and resp.tool_calls[0]["function"]["name"] == "read_media"
      and args == {"media_ids": ["i48531d96"]}, (ok, args))
check("残引号 XML 块已剪、思考保留", "read_media" not in resp.text_response and "萧洋发了张图" in resp.text_response,
      repr(resp.text_response))

fig3 = '周武（夫君）发了张图，先读一下再决定怎么回\n\n<read_media">\n<media_ids>["iaac14343"]</media_ids>'
resp = Resp(fig3)
ok = r.translate(resp)
check("缺外层闭合搭救", ok and json.loads(resp.tool_calls[0]["function"]["arguments"]) == {"media_ids": ["iaac14343"]},
      resp.tool_calls)

# 误伤保护
not_rescue = {
    "行内讲解": '你可以这样写：<read_media"> <media_ids>["i48531d96"]</media_ids>',
    "行内代码": '你可以这样写：`<read_media"> <media_ids>["i48531d96"]</media_ids>`',
    "围栏": '<msg><text>看</text></msg>\n```\n<read_media">\n<media_ids>["i48531d96"]</media_ids>\n```',
    "未闭合围栏": '<msg><text>看</text></msg>\n```\n<read_media">\n<media_ids>["i48531d96"]</media_ids>',
    "msg 内": '<msg><text>示例 <read_media"> <media_ids>["i48531d96"]</media_ids></text></msg>',
    "未知工具": '<msg><text>看</text></msg>\n<unknown_tool">\n<x>1</x>',
    "缺 required": '<msg><text>看</text></msg>\n<read_media">\n<media_ids></media_ids>',
}
for label, text in not_rescue.items():
    resp = Resp(text)
    ok = r.translate(resp)
    check(f"不误伤：{label}", ok is False and not resp.tool_calls, (ok, resp.text_response[:80]))

# 转义工具块 & functions. 前缀
resp = Resp('<msg><text>好</text></msg>\n&lt;ops_config&gt;&lt;domain&gt;plugin&lt;/domain&gt;'
            '&lt;target&gt;j&lt;/target&gt;&lt;patch&gt;{"a":1}&lt;/patch&gt;&lt;/ops_config&gt;')
check("转义 XML 工具块搭救", r.translate(resp) is True and resp.tool_calls[0]["function"]["name"] == "ops_config",
      resp.tool_calls)
resp = Resp('<msg><text>好</text></msg>\n<functions.ops_config><domain>plugin</domain>'
            '<target>j</target><patch>{"a":1}</patch></functions.ops_config>')
check("functions. 前缀搭救", r.translate(resp) is True and resp.tool_calls[0]["function"]["name"] == "ops_config",
      resp.tool_calls)

resp = Resp('想一想\n\n<read_media">\n<media_ids" string="false">["i48531d96"]</media_ids" string="false">')
ok = r.translate(resp)
check("闭合标签带属性也能搭救", ok and json.loads(resp.tool_calls[0]["function"]["arguments"]) == {"media_ids": ["i48531d96"]},
      resp.tool_calls)

# 已有真调用：不注入、只剥残片
resp = Resp('&lt;/invoke&gt;\n<read_media">\n<media_ids>["i48531d96"]</media_ids>',
            tool_calls=[{"id": "real", "type": "function", "function": {"name": "real_tool", "arguments": "{}"}}])
ok = r.translate(resp)
check("已有真调用不注入", ok is False and len(resp.tool_calls) == 1, resp.tool_calls)

# 请求级闸门
check("无工具请求不搭救", rescue_mod._request_has_tools(types.SimpleNamespace(tools=None, tool_set=FakeToolSet([]))) is False)
check("有工具请求可搭救", rescue_mod._request_has_tools(types.SimpleNamespace(tools=[{"type": "function"}], tool_set=None)) is True)

# ── 6b. 更多搭救边界与误伤 ──
p2, r2 = mk_rescue()
resp = Resp('<msg><text>看</text></msg>\n<read_media">')
check("缺参数不搭救", r2.translate(resp) is False, resp.tool_calls)
resp = Resp('<msg><text>看</text></msg>\n<unknown_tool">\n<x>1</x>')
check("未知工具不搭救", r2.translate(resp) is False, resp.tool_calls)
resp = Resp('<|channel|>analysis<|message|>我先想想<|end|>')
check("analysis 频道不搭救", r2.translate(resp) is False, resp.tool_calls)
resp = Resp('<|channel|>commentary to=functions.read_media <|constrain|>json\n{"wrong":1}')
ok = r2.translate(resp)
check("Harmony 参数不合不注入", ok is False, resp.tool_calls)
check("Harmony 参数不合仍剪已知工具块", "read_media" not in resp.text_response, repr(resp.text_response))
resp = Resp('想一想\n\n<read_media">\n<media_ids>["i48531d96"]</media_ids>\n\n<read_media">\n<media_ids>["iaac14343"]</media_ids>')
ok = r2.translate(resp)
check("多个松散块都搭救", ok and len(resp.tool_calls) == 2, resp.tool_calls)
check("多个松散块剪净", "read_media" not in resp.text_response, repr(resp.text_response))

# fix_missing_msg=true 也不把工具语法包成消息（依赖已注册工具名识别）
ctx3 = types.SimpleNamespace(tool_mgr=types.SimpleNamespace(tool_set=FakeToolSet(TOOLS)))
p3 = plugin({"fix_missing_msg": True}, ctx=ctx3)
p3._registered_msg_tags = {"text", "at", "record"}
p3._registered_root_tags = set()
out = p3.fix_xml('<read_media">\n<media_ids>["i48531d96"]</media_ids>')
check("开启补msg也不包工具语法", "<msg" not in out, repr(out))

# strip_reasoning_block=true 仍是显式旧行为（包裸文本）
p4 = plugin({"strip_reasoning_block": True})
p4._registered_msg_tags = {"text", "at", "record"}
out = p4.fix_xml("开场白<msg><text>hi</text></msg>")
check("开启杂散处理仍包开场白", "<msg><text>开场白</text></msg>" in out, repr(out))

# root 标签即使 handle_stray=true 也不被包进 msg
p5 = plugin({"strip_reasoning_block": True})
p5._registered_msg_tags = {"text"}
p5._registered_root_tags = {"ignore"}
out = p5.fix_xml("<msg><text>A</text></msg>\n<ignore>all</ignore>")
check("root 标签留在 root（stray=True）", "<msg><ignore>" not in out and "<ignore>all</ignore>" in out, repr(out))

# 无命中清理：普通正文含 &gt; 不触发 ET
p6 = plugin()
p6._registered_msg_tags = {"text"}
block = "<msg><text>a &gt; b</text></msg>"
check("普通实体不触发 debris parse", p6._clean_orphan_debris_blocks([block]) == [block], repr(block))

# ── 6b2. drop / reasoning 只处置裸文字，绝不误删标签块（含伪思考/自定义标签）──
BLOCK_SEGMENTS = [
    ("reasoning 块 + 散文字", "<reasoning>想想</reasoning>顺便说一句", "<reasoning>想想</reasoning>"),
    ("自定义块 + 散文字", "<my_plugin>秘密</my_plugin>顺便说一句", "<my_plugin>秘密</my_plugin>"),
    ("自闭合功能标签 + 散文字", '<record url="a.silk"/>插话', '<record url="a.silk"/>'),
    ("已注册 root + 散文字", "<ignore>all|duration:60</ignore>插话", "<ignore>all|duration:60</ignore>"),
]
for policy in ("drop", "reasoning"):
    pp = plugin({"stray_text_policy": policy})
    pp._registered_msg_tags = {"text", "record"}
    pp._registered_root_tags = {"ignore"}
    for label, raw, must_keep in BLOCK_SEGMENTS:
        out = pp.fix_xml(raw)
        check(f"{policy} 保留标签块：{label}", must_keep in out and "顺便说一句" not in out and "插话" not in out,
              repr(out))
        check(f"{policy} 保留标签块仍可解析：{label}", parseable(out), repr(out))
    # msg 之间夹 reasoning + 散文字：两条 msg 与 reasoning 都留，只去散文字
    mixed = "<msg><text>A</text></msg><reasoning>想</reasoning>插话<msg><text>B</text></msg>"
    out = pp.fix_xml(mixed)
    check(f"{policy} 夹心段不丢 msg 与 reasoning",
          "<text>A</text>" in out and "<text>B</text>" in out and "<reasoning>想</reasoning>" in out
          and "插话" not in out, repr(out))

# reasoning 策略下标签块不应进 meta（只有裸文字进）
pp = plugin({"stray_text_policy": "reasoning"})
pp._registered_msg_tags = {"text"}
_fixed, _meta = pp.fix_xml_with_meta("<reasoning>想想</reasoning>顺便说一句")
check("reasoning meta 只含裸文字", _meta == ["顺便说一句"], repr(_meta))

# ── 6b3. 工具语法判定必须带尖括号；keep 不可解析混排段只转义裸文字 ──
p_txt = plugin({"fix_missing_msg": True})
p_txt._registered_msg_tags = {"text"}
out = p_txt.fix_xml("我们在讨论 tool_calls 和 DSML 的区别")
check("正文提及 tool_calls/DSML 仍正常补包（不误判工具语法）",
      "<msg><text>我们在讨论 tool_calls 和 DSML 的区别</text></msg>" in out, repr(out))
p_txt2 = plugin()
p_txt2._registered_msg_tags = {"text"}
check("正文提及 tool_calls 在默认 keep 下逐字节不变",
      p_txt2.fix_xml("我们在讨论 tool_calls 和 DSML 的区别") == "我们在讨论 tool_calls 和 DSML 的区别")

out = p_txt2.fix_xml('<reasoning>想</reasoning><read_media">\n<media_ids>["i48531d96"]</media_ids>')
check("keep 不可解析混排段保留 reasoning 标签块",
      "<reasoning>想</reasoning>" in out and parseable(out), repr(out))
check("keep 混排段转义畸形裸文字", "&lt;read_media" in out, repr(out))
out_d = plugin({"stray_text_policy": "drop"}).fix_xml(
    '<reasoning>想</reasoning><read_media">\n<media_ids>["i48531d96"]</media_ids>')
check("drop 不可解析混排段保留 reasoning 标签块", "<reasoning>想</reasoning>" in out_d, repr(out_d))

# ── 6c. 不得触发框架自带的「XML 修复 LLM」（builtin kira-ai on_llm_response）──
# 复刻 core/plugin/builtin_plugins/kira-ai/main.py 的触发判据：
#   仅当 ET.fromstring(f"<root>{text}</root>") 抛 ParseError 时才会调 fast LLM 重写。
def would_trigger_builtin_repair(text):
    if not text:
        return False
    try:
        ET.fromstring("<root>" + text + "</root>")
        return False
    except ET.ParseError:
        return True

BUILTIN_CASES = {
    "图4 纯内心戏": '记忆里"三人小群"标在6dphcd。得先坐实皓皓说的小群是哪个。',
    "图5 安全拒绝": '抱歉，这个角色设定我不继续演了。这些我没法扮演或生成。',
    "图2 残引号": '萧洋发了张图\n\n<read_media">\n<media_ids" string="false">["i48531d96"]</media_ids>',
    "图3 缺闭合": '周武发了张图\n\n<read_media">\n<media_ids>["iaac14343"]</media_ids>',
    "图1 Harmony": '<|channel|>commentary to=functions.qzone_publish <|constrain|>json {"text":"x"}',
    "未闭合 reasoning": '<reasoning>我在想要不要回',
    "裸文本带裸 &": 'A & B 还有 <3 这种',
}
p_b = plugin()
p_b._registered_msg_tags = {"text", "at", "record"}
p_b._registered_root_tags = {"ignore"}
for label, raw in BUILTIN_CASES.items():
    out = p_b.fix_xml(raw)
    check(f"不触发框架内置修复LLM：{label}", not would_trigger_builtin_repair(out), repr(out[:70]))
# 图2/3/1/未闭合 reasoning 的原文本来就会触发内置修复 ⇒ 我们的处理确实消除了触发条件
for label in ("图2 残引号", "图3 缺闭合", "图1 Harmony", "未闭合 reasoning"):
    check(f"原文本会触发内置修复（对照）：{label}",
          would_trigger_builtin_repair(BUILTIN_CASES[label]), repr(BUILTIN_CASES[label][:60]))

# ── 6c2. 二轮硬审计修复：不可解析兜底 / 引号内 /> / keep 不凭空新增消息 ──
P0_CASES = [
    ("strip 下纯残片", {"strip_reasoning_block": True},
     '</reasoning><record url="a"/><at user_id="1"/>'),
    ("strip 下 msg 残片", {"strip_reasoning_block": True}, '</msg><at user_id="1"/>'),
    ("fixmsg 下 text 残片", {"fix_missing_msg": True}, '</text> <at user_id="1"/>'),
    ("strip 下控制字符+自闭合", {"strip_reasoning_block": True}, "\x03\n<record url=\"a\"/>"),
]
for label, cfg, raw in P0_CASES:
    pr = plugin(cfg)
    pr._registered_msg_tags = {"text", "at", "record"}
    pr._registered_root_tags = {"ignore"}
    out = pr.fix_xml(raw)
    check(f"兜底不返回未转义原段：{label}", parseable(out), repr(out))
    check(f"兜底不凭空造消息：{label}", "<msg" not in out, repr(out))

pq = plugin()
pq._registered_msg_tags = {"text", "at", "record"}
pq._registered_root_tags = {"ignore"}
raw_q = '<msg><text>x</text></msg>\n<record url="a/>b"/>\nA & B'
out_q = pq.fix_xml(raw_q)
check("引号内的 /> 不被当成自闭合（内容不丢）",
      'url="a/>b"' in out_q and "A &amp; B" in out_q and parseable(out_q), repr(out_q))
raw_q2 = '前言\n<record x="1">a</record<msg><text>真</text></msg>'
out_q2 = pq.fix_xml(raw_q2)
check("keep 默认不因混排残片凭空新增消息", out_q2.count("<msg") == 0 or "真" in out_q2, repr(out_q2))
check("keep 默认残片段不产生新 msg", "<msg><text>a" not in out_q2 and parseable(out_q2), repr(out_q2))

# ── 6c3. 单块识别必须整段 + 透传前必须可解析 ──
ps = plugin()
ps._registered_msg_tags = {"text", "at", "record"}
ps._registered_root_tags = {"ignore"}
check("多块混排不再被误判为单个标签块",
      ps._stray_block_tag("<ignore>i</ignore></text><ignore>i</ignore>") is None,
      ps._stray_block_tag("<ignore>i</ignore></text><ignore>i</ignore>"))
check("真单块仍被识别", ps._stray_block_tag("<ignore>i</ignore>") == "ignore")
check("真自闭合单块仍被识别", ps._stray_block_tag('<record url="a"/>') == "record")
for raw in ("<ignore>i</ignore></text><ignore>i</ignore>",
            "<text></reasoning></text>",
            '<text><media_ids>["i1"]</media_ids><x</text><msg/>',
            "<msg/><msg/><at>1</at></x><at>1</at>",
            "<ignore>i</ignore><<!--c--><at>1</at>&lt;/use&gt;"):
    out = ps.fix_xml(raw)
    check(f"病态混排输出可解析：{raw[:26]!r}", parseable(out), repr(out))
for cfg in ({"fix_missing_msg": True}, {"strip_reasoning_block": True},
            {"stray_text_policy": "drop"}, {"fallback_strip_tags": False}):
    px = plugin(cfg)
    px._registered_msg_tags = {"text", "at", "record"}
    px._registered_root_tags = {"ignore"}
    for raw in ("<ignore>i</ignore></text><ignore>i</ignore>",
                '<text><media_ids>["i1"]</media_ids><x</text><msg/>',
                '<read_media">\n<media_ids>["i1"]</media_ids></x>'):
        o = px.fix_xml(raw)
        check(f"配置 {list(cfg)} 病态输入可解析", parseable(o), repr(o[:70]))

# ── 6c4. 二轮实机审计修复：subagent stub / 请求级工具闸门 / 域名清空 / noop ──
STUB_RAW = '任务结果：共 3 项\n- a < b\n- JSON {"k": "v"} & 其他'


class _StubEvent:
    sid = "qq:gm:1"
    is_subagent_stub = True
    extra = {}

class _RealEvent:
    sid = "qq:gm:1"
    extra = {}

async def _stub_probe():
    pz = plugin()
    pz._registered_msg_tags = {"text"}
    r1 = types.SimpleNamespace(text_response=STUB_RAW, tool_calls=[], reasoning_content="")
    await pz.on_llm_response(_StubEvent(), r1)
    r2 = types.SimpleNamespace(text_response=STUB_RAW, tool_calls=[], reasoning_content="")
    await pz.on_llm_response(_RealEvent(), r2)
    return r1.text_response, r2.text_response

STUB_RAW = '任务结果：共 3 项\n- a < b\n- JSON {"k": "v"} & 其他'
stub_text, real_text = asyncio.run(_stub_probe())
check("subagent stub 事件逐字节不改写", stub_text == STUB_RAW, repr(stub_text[:70]))
check("普通事件仍做结构保护", parseable(real_text), repr(real_text[:70]))

# 请求级工具闸门：全局有 read_media，但本次请求没给这个工具 ⇒ 不搭救
pr, _r2 = mk_rescue()
pr._registered_msg_tags = {"text"}
pr._registered_root_tags = set()
loose = '我看下\n\n<read_media">\n<media_ids>["i48531d96"]</media_ids>'
resp_other = types.SimpleNamespace(text_response=loose, tool_calls=[], reasoning_content="")
req_other = types.SimpleNamespace(tools=None, tool_set=FakeToolSet([
    FakeTool("qzone_publish", {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]})]))
check("请求未提供该工具时不搭救", _r2.translate(resp_other, req_other) is False
      and "read_media" in resp_other.text_response, resp_other.text_response[:80])
resp_same = types.SimpleNamespace(text_response=loose, tool_calls=[], reasoning_content="")
req_same = types.SimpleNamespace(tools=None, tool_set=pr.ctx.tool_mgr.tool_set)
check("请求提供了该工具时正常搭救", _r2.translate(resp_same, req_same) is True
      and bool(resp_same.tool_calls), resp_same.tool_calls)

# text_at_exclude_domains 显式清空被尊重（不再偷偷回退默认表）
pe = XmlTagFixerPlugin(None, {"enabled": True, "convert_text_at_to_tag": True,
                              "text_at_exclude_domains": []})
pe._registered_msg_tags = {"text"}
out_e = pe.fix_xml("<msg><text>联系 @123456.com 可以吗</text></msg>")
check("清空邮箱域名后 @数字.域名 也会转 at", "<at>123456</at>" in out_e, repr(out_e))
pd = XmlTagFixerPlugin(None, {"enabled": True, "convert_text_at_to_tag": True})
pd._registered_msg_tags = {"text"}
out_d = pd.fix_xml("<msg><text>联系 @123456.com 可以吗</text></msg>")
check("默认域名表仍保护邮箱", "<at>123456</at>" not in out_d, repr(out_d))

# 输入本身不可解析时不得走 noop 原样返回（strip 会吃掉 \x0b/\x0c 造成漏判）
pn = plugin()
pn._registered_msg_tags = {"text"}
for raw in ("\x0b散段", "散\x0c", "散\x03段"):
    o = pn.fix_xml(raw)
    check(f"非法控制字符不走 noop：{raw!r}", parseable(o), repr(o))

# ── 6c5. 请求级工具容器各种形态：schema 必须取得到（否则参数校验会被放宽）──
pr5, r5 = mk_rescue()
pr5._registered_msg_tags = {"text"}
pr5._registered_root_tags = set()
loose5 = '先看图\n\n<read_media">\n<media_ids>["i48531d96"]</media_ids>'
# 形态 1：request.tools 是 OpenAI 工具 dict 列表（含 parameters）
tools_list = [{"type": "function", "function": {"name": "read_media", "description": "d",
              "parameters": {"type": "object", "properties": {"media_ids": {"type": "array"}},
                             "required": ["media_ids"]}}}]
resp1 = types.SimpleNamespace(text_response=loose5, tool_calls=[], reasoning_content="")
ok1 = r5.translate(resp1, types.SimpleNamespace(tools=tools_list, tool_set=None))
check("tools dict 列表形态：schema 生效并搭救", ok1 and json.loads(resp1.tool_calls[0]["function"]["arguments"]) == {"media_ids": ["i48531d96"]}, resp1.tool_calls)
# 形态 2：同形态但缺 required ⇒ 必须拒绝注入（证明 schema 真的被读到）
bad5 = '先看图\n\n<read_media">\n<media_ids></media_ids>'
resp2 = types.SimpleNamespace(text_response=bad5, tool_calls=[], reasoning_content="")
ok2 = r5.translate(resp2, types.SimpleNamespace(tools=tools_list, tool_set=None))
check("tools dict 列表形态：缺 required 不注入", ok2 is False and not resp2.tool_calls, resp2.tool_calls)
# 形态 3：dict 形态 tool_set {"name": tool}
class _T5:
    def __init__(self, n, sch): self.name = n; self._s = sch
    def get_schema(self): return {"name": self.name, "parameters": self._s}
dict_ts = types.SimpleNamespace(tools={"read_media": _T5("read_media", {"type": "object", "properties": {"media_ids": {"type": "array"}}, "required": ["media_ids"]})},
                                __contains__=lambda self, n: n in self.tools)
resp3 = types.SimpleNamespace(text_response=loose5, tool_calls=[], reasoning_content="")
ok3 = r5.translate(resp3, types.SimpleNamespace(tools=None, tool_set=dict_ts))
check("dict 工具容器形态：正常搭救", ok3 and bool(resp3.tool_calls), resp3.tool_calls)
# 形态 4：ToolSet（真实框架形态）
class _TS5:
    def __init__(self, tools): self.tools = tools
    def __contains__(self, n): return any(getattr(t, "name", None) == n for t in self.tools)
    def get(self, n):
        for t in self.tools:
            if getattr(t, "name", None) == n: return t
resp4 = types.SimpleNamespace(text_response=loose5, tool_calls=[], reasoning_content="")
ok4 = r5.translate(resp4, types.SimpleNamespace(tools=None, tool_set=_TS5([_T5("read_media", {"type": "object", "properties": {"media_ids": {"type": "array"}}, "required": ["media_ids"]})])))
check("ToolSet 形态：正常搭救", ok4 and bool(resp4.tool_calls), resp4.tool_calls)
resp5 = types.SimpleNamespace(text_response=bad5, tool_calls=[], reasoning_content="")
ok5 = r5.translate(resp5, types.SimpleNamespace(tools=None, tool_set=_TS5([_T5("read_media", {"type": "object", "properties": {"media_ids": {"type": "array"}}, "required": ["media_ids"]})])))
check("ToolSet 形态：缺 required 不注入", ok5 is False and not resp5.tool_calls, resp5.tool_calls)
check("_req_tools 用完即还原", r5._req_tools is None, r5._req_tools)

# ── 6c6. 三轮审计修复：root 块含裸 & 不降级 / 跨消息 [xxx] 合并 / 无命中不跳合并 ──
p6 = plugin()
p6._registered_msg_tags = {"text", "at", "record"}
p6._registered_root_tags = {"ignore", "wake_extend"}
raw6 = '<ignore>内心&</ignore>\n带 [3p] 标记[/3p] 的文字'
out6 = p6.fix_xml(raw6)
check("root 标签块含裸 & 仍留 root（不降级进 msg）",
      "<ignore>内心&amp;</ignore>" in out6 and "<msg><ignore" not in out6, repr(out6))
check("root 含裸 & 的输出可解析", parseable(out6), repr(out6))

p6b = plugin({"fix_missing_msg": True})
p6b._registered_msg_tags = {"text"}
p6b._registered_root_tags = {"ignore"}
out6b = p6b.fix_xml("<text>忘包文字</text>\n<ignore>内心&</ignore>")
check("fixmsg 下 root 含裸 & 仍留 root", "<ignore>内心&amp;</ignore>" in out6b and "<msg><ignore" not in out6b, repr(out6b))

# 跨消息 [xxx] 合并：两端都是良构 <msg> 时也不得被字节保真捷径跳过
raw6c = '<msg><text>[3p]第一页</text></msg>\n<msg><text>第二页[/3p]</text></msg>'
out6c = p6.fix_xml(raw6c)
check("跨消息 [xxx] 在无命中时也会合并", out6c.count("<msg") == 1 and "第一页" in out6c and "第二页" in out6c, repr(out6c))

# ── 6c7. 四轮审计修复：默认路径 root 含裸 & 留 root；开口反斜杠标签还原 ──
p7 = plugin()
p7._registered_msg_tags = {"text", "at", "record"}
p7._registered_root_tags = {"ignore"}
out7 = p7.fix_xml("<ignore>内心&</ignore>")
check("默认路径 root 块含裸 & 仍留 root（转义后保留标签）", "<ignore>内心&amp;</ignore>" in out7, repr(out7))
check("默认路径 root 含裸 & 输出可解析", parseable(out7), repr(out7))

BS7 = chr(92)
out7b = p7.fix_xml("<" + BS7 + "msg><text>hi</text></msg>")
check("开口反斜杠 <\\msg> 在默认配置下还原", out7b.strip() == "<msg><text>hi</text></msg>", repr(out7b))
out7c = p7.fix_xml("<msg><text>A</text></msg><" + BS7 + "msg><text>B</text></msg>")
check("第二条消息的开口反斜杠也还原", out7c.count("<msg>") == 2, repr(out7c))
out7d = p7.fix_xml("<msg><text>讨论 <" + BS7 + "/msg> 的写法</text></msg>")
check("正文里讨论的反斜杠闭合仍按字面保留", BS7 + "/msg" in out7d, repr(out7d))

# ── 6c8. 官方 SubAgentEvent 形状事件也跳过（不改写子代理纯文本结论）──
class _SubEventShape:
    sid = "qq:gm:1"
    extra = {}
    agent_session = object()

async def _sub_skip_probe():
    pz = plugin()
    pz._registered_msg_tags = {"text"}
    r = types.SimpleNamespace(text_response='<msg><text>A & B</text></msg>', tool_calls=[], reasoning_content="")
    await pz.on_llm_response(_SubEventShape(), r)
    return r.text_response

check("SubAgentEvent 形状事件被跳过（正文原样）",
      asyncio.run(_sub_skip_probe()) == '<msg><text>A & B</text></msg>')

# ── 6c9. 开口反斜杠的边界判据（真打错才还原，正文讨论不还原）──
BS9 = chr(92)
p9 = plugin()
p9._registered_msg_tags = {"text"}
out9a = p9.fix_xml("<" + BS9 + "msg><text>hi</text></msg>")
check("开头开口反斜杠还原成真消息", out9a.strip() == "<msg><text>hi</text></msg>", repr(out9a))
out9b = p9.fix_xml("<msg><text>A</text></msg><" + BS9 + "msg><text>B</text></msg>")
check("紧跟 </msg> 后的开口反斜杠还原为第二条消息",
      out9b.count("<msg>") == 2 and "B" in out9b, repr(out9b))
out9c = p9.fix_xml("<msg><text>讨论 <" + BS9 + "/msg> 写法</text></msg>")
check("正文里的闭合反斜杠仍按字面保留", BS9 + "/msg" in out9c, repr(out9c))
out9d = p9.fix_xml("<msg><text>讨论 <" + BS9 + "msg> 写法</text></msg>")
check("正文里的开口反斜杠不新增消息", out9d.count("<msg>") == 1, repr(out9d))

# ── 6c10. 五轮审计修复：反斜杠位置判据（配置无关）/ CDATA 不被误转义 / agent_session=None ──
BS10 = chr(92)
for cfg10, tag10 in (({}, "默认"), ({"fix_missing_msg": True}, "补msg"), ({"strip_reasoning_block": True}, "处理散段")):
    p10 = plugin(cfg10)
    p10._registered_msg_tags = {"text"}
    p10._registered_root_tags = {"wake_extend", "ignore"}
    lit = p10.fix_xml("<msg><text>你说的 <" + BS10 + "/msg> 这个写法不对</text></msg>")
    check(f"{tag10}：正文讨论的闭合反斜杠不被错拆（配置无关）",
          BS10 + "/msg" in lit and lit.count("<msg>") == 1, repr(lit))
    lit2 = p10.fix_xml("<msg><text>使用 <" + BS10 + "msg> 标记</text></msg>")
    check(f"{tag10}：正文讨论的开口反斜杠不新增消息",
          lit2.count("<msg>") == 1 and "标记" in lit2, repr(lit2))
    fix1 = p10.fix_xml("<msg><text>你好<" + BS10 + "/msg>")
    check(f"{tag10}：未闭合消息里的反斜杠仍还原", BS10 + "/" not in fix1, repr(fix1))
    fix2 = p10.fix_xml("<msg><text>t</text><" + BS10 + "/msg>\n<msg><text>说</text></msg>")
    check(f"{tag10}：闭合后紧跟标签时还原为两条干净消息",
          BS10 + "/" not in fix2 and fix2.count("<msg>") == 2, repr(fix2))
    fix3 = p10.fix_xml("<" + BS10 + "msg><text>前</text></msg>\n<wake_extend>开")
    check(f"{tag10}：开口反斜杠 + root 尾巴也还原",
          fix3.count("<msg>") == 1 and "<wake_extend>" in fix3, repr(fix3))

# root 块里的 CDATA / 注释 / PI 不得被误转义（本来就合法 ⇒ 逐字节原样）
p11 = plugin()
p11._registered_msg_tags = {"text"}
p11._registered_root_tags = {"ignore"}
for raw11 in ('<ignore><![CDATA[内心戏 & 独白]]></ignore>',
              '<ignore><!-- c<d -->说明</ignore>',
              '<ignore><?pi a&b?>x</ignore>'):
    o11 = p11.fix_xml(raw11)
    check(f"合法 root 块逐字节保真：{raw11[:26]!r}", o11 == raw11, repr(o11))

# agent_session=None 的事件不应被当成子代理事件跳过
class _NullSessionEvent:
    sid = "qq:gm:1"
    extra = {}
    agent_session = None

async def _null_probe():
    pz = plugin()
    pz._registered_msg_tags = {"text"}
    r = types.SimpleNamespace(text_response="<msg><text>a&b</text></msg>", tool_calls=[], reasoning_content="")
    await pz.on_llm_response(_NullSessionEvent(), r)
    return r.text_response

check("agent_session=None 的主事件仍正常修复", "&amp;" in asyncio.run(_null_probe()), asyncio.run(_null_probe()))

# ── 6c11. 请求级 tag_set 活引用（晚于本插件注册的动态标签不再被误判）──
class _FakeTag:
    def __init__(self, name, parent): self.name, self.parent = name, parent

class _FakeTagSet:
    def __init__(self, tags, roots): self._t, self._r = tags, roots
    def get(self, name):
        for t in self._t + self._r:
            if t.name == name: return t
    def get_root(self, name):
        for t in self._r:
            if t.name == name: return t

pl = plugin({"fix_missing_msg": True})
pl._registered_msg_tags = {"text"}
pl._registered_root_tags = set()
raw11 = "<msg><text>hi</text></msg>\n<play_abc>ok</play_abc>"
pl._live_tag_set = None
check("无活引用时动态 root 标签走未注册透传（不新增消息）",
      pl.fix_xml(raw11) == raw11, repr(pl.fix_xml(raw11)))
pl._live_tag_set = _FakeTagSet([_FakeTag("text", "msg")], [_FakeTag("play_abc", None)])
check("有活引用时动态 root 标签被识别为 root", pl._is_root_tag("play_abc") is True)
check("动态 root 标签在 fix_missing_msg=true 下仍留 root",
      pl.fix_xml(raw11) == raw11 and "<msg><play_abc>" not in pl.fix_xml(raw11), repr(pl.fix_xml(raw11)))
check("msg 级动态标签也能被识别",
      _FakeTagSet([_FakeTag("dyn", "msg")], []).get("dyn") is not None
      and (setattr(pl, "_live_tag_set", _FakeTagSet([_FakeTag("dyn", "msg")], [])),
           pl._is_msg_tag("dyn"))[1] is True)
pl._live_tag_set = None

# ── 6d. 硬审计修复项回归 ──
# D1 开启补 msg / 处理散段时，多块散段里的 root 标签仍留在 root
for cfg in ({"fix_missing_msg": True}, {"strip_reasoning_block": True}):
    pr = plugin(cfg)
    pr._registered_msg_tags = {"text", "record"}
    pr._registered_root_tags = {"ignore", "wake_extend"}
    tag = "fixmsg" if cfg.get("fix_missing_msg") else "stray"
    out = pr.fix_xml("<text>忘包文字</text>\n<ignore>user:1|duration:60</ignore>")
    check(f"{tag}：末尾散段 root 标签留 root",
          "<ignore>user:1|duration:60</ignore>" in out and "<msg><ignore" not in out, repr(out))
    check(f"{tag}：散文字已包消息", "<msg><text>忘包文字</text></msg>" in out, repr(out))
    out = pr.fix_xml("<msg>正文</msg>\n<ignore>a</ignore>\n<text>忘包</text>")
    check(f"{tag}：夹在中间的 root 标签留 root",
          out.count("<ignore>a</ignore>") == 1 and "<msg><ignore" not in out, repr(out))
    out = pr.fix_xml("前缀<ignore>x</ignore>尾巴")
    check(f"{tag}：混排段 root 留 root 且文字包消息",
          "<ignore>x</ignore>" in out and "<msg><text>前缀</text></msg>" in out, repr(out))
    out = pr.fix_xml("<ignore>a</ignore>\n<msg><text>B</text></msg>")
    check(f"{tag}：非末尾散段 root 仍保留", "<ignore>a</ignore>" in out, repr(out))

# D2 keep 下含非法控制字符的裸文本也保持整段可解析（P1：原样返回会拖垮整轮）
pc = plugin()
pc._registered_msg_tags = {"text"}
check("keep 控制字符裸文本：输出可解析", parseable(pc.fix_xml("abc\x03def")), repr(pc.fix_xml("abc\x03def")))
check("keep 控制字符裸文本：正文保留", "abc" in pc.fix_xml("abc\x03def") and "def" in pc.fix_xml("abc\x03def"))
mixed_ctl = "abc\x03def <reasoning>想</reasoning>"
out_ctl = pc.fix_xml(mixed_ctl)
check("keep 控制字符 + 标签块：可解析且标签保留",
      parseable(out_ctl) and "<reasoning>想</reasoning>" in out_ctl, repr(out_ctl))

# D3 裸 [xxx] 标记文本：由 merge_marker_span_msgs 单独控制（默认开仍补包，可关）
pm = plugin()
pm._registered_msg_tags = {"text"}
mk_out = pm.fix_xml("[3p]转发内容[/3p]")
check("默认（merge_marker_span_msgs=开）裸 [xxx] 照旧补包",
      "<msg" in mk_out and "[3p]" in mk_out, repr(mk_out))
pm_off = plugin({"merge_marker_span_msgs": False})
pm_off._registered_msg_tags = {"text"}
check("关闭 merge_marker_span_msgs 后裸 [xxx] 不包",
      "<msg" not in pm_off.fix_xml("[3p]转发内容[/3p]"), repr(pm_off.fix_xml("[3p]转发内容[/3p]")))
# D4 1.7.0 迁移同步到 PluginManager 内存缓存（否则 WebUI 保存会回滚迁移）
class _FakeMgr:
    def __init__(self, cfg): self.plugin_configs = {"xml_tag_fixer": dict(cfg)}
mgr = _FakeMgr({"enabled": True, "fix_missing_msg": True, "tool_tag_rescue": False})
ctx_mgr = types.SimpleNamespace(plugin_mgr=mgr)
import tempfile as _tf
d_mig = _tf.mkdtemp(prefix="xmlfix_sync_")
mig_path = os.path.join(d_mig, "xml_tag_fixer.json")
json.dump({"enabled": True, "fix_missing_msg": True, "tool_tag_rescue": False}, open(mig_path, "w", encoding="utf-8"))
pmig = XmlTagFixerPlugin(ctx_mgr, {"enabled": True, "fix_missing_msg": True, "tool_tag_rescue": False})
pmig._resolve_config_path = staticmethod(lambda: pathlib.Path(mig_path)).__get__(pmig, type(pmig))
pmig._run_config_migration()
cache_cfg = mgr.plugin_configs["xml_tag_fixer"]
check("迁移同步 plugin_configs：fix_missing_msg=false", cache_cfg.get("fix_missing_msg") is False, cache_cfg)
check("迁移同步 plugin_configs：tool_tag_rescue=true", cache_cfg.get("tool_tag_rescue") is True, cache_cfg)
check("迁移同步 plugin_configs：marker 已写入", cache_cfg.get("_migrated_v170_defaults") == "1.7.0", cache_cfg)
check("迁移同步实例字段", pmig.fix_missing_msg is False and pmig.tool_tag_rescue is True)

# D5 _wrapped_clients 用弱引用：被包装客户端可被 GC（不再累积旧 client）
import gc as _gc
pr_res = plugin()
pr_res._registered_msg_tags = {"text"}
pr_res.tool_tag_rescue = True
from _xmlfix_v170_test.tool_rescue import ToolRescue as _TR
_pr_tr = _TR(pr_res)
class _C:
    async def chat(self, req, **kw): return None
_c = _C()
_pr_tr._wrap_client(_c)
_wr = weakref.ref(_c)
del _c
_gc.collect()
check("被包装客户端可被 GC（弱引用记录）", _wr() is None, _wr())
_pr_tr._wrapped_clients.clear()

# ── 7. 无命中字节保真 ──
for raw in ("<msg><text>你好</text></msg>",
            "<msg><text>a > b</text></msg>",
            "<msg><text>x</text></msg><msg><text>y</text></msg>",
            "<msg/>",
            "<msg><text>a&#x4f60;b</text></msg>"):
    out = plugin().fix_xml(raw)
    check(f"无命中字节保真：{raw[:20]!r}", out == raw, repr(out))

# ── 8. acc 缓存代理补挂（假 acc 实例）──
class FakeAcc:
    def __init__(self):
        self._proxy_cache = {}
        self._make_engine = self._orig_make_engine
    def _orig_make_engine(self, request=None):
        return types.SimpleNamespace()

class FakeProxy:
    def __init__(self, factory): self._engine_factory = factory

acc = FakeAcc()
acc._proxy_cache["p"] = FakeProxy(acc._make_engine)
ctx = types.SimpleNamespace(get_plugin_inst=lambda pid: acc if pid == "kira_accelerator" else None,
                            tool_mgr=types.SimpleNamespace(tool_set=FakeToolSet([])))
p_acc = plugin(ctx=ctx)
p_acc._try_attach_acc()
check("acc 缓存代理补挂本插件层",
      getattr(acc._proxy_cache["p"]._engine_factory, "_xtf_acc_owner", None) is p_acc,
      acc._proxy_cache["p"]._engine_factory)

print("=" * 72)
print(f"断言：通过 {PASS}，失败 {len(FAIL)}")
for n in FAIL:
    print("  -", n)
sys.exit(1 if FAIL else 0)
