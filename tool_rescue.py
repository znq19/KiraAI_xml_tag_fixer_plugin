"""工具调用搭救（tool-call rescue）：把模型写在输出文本里的工具调用翻译成框架原生 tool_calls。

背景：DeepSeek V4 系等模型在「XML 输出契约 + 原生工具通道」混合提示下，
会把工具调用写成文本 —— 自造 XML 标签（<ops_config>…）或漏出内部 DSML 标记
（<｜DSML｜invoke> 及其退化形态）。框架 parse_xml 对未知顶层标签静默丢弃 ⇒
调用永远不会发生，模型也收不到失败信号，于是反复重犯。

本模块在**响应边界**（模型客户端 chat 返回处、框架锁存 has_tool_calls 之前）
把这类文本调用翻译成标准 tool_calls 注入响应：之后的执行、结果回灌、
多步续跑、消息历史全部走框架原生路径（模型完全无感）。

接管方式（与 acc 同一套纪律）：
- 包装 `ProviderManager.get_model_client`（两代框架签名一致），在返回的每个
  模型客户端实例上包一层 `chat`（与框架自己的 `_guard_model_call` 同款手法）。
- 签名一律透传（*args/**kwargs），幂等标记，卸载只在「当前实现是我们装的」时还原。

1.7.0：统一由 `tool_tag_rescue` 一个总开关控制所有形态（DSML / XML 工具标签 /
残引号·缺闭合 XML / Harmony 频道 / 转义形态）。

不误伤原则（每条都有测试）：
- 请求真的带工具才翻译；已注册输出标签（含插件自定义根标签）永不碰；
- `<msg>` 内、代码围栏（含未闭合）、行内代码内的内容永不碰；
- 新增的松散形态（残引号/缺闭合）只认行首候选 + 闭合参数 + schema 通过；
- 本轮已有真实 tool_calls 时只剥泄漏残片、绝不重复执行（防双执行）；
- 参数按工具 JSON schema 校验+类型归一，不合法不执行；
- 同轮同 (工具+参数) 幂等去重；只剪被救块，周围文本原样保留。
"""
from __future__ import annotations

import contextvars
import json
import re
import uuid
import weakref
from typing import Any, Optional

from core.plugin import logger

# ── DSML 形态（DeepSeek 内部工具标记；上游 vllm#48931/#51914 实锤会漏成文本）────
# 管符变体：ASCII | 与全角 ｜ 可混用且可重复（退化形态常见双管 ｜｜）
_P = r"[|｜]+"
_DSML_ANY = re.compile(rf"</?{_P}DSML{_P}", re.I)
# 标准 invoke：<｜DSML｜invoke name="X">…</｜DSML｜invoke>（闭合符可退化）
_DSML_INVOKE = re.compile(
    rf"<(?:{_P}DSML{_P})?invoke\s+name=\"([^\"]+)\"[^>]*>(.*?)(?:</(?:{_P}DSML{_P}\s*)?invoke\s*>|</(?:{_P}DSML{_P}\s*)?calls\s*>|$)",
    re.S)
# 参数：<｜DSML｜parameter name="k">v</…> 或退化裸 <parameter name="k">v</…>
_DSML_PARAM = re.compile(
    rf"<(?:{_P}DSML{_P})?parameter\s+name=\"([^\"]+)\"[^>]*?>(.*?)(?:</(?:{_P}DSML{_P}\s*)?parameter\s*>|</{_P}DSML{_P}\s*invoke|</{_P}DSML{_P}\s*calls|$)",
    re.S)
# 退化 invoke 头：<exec"> / <exec> / <exec >（名字粘连、可带残引号）
_DEGEN_HEAD = re.compile(r"<([a-zA-Z_][\w-]*)[\"']?\s*>")

# ── 纯 XML 化调用：<toolname>…</toolname>（顶层、msg 外）──────────────────────
# <tool …>inner</tool> 或自闭合 <tool …/>：属性与内层都可能是参数载体
_XML_TOOL = re.compile(
    r"<(?P<name>[a-zA-Z_]\w*)(?P<attrs>(?:\s+[\w-]+(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'))?)*)\s*(?:/>|>(?P<inner>.*?)</(?P=name)>)",
    re.S)
_XML_PARAM = re.compile(r"<([a-zA-Z_]\w*)>(.*?)</\1>", re.S)
# 属性参数：name="value" 或 name='value'（值经 unescape + JSON 归一）
_XML_ATTR = re.compile(r"""([a-zA-Z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")

# ── 1.7.0 新增：Harmony 频道 / 残引号·缺闭合 XML 工具调用 ────────────────────
# gpt-oss 等模型的文本态频道：<|channel|>commentary to=functions.NAME <|constrain|>json {...}
_HARMONY_CHANNEL = re.compile(
    r"<\|channel\|>\s*([A-Za-z_]+)(?:\s+to=functions\.([A-Za-z_][\w.-]*))?")
_HARMONY_TAIL_TOKENS = re.compile(r"\s*(?:<\|(?:call|return|end)\|>)+")
# 行首候选头（松散形态专用：残引号 / 缺外层闭合 / functions. 前缀）
_LOOSE_TOOL_HEAD = re.compile(
    r"(?m)^[ \t]*<(?P<name>(?:functions\.)?[A-Za-z_][\w.-]*)(?P<q>[\"']?)(?P<attrs>[^<>\n]*?)>")
# 参数标签：容忍名字后残引号 / 属性 / 闭合标签带属性（如 </text string="false">）
_LOOSE_PARAM = re.compile(
    r"<([A-Za-z_][\w.-]*)[\"']?(?:\s[^<>]*)?>(.*?)</\1[^<>]*>", re.S)
_WS_RE = re.compile(r"\s*")

# 工具调用碎片（永远不可能是正文内容）：闭合符/标记，裸或实体转义形态。
# 用于"只剥不执行"的兜底清理（比如模型退化刷出几百条 </invoke> 的 flood）。
_DEBRIS_NAMES = r"(?:invoke|parameter|tool_calls|calls|function_calls|functions)"
_TOOL_DEBRIS = re.compile(
    # 整行形态（连行尾换行一起吃，flood 剥完不留几百个空行）
    rf"^[ \t]*(?:</{_DEBRIS_NAMES}\s*>|&lt;/{_DEBRIS_NAMES}\s*&gt;)[ \t]*\n?"
    # 行内形态
    rf"|(?:</{_DEBRIS_NAMES}\s*>|&lt;/{_DEBRIS_NAMES}\s*&gt;)",
    re.M)
# 转义形态的工具块（&lt;toolname&gt;…&lt;/toolname&gt;）
_XML_TOOL_ESC = re.compile(r"&lt;([a-zA-Z_]\w*)&gt;.*?&lt;/\1&gt;", re.S)

# ── 保护区（绝不碰）────────────────────────────────────────────────────────
_MSG_REGION = re.compile(r"<msg\b.*?</msg>|<msg\s*/>", re.S)
_FENCE_REGION = re.compile(r"```.*?(?:```|\Z)", re.S)


def _inline_code_spans(text: str) -> list:
    """行内代码（`...` / ``...``）保护区；未闭合的反引号不保护（与常见实现一致）。"""
    spans = []
    failed: set = set()
    i, n = 0, len(text)
    while i < n:
        if text[i] != "`":
            i += 1
            continue
        j = i
        while j < n and text[j] == "`":
            j += 1
        ticks = text[i:j]
        if ticks in failed:
            i = j
            continue
        end = text.find(ticks, j)
        if end == -1:
            failed.add(ticks)
            i = j
            continue
        stop = end + len(ticks)
        spans.append((i, stop))
        i = stop
    return spans


def _protected_spans(text: str) -> list:
    spans = [(m.start(), m.end()) for m in _MSG_REGION.finditer(text)]
    spans += [(m.start(), m.end()) for m in _FENCE_REGION.finditer(text)]
    spans += _inline_code_spans(text)
    return spans


_KNOWN_TOOL_PATTERN_CACHE: dict = {}


def _known_tool_hit(text: str, known_tools) -> bool:
    """低成本判断文本里是否可能出现「已知工具名标签」（无命中直接跳过全量扫描）。"""
    if not known_tools:
        return False
    if "<" not in text and "&lt;" not in text:
        return False
    key = frozenset(known_tools)
    pat = _KNOWN_TOOL_PATTERN_CACHE.get(key)
    if pat is None:
        names = "|".join(re.escape(n) for n in sorted(key, key=len, reverse=True) if n)
        if not names:
            return False
        try:
            pat = re.compile(
                r"(?:<|&lt;)(?:functions\.)?(?:" + names + r")(?=[\s/>\"']|&gt;)")
        except re.error:
            return False
        if len(_KNOWN_TOOL_PATTERN_CACHE) > 8:
            _KNOWN_TOOL_PATTERN_CACHE.clear()
        _KNOWN_TOOL_PATTERN_CACHE[key] = pat
    return pat.search(text) is not None


def _has_any_candidate(text: str, known_tools=None) -> bool:
    """无命中快路径：文本里完全没有任何工具调用形态时直接跳过全量扫描。"""
    if not text:
        return False
    low = text.lower()
    if ("<|channel|>" in text or "dsml" in low or "<invoke" in low
            or "<parameter" in low or "</invoke" in low or "</parameter" in low
            or "tool_calls" in low):
        return True
    return _known_tool_hit(text, known_tools or ())


#: 本次 translate 生效的请求级工具容器（None=回退全局工具表）。
#: 用 ContextVar 而不是实例属性：同一事件循环里多个 await 间不会串，线程也互不干扰。
_REQ_TOOLS: contextvars.ContextVar = contextvars.ContextVar("xtf_req_tools", default=None)


def _request_tool_container(request):
    """取本次请求实际提供的工具容器（tool_set 或 tools 列表）；取不到返回 None。"""
    if request is None:
        return None
    try:
        ts = getattr(request, "tool_set", None)
        if ts is not None:
            tools = getattr(ts, "tools", None)
            if tools:
                return ts
        tl = getattr(request, "tools", None)
        if isinstance(tl, (list, tuple)) and tl:
            return tl
    except Exception:
        return None
    return None


def _request_tool_names(container) -> set:
    """从请求工具容器里取工具名集合；取不到返回空集（调用方回退全局）。"""
    names = set()
    if container is None:
        return names
    try:
        tools = getattr(container, "tools", None)
        if tools is None and isinstance(container, (list, tuple, dict)):
            tools = container
        if isinstance(tools, dict):
            names |= set(tools.keys())
            for t in tools.values():
                n = getattr(t, "name", None)
                if n:
                    names.add(n)
        else:
            for t in tools:
                if isinstance(t, dict):
                    fn = t.get("function") or {}
                    n = fn.get("name") if isinstance(fn, dict) else None
                    if n:
                        names.add(n)
                else:
                    n = getattr(t, "name", None)
                    if n:
                        names.add(n)
    except Exception:
        return set()
    return names


def _request_has_tools(request) -> bool:
    """请求级闸门：这次调用真的带工具才做搭救（摘要/决策等直调不碰）。"""
    try:
        if getattr(request, "tools", None):
            return True
        ts = getattr(request, "tool_set", None)
        if ts is None:
            return False
        tools = getattr(ts, "tools", None)
        if tools is not None:
            return bool(tools)
        return bool(ts)
    except Exception:
        return False


def strip_tool_debris(text: str, known_tools=None) -> str:
    """剥除工具调用碎片（invoke/parameter/calls 族的闭合符与 DSML 标记，裸或转义形态）。

    这些碎片永远不可能是正文内容（它们是工具调用语法的 token）；模型退化时会
    刷出几百条（flood）。msg/代码围栏内的内容绝不碰（那是给用户看的）。
    只剥不执行 —— 本函数不做任何调用识别。

    传 known_tools（注册工具名集合）时，连"工具形状的块"（<已注册工具名>…</>，
    含转义形态）也一并剥掉 —— 搭救关时它们不会执行，留在文本里只会污染历史。
    """
    has_markup = ("invoke" in text or "parameter" in text
                  or "DSML" in text or "tool_calls" in text)
    tool_hit = _known_tool_hit(text, known_tools) if known_tools else False
    if not has_markup and not tool_hit:
        return text
    if not text:
        return text
    spans = _protected_spans(text)
    cuts = []
    for dm in _TOOL_DEBRIS.finditer(text):
        if not _in_protected(spans, dm.start(), dm.end()):
            cuts.append((dm.start(), dm.end()))
    for dm in _DSML_ANY.finditer(text):
        if not _in_protected(spans, dm.start(), dm.end()):
            cuts.append((dm.start(), dm.end()))
    if known_tools and tool_hit:
        for m in _XML_TOOL.finditer(text):
            name = m.group("name")
            if name not in known_tools:
                continue
            if _in_protected(spans, m.start(), m.end()):
                continue
            cuts.append((m.start(), m.end()))
        for m in _XML_TOOL_ESC.finditer(text):
            name = m.group(1)
            if name not in known_tools:
                continue
            if _in_protected(spans, m.start(), m.end()):
                continue
            cuts.append((m.start(), m.end()))
    if not cuts:
        return text
    out = text
    for s, e in sorted(set(cuts), reverse=True):
        if _overlaps_protected(spans, s, e):
            continue
        out = out[:s] + out[e:]
    return out


def _in_protected(spans, s, e) -> bool:
    return any(s >= a and e <= b for a, b in spans)


def _overlaps_protected(spans, s, e) -> bool:
    """剥除区间与保护区有交集 ⇒ 不可剥（病态嵌套时保 msg 内容不丢）。"""
    return any(s < b and e > a for a, b in spans)



def _unescape(s: str) -> str:
    return (s.replace("&lt;", "<").replace("&gt;", ">")
             .replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&"))


#: 当前生效的 ToolRescue 实例（模块级转发点）。
#: 旧实例留下的包装闭包不再持有旧 mgr：每次调用都从这里取当前实例，
#: 卸载后为 None（纯透传），热重载后自动分派到新实例。
_ACTIVE_RESCUE = None


def _callable_contains(fn: Any, target: Any, depth: int = 0, seen: set[int] | None = None) -> bool:
    """Return True when target appears in fn's wrapper/closure chain."""
    if fn is None or target is None or depth > 10:
        return False
    if fn is target or getattr(fn, "__func__", None) is target:
        return True
    if seen is None:
        seen = set()
    if id(fn) in seen:
        return False
    seen.add(id(fn))
    for attr in ("__wrapped__", "_xtf_rescue_original", "_kira_bridge_orig",
                 "_kira_accel_original"):
        inner = getattr(fn, attr, None)
        if inner is not None and inner is not fn and _callable_contains(inner, target, depth + 1, seen):
            return True
    for cell in getattr(fn, "__closure__", None) or ():
        try:
            value = cell.cell_contents
        except Exception:
            continue
        if callable(value) and _callable_contains(value, target, depth + 1, seen):
            return True
    return False


def _legacy_chat_original(fn: Any):
    """Extract the wrapped original from a 1.5.7-style chat_rescued closure.

    Old versions stored a boolean marker and closed over (original, mgr). When
    upgrading in-process we replace that wrapper with a new one around the same
    original so the old plugin instance can no longer act on responses.
    """
    code = getattr(fn, "__code__", None)
    closure = getattr(fn, "__closure__", None)
    if code is None or not closure:
        return None
    try:
        mapping = dict(zip(code.co_freevars, [c.cell_contents for c in closure]))
    except Exception:
        return None
    original = mapping.get("original")
    if callable(original) and "mgr" in mapping:
        return original
    return None


def _unwrap_client_chain(client: Any) -> Any:
    cur = client
    for _ in range(4):
        inner = getattr(cur, "_wrapped", None)
        if inner is None or inner is cur:
            break
        cur = inner
    return cur


class ToolRescue:
    """工具调用搭救引擎（挂到 ProviderManager.get_model_client）。"""

    _MARK = "_xtf_rescue_patch"
    _WRAP_MARK = "_xtf_rescue_wrapped"

    @property
    def _req_tools(self):
        """当前上下文生效的请求级工具容器（只读；写入走 translate 的 ContextVar token）。"""
        return _REQ_TOOLS.get()

    def __init__(self, plugin):
        self.plugin = plugin
        self._patched_cls = None
        self._patch_func = None
        self._installed = False
        self._terminated = False
        self._wrapped_clients: list[dict[str, Any]] = []

    # ───────────────────────────── 安装 / 卸载 ─────────────────────────────
    @staticmethod
    def _is_own_patch(fn) -> bool:
        """是不是「本插件装的 patched_get_model_client」。

        functools.wraps 会把我们的标记属性复制到别的插件的包装上（加速器 guard
        就是这样把 `_xtf_rescue_patch` / `_xtf_rescue_owner` 复制走的），只看标记
        会把别人的 guard 当成自己的补丁 → 卸载时把别人的 guard 卸掉。这里改看
        代码对象名（wraps 不会复制 __code__）。
        """
        try:
            code = getattr(fn, "__code__", None)
            return code is not None and getattr(code, "co_name", "") == "patched_get_model_client"
        except Exception:
            return False

    def install(self) -> bool:
        """包装 ProviderManager.get_model_client（探测式；两代签名一致）。"""
        global _ACTIVE_RESCUE
        if self._installed:
            return True
        try:
            from core.provider.provider_manager import ProviderManager
        except Exception:
            logger.warning("[xml_tag_fixer] 找不到 ProviderManager，工具搭救未启用")
            return False
        self._terminated = False
        current = ProviderManager.get_model_client
        if self._is_own_patch(current):
            # 已装过（上次 terminate 没卸干净 / 热重载）：认领并把所有权转给本实例。
            # 旧补丁函数通过模块级 _ACTIVE_RESCUE 分派，不会继续使用旧配置。
            _ACTIVE_RESCUE = self
            try:
                setattr(current, "_xtf_rescue_owner", self)
                setattr(current, "_xtf_rescue_patch", True)
            except Exception:
                pass
            self._patched_cls = ProviderManager
            self._patch_func = current
            self._installed = True
            logger.info("[xml_tag_fixer] 工具搭救接管点已存在，本次实例认领并接管分派")
            return True
        original = current

        def patched_get_model_client(p_self, *args, **kwargs):
            client = original(p_self, *args, **kwargs)
            active = _ACTIVE_RESCUE
            if active is None or getattr(active, "_terminated", False):
                return client
            try:
                return active._wrap_client(client)
            except Exception:
                # 铁律：搭救失败绝不拖垮模型解析（调用方把任何异常都报成
                # "Default LLM model not configured"，会把排查方向带偏）
                logger.exception("[xml_tag_fixer] 客户端包装失败，按未包装放行")
                return client

        patched_get_model_client._xtf_rescue_original = original
        setattr(patched_get_model_client, self._MARK, True)
        setattr(patched_get_model_client, "_xtf_rescue_owner", self)
        ProviderManager.get_model_client = patched_get_model_client
        _ACTIVE_RESCUE = self
        self._patched_cls = ProviderManager
        self._patch_func = patched_get_model_client
        self._installed = True
        logger.info("[xml_tag_fixer] 工具调用搭救已接管（ProviderManager.get_model_client → chat 翻译层）")
        return True

    @staticmethod
    def _dead_layer_inner(fn):
        """若 fn 是「已终止/已卸载的旧包装层」→ 返回它包的内层；否则 None。"""
        try:
            if ToolRescue._is_own_patch(fn):
                owner = getattr(fn, "_xtf_rescue_owner", None)
                if owner is None or getattr(owner, "_terminated", False):
                    return getattr(fn, "_xtf_rescue_original", None)
                return None
            if getattr(fn, "__kira_accel__", False):
                owner = getattr(fn, "__kira_accel_owner__", None)
                # 只有「能确认 owner 已终止」才算死层：owner 缺失（第三方用
                # owner_token=None 装的 guard）不判死，避免误跳别人的活跃层。
                if owner is not None and getattr(owner, "_terminated", False):
                    return (getattr(fn, "__kira_accel_original__", None)
                            or getattr(fn, "__wrapped__", None))
        except Exception:
            return None
        return None

    def _splice_dead_layers(self, fn, depth: int = 0, seen=None):
        """把包装函数闭包里「指向已终止旧层」的引用直接跳到其内层（纯透传层）。

        加速器/本插件热重载时，旧 guard 或旧补丁可能被压在别人的闭包里（它们的
        uninstall 因为「当前不是自己装的」而拒绝还原）。那些层对已终止实例是
        透传（行为等价），但会滞留旧实例并让链越叠越长。这里沿闭包把指向死层的
        引用改成指向其内层 —— 同一个函数对象被谁捕获都生效，不改行为。

        `seen` 是**当前递归路径**（退出时移除）：同一个死层可能被兄弟闭包
        （如 guard 的 `impl.original` 与 `swrapper.original`）各引用一次，
        共享的全局 seen 会让第二处被漏掉。
        """
        if fn is None or depth > 8:
            return fn
        if seen is None:
            seen = set()
        if id(fn) in seen:
            return fn
        seen.add(id(fn))
        try:
            inner = self._dead_layer_inner(fn)
            if inner is not None and inner is not fn:
                return self._splice_dead_layers(inner, depth + 1, seen)
            closure = getattr(fn, "__closure__", None)
            if not closure:
                return fn
            for cell in closure:
                try:
                    val = cell.cell_contents
                except ValueError:
                    continue
                if not callable(val):
                    continue
                if not (hasattr(val, "__code__") or hasattr(val, "__closure__")):
                    continue
                new = self._splice_dead_layers(val, depth + 1, seen)
                if new is not val and new is not fn:
                    try:
                        cell.cell_contents = new
                    except Exception:
                        continue
                    for attr in ("_xtf_rescue_original", "__kira_accel_original__", "__wrapped__"):
                        try:
                            if getattr(fn, attr, None) is val:
                                setattr(fn, attr, new)
                        except Exception:
                            pass
            # 闭包 cell 可能是共享的（同一外层函数里多个闭包共用同一个 cell）：
            # 若死层已由兄弟闭包先跳过，这里 val 已不是死层、属性却还指着死层
            # → 单独把属性也修掉。
            for attr in ("_xtf_rescue_original", "__kira_accel_original__", "__wrapped__"):
                try:
                    cur = getattr(fn, attr, None)
                    if cur is None or cur is fn or not callable(cur):
                        continue
                    inner = self._dead_layer_inner(cur)
                    if inner is None or inner is cur:
                        continue
                    fixed = self._splice_dead_layers(inner, depth + 1, seen)
                    if fixed is not fn:
                        setattr(fn, attr, fixed)
                except Exception:
                    pass
            return fn
        finally:
            seen.discard(id(fn))

    def _splice_attr_refs(self, fn, depth: int = 0, seen=None) -> bool:
        """链上包装函数的属性（_xtf_rescue_original / __kira_accel_original__ /
        __wrapped__）若还指着已终止旧层，同样跳到它的内层（与闭包一致）。
        返回是否真的改动过任何引用。"""
        if fn is None or depth > 8:
            return False
        if seen is None:
            seen = set()
        if id(fn) in seen:
            return False
        seen.add(id(fn))
        changed = False
        for attr in ("_xtf_rescue_original", "__kira_accel_original__", "__wrapped__"):
            val = getattr(fn, attr, None)
            if val is None or not callable(val):
                continue
            new = self._splice_dead_layers(val)
            if new is not val:
                try:
                    setattr(fn, attr, new)
                    changed = True
                except Exception:
                    pass
                val = new
            if self._splice_attr_refs(val, depth + 1, seen):
                changed = True
        return changed

    def _closure_has_dead(self, fn, depth: int = 0, seen=None) -> bool:
        """浅查闭包（最多 depth 3）里有没有死层引用（不修改任何东西）。"""
        if fn is None or depth > 5:
            return False
        closure = getattr(fn, "__closure__", None)
        if not closure:
            return False
        if seen is None:
            seen = set()
        for cell in closure:
            try:
                val = cell.cell_contents
            except ValueError:
                continue
            if not callable(val):
                continue
            if self._dead_layer_inner(val) is not None:
                return True
            if (hasattr(val, "__code__") or hasattr(val, "__closure__")) \
                    and id(val) not in seen:
                seen.add(id(val))
                if self._closure_has_dead(val, depth + 1, seen):
                    return True
        return False

    def _fast_has_dead_layer(self):
        """快检：属性链 + 闭包里有死层吗（常态几微秒）。"""
        try:
            from core.provider.provider_manager import ProviderManager as _PM
            top0 = getattr(_PM, "get_model_client", None)
            if top0 is None:
                return False
            queue, seen0 = [top0], set()
            while queue and len(seen0) < 32:
                cur0 = queue.pop(0)
                if id(cur0) in seen0:
                    continue
                seen0.add(id(cur0))
                if self._dead_layer_inner(cur0) is not None:
                    return True
                if self._closure_has_dead(cur0, 0, {id(cur0)}):
                    return True
                for attr in ("_xtf_rescue_original", "__kira_accel_original__", "__wrapped__"):
                    nxt = getattr(cur0, attr, None)
                    if nxt is not None and id(nxt) not in seen0:
                        queue.append(nxt)
            pf0 = self._patch_func
            cl0 = getattr(pf0, "__closure__", None) if pf0 is not None else None
            code0 = getattr(pf0, "__code__", None) if pf0 is not None else None
            if cl0 and code0 and "original" in code0.co_freevars:
                try:
                    v0 = cl0[code0.co_freevars.index("original")].cell_contents
                    if self._dead_layer_inner(v0) is not None:
                        return True
                except Exception:
                    pass
            return False
        except Exception:
            return True      # 判断不了就走完整清理（安全侧）

    def prune_dead_acc_guard(self, force: bool = False) -> bool:
        """清理 get_model_client 链上「已终止旧实例留下的包装层」（加速器 / 本插件）。

        场景：本插件比加速器晚加载时，我们的补丁在加速器 guard 之上。加速器
        自己热重载时它的 uninstall 因为「当前不是自己装的」而拒绝还原，旧 acc
        guard（绑定已终止旧实例）被夹在我们补丁下面；它的 `_stream_wrap_client`
        对已终止实例是透传（行为等价），但会滞留 1 个旧加速器实例与 1 层包装。
        这里把闭包里指向死层的引用跳到它的内层（透传层，跳过不改变行为）。
        只有确认那一层是「已终止/已卸载」的旧层时才动，活跃层不碰。
        """
        if not force and not self._fast_has_dead_layer():
            return False
        changed = False
        try:
            pf = self._patch_func
            if pf is not None:
                code = getattr(pf, "__code__", None)
                closure = getattr(pf, "__closure__", None)
                if code is not None and closure:
                    names = code.co_freevars
                    if "original" in names and len(closure) == len(names):
                        cell = closure[names.index("original")]
                        try:
                            start = cell.cell_contents
                        except ValueError:
                            start = None
                        if start is not None:
                            new = self._splice_dead_layers(start)
                            if new is not start:
                                cell.cell_contents = new
                                try:
                                    pf._xtf_rescue_original = new
                                except Exception:
                                    pass
                                changed = True
        except Exception:
            logger.debug("[xml_tag_fixer] 清理旧补丁闭包跳过", exc_info=True)
        try:
            from core.provider.provider_manager import ProviderManager
            top = getattr(ProviderManager, "get_model_client", None)
            if top is not None:
                before = top
                new_top = self._splice_dead_layers(top)
                if new_top is not before:
                    ProviderManager.get_model_client = new_top
                    changed = True
                top = new_top
                if self._splice_attr_refs(top):   # 属性里的死引用也一并跳过
                    changed = True
                # 加速器 guard 是 functools.wraps 包出来的：它把本插件补丁的
                # `_xtf_rescue_*` 属性整份复制走了（指向旧 rescue / 旧实例）。
                # 加速器自己不读这些属性，删掉复制品可避免旧实例被它们滞留。
                node, seen2 = top, set()
                while node is not None and id(node) not in seen2 and len(seen2) < 12:
                    seen2.add(id(node))
                    if getattr(node, "__kira_accel__", False) and getattr(node, "_xtf_rescue_patch", False):
                        for a in ("_xtf_rescue_patch", "_xtf_rescue_owner", "_xtf_rescue_original"):
                            try:
                                if hasattr(node, a):
                                    delattr(node, a)
                                    changed = True
                            except Exception:
                                pass
                    node = (getattr(node, "__kira_accel_original__", None)
                            or getattr(node, "__wrapped__", None)
                            or getattr(node, "_xtf_rescue_original", None))
        except Exception:
            logger.debug("[xml_tag_fixer] 清理 get_model_client 死层跳过", exc_info=True)
        if changed:
            logger.info("[xml_tag_fixer] 已跳过加速器/旧补丁留下的失效包装层（纯透传层）")
        return changed

    def uninstall(self) -> None:
        global _ACTIVE_RESCUE
        self._terminated = True
        if _ACTIVE_RESCUE is self:
            _ACTIVE_RESCUE = None
        cls = self._patched_cls
        if cls is not None:
            current = getattr(cls, "get_model_client", None)
            if (
                self._is_own_patch(current)
                and getattr(current, "_xtf_rescue_owner", None) is self
                and _ACTIVE_RESCUE is None
            ):
                try:
                    cls.get_model_client = current._xtf_rescue_original
                    logger.info("[xml_tag_fixer] 工具搭救已卸载还原")
                except Exception:
                    logger.exception("[xml_tag_fixer] 工具搭救卸载还原失败")
            # 旧补丁函数可能仍被别的插件（如加速器的 PatchHandle）持有：
            # 把它的 owner 指针放开，避免热重载后旧插件实例（连同旧 rescue）
            # 被它一直滞留。
            try:
                pf = getattr(self, "_patch_func", None)
                for cand in (current, pf):
                    if cand is not None and self._is_own_patch(cand) \
                            and getattr(cand, "_xtf_rescue_owner", None) is self:
                        setattr(cand, "_xtf_rescue_owner", None)
                        # 补丁已失效：标记摘掉（`_is_own_patch` 认的是代码对象名，
                        # 不依赖这个属性），这样即便别的插件稍后把 class 属性还原
                        # 到这份旧补丁，也不会被当成「还装着的补丁层」。
                        try:
                            setattr(cand, "_xtf_rescue_patch", False)
                        except Exception:
                            pass
            except Exception:
                logger.debug("[xml_tag_fixer] 清理旧补丁 owner 失败（忽略）", exc_info=True)
        self._restore_wrapped_clients()
        # 我们的补丁可能被别的插件（加速器 guard）包在闭包里没法用 class 属性还原：
        # 就地把它从链上跳过（纯透传层），免得残留一层 / 滞留旧实例。
        try:
            self.prune_dead_acc_guard(force=True)
        except Exception:
            logger.debug("[xml_tag_fixer] 卸载后清理死层跳过", exc_info=True)
        self._patched_cls = None
        self._installed = False

    @staticmethod
    def _weak_or_strong(obj):
        """Return (weakref, strong) for a callable: weak when possible.

        记录里只放弱引用：wrapper 闭包捕获了 original（绑定方法）→ client，
        若记录强引用 wrapper/original，客户端就永远无法回收（多次 provider 重载
        会累积旧 client）。weakref 拿不到的极少数对象才退回强引用。
        """
        try:
            if getattr(obj, "__self__", None) is not None:
                return weakref.WeakMethod(obj), None
            return weakref.ref(obj), None
        except TypeError:
            return None, obj

    def _rec_callable(self, rec, name):
        ref = rec.get(name + "_wref")
        if ref is not None:
            return ref()
        return rec.get(name)

    def _restore_wrapped_clients(self) -> None:
        """Restore wrappers we installed when they are still on top.

        If another ToolRescue instance took over (hot reload), keep the wrappers
        in place: they dispatch through the module-level active owner.
        """
        if _ACTIVE_RESCUE is not None and _ACTIVE_RESCUE is not self:
            self._wrapped_clients.clear()
            return
        for rec in self._wrapped_clients:
            ref = rec.get("client")
            client = ref() if ref is not None else rec.get("client_strong")
            if client is None:
                continue
            wrapper = self._rec_callable(rec, "wrapper")
            original = self._rec_callable(rec, "original")
            if wrapper is None or original is None:
                continue
            try:
                if getattr(client, "chat", None) is wrapper:
                    setattr(client, "chat", original)
                    if getattr(client, self._WRAP_MARK, None) is wrapper:
                        try:
                            delattr(client, self._WRAP_MARK)
                        except Exception:
                            pass
            except Exception:
                continue
        self._wrapped_clients.clear()

    def _wrap_client(self, client, _depth: int = 0):
        """在模型客户端实例上包 chat（实例级，仿框架 _guard_model_call）。

        代理穿透：acc 的流式引擎会把 client 换成 `LLMClientProxy`
        （`__slots__` 类 ⇒ 实例上不能 setattr）——穿到它包的真客户端上包；
        真客户端的实例属性遮蔽其类方法，代理的 `chat` 里调 `wrapped.chat`
        依然会命中我们的包装 ⇒ 搭救与流式引擎两不误。
        包不了就原样放行（宁可不搭救，绝不可让模型解析报错）。
        """
        if client is None or _depth > 5:
            return client
        target = _unwrap_client_chain(client)
        chat = getattr(target, "chat", None)
        if not callable(chat):
            return client

        if getattr(chat, self._WRAP_MARK, False):
            # Current chat is already our wrapper (e.g. marker attr lost on a
            # restricted object) → do not stack a second wrapper.
            return client

        marker = getattr(target, self._WRAP_MARK, None)
        if marker is not None:
            if callable(marker) and getattr(marker, self._WRAP_MARK, False):
                if _callable_contains(chat, marker):
                    return client
                # Stale marker: wrapper was removed by someone else → clear & rewrap.
                try:
                    delattr(target, self._WRAP_MARK)
                except Exception:
                    pass
            else:
                # Legacy boolean marker (<=1.5.7). If the old wrapper is still on
                # top, unwrap to its original so old plugin config stops acting.
                legacy_original = _legacy_chat_original(chat)
                if legacy_original is not None:
                    chat = legacy_original
                try:
                    delattr(target, self._WRAP_MARK)
                except Exception:
                    pass

        original = chat  # 已是绑定方法 / 原 guard
        rescuer = self

        async def chat_rescued(request, *args, **kwargs):
            resp = await original(request, *args, **kwargs)
            active = _ACTIVE_RESCUE
            if active is None or getattr(active, "_terminated", False):
                # No live global owner: fall back to the instance that installed
                # this wrapper, unless it has already been terminated.
                active = None if getattr(rescuer, "_terminated", False) else rescuer
            if active is None:
                return resp
            try:
                # 请求级闸门：这次调用真的带了工具才做搭救（直调场景：摘要/决策等）
                # ⇒ 文本里的工具形状块不是调用尝试 ⇒ 不动（防直调内容被误剥丢文）
                if getattr(active.plugin, "enabled", True) and _request_has_tools(request):
                    active.translate(resp, request)
            except Exception:
                # 搭救失败绝不影响原响应
                logger.exception("[xml_tag_fixer] 工具搭救翻译异常（已忽略，原样放行）")
            return resp

        setattr(chat_rescued, self._WRAP_MARK, True)
        try:
            target.chat = chat_rescued
        except (AttributeError, TypeError):
            # __slots__ 代理对象（没有可穿透的 _wrapped）：包不了就放行。
            logger.debug("[xml_tag_fixer] 客户端不可实例包装（%s），跳过搭救",
                         type(target).__name__)
            return client
        try:
            target._xtf_rescue_wrapped = chat_rescued
        except (AttributeError, TypeError):
            # 包装已生效；标记写不进去时由 wrapper 自身的 _WRAP_MARK 兜底识别。
            pass
        try:
            client_ref = weakref.ref(target)
        except TypeError:
            client_ref = None
        wrapper_ref, wrapper_strong = self._weak_or_strong(chat_rescued)
        original_ref, original_strong = self._weak_or_strong(original)
        if client_ref is not None:
            self._wrapped_clients.append({
                "client": client_ref,
                "wrapper_wref": wrapper_ref, "wrapper": wrapper_strong,
                "original_wref": original_ref, "original": original_strong,
            })
            # 清理已回收客户端的残留记录（插件长期运行 / provider 反复重载时不累积）
            if len(self._wrapped_clients) > 64:
                self._wrapped_clients = [
                    rec for rec in self._wrapped_clients
                    if rec.get("client") is not None and rec["client"]() is not None
                ]
        else:
            # 极少数客户端不可弱引用（`__slots__` 无 `__weakref__`）：只能强引用记账，
            # 否则 uninstall 后包装永久残留。数量受客户端数量约束（框架按 key 缓存）。
            self._wrapped_clients.append({
                "client": None, "client_strong": target,
                "wrapper_wref": wrapper_ref, "wrapper": wrapper_strong,
                "original_wref": original_ref, "original": original_strong,
            })
        return client

    # ───────────────────────────── 翻译主入口 ─────────────────────────────
    def translate(self, resp, request=None) -> bool:
        """若响应文本里有「文本形态的工具调用」→ 剥掉并注入合成 tool_calls。
        返回是否有注入。resp 就地修改（它是刚产出的新对象）。

        传 request 时只搭救**本次请求实际提供的工具**（子代理/按会话过滤工具集
        的场景下，全局工具名可能根本不在该请求的工具列表里，注入会执行失败）。
        """
        if resp is None:
            return False
        text = getattr(resp, "text_response", None) or ""
        if not text:
            return False
        # 只有当请求里能解析出**明确的工具名集合**时才按请求收紧；
        # 拿不到名字（老接口/桩请求）就回退全局工具表，保持原有搭救能力。
        container = _request_tool_container(request)
        token = _REQ_TOOLS.set(container if _request_tool_names(container) else None)
        try:
            return self._translate_inner(resp, text)
        finally:
            _REQ_TOOLS.reset(token)

    def _translate_inner(self, resp, text) -> bool:
        names = self._tool_names()
        if names and not _has_any_candidate(text, names):
            return False
        has_real = bool(getattr(resp, "tool_calls", None))
        calls, cleaned, changed = self._scan(text, has_real_calls=has_real)
        if changed:
            resp.text_response = cleaned
        if not calls:
            return False
        synth = [{
            "id": f"rescued-{uuid.uuid4().hex[:12]}",
            "type": "function",
            "function": {"name": c["name"], "arguments": json.dumps(c["args"], ensure_ascii=False)},
        } for c in calls]
        resp.tool_calls = list(resp.tool_calls or []) + synth
        logger.info("[xml_tag_fixer] 搭救 %d 个文本态工具调用 → 原生 tool_calls: %s",
                    len(synth), ", ".join(c["name"] for c in calls))
        self.plugin._note_rescued(calls)  # 反馈记录（默认关）
        return True

    def _global_tool_set(self):
        try:
            tm = getattr(self.plugin.ctx, "tool_mgr", None)
            return getattr(tm, "tool_set", None)
        except Exception:
            return None

    def _tool_names(self) -> set:
        req_names = _request_tool_names(_REQ_TOOLS.get())
        if req_names:
            return req_names
        try:
            ts = self._global_tool_set()
            tools = getattr(ts, "tools", None) or []
            if isinstance(tools, dict):
                names = set(tools.keys())
                names |= {getattr(t, "name", None) for t in tools.values()}
                return names - {None}
            return {getattr(t, "name", None) for t in tools} - {None}
        except Exception:
            return set()

    @staticmethod
    def _normalize_tool_name(name: str) -> str:
        n = (name or "").strip()
        if n.startswith("functions."):
            n = n[len("functions."):]
        return n

    # ───────────────────────────── 扫描识别 ─────────────────────────────
    def _scan(self, text: str, has_real_calls: bool):
        """返回 (calls, cleaned_text, changed)。calls 元素：{"name", "args"}。"""
        spans = _protected_spans(text)
        calls: list[dict] = []
        cuts: list = []  # (start, end) 待剥除区间

        # 形态 A/B：DSML（完整块 / 退化块 / 裸 invoke 无 DSML 前缀）
        _has_tool_markup = bool(
            _DSML_ANY.search(text) or _TOOL_DEBRIS.search(text)
            or re.search(r"<invoke\s+name=", text))
        if getattr(self.plugin, "rescue_dsml", True) and _has_tool_markup:
            for m in _DSML_INVOKE.finditer(text):
                if _in_protected(spans, m.start(), m.end()):
                    continue
                name = m.group(1)
                inner = m.group(2)
                args = self._parse_dsml_params(inner)
                if self._eligible(name, args, text, m.start()):
                    calls.append({"name": name, "args": args})
                    cuts.append((m.start(), m.end()))
                else:
                    # 失败的调用尝试（已注册工具但参数不合法）= 碎片：整块剥除
                    #（框架本就静默丢弃，留在文本里只会污染历史）
                    tail = text[m.end():]
                    if _TOOL_DEBRIS.search(tail) or _DSML_PARAM.search(tail) or _DSML_ANY.search(tail):
                        cuts.append((m.start(), m.end()))
                    else:
                        cuts.append((m.start(), m.end() - len(inner)))  # 孤立头只剥头
            # 退化形态：无 invoke 前缀的 <工具名"> 头 + 裸 parameter
            if not calls:
                for hm in _DEGEN_HEAD.finditer(text):
                    name = hm.group(1)
                    if not self._tool_known(name):
                        continue
                    tail = text[hm.end():]
                    pm = list(_DSML_PARAM.finditer(tail))
                    if not pm:
                        continue
                    if _in_protected(spans, hm.start(), hm.end()):
                        continue
                    end = hm.end() + pm[-1].end()
                    # 吞掉尾随的 DSML 闭合残片
                    closer = _DSML_ANY.search(text, end)
                    if closer and closer.start() - end < 200:
                        end = closer.end()
                    args = self._parse_dsml_params(tail[:pm[-1].end()])
                    if self._eligible(name, args, text, hm.start()):
                        calls.append({"name": name, "args": args})
                        cuts.append((hm.start(), end))

            # DSML 残片 + 裸闭合残片一律剥除——无论是否搭救成功
            for dm in _DSML_ANY.finditer(text):
                if not _in_protected(spans, dm.start(), dm.end()):
                    cuts.append((dm.start(), dm.end()))
            for dm in _TOOL_DEBRIS.finditer(text):
                if not _in_protected(spans, dm.start(), dm.end()):
                    cuts.append((dm.start(), dm.end()))


        # 形态 C：纯 XML 化调用（ops_config 那种）
        if getattr(self.plugin, "rescue_xml_tooltag", True):
            for m in _XML_TOOL.finditer(text):
                if _in_protected(spans, m.start(), m.end()):
                    continue
                name = m.group("name")
                if not self._tool_known(name) or self._tag_known(name):
                    continue
                args = self._parse_xml_params(m.group("inner") or "", m.group("attrs") or "")
                if args is None:
                    continue
                if self._eligible(name, args, text, m.start()):
                    calls.append({"name": name, "args": args})
                # 已注册工具的形状块：救不救都剥掉（救=已执行；没救=失败的调用尝试，
                # 群里本来看不到，留在文本里只污染历史）
                cuts.append((m.start(), m.end()))
            # 转义形态 &lt;tool&gt;…&lt;/tool&gt;
            self._scan_escaped_xml(text, spans, cuts, calls)
            # 松散形态（残引号 / 缺外层闭合 / functions. 前缀；仅行首候选）
            self._scan_loose_xml(text, spans, cuts, calls)

        # 形态 D：Harmony 频道
        self._scan_harmony(text, spans, cuts, calls)

        # 幂等去重（同轮同 工具+参数 只留一个）
        deduped = []
        seen = set()
        for c in calls:
            key = (c["name"], json.dumps(c["args"], sort_keys=True, ensure_ascii=False))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(c)

        # 防双执行：本轮已有真调用 ⇒ 只剥残片，绝不注入
        if has_real_calls:
            deduped = []

        if not cuts and len(deduped) == len(calls):
            return deduped, text, False
        # 合并重叠区间（多形态命中同一块时避免二次切割错位）
        merged: list = []
        for s, e in sorted(set(cuts)):
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        cleaned = text
        for s, e in reversed(merged):
            if _overlaps_protected(spans, s, e):
                continue  # 病态嵌套：宁可留下，绝不误删 msg/围栏内容
            cleaned = cleaned[:s] + cleaned[e:]
        return deduped, cleaned, cleaned != text

    def _scan_escaped_xml(self, text, spans, cuts, calls) -> None:
        if "&lt;" not in text:
            return
        for m in _XML_TOOL_ESC.finditer(text):
            if _in_protected(spans, m.start(), m.end()):
                continue
            name = m.group(1)
            if not self._tool_known(name) or self._tag_known(name):
                continue
            raw = _unescape(m.group(0))
            mm = _XML_TOOL.search(raw)
            if not mm or mm.group("name") != name:
                continue
            args = self._parse_xml_params(mm.group("inner") or "", mm.group("attrs") or "")
            if args is None:
                continue
            if self._eligible(name, args, text, m.start()):
                calls.append({"name": name, "args": args})
                cuts.append((m.start(), m.end()))

    def _scan_loose_xml(self, text, spans, cuts, calls) -> None:
        """残引号/缺外层闭合的已知工具 XML（只认行首候选，避免行内讲解误伤）。"""
        if "<" not in text:
            return
        for m in _LOOSE_TOOL_HEAD.finditer(text):
            raw_name = m.group("name")
            name = self._normalize_tool_name(raw_name)
            if not name or not self._tool_known(name) or self._tag_known(name):
                continue
            lead = len(m.group(0)) - len(m.group(0).lstrip(" \t"))
            start = m.start() + lead
            if _in_protected(spans, start, m.end()):
                continue
            if any(not (m.end() <= s or start >= e) for s, e in cuts):
                continue
            head_end = m.end()
            close_re = re.compile(rf"</{re.escape(raw_name)}[^<>]*>")
            cm = close_re.search(text, head_end)
            if cm is not None:
                close_start, close_end = cm.start(), cm.end()
            else:
                close_start = close_end = None
            inner_end = close_start if close_start is not None else len(text)

            params = {}
            cur = head_end
            last_end = None
            while cur < inner_end:
                ws = _WS_RE.match(text, cur, inner_end)
                nxt_pos = ws.end() if ws else cur
                pm = _LOOSE_PARAM.match(text, nxt_pos, inner_end)
                if pm is None or pm.end() > inner_end:
                    break
                params[pm.group(1)] = _jsonish(_unescape(pm.group(2)).strip())
                last_end = pm.end()
                cur = last_end
                if len(params) >= 64:
                    break

            args = {}
            attrs = m.group("attrs") or ""
            if attrs:
                for am in _XML_ATTR.finditer(attrs):
                    val = am.group(2) if am.group(2) is not None else am.group(3) or ""
                    args[am.group(1)] = _jsonish(_unescape(val))

            if close_end is not None:
                end_pos = close_end
                inner = text[head_end:close_start]
            else:
                if last_end is None:
                    continue
                end_pos = last_end
                inner = text[head_end:end_pos]

            inner_stripped = (inner or "").strip()
            if inner_stripped.startswith("{"):
                try:
                    obj = json.loads(_unescape(inner_stripped))
                    if isinstance(obj, dict):
                        args.update(obj)
                except Exception:
                    pass
            elif params:
                args.update(params)
            elif not args:
                continue
            if close_end is None and not params and not args:
                continue
            if _overlaps_protected(spans, start, end_pos):
                continue
            if self._eligible(name, args, text, start):
                calls.append({"name": name, "args": args})
                cuts.append((start, end_pos))

    def _scan_harmony(self, text, spans, cuts, calls) -> None:
        """Harmony 频道工具调用：<|channel|>commentary to=functions.NAME … json {...}。"""
        if "<|channel|>" not in text:
            return
        for m in _HARMONY_CHANNEL.finditer(text):
            if _in_protected(spans, m.start(), m.end()):
                continue
            channel = (m.group(1) or "").lower()
            raw_name = m.group(2)
            nxt = _HARMONY_CHANNEL.search(text, m.end())
            seg_end = nxt.start() if nxt else len(text)
            if channel != "commentary" or not raw_name:
                continue
            name = self._normalize_tool_name(raw_name)
            if not self._tool_known(name) or self._tag_known(name):
                continue
            seg = text[m.end():seg_end]
            brace = seg.find("{")
            if brace == -1:
                continue
            try:
                obj, consumed = json.JSONDecoder().raw_decode(seg[brace:])
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            end_pos = m.end() + brace + consumed
            tail = _HARMONY_TAIL_TOKENS.match(text, end_pos)
            if tail:
                end_pos = tail.end()
            if _overlaps_protected(spans, m.start(), end_pos):
                continue
            args = dict(obj)
            if self._eligible(name, args, text, m.start()):
                calls.append({"name": name, "args": args})
            # 已知工具频道：救不救都剥掉（失败尝试留在历史只会喂养退化）
            cuts.append((m.start(), end_pos))

    # ───────────────────────────── 判定与解析 ─────────────────────────────
    def _tool_known(self, name: str) -> bool:
        if name in (self.plugin.rescue_deny or []):
            return False
        # 请求级优先：只认这次请求真给了模型的工具（子代理/过滤工具集场景）
        container = _REQ_TOOLS.get()
        if container is None:
            tm = getattr(self.plugin.ctx, "tool_mgr", None)
            container = getattr(tm, "tool_set", None)
        if container is None:
            return False
        try:
            if isinstance(container, (list, tuple, dict)):
                return name in _request_tool_names(container)
            try:
                return name in container
            except TypeError:
                # 容器没实现 __contains__（如简单命名空间包装的 dict 工具表）
                return name in _request_tool_names(container)
        except Exception:
            return False

    def _tag_known(self, name: str) -> bool:
        """注册输出标签（msg 级 + 根级）豁免判定。

        主判据：on_llm_request 缓存的本请求 tag_set 名单；
        兜底：全局 `core.tag.tag_registry` 实时查（缓存还没建立时也安全）。
        """
        if (name in self.plugin._registered_msg_tags
                or name in self.plugin._registered_root_tags):
            return True
        try:
            from core.tag import tag_registry
            return (tag_registry.get(name=name) is not None
                    or tag_registry.get_root(name=name) is not None)
        except Exception:
            return False

    def _eligible(self, name: str, args: Optional[dict], text: str, pos: int) -> bool:
        if args is None:
            return False
        return self._validate_schema(name, args)

    @staticmethod
    def _extract_parameters(tool) -> Optional[dict]:
        """从各种工具形态里取 JSON schema 的 parameters 子字典。

        支持：BaseTool（get_schema/类属性）、OpenAI 工具 dict
        （{"type":"function","function":{"name","parameters"}}）、
        裸 schema dict、{"name","parameters"} dict。取不到返回 None。
        """
        if tool is None:
            return None
        if isinstance(tool, dict):
            if isinstance(tool.get("parameters"), dict):
                return tool["parameters"]
            fn = tool.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("parameters"), dict):
                return fn["parameters"]
            if tool.get("type") == "object" and isinstance(tool.get("properties"), dict):
                return tool
            return None
        getter = getattr(tool, "get_schema", None)
        if callable(getter):
            try:
                schema = getter()
            except Exception:
                schema = None
            if isinstance(schema, dict):
                if isinstance(schema.get("parameters"), dict):
                    return schema["parameters"]
                if schema.get("type") == "object" and isinstance(schema.get("properties"), dict):
                    return schema
        attrs = getattr(tool, "parameters", None)
        if isinstance(attrs, dict) and (attrs.get("properties") or attrs.get("required")):
            return attrs
        return None

    def _find_tool(self, container, name: str):
        """在工具容器（ToolSet / dict / list[dict|BaseTool]）里按名字找工具。"""
        if container is None:
            return None
        try:
            if isinstance(container, dict):
                if name in container:
                    return container[name]
                tools = container.get("tools")
                if tools:
                    return self._find_tool(tools, name)
                return None
            if isinstance(container, (list, tuple, set)):
                for t in container:
                    if isinstance(t, dict):
                        fn = t.get("function")
                        n = (fn.get("name") if isinstance(fn, dict) else None) or t.get("name")
                    else:
                        n = getattr(t, "name", None)
                    if n == name:
                        return t
                return None
            getter = getattr(container, "get", None)
            if callable(getter):
                return getter(name)
            return self._find_tool(getattr(container, "tools", None), name)
        except Exception:
            return None

    def _schema_of(self, name: str) -> Optional[dict]:
        """取工具 parameters schema：先查本次请求的工具容器，再查全局工具表。

        拿不到 schema 时返回 {}（与历史行为一致：required 校验退化为宽容通过），
        但会打 debug 便于排查「工具存在却读不到 schema」的情况。
        """
        for container in (_REQ_TOOLS.get(), self._global_tool_set()):
            params = self._extract_parameters(self._find_tool(container, name))
            if params:
                return params
        logger.debug("[xml_tag_fixer] 未取到工具 %s 的 schema（参数校验将宽容通过）", name)
        return {}

    def _validate_schema(self, name: str, args: dict) -> bool:
        schema = self._schema_of(name)
        if not schema:
            return True  # 拿不到 schema 就放行（工具自己兜底）
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        if any(r not in args for r in required):
            logger.warning("[xml_tag_fixer] 搭救参数缺 required，放弃: %s %s", name, args)
            return False
        for k, v in list(args.items()):
            spec = props.get(k)
            if spec is None:
                continue  # 额外键宽容保留
            fixed = self._coerce(v, spec)
            if fixed is _SKIP:
                logger.warning("[xml_tag_fixer] 搭救参数类型不归一，放弃: %s.%s", name, k)
                return False
            args[k] = fixed
        return True

    @staticmethod
    def _coerce(v, spec):
        t = spec.get("type")
        if t in ("object", "array"):
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except Exception:
                    return _SKIP
            return v
        if t == "integer":
            try:
                return int(float(str(v).strip()))
            except Exception:
                return _SKIP
        if t == "number":
            try:
                return float(str(v).strip())
            except Exception:
                return _SKIP
        if t == "boolean":
            if isinstance(v, bool):
                return v
            s = str(v).strip().lower()
            if s in ("true", "1", "yes"): return True
            if s in ("false", "0", "no"): return False
            return _SKIP
        return v

    def _parse_dsml_params(self, inner: str) -> dict:
        args = {}
        for pm in _DSML_PARAM.finditer(inner):
            val = _unescape(pm.group(2)).strip()
            args[pm.group(1)] = _jsonish(val)
        return args

    def _parse_xml_params(self, inner: str, attrs: str = "") -> Optional[dict]:
        args: dict = {}
        # 属性形态：<qzone_publish text="…">（模型把参数写进属性，第二轮实拍形态）
        if attrs:
            for am in _XML_ATTR.finditer(attrs):
                args[am.group(1)] = _jsonish(_unescape(am.group(2) if am.group(2) is not None else am.group(3) or ""))
        inner = (inner or "").strip()
        if not inner:
            return args
        # JSON 形态：<ops_config>{"domain": ...}</ops_config>
        if inner.startswith("{"):
            try:
                obj = json.loads(_unescape(inner))
                if not isinstance(obj, dict):
                    return None
                args.update(obj)
                return args
            except Exception:
                return None
        # 子标签形态（可能整体被转义过）
        src = _unescape(inner) if "&lt;" in inner else inner
        found = False
        for pm in _XML_PARAM.finditer(src):
            args[pm.group(1)] = _jsonish(pm.group(2).strip())
            found = True
        if not found and not args:
            return None
        return args


class _Skip: ...
_SKIP = _Skip()


def _jsonish(v: str):
    """看起来是 JSON 就解析，否则原样字符串。"""
    s = v.strip()
    if s[:1] in "{[":
        try:
            return json.loads(s)
        except Exception:
            pass
    return v
