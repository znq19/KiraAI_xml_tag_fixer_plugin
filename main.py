import json
import re
import weakref
import bisect
import xml.etree.ElementTree as ET
from functools import lru_cache
from typing import Optional
from xml.sax.saxutils import escape as xml_escape, unescape as xml_unescape

from core.plugin import BasePlugin, logger, on, Priority
from core.provider import LLMResponse
from core.chat import MessageChain
from core.chat.message_elements import At, Record, Reply
try:                                   # 仅用于类型标注；异常路径下不阻断插件加载
    from core.chat.message_utils import KiraMessageBatchEvent
except Exception:                      # pragma: no cover
    KiraMessageBatchEvent = object

# 全局标签注册表（一次性解析并缓存；解析失败缓存 None，不反复 import）
_TAG_REGISTRY = False


def _get_tag_registry():
    """返回全局 tag_registry；不可用时返回 None。

    ⚠ 只缓存**成功**结果：一次性 import 失败若被缓存成 None，本进程会永久失去
      全局表兜底（core.tag 单独 reload 时也会拿到陈旧对象）。失败则下次重试。
    """
    global _TAG_REGISTRY
    if _TAG_REGISTRY is not False:
        return _TAG_REGISTRY
    try:
        from core.tag import tag_registry
    except Exception:
        return None
    _TAG_REGISTRY = tag_registry
    return tag_registry


# 本插件的 plugin_id（= manifest.json 的 plugin_id = 配置文件名）
PLUGIN_ID = "xml_tag_fixer"

# MiMo TTS 插件的 plugin_id（用于接管其格式修复功能）
MIMO_PLUGIN_ID = "kira-ai-plugin-mimo-tts"
# 可选流式协同：acc 抢发 / QQ 官方 bot 的 token 预览（特征探测，缺失时零影响）
ACC_PLUGIN_ID = "kira_accelerator"
QQBOT_PLUGIN_ID = "qqbot-fullmsg-bridge"

# 切块器用的 <msg> 扫描正则（模块级，避免每次调用重复编译）
# 属性部分懒惰匹配，且不吞掉自闭合的 /（对齐原实现的开口识别口径）
_MSG_OPEN_SEARCH_RE = re.compile(r"<msg(?:\s[^>]*?)?(/?)>")
_MSG_ANY_SEARCH_RE = re.compile(r"<msg(?:\s[^>]*?)?(/?)>|</msg\s*>")

# 标签定界符修复：`<<msg`（首尖括号打重）与 `<\/msg>`（反斜杠转义）
_DBL_ANGLE_RE = re.compile(r"<<(\w+)")
_BACKSLASH_TAG_RE = re.compile(r"<\\(/?)([a-zA-Z][\w-]*)>")
# 任意闭合标签（用于未闭合标签统计 / <msg> 深度前缀表）
_CLOSE_ANY_TAG_RE = re.compile(r"</([A-Za-z][\w-]*)\s*>")

# 最终可见文本里的孤儿残片：任意完整闭合标签，或工具协议特有的截断尾部。
# 只在整行/整条完全由这些 token 组成时清理，绝不做行内替换。
_VISIBLE_DEBRIS_TOKEN_RE = re.compile(
    r"(?:</([a-zA-Z_][\w.:-]*)[ \t]*>"
    r"|((?:tool_calls|function_calls|calls|functions|invoke|parameter)[ \t]*>))",
    re.IGNORECASE,
)
_VISIBLE_TOOL_DEBRIS_NAMES = frozenset({
    "tool_calls", "function_calls", "calls", "functions", "invoke", "parameter",
})
_VISIBLE_TOOL_FRAGMENT_MARKERS = ("calls", "invoke", "parameter", "functions")

# ========== 一次性配置迁移 ==========
#
# 1.5.0 把「处理 msg 外杂散内容」(strip_reasoning_block) 的默认值由 true 改为
# false：总开关打开时，模型写在 <msg> 外的**规划/心声**会被当成消息发出去。
# 对"把规划写到输出里"的模型，这是很尴尬的泄漏。
#
# 但只改 schema 默认值会产生歧义：框架 _ensure_plugin_config 只要发现配置
# 文件里缺少某个键，就会写入该键的默认值 —— 于是"从没配过"和"主动配成 false"
# 在文件里长得一模一样，无法区分该不该迁移。
#
# 所以这里用一个显式标记键来保证"只迁移一次"：
#   - 没有标记 + 没有显式配置 → 迁移为 false，并打标记
#   - 没有标记 + 已显式配置  → 尊重用户选择，只打标记
#   - 已有标记               → 什么都不做（用户之后怎么改都不再干预）
_MIGRATION_KEY = "_migrated_strip_reasoning_default"
_MIGRATION_VERSION = "1.5.1"
_STRIP_KEY = "strip_reasoning_block"
# v1.4.0 schema 的默认值（上游实测）。只有"当前值 == 这个"才迁移。
_LEGACY_DEFAULT = True

# 1.7.0 默认值迁移：
#   - fix_missing_msg: true → false（避免裸文本/内心戏被自动包成消息）
#   - tool_tag_rescue: false → true（统一工具搭救开关默认开启）
_MIGRATION_KEY_170 = "_migrated_v170_defaults"
_MIGRATION_VERSION_170 = "1.7.0"
_FIX_MSG_KEY = "fix_missing_msg"
_TOOL_RESCUE_KEY = "tool_tag_rescue"

# 当前活跃的插件实例（热重载后旧闭包也按新实例分派；弱引用避免泄漏）
_ACTIVE_PLUGIN_REF = None


def _get_active_plugin(fallback=None):
    """返回当前活跃插件实例；没有活跃实例时退回 fallback（旧实例）。"""
    ref = _ACTIVE_PLUGIN_REF
    inst = ref() if ref is not None else None
    if inst is not None and not getattr(inst, "_terminated", False):
        return inst
    return fallback


def _atomic_write_json(path, data) -> bool:
    """原子写 JSON：临时文件 + fsync + os.replace。

    框架自身的 save_config 是 `open(w)` 直写，写一半崩溃会丢整个配置。
    插件绝不走那条路 —— 迁移必须保证"要么完整写成，要么原文件不动"。
    """
    import os
    import tempfile
    d = os.path.dirname(str(path))
    try:
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".xmlfix_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, str(path))
            return True
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception as e:
        logger.error(f"[xml_tag_fixer] 原子写配置失败，保持原文件不动: {e}")
        return False


def _read_json(path) -> Optional[dict]:
    """读 JSON。任何异常都返回 None（调用方据此中止迁移，绝不覆盖）。"""
    import os
    if not os.path.isfile(str(path)):
        return None
    try:
        with open(str(path), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.error(f"[xml_tag_fixer] 读取配置失败，跳过迁移: {e}")
        return None


def migrate_config_once(config_path) -> Optional[str]:
    """把「处理 msg 外杂散内容」的默认值一次性迁移为 false。

    返回描述迁移结果的字符串（供日志），无需迁移时返回 None。

    安全约定（宁可不动，也不丢配置）：
      1. 读不到 / 解析不了现有配置 → 直接中止，不写任何东西
      2. 只增改 _STRIP_KEY 与 _MIGRATION_KEY 两个键，其余键原样保留
      3. 原子写（临时文件 + fsync + os.replace）
      4. 写回后重新解析校验，确认配置仍完整可读
      5. 任何一步失败 → 放弃迁移，保持原文件不变
    """
    import os

    cfg = _read_json(config_path)
    if cfg is None:
        # 文件不存在 = 全新安装，schema 默认值即 false，无需迁移
        # 存在但读不了 → 中止（绝不覆盖）
        return None

    if _MIGRATION_KEY in cfg:
        # ★ 已经迁移过 ⇒ 什么都不做。
        # 这是"只做一次"的关键：用户之后手动把开关打开，重载/重启都不会被改回。
        return None

    before = dict(cfg)
    cur = cfg.get(_STRIP_KEY, _LEGACY_DEFAULT)

    # 为什么不能靠"键是否存在"区分"用户配过"：
    #   框架 _ensure_plugin_config 只要发现配置缺某个键，就会写入该键的
    #   schema 默认值并立刻落盘 ⇒ 跑过 v1.4.0 的用户文件里**必然**已有
    #   该键，值为 v1.4.0 的默认值 True。两者在文件里完全无法区分。
    # 所以改用"值 == 旧版本默认值"当判据：
    #   - 值为旧默认 True  → 极大概率是框架补的 ⇒ 迁移为 False
    #   - 值已是 False     → 保持
    #   - 键不存在         → 设为 False
    # 代价：极少数**真的主动打开过**的用户会被改回 False（下面日志会提示怎么恢复）。
    if cur is not _LEGACY_DEFAULT:
        action = f"已是 {cur!r}，无需改动"
    else:
        cfg[_STRIP_KEY] = False
        action = ("由旧默认 true 迁移为 false（关闭 msg 外杂散内容；"
                  "需要原来的行为请到 WebUI 重新打开该开关）")

    cfg[_MIGRATION_KEY] = _MIGRATION_VERSION

    # 二次确认：除这两个键外不得有任何改动
    for k, v in before.items():
        if k in (_STRIP_KEY,):
            continue
        if cfg.get(k) != v:
            logger.error("[xml_tag_fixer] 迁移会改动其它键，已放弃")
            return None

    if not _atomic_write_json(config_path, cfg):
        return None

    # 写回后校验：配置必须仍然完整可读，且键数不少于迁移前
    check = _read_json(config_path)
    if check is None or len(check) < len(before):
        logger.error("[xml_tag_fixer] 迁移后校验失败（配置可能损坏），请手动检查")
        return None

    logger.info(f"[xml_tag_fixer] 配置迁移 1.5.0：{action}")
    return action


def migrate_config_v170(config_path) -> Optional[str]:
    """1.7.0 默认值一次性迁移（幂等、原子写、失败不覆盖）。

    迁移内容：
      - fix_missing_msg：旧默认 true → false（不再自动把裸文本/内心戏补成消息）
      - tool_tag_rescue：旧默认 false → true（统一工具搭救默认开启）

    与 1.5.1 迁移一样，用一个显式 marker 保证只做一次；之后用户怎么改都不再干预。
    """
    cfg = _read_json(config_path)
    if cfg is None:
        return None
    if _MIGRATION_KEY_170 in cfg:
        return None

    before = dict(cfg)
    actions = []

    cur_fix = cfg.get(_FIX_MSG_KEY, True)       # 旧 schema 默认 true
    if cur_fix is not False:
        cfg[_FIX_MSG_KEY] = False
        actions.append("fix_missing_msg: true→false（默认不再自动补 <msg>，防止暴露内心戏）")
    else:
        actions.append("fix_missing_msg: 已是 false，保持")

    cur_rescue = cfg.get(_TOOL_RESCUE_KEY, False)  # 旧 schema 默认 false
    if cur_rescue is not True:
        cfg[_TOOL_RESCUE_KEY] = True
        actions.append("tool_tag_rescue: false→true（统一工具搭救默认开启）")
    else:
        actions.append("tool_tag_rescue: 已是 true，保持")

    cfg[_MIGRATION_KEY_170] = _MIGRATION_VERSION_170

    # 二次确认：除目标键与 marker 外不得改动其它配置
    for k, v in before.items():
        if k in (_FIX_MSG_KEY, _TOOL_RESCUE_KEY):
            continue
        if cfg.get(k) != v:
            logger.error("[xml_tag_fixer] 1.7.0 迁移会改动其它键，已放弃")
            return None

    if not _atomic_write_json(config_path, cfg):
        return None

    check = _read_json(config_path)
    if check is None or len(check) < len(before):
        logger.error("[xml_tag_fixer] 1.7.0 迁移后校验失败（配置可能损坏），请手动检查")
        return None

    action = "；".join(actions)
    logger.info(f"[xml_tag_fixer] 配置迁移 1.7.0：{action}")
    return action


class XmlTagFixerPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.enabled = cfg.get("enabled", True)
        self.only_final = cfg.get("only_final_message", False)
        # text 包裹模式：blacklist（默认，只包落单文字+黑名单标签）/ whitelist（旧行为，除豁免外全包）
        self.wrap_mode = cfg.get("wrap_mode", "blacklist")
        if self.wrap_mode not in ("blacklist", "whitelist"):
            logger.warning(f"无法识别的 wrap_mode: {self.wrap_mode!r}，回退为 blacklist")
            self.wrap_mode = "blacklist"
        self.fix_missing_msg = cfg.get("fix_missing_msg", False)
        self.fix_double_brackets = cfg.get("fix_double_brackets", True)
        # 还原 `<\/msg>` 这类反斜杠转义的标签定界符（模型从 JSON/正则习惯串味）
        self.fix_backslash_tags = cfg.get("fix_backslash_tags", True)
        self.fix_at_tag_format = cfg.get("fix_at_tag_format", True)
        self.convert_text_at_to_tag = cfg.get("convert_text_at_to_tag", False)
        # 提取 text 内嵌套的 at 标签为 msg 直接子元素（模型常把 at 写进 text 里导致失效）
        self.extract_at_from_text = cfg.get("extract_at_from_text", True)
        self.escape_special_chars = cfg.get("escape_special_chars", True)
        self.escape_code_fences = cfg.get("escape_code_fences", True)
        self.fallback_wrap_text = cfg.get("fallback_wrap_text", True)
        self.fallback_strip_tags = cfg.get("fallback_strip_tags", True)
        self.flatten_no_wrap_tags = cfg.get("flatten_no_wrap_tags", True)
        self.fix_record_split = cfg.get("fix_record_split", True)
        self.split_blank_line_messages = cfg.get("split_blank_line_messages", False)
        self.merge_marker_span_msgs = cfg.get("merge_marker_span_msgs", True)
        # 「处理 msg 外杂散内容」总开关（键名保留 strip_reasoning_block 兼容旧配置）
        # 1.5.0 起默认关闭：打开时模型写在 <msg> 外的**规划/心声**会被当成消息发出。
        self.handle_stray_content = cfg.get("strip_reasoning_block", False)
        # msg 外裸文本处置（仅在 fix_missing_msg / handle_stray_content 都关闭时生效）：
        #   keep      默认：不处理，原样保留在历史里（框架本来就不发送没有 <msg> 的裸文本）
        #   drop      ：丢弃这些裸文本
        #   reasoning ：转存到模型思考区（reasoning_content），不进消息也不丢历史
        self.stray_text_policy = cfg.get("stray_text_policy", "keep")
        if self.stray_text_policy not in ("keep", "drop", "reasoning"):
            logger.warning(
                f"无法识别的 stray_text_policy: {self.stray_text_policy!r}，回退为 keep")
            self.stray_text_policy = "keep"
        self._terminated = False
        self._tag_cache: dict = {}
        #: 当前请求的 TagSet 活引用（弱引用）。有些插件（如 gamehub 的动态 root 标签）
        #: 在本插件 MEDIUM 钩子**之后**才把标签注册进请求级 tag_set，快照会漏；
        #: 保留引用即可在响应时实时查询，避免把已注册标签误判成未注册。
        self._live_tag_set = None
        # @on.llm_request 缓存的已注册标签名（区分 msg 级 / root 级），
        # 用于杂散内容按身份分流：已注册标签内容绝不转义，未注册标签内部整体转义。
        # 初始值填入框架内置标签：即使缓存尚未刷新（异常/首次），内置功能标签也受保护
        self._registered_msg_tags: set = {
            "text", "image", "at", "reply", "forward", "emoji",
            "record", "file", "video", "poke", "json",
        }
        self._registered_root_tags: set = set()
        # 排除的邮箱域名后缀（额外保护）。
        # 未配置 / 配成 null → 用默认表；显式配成空列表 → 尊重用户（不再回退默认）。
        _domains = cfg.get("text_at_exclude_domains")
        if _domains is None:
            _domains = ["com", "cn", "net", "org", "edu", "gov", "io",
                        "co", "uk", "jp", "de", "fr", "ru"]
        elif not isinstance(_domains, (list, tuple, set)):
            _domains = [str(_domains)]
        self.text_at_exclude_domains = [str(d).strip() for d in _domains if str(d).strip()]
        # 框架内置媒体/控制标签：内容不是普通文本，完全不递归、不包裹
        self.IGNORE_TAGS = {
            "file", "record", "video", "image", "sticker", "forward", "reply", "reasoning",
            "at", "face", "json", "lightapp", "animation", "poke", "node", "location", "share",
            "voice", "shortvideo", "gif", "cardimage", "tts", "pe", "redbag", "emoji", "img", "selfie"
        }
        # 不包裹 <text> 的自定义标签：内置 mimo_tts + 用户配置（宽容归一化）
        self.BUILTIN_NO_WRAP_TAGS = {"mimo_tts"}
        self.no_wrap_tags = set(self.BUILTIN_NO_WRAP_TAGS)
        for item in (cfg.get("no_wrap_tags") or ["mimo_tts"]):
            name = self._normalize_tag_name(item)
            if name:
                self.no_wrap_tags.add(name)
            elif item and str(item).strip():
                logger.debug(f"忽略无法识别的 no_wrap_tags 配置项: {item!r}")

        # 强制包裹黑名单（仅 blacklist 模式生效）：名单内标签里的文字强制包进 <text>
        # 优先级 IGNORE_TAGS > no_wrap_tags > force_wrap_tags：重复时赦免优先
        self.force_wrap_tags = set()
        for item in (cfg.get("force_wrap_tags") or []):
            name = self._normalize_tag_name(item)
            if name:
                self.force_wrap_tags.add(name)
            elif item and str(item).strip():
                logger.debug(f"忽略无法识别的 force_wrap_tags 配置项: {item!r}")
        self.force_wrap_tags -= self.IGNORE_TAGS
        self.force_wrap_tags -= self.no_wrap_tags

        # ── 工具调用搭救（tool_rescue）─────────────────────────────────
        # 模型把工具调用写成文本（自造 XML 标签 / DSML 泄漏 / Harmony 频道 / 残引号 XML）
        # 时，在响应边界翻译成框架原生 tool_calls —— 执行/回灌/续跑全走框架原生路径。
        # 1.7.0 起统一为一个总开关（旧 rescue_dsml / rescue_xml_tooltag 键忽略）。
        self.tool_tag_rescue = cfg.get("tool_tag_rescue", True)
        # 内部兼容属性：统一开关开启时全部形态都启用（旧配置细项不再生效）
        self.rescue_dsml = True
        self.rescue_xml_tooltag = True
        # 搭救成功后的提示记录：默认关；开启也只用 persist=False 的当轮提示
        # （不写长期记忆、不落历史存档 —— 下轮即消失，零污染）。
        self.rescue_feedback = cfg.get("rescue_feedback", False)
        self.rescue_deny = [str(x) for x in (cfg.get("rescue_deny") or [])]
        # 工具调用碎片清理（invoke/parameter/calls 闭合符与 DSML 标记，裸/转义形态）。
        # 消息卫生项，与搭救开关独立：模型退化 flood 时几百条残片会让消息变垃圾场。
        self.strip_tool_debris = cfg.get("strip_tool_debris", True)
        self._rescue = None          # ToolRescue 实例（initialize 时创建）
        self._rescue_notes = []      # 待注入的当轮提示（下轮 on_llm_request 消费）

        self._mimo_checked = False
        # 流式协同只保存“自己挂上去的那一层”，卸载时绝不误拆其他插件包装。
        self._acc_instance = None
        self._acc_original_make_engine = None
        self._qq_preview_instance = None
        self._qq_preview_original = None

    # ========== 标签定界符修复（双尖括号 / 反斜杠转义）==========

    def _known_tag_names(self) -> set:
        """当前环境里"确实算标签"的名字集合。"""
        return (
            self.IGNORE_TAGS
            | self._registered_msg_tags
            | self._registered_root_tags
            | self.no_wrap_tags
            | self.force_wrap_tags
            | {"msg", "text"}
        )

    def _is_tag_like(self, name: str, xml_str: str) -> bool:
        """判断某个名字"确实像标签"，用于给 `<<name` / `<\\name>` 的还原把关。

        判据（任一成立即可）：
        1. 在已知标签名单里（框架内置 / 本次请求已注册 / 用户配置的豁免名单）；
        2. 文本别处存在**同名的闭合标签** `</name>` ——
           模型写错开口却写对闭合是最常见形态（`<<msg>...</msg>`）。

        ⚠ 不能用"别处存在 `<name`"当判据：`a<<b` 里那个被折叠出来的
        `<b` 自身就会让判据自匹配，等于没判据。闭合标签的形态唯一，
        不会被开口修复操作本身制造出来。
        """
        return name in self._known_tag_names() or f"</{name}>" in xml_str

    def _apply_backslash_tags(self, xml_str: str) -> str:
        r"""把 `<\/msg>` / `<\\msg>` 这类"反斜杠转义定界符"还原成真标签。

        模型从 JSON/正则习惯串味过来时，会把闭合标签写成 `<\/msg>`。
        旧版对此毫无处理 —— 它被 _escape_specials 当成普通文本，
        转义成 `&lt;\/msg&gt;` 后原样发出去，用户就在消息末尾看到一串
        `<\/msg>` 乱码（即 issue 截图里的现象）。

        只匹配 `<` + 反斜杠 + 可选 `/` + 合法标签名 + `>` 的形态；
        且仅当该名字"确实像标签"（在已知名单里，或别处以正常形态出现过）
        才还原，避免误伤 `C:\\dir` 之类的普通文本。

        ⚠ 此步必须排在 _escape_code_fences 之后：围栏内此刻已是 `&lt;`，
        因此代码里的 `<\/msg>` 作为原文保留，不会被改写。
        """
        def _repl(m):
            slash, name = m.group(1), m.group(2)
            if not self._is_tag_like(name, xml_str):
                return m.group(0)
            logger.debug(f"已还原反斜杠转义的标签 <\\{slash}{name}>")
            return f"<{slash}{name}>"

        return _BACKSLASH_TAG_RE.sub(_repl, xml_str)

    def _fix_double_brackets_safe(self, xml_str: str) -> str:
        """`<<msg` → `<msg`，但**不再无差别吞掉 `<<`**。

        旧实现 `re.sub(r'<<(\\w+)', r'<\\1')` 不判断右侧是不是真标签，
        会把普通文本里的比较/移位运算符一起吃掉：
        `a<<b` → `a<b`（丢一个 `<`）、`1<<2` → `1<2`、`vector<<T>` → `vector<T>`。
        这是内容损坏，不是修复。

        新判据：仅当 `<<name` 的 name 确实是标签（在已知名单内，
        或本文本别处存在同名闭合标签 `</name>`）时才折叠 ——
        不能只看"别处有 `<name`"，那会被自身折叠结果带来自匹配。
        """
        if not self.fix_double_brackets:
            return xml_str

        def _repl(m):
            name = m.group(1)
            if self._is_tag_like(name, xml_str):
                return f"<{name}"
            return m.group(0)

        return _DBL_ANGLE_RE.sub(_repl, xml_str)

    @staticmethod
    def _normalize_tag_name(item) -> str:
        """宽容地把用户盲填的内容归一化为纯标签名。

        mimo_tts / <mimo_tts> / </mimo_tts> / <mimo_tts voice="x"> / ' Mimo_TTS '
        都能识别为 mimo_tts；提取不出合法名字的返回空串。
        """
        if not item:
            return ""
        s = str(item).strip().lower()
        s = re.sub(r"^</?", "", s)
        s = re.sub(r"/?>$", "", s)
        m = re.match(r"[a-z0-9_]+", s)
        return m.group(0) if m else ""

    async def initialize(self):
        global _ACTIVE_PLUGIN_REF
        self._terminated = False
        # 迁移必须在安装搭救/协同之前跑完：旧用户 tool_tag_rescue false→true 要本轮生效
        self._run_config_migration()
        _ACTIVE_PLUGIN_REF = weakref.ref(self)
        if self.tool_tag_rescue:
            try:
                try:
                    from .tool_rescue import ToolRescue
                except ImportError:
                    from tool_rescue import ToolRescue
                self._rescue = ToolRescue(self)
                self._rescue.install()
            except Exception:
                logger.exception("[xml_tag_fixer] 工具搭救安装失败（不影响修复主功能）")
                self._rescue = None
        logger.info(f"XmlTagFixerPlugin initialized (mode={self.wrap_mode}, force_wrap={sorted(self.force_wrap_tags)}, "
                    f"only_final={self.only_final}, fix_msg={self.fix_missing_msg}, "
                    f"double_brackets={self.fix_double_brackets}, fix_at={self.fix_at_tag_format}, "
                    f"convert_at={self.convert_text_at_to_tag}, escape={self.escape_special_chars}, "
                    f"fallback={self.fallback_wrap_text}, no_wrap={sorted(self.no_wrap_tags)}, "
                    f"flatten={self.flatten_no_wrap_tags}, record_split={self.fix_record_split}, "
                    f"split_blank={self.split_blank_line_messages}, stray={self.handle_stray_content}, "
                    f"stray_policy={self.stray_text_policy}, "
                    f"tool_rescue={self.tool_tag_rescue and self._rescue is not None})")
        self._try_takeover_mimo()
        self._try_attach_stream_peers()

    def _sync_manager_config(self, cfg: dict) -> None:
        """把迁移后的配置同步到 PluginManager 的内存缓存 plugin_configs。

        框架 init_plugin 会先把 cfg 放进 plugin_configs 再调 initialize()；WebUI
        读的是这份缓存。不同步的话界面仍显示旧默认值，用户改任一设置点保存时，
        整份旧配置（连同迁移 marker）会被写回文件 ⇒ 迁移被永久回滚，隐私默认失效。
        """
        try:
            mgr = getattr(self.ctx, "plugin_mgr", None)
            cache = getattr(mgr, "plugin_configs", None)
            if not isinstance(cache, dict):
                return
            keys = (_STRIP_KEY, _FIX_MSG_KEY, _TOOL_RESCUE_KEY,
                    _MIGRATION_KEY, _MIGRATION_KEY_170)
            entry = cache.get(PLUGIN_ID)
            if isinstance(entry, dict):
                for k in keys:
                    if k in cfg:
                        entry[k] = cfg[k]
            elif entry is None:
                cache[PLUGIN_ID] = dict(cfg)
        except Exception:
            logger.debug("[xml_tag_fixer] 同步迁移结果到插件管理器缓存失败（忽略）",
                         exc_info=True)

    def _run_config_migration(self) -> None:
        """执行一次性配置迁移（幂等），并让当前会话立即采用迁移后的值。

        1.5.1（strip_reasoning_block）与 1.7.0（fix_missing_msg / tool_tag_rescue）
        各只生效一次；之后无论用户怎么改都不再干预。
        迁移失败一律静默降级（保持原配置与原行为），绝不影响插件可用性。
        """
        try:
            path = self._resolve_config_path()
            if path is None:
                logger.debug("[xml_tag_fixer] 无法定位插件配置文件，跳过迁移")
                return
            a1 = migrate_config_once(path)
            a2 = migrate_config_v170(path)
            if a1 is None and a2 is None:
                return
            # ★ 迁移改的是文件，但本实例字段在 __init__ 时就读定了 ⇒ 必须回填
            cfg = _read_json(path)
            if isinstance(cfg, dict):
                if _STRIP_KEY in cfg:
                    self.handle_stray_content = cfg[_STRIP_KEY]
                if isinstance(cfg.get(_FIX_MSG_KEY), bool):
                    self.fix_missing_msg = cfg[_FIX_MSG_KEY]
                if isinstance(cfg.get(_TOOL_RESCUE_KEY), bool):
                    self.tool_tag_rescue = cfg[_TOOL_RESCUE_KEY]
                logger.info(
                    f"[xml_tag_fixer] 迁移后当前会话立即采用 strip={self.handle_stray_content}, "
                    f"fix_missing_msg={self.fix_missing_msg}, "
                    f"tool_tag_rescue={self.tool_tag_rescue}")
                self._sync_manager_config(cfg)
        except Exception as e:
            logger.error(f"[xml_tag_fixer] 配置迁移异常（已忽略，保持原配置）: {e}")

    @staticmethod
    def _resolve_config_path():
        """定位 data/config/plugins/xml_tag_fixer.json。

        框架布局：`get_config_path()/plugins/<plugin_id>.json`
        （见 core/plugin/manager.py 的 PLUGIN_CONFIG_DIR）。
        只做定位，不做任何猜测性写入。
        """
        try:
            from core.utils.path_utils import get_config_path
            return get_config_path() / "plugins" / f"{PLUGIN_ID}.json"
        except Exception:
            return None

    async def terminate(self):
        global _ACTIVE_PLUGIN_REF
        self._terminated = True
        self._live_tag_set = None
        if _ACTIVE_PLUGIN_REF is not None and _ACTIVE_PLUGIN_REF() is self:
            _ACTIVE_PLUGIN_REF = None
        self._detach_stream_peers()
        self._restore_mimo()
        if self._rescue is not None:
            try:
                self._rescue.uninstall()
            except Exception:
                logger.exception("[xml_tag_fixer] 工具搭救卸载异常")
            self._rescue = None
        logger.info("XmlTagFixerPlugin terminated")

    @on.loaded()
    async def _on_loaded(self, *_):
        # 所有插件加载完成后再检测一次（覆盖协同插件比本插件后加载的情况）
        self._try_takeover_mimo()
        self._try_attach_stream_peers()

    def _try_takeover_mimo(self):
        """接管 MiMo TTS 插件的格式修复：将其 auto_format_fix 运行时置 False。

        本插件的 flatten_no_wrap_tags 与 fix_record_split 已完整覆盖 mimo 的
        标签摊平与语音拆分（after_xml_parse 阶段的 Record 不区分来源标签），
        两边同时做会重复处理。仅运行时改实例属性，不写 mimo 的配置文件。
        若本插件对应能力被关闭，则不动 mimo，避免修复能力出现空窗。
        """
        if self._mimo_checked:
            return
        try:
            inst = self.ctx.get_plugin_inst(MIMO_PLUGIN_ID)
        except Exception:
            return
        if inst is None:
            return
        self._mimo_checked = True
        if getattr(inst, "auto_format_fix", False):
            if self.flatten_no_wrap_tags and self.fix_record_split:
                inst.auto_format_fix = False
                try:
                    inst._xtf_auto_format_disabled_by = self
                except Exception:
                    pass
                logger.info("已接管 MiMo TTS 的格式修复（标签摊平 + 语音拆分由本插件处理），"
                            "mimo 插件的 auto_format_fix 已运行时关闭")

    def _restore_mimo(self):
        """terminate 时还原我们运行时关掉的 mimo auto_format_fix（仅还原自己改的）。"""
        try:
            inst = self.ctx.get_plugin_inst(MIMO_PLUGIN_ID)
        except Exception:
            return
        if inst is None:
            return
        try:
            if getattr(inst, "_xtf_auto_format_disabled_by", None) is self:
                inst.auto_format_fix = True
                delattr(inst, "_xtf_auto_format_disabled_by")
                logger.info("已还原 MiMo TTS 的 auto_format_fix（本插件已停用/卸载）")
        except Exception:
            logger.debug("[xml_tag_fixer] 还原 mimo auto_format_fix 失败（忽略）",
                         exc_info=True)

    # ========== 可选流式协同（acc 抢发 / QQ 官方 token 预览）==========

    def _try_attach_stream_peers(self):
        """在请求开始前挂接流式协同；插件不存在/接口变化时自然跳过。"""
        if not self.enabled:
            return
        for attach in (self._try_attach_acc, self._try_attach_qq_preview):
            try:
                attach()
            except Exception:
                logger.debug(f"[xml_tag_fixer] 流式协同挂接跳过: {attach.__name__}",
                             exc_info=True)
        # 加速器自身重载可能留下 1 层已终止的 guard（被我们的补丁压着）→ 顺手清掉
        try:
            if self._rescue is not None:
                self._rescue.prune_dead_acc_guard()
        except Exception:
            logger.debug("[xml_tag_fixer] 清理旧加速器 guard 层跳过", exc_info=True)

    def _try_revive_acc_wrapper(self, node, acc_ref=None) -> bool:
        """把「已终止旧实例」留下的本插件 acc 包装层就地复活：把闭包里的插件
        实例（自由变量 `self`）改指当前活跃实例。成功返回 True。

        为什么必须就地改闭包：本插件的包装函数可能被别的插件（输出改写器）
        的闭包提前捕获，或记录在它自己的属性里；只改父节点属性影响不到
        已经捕获的行为，而在别人外层再叠一层又会让每次重载多一层、
        旧实例被旧闭包滞留。改同一个函数对象的闭包单元对两边同时生效。
        """
        try:
            if getattr(node, "__self__", None) is not None:
                return False        # bound method 没法写 owner 属性，交给重建路径
            closure = getattr(node, "__closure__", None) or ()
            names = getattr(getattr(node, "__code__", None), "co_freevars", ()) or ()
            if not names or len(closure) != len(names):
                return False
            changed = False
            for nm, cell in zip(names, closure):
                try:
                    cur = cell.cell_contents
                except ValueError:
                    continue
                if nm == "self":
                    if getattr(cur, "_terminated", False):
                        cell.cell_contents = self
                        changed = True
                elif nm == "acc_ref" and acc_ref is not None and cur is not acc_ref:
                    if getattr(cur, "_make_engine", None) is not None:   # 原来是 acc 实例
                        cell.cell_contents = acc_ref
                        changed = True
            if changed:
                try:
                    node._xtf_acc_owner = self
                except Exception:
                    return False    # owner 改不动 ⇒ 不算复活成功，让上层重建一层
            return changed
        except Exception:
            logger.debug("[xml_tag_fixer] acc 旧包装层就地复活失败（改用重建）", exc_info=True)
            return False

    def _revive_dead_acc_layers(self, node, inst, acc_ref=None, depth: int = 0, seen=None):
        """把 acc 工厂链里「属于已 terminate 旧实例」的本插件层就地复活为活跃层。

        热重载/热更新后旧层还在链上：旧模块的全局引用已清空，那一层拿不到
        活跃实例 ⇒ 已缓存代理的抢发清理与 on_complete 搭救静默失效。
        别的插件（如输出改写器）可能把我们包在中间、并用 `_owr_original` /
        `_acc_original` 串链：沿属性下探，能就地复活就绝不替换（不叠新层）；
        只有闭包形状不符、无法就地复活时才退回「用活跃实例重建一层」。
        """
        if node is None or depth > 8:
            return node
        if seen is None:
            seen = set()
        if id(node) in seen:
            return node
        seen.add(id(node))
        owner = getattr(node, "_xtf_acc_owner", None)
        if owner is not None:
            if not getattr(owner, "_terminated", False):
                return node                      # 活跃层：保持
            if self._try_revive_acc_wrapper(node, acc_ref):
                return node                      # 已就地复活（同一个函数对象）
            inner = getattr(node, "_xtf_acc_original", None)
            if inner is None or inner is node:
                return node
            return self._build_acc_engine_factory(
                self._revive_dead_acc_layers(inner, inst, acc_ref, depth + 1, seen), acc_ref or inst)
        for attr in ("_xtf_acc_original", "_owr_original", "_acc_original"):
            inner = getattr(node, attr, None)
            if inner is None or inner is node:
                continue
            fixed = self._revive_dead_acc_layers(inner, inst, acc_ref, depth + 1, seen)
            if fixed is not inner:
                try:
                    setattr(node, attr, fixed)
                except Exception:
                    logger.debug("[xml_tag_fixer] 复活 acc 失效层失败（忽略）", exc_info=True)
            return node
        return node

    @staticmethod
    def _live_plugin_from_acc(acc, fallback):
        """从 acc 实例当前的 `_make_engine` 链上找活跃插件实例。

        旧模块遗留的闭包看不到新模块的全局引用，通过 acc 实例兜底，
        让旧闭包也能把协同工作转交给新实例（热重载后不失效）。
        """
        try:
            cur = getattr(acc, "_make_engine", None)
        except Exception:
            return fallback
        seen = set()
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            owner = getattr(cur, "_xtf_acc_owner", None)
            if owner is not None and not getattr(owner, "_terminated", False):
                return owner
            nxt = None
            for attr in ("_xtf_acc_original", "_owr_original", "_acc_original"):
                cand = getattr(cur, attr, None)
                if cand is not None and cand is not cur:
                    nxt = cand
                    break
            if nxt is None:
                break
            cur = nxt
        return fallback

    @staticmethod
    def _acc_factory_chain_has_xtf(fn, depth: int = 0, seen=None) -> bool:
        """探测 acc 引擎工厂链里是否已有本插件的包装层（含旧实例）。"""
        if fn is None or depth > 8:
            return False
        if getattr(fn, "_xtf_acc_owner", None) is not None:
            return True
        if seen is None:
            seen = set()
        if id(fn) in seen:
            return False
        seen.add(id(fn))
        for attr in ("_owr_original", "_xtf_acc_original", "_acc_original"):
            inner = getattr(fn, attr, None)
            if inner is not None and inner is not fn:
                if XmlTagFixerPlugin._acc_factory_chain_has_xtf(inner, depth + 1, seen):
                    return True
        return False

    @staticmethod
    def _acc_factory_chain_has_live_xtf(fn, depth: int = 0, seen=None) -> bool:
        """链上是否有「还活着」的本插件层（已终止旧实例的层不算）。

        与 `_acc_factory_chain_has_xtf` 的区别：热重载后旧层仍然在链上，
        但它的 owner 已 terminate；此时必须补一层新的活跃层，否则协同永远失效。
        其它插件的包装层会用 `_owr_original` / `_acc_original` 串起来，这里一并穿透。
        """
        if fn is None or depth > 8:
            return False
        owner = getattr(fn, "_xtf_acc_owner", None)
        if owner is not None:
            return not getattr(owner, "_terminated", False)
        if seen is None:
            seen = set()
        if id(fn) in seen:
            return False
        seen.add(id(fn))
        for attr in ("_owr_original", "_xtf_acc_original", "_acc_original"):
            inner = getattr(fn, attr, None)
            if inner is not None and inner is not fn:
                if XmlTagFixerPlugin._acc_factory_chain_has_live_xtf(inner, depth + 1, seen):
                    return True
        return False

    def _build_acc_engine_factory(self, base, acc=None):
        """构建 acc 引擎工厂包装；闭包按当前活跃实例分派（热重载后自动跟随）。"""
        acc_ref = acc if acc is not None else getattr(base, "__self__", None)

        def make_engine(request=None):
            engine = base(request)
            plugin = _get_active_plugin(self)
            if plugin is self and getattr(plugin, "_terminated", False):
                # 本闭包来自已重载的旧模块：转交给 acc 上当前的活跃实例
                plugin = XmlTagFixerPlugin._live_plugin_from_acc(acc_ref, plugin)
            if plugin is None or not getattr(plugin, "enabled", False) \
                    or getattr(plugin, "_terminated", False):
                return engine
            try:
                plugin._instrument_acc_engine(engine, request)
            except Exception:
                logger.exception("[xml_tag_fixer] acc 引擎协同异常（按原引擎放行）")
            return engine

        make_engine._xtf_acc_owner = self
        make_engine._xtf_acc_original = base
        return make_engine

    def _patch_cached_acc_proxies(self, inst) -> int:
        """把 acc 已缓存代理的 _engine_factory 补上本插件层。

        acc 的 LLMClientProxy 在创建时捕获当时的 _make_engine 绑定方法并按
        (provider, model) 长期缓存；插件热重载/后启用/acc 重载后，已有代理不会
        自动看到新的 _make_engine ⇒ 抢发清理与 on_complete 搭救会被整条绕过。
        这里只给“链上完全没有本插件层”的代理补一层；已有旧实例层的由活跃实例
        分派自动接管（不重复叠加）。
        """
        cache = getattr(inst, "_proxy_cache", None)
        if not isinstance(cache, dict) or not cache:
            return 0
        patched = 0
        for proxy in list(cache.values()):
            try:
                cur = getattr(proxy, "_engine_factory", None)
                if not callable(cur):
                    continue
                # 链上「已终止旧实例」的层就地换成活跃层（不叠在别人外层之上）
                revived = self._revive_dead_acc_layers(cur, inst, inst)
                if revived is not cur:
                    try:
                        object.__setattr__(proxy, "_engine_factory", revived)
                    except Exception:
                        try:
                            proxy._engine_factory = revived
                        except Exception:
                            continue
                    cur = revived
                    patched += 1
                # 只认「还活着」的本插件层：旧实例残留的层不能挡住补挂
                if self._acc_factory_chain_has_live_xtf(cur):
                    continue
                new_factory = self._build_acc_engine_factory(cur, inst)
                try:
                    object.__setattr__(proxy, "_engine_factory", new_factory)
                except Exception:
                    try:
                        proxy._engine_factory = new_factory
                    except Exception:
                        continue
                patched += 1
            except Exception:
                continue
        return patched

    def _try_attach_acc(self):
        """包装 acc 的引擎工厂：抢发前清残片，完成时接工具搭救。

        只操作当前 acc 实例；原 emit/on_complete 全部保留。正常段内容不变，
        纯残片按“已处理但无需投递”返回 True，让 acc 的防重复台账保持一致。
        """
        try:
            inst = self.ctx.get_plugin_inst(ACC_PLUGIN_ID)
        except Exception:
            return
        if inst is None:
            return
        current = getattr(inst, "_make_engine", None)
        if not callable(current):
            return
        # 先把链上「已终止旧实例」的本插件层就地复活为活跃层（任意深度）
        revived = self._revive_dead_acc_layers(current, self, inst)
        if revived is not current:
            try:
                inst._make_engine = revived
                current = revived
            except Exception:
                logger.debug("[xml_tag_fixer] acc 工厂链复活失败（忽略）", exc_info=True)
        if getattr(current, "_xtf_acc_owner", None) is self:
            self._acc_instance = inst
            self._acc_original_make_engine = getattr(current, "_xtf_acc_original", None)
            patched = self._patch_cached_acc_proxies(inst)
            if patched:
                logger.info(f"[xml_tag_fixer] 已补挂 {patched} 个 acc 缓存代理的协同层")
            return
        if self._acc_instance is inst:
            # 已有别的插件包在我们外层：不重复叠加，但要确保缓存代理有本插件层
            patched = self._patch_cached_acc_proxies(inst)
            if patched:
                logger.info(f"[xml_tag_fixer] 已补挂 {patched} 个 acc 缓存代理的协同层")
            return
        if self._acc_factory_chain_has_live_xtf(current):
            # 链上已有活跃的本插件层（刚复活的那层，或被别的插件压在中间）：
            # 不重复叠加，只把缓存代理补齐
            self._acc_instance = inst
            self._acc_original_make_engine = None
            patched = self._patch_cached_acc_proxies(inst)
            if patched:
                logger.info(f"[xml_tag_fixer] 已补挂 {patched} 个 acc 缓存代理的协同层")
            return
        original = getattr(current, "_xtf_acc_original", current)
        make_engine = self._build_acc_engine_factory(original, inst)
        inst._make_engine = make_engine
        self._acc_instance = inst
        self._acc_original_make_engine = original
        patched = self._patch_cached_acc_proxies(inst)
        logger.info("[xml_tag_fixer] 已接入 acc 抢发残片清理与工具搭救协同"
                    + (f"（补挂 {patched} 个缓存代理）" if patched else ""))

    def _instrument_acc_engine(self, engine, request):
        if getattr(engine, "_xtf_acc_instrumented", False):
            return
        acc_ref = self._acc_instance
        original_emit = getattr(engine, "emit", None)
        if callable(original_emit):
            async def emit_clean(seg):
                plugin = _get_active_plugin(self)
                if plugin is self and getattr(plugin, "_terminated", False):
                    plugin = XmlTagFixerPlugin._live_plugin_from_acc(acc_ref, plugin)
                if plugin is None or not getattr(plugin, "enabled", False) \
                        or getattr(plugin, "_terminated", False):
                    return await original_emit(seg)
                try:
                    cleaned = "\n".join(plugin._clean_orphan_debris_blocks([seg]))
                except Exception:
                    logger.exception("[xml_tag_fixer] acc 抢发清理异常（按原段放行）")
                    return await original_emit(seg)
                if not cleaned:
                    # 纯残片不投递，但必须让 acc 视为已消费，避免后续引擎停发/框架重发。
                    logger.debug("[xml_tag_fixer] acc 抢发段仅含残片，已静默消费")
                    return True
                return await original_emit(cleaned)
            engine.emit = emit_clean

        previous = getattr(engine, "on_complete", None)

        def complete(resp):
            plugin = _get_active_plugin(self)
            if plugin is self and getattr(plugin, "_terminated", False):
                plugin = XmlTagFixerPlugin._live_plugin_from_acc(acc_ref, plugin)
            active = (plugin is not None and getattr(plugin, "enabled", False)
                      and not getattr(plugin, "_terminated", False))
            try:
                # 与普通 chat 包装同一请求级闸门：摘要/决策等无工具直调不翻译。
                if active:
                    rescue = getattr(plugin, "_rescue", None)
                    if rescue is None:
                        try:
                            from .tool_rescue import _ACTIVE_RESCUE
                        except ImportError:
                            from tool_rescue import _ACTIVE_RESCUE
                        rescue = _ACTIVE_RESCUE
                    try:
                        try:
                            from .tool_rescue import _request_has_tools
                        except ImportError:
                            from tool_rescue import _request_has_tools
                        has_tools = _request_has_tools(request)
                    except Exception:
                        has_tools = bool(getattr(request, "tools", None) or getattr(request, "tool_set", None))
                    if rescue is not None and not getattr(rescue, "_terminated", False) and has_tools:
                        rescue.translate(resp, request)
            except Exception:
                logger.exception("[xml_tag_fixer] acc 工具搭救异常（保留原响应）")
            try:
                # acc 台账原本记录未清理段；若本轮会经过最终修复，必须同步成同一形态，
                # 否则“抢发的是清理文、台账是原始文”会导致混合正文段剥离失败并重复。
                # only_final 跳过带工具步时保留原台账，因为最终 text_response 不会被改写。
                if active and not (plugin.only_final and getattr(resp, "tool_calls", None)):
                    segs = getattr(resp, "_accel_early_sent_segments", None)
                    if isinstance(segs, list):
                        resp.__dict__["_accel_early_sent_segments"] = [
                            "\n".join(plugin._clean_orphan_debris_blocks([seg])) for seg in segs
                        ]
            except Exception:
                logger.exception("[xml_tag_fixer] acc 抢发台账规范化异常（保留原台账）")
            if previous is not None:
                previous(resp)
        engine.on_complete = complete
        engine._xtf_acc_instrumented = True

    def _try_attach_qq_preview(self):
        """清理 QQ 官方 bot 的 token 预览文字，不碰原始 XML 与权威发送。"""
        try:
            inst = self.ctx.get_plugin_inst(QQBOT_PLUGIN_ID)
        except Exception:
            return
        manager = getattr(inst, "c2c_stream", None) if inst is not None else None
        current = getattr(manager, "observe_raw", None)
        if not callable(current):
            return
        if getattr(current, "_xtf_qq_owner", None) is self:
            self._qq_preview_instance = manager
            self._qq_preview_original = current._xtf_qq_original
            return
        if self._qq_preview_instance is manager:
            return
        original = getattr(current, "_xtf_qq_original", current)
        func = getattr(original, "__func__", original)
        display = getattr(func, "__globals__", {}).get("display_text_of")
        if not callable(display):
            return

        def observe_raw(adapter, client, target, msg_id, raw):
            plugin = _get_active_plugin(self)
            if plugin is None or not getattr(plugin, "enabled", False) \
                    or getattr(plugin, "_terminated", False):
                return original(adapter, client, target, msg_id, raw)
            # 原始 `</use>` 本就会被 display_text_of 截掉；只检查实体和工具截断候选。
            if raw and not any(x in raw for x in ("&lt;", "&gt;", "&#")):
                folded = raw.lower()
                if not any(x in folded for x in _VISIBLE_TOOL_FRAGMENT_MARKERS):
                    return original(adapter, client, target, msg_id, raw)
            try:
                shown = display(raw)
                if not plugin.fallback_strip_tags:
                    return original(adapter, client, target, msg_id, raw)
                decoded = xml_unescape(shown, {"&quot;": '"', "&apos;": "'"})
                cleaned = plugin._clean_orphan_debris_text(decoded)
                if cleaned == decoded:
                    cleaned = shown       # 普通实体正文保持原预览，不做额外规范化
            except Exception:
                return original(adapter, client, target, msg_id, raw)
            if cleaned == shown:
                return original(adapter, client, target, msg_id, raw)
            if not cleaned:
                return None               # 纯残片预览不创建流，也不留下垃圾帧
            result = original(adapter, client, target, msg_id, raw)
            try:
                # observe_raw 是同步函数；在后台 flusher 运行前替换为权威清理文本。
                sess = manager._sessions.get(target)
                if sess is not None and sess.value == shown:
                    sess.value = cleaned
            except Exception:
                logger.debug("[xml_tag_fixer] QQ 预览清理后同步失败（保留原流程）",
                             exc_info=True)
            return result

        observe_raw._xtf_qq_owner = self
        observe_raw._xtf_qq_original = original
        manager.observe_raw = observe_raw
        self._qq_preview_instance = manager
        self._qq_preview_original = original
        logger.info("[xml_tag_fixer] 已接入 QQ 官方 bot 流式预览残片清理")

    def _detach_stream_peers(self):
        """只还原本实例装上的包装；其他插件后装的层不动。"""
        inst, original = self._acc_instance, self._acc_original_make_engine
        if inst is not None and original is not None:
            try:
                if getattr(inst._make_engine, "_xtf_acc_owner", None) is self:
                    inst._make_engine = original
            except Exception:
                logger.debug("[xml_tag_fixer] acc 协同卸载跳过", exc_info=True)
        if inst is not None:
            # 已缓存代理的工厂层若就是本实例这一层，也还原掉：
            # 停用/卸载后旧实例不再被自己的包装层（闭包 + __dict__）滞留。
            try:
                cache = getattr(inst, "_proxy_cache", None)
                if isinstance(cache, dict):
                    for p in list(cache.values()):
                        try:
                            f = getattr(p, "_engine_factory", None)
                            if getattr(f, "_xtf_acc_owner", None) is not self:
                                continue
                            orig = getattr(f, "_xtf_acc_original", None)
                            if orig is None:
                                continue
                            try:
                                object.__setattr__(p, "_engine_factory", orig)
                            except Exception:
                                p._engine_factory = orig
                        except Exception:
                            continue
            except Exception:
                logger.debug("[xml_tag_fixer] acc 代理工厂还原跳过", exc_info=True)
        manager, original = self._qq_preview_instance, self._qq_preview_original
        if manager is not None and original is not None:
            try:
                if getattr(manager.observe_raw, "_xtf_qq_owner", None) is self:
                    manager.observe_raw = original
            except Exception:
                logger.debug("[xml_tag_fixer] QQ 预览协同卸载跳过", exc_info=True)
        self._acc_instance = self._acc_original_make_engine = None
        self._qq_preview_instance = self._qq_preview_original = None

    # ========== 代码围栏感知转义 ==========

    def _escape_code_fences(self, xml_str: str) -> str:
        """代码围栏 ``` 内的内容整体转义为纯文本。

        围栏内的 <foo>、<msg> 等只是代码文本，不应被当作标签：不转义会被
        ET 解析成元素、遭框架静默跳过（用户看到的代码缺行），<msg> 字样还会
        误导切块器把围栏切开。围栏内 & 一律转义（包括已有实体 &amp;），
        保证代码经 ET 往返逐字保真。围栏未闭合时剩余内容全部当代码，
        与兜底逻辑 _strip_outside_fences 的约定一致。
        """
        if not self.escape_code_fences or "```" not in xml_str:
            return xml_str
        parts = xml_str.split("```")
        for i in range(1, len(parts), 2):
            parts[i] = xml_escape(parts[i])
        return "```".join(parts)

    # ========== msg 外杂散内容：统一保护 / 分流 ==========

    # 成对的非 msg 标签块 <foo ...>...</foo>
    # ⚠ 不能用 `(.*?)</\1>`：同名嵌套（<foo>a<foo>b</foo>c</foo>）时会把
    #   内层闭合当成外层闭合，导致"合法输入被改成缺闭合标签"的硬回归
    #   （整轮不可解析）。这里用"内部不得再出现同名开口"约束，逼匹配走最外层。
    _STRAY_PAIR_RE = re.compile(
        r"<([a-zA-Z][\w-]*)((?:\s[^>]*)?)>"
        r"((?:(?!</?\1(?:\s[^>]*)?>).)*?)"
        r"</\1>",
        re.DOTALL,
    )
    # 散段是「单个标签块」（成对或自闭合）的识别
    _STRAY_SINGLE_BLOCK_RE = re.compile(
        r"^<([a-zA-Z][\w-]*)(?:\s[^>]*)?>(?:(?!</?\1(?:\s[^>]*)?>).)*?</\1>\Z"
        r"|^<([a-zA-Z][\w-]*)(?:\s[^>]*?)?/>\Z", re.DOTALL)
    # 标签开口（判断未闭合尾巴用；属性懒惰匹配，避免吞掉自闭合的 /）
    _TAG_OPEN_RE = re.compile(r"<([a-zA-Z][\w-]*)(?:\s[^>]*?)?(/?)>")

    def _note_rescued(self, calls: list) -> None:
        """搭救成功的当轮提示（默认关；开启也只用 persist=False —— 不落长期记忆）。"""
        if not self.rescue_feedback:
            return
        names = ", ".join(c["name"] for c in calls)
        self._rescue_notes.append(
            f"<system_reminder>你刚才的回复把工具调用写成了文本（如 <工具名>…</工具名> 或 "
            f"<|channel|>commentary 这类形态），系统已把它转换为原生工具调用并执行：{names}"
            f"（参数已按工具 schema 校验，原文本已从消息中移除）。下次请直接使用原生工具调用通道。"
            f"</system_reminder>")
        # 防泄漏：若长期没有 on_llm_request 消费（直调/异常路径），只保留最近 32 条
        if len(self._rescue_notes) > 32:
            del self._rescue_notes[:-32]

    @on.llm_request()
    async def cache_registered_tags(self, event, req, tag_set, *_):
        """缓存本次请求 tag_set 的已注册标签名，供杂散内容按身份分流。

        已注册标签（内置 text/record/file 及插件注册的 mimo_tts 等）内容绝不转义；
        未注册标签（reasoning/think/foo 等）内部整体转义后原样保留。
        """
        # 协同插件可能刚重载：请求前重挂到新实例，当前这轮流式输出即受保护。
        self._try_attach_stream_peers()
        try:
            msg_tags = {t.name for t in tag_set.get_all()}
            root_tags = {t.name for t in tag_set.get_all_root()}
        except Exception:
            msg_tags, root_tags = set(), set()
        # ★ 框架 v3.5.2+ 的 ON_LLM_REQUEST 早于 tag_registry→tag_set 注册：
        #   此刻 tag_set 只有 SYS_HIGH 阶段内置插件注册的标签，@register.tag 的
        #   插件标签还没补进来。必须与全局 tag_registry 取并集，否则缓存会被
        #   空集合覆盖，已注册的 msg 级标签会被误判成未注册（漏补/漏保护）。
        try:
            from core.tag import tag_registry
            msg_tags |= {t.name for t in tag_registry.get_all()}
            root_tags |= {t.name for t in tag_registry.get_all_root()}
        except Exception:
            pass
        if msg_tags or root_tags:
            self._registered_msg_tags = msg_tags
            self._registered_root_tags = root_tags
            sid = getattr(event, "sid", None) if event is not None else None
            if sid is not None:
                try:
                    try:
                        ts_ref = weakref.ref(tag_set) if tag_set is not None else None
                    except TypeError:
                        ts_ref = tag_set
                    self._tag_cache[str(sid)] = (set(msg_tags), set(root_tags), ts_ref)
                    if len(self._tag_cache) > 128:
                        for k in list(self._tag_cache)[:64]:
                            self._tag_cache.pop(k, None)
                except Exception:
                    pass
        # 搭救反馈提示（persist=False：只活在当轮请求里，不写记忆/历史）
        if self._rescue_notes:
            try:
                from core.prompt_manager import Prompt
                notes, self._rescue_notes = self._rescue_notes, []
                for note in notes:
                    req.system_prompt.append(Prompt(
                        content=note, name="tool_rescue_note",
                        source="system", persist=False))
            except Exception:
                self._rescue_notes = []
                logger.debug("[xml_tag_fixer] 搭救提示注入失败（忽略）", exc_info=True)

    @staticmethod
    def _inside_msg(prefix: str) -> bool:
        """粗判某位置是否处于未闭合的 <msg> 内部（msg 不会合法嵌套，计数即可）。"""
        opens = len(re.findall(r"<msg(?:\s[^>]*)?>", prefix))
        self_closing = len(re.findall(r"<msg(?:\s[^>]*)?/>", prefix))
        return opens - self_closing - prefix.count("</msg>") > 0

    # ========== 可解析性硬闸门 ==========
    #
    # 框架侧（core/workflow/src/im/output_parser.py 的 XMLOutputParser.parse）对整段文本只有一次
    # ET.fromstring 机会，解析失败就走 `logger.error("Error parsing message")`
    # 直接 return []，**本轮一条消息都发不出去**。所以"输出必须可解析"是
    # 本插件的最高不变量，任何修复分支都必须过这道闸。

    # XML 1.0 不允许的控制字符（\t \n \r 除外）；留着会让框架解析整体失败
    _ILLEGAL_XML_CHARS_RE = re.compile(
        "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ufdd0-\ufdef\ufffe\uffff]"
    )

    @staticmethod
    def _is_parseable(xml_str: str) -> bool:
        """整段文本能否被框架的 <root> 包裹方式解析成功。"""
        try:
            ET.fromstring(f"<root>{xml_str}</root>")
            return True
        except Exception:
            return False

    def _sanitize_illegal_chars(self, s: str) -> str:
        """剔除 XML 1.0 非法控制字符。仅在兜底/闸门阶段调用，正常路径不动用户内容。"""
        return self._ILLEGAL_XML_CHARS_RE.sub("", s)

    def _salvage_block(self, block: str) -> list:
        """单块不可解析时的抢救：先剥壳清洗，仍不行就丢弃。

        丢弃比原样透传安全得多 —— 原样透传会拖垮整轮解析（见 _is_parseable 注释）。
        """
        cleaned = self._fallback_wrap(block, allow_original=False)
        for b in cleaned:
            if self._is_parseable(b):
                return [b]
        logger.debug(f"闸门丢弃无法抢救的块: {block[:80]}")
        return []

    def _last_resort(self, xml_str: str) -> str:
        """总闸门兜底的兜底：把整段当纯文本救成一条消息。

        走到这里说明逐块修复全线失守。此时唯一还能保证的收益是"别把整轮弄没"，
        因此剥掉全部结构性标签、剔除非法字符、整段转义成 <msg><text>。
        若清洗后已无内容，返回空串 —— 空串让框架解析出 0 条消息并静默结束，
        比发一条坏格式导致整轮丢弃损失更小。
        """
        text = xml_unescape(self._sanitize_illegal_chars(xml_str),
                            {"&quot;": '"', "&apos;": "'"})
        if "```" in text:
            text = self._strip_outside_fences(text)
        else:
            text = self._strip_structural_tags(text)
        # 残余的成对标签一律剥掉（此时不再区分注册与否）
        text = re.sub(r"</?[a-zA-Z][\w-]*(?:\s[^<>]*)?/?>", "", text)
        text = self._sanitize_illegal_chars(text).strip()
        if not text:
            logger.debug("总闸门清洗后无内容，本轮静默")
            return ""
        logger.warning("触发总闸门兜底：整段清洗为纯文本消息")
        return f"<msg><text>{xml_escape(text)}</text></msg>"

    def _split_msg_segments(self, xml_str: str) -> list:
        """位置感知 + **嵌套深度感知** 的切块。

        旧实现用 `find("</msg>")` 找闭合，遇到嵌套 <msg>（模型写草稿、示例、
        或把 </text> 打字成 </msg>）会把内层 </msg> 误当成外层闭合，
        切出的残片（如 `</text></msg>`）留在结果里 ⇒ 整轮不可解析。

        这里按深度配对：只有深度回到 0 的那个 </msg> 才是真正的闭合。
        返回 [(is_msg, text), ...]，msg 块与散段都保留，顺序不乱。
        """
        segments = []
        pos = 0
        length = len(xml_str)
        while pos < length:
            m = _MSG_OPEN_SEARCH_RE.search(xml_str, pos)
            if not m:
                tail = xml_str[pos:]
                if tail.strip():
                    segments.append((False, tail))
                break
            if m.start() > pos:
                gap = xml_str[pos:m.start()]
                if gap.strip():
                    segments.append((False, gap))
            if m.group(1) == "/":
                # 自闭合 <msg/> 或 <msg .../>：独立成块。
                # 空消息 <msg/> 是合法的「静默」操作，原样透传：
                # 框架会自行优雅处理，下游插件和记忆持久化都依赖这个标记
                segments.append((True, m.group(0)))
                pos = m.end()
                continue
            depth = 1
            scan = m.end()
            closed = False
            while depth > 0:
                nxt = _MSG_ANY_SEARCH_RE.search(xml_str, scan)
                if not nxt:
                    break
                if nxt.group(0).startswith("</"):
                    depth -= 1
                    if depth == 0:
                        segments.append((True, xml_str[m.start():nxt.end()]))
                        pos = nxt.end()
                        closed = True
                        break
                elif nxt.group(1) == "/":
                    pass  # 嵌套的自闭合 msg 不改变深度
                else:
                    depth += 1
                scan = nxt.end()
            if not closed:
                # 未闭合：截断为独立块，交给修复/兜底
                segments.append((True, xml_str[m.start():]))
                pos = length
        return segments

    @staticmethod
    @lru_cache(maxsize=128)
    def _open_tag_pattern(tag: str):
        return re.compile(rf"<{re.escape(tag)}(?:\s[^>]*?)?(/?)>")

    @staticmethod
    def _find_matching_close(tag: str, s: str, start: int) -> Optional[int]:
        """从 `start` 起为标签 `tag` 找"配对的那一个" `</tag>`，返回其起始下标。

        必须做深度配对：同名嵌套时（`<record a><record b>`）第一个 `</record>`
        关闭的是**内层**，用 `f"</{tag}>" in rest` 这种全局包含判断会误判成已关闭。
        """
        opens = XmlTagFixerPlugin._open_tag_pattern(tag)
        depth = 1
        pos = start
        while pos < len(s):
            nxt = opens.search(s, pos)
            close_idx = s.find(f"</{tag}>", pos)
            if close_idx == -1:
                return None
            if nxt and nxt.start() < close_idx:
                if nxt.group(1) != "/":
                    depth += 1
                pos = nxt.end()
                continue
            depth -= 1
            if depth == 0:
                return close_idx
            pos = close_idx + len(tag) + 3
        return None

    def _handle_unclosed_tail(self, xml_str: str) -> str:
        """处理 root 级未闭合的非 msg 标签尾巴。

        - **已注册/no_wrap 标签**：补上闭合标签救回内容（如模型没写完的 mimo_tts）
        - **未注册标签**（reasoning/think 等框架本来就静默跳过的）：
          在**该标签最后一个闭合标签处**补上闭合，把它封成一个完整块。
          该块随后由 _protect_stray_blocks 内部转义 ⇒ 用户看不到、不会污染
          结果，且**不吞掉其后紧跟的真消息**。
          （旧行为是"剥到末尾"，会把后面的真消息一起删掉 —— 那是内容丢失。）
        - msg 内部的未闭合标签不动（留给解析失败 → 兜底管线）

        无论「处理 msg 外杂散内容」开关如何，这一步都必须执行：
        它的首要职责是**防止坏结构破坏解析**，而不是决定内容去留。
        """
        # ── 性能：一次性统计每个标签的开/闭数量 ──
        # 原实现每轮对每个候选都做 O(n) 深度配对；几百个未闭合 root 标签时
        # 会退化为 O(迭代数 × n²)。这里只用 O(1) 计数做必要条件判据：
        #   - 已注册分支只在末尾追加闭合 ⇒ 开数 > 闭数 即必然未闭合，免深度配对；
        #   - 任意标签完全没有闭合标签时同理（close_counts == 0）。
        open_counts: dict = {}
        close_counts: dict = {}
        for m in self._TAG_OPEN_RE.finditer(xml_str):
            if m.group(2) == "/":
                continue
            t = m.group(1)
            open_counts[t] = open_counts.get(t, 0) + 1
        for m in _CLOSE_ANY_TAG_RE.finditer(xml_str):
            t = m.group(1)
            close_counts[t] = close_counts.get(t, 0) + 1

        for _ in range(64):
            target = None
            for m in self._TAG_OPEN_RE.finditer(xml_str):
                tag = m.group(1)
                if tag == "msg" or m.group(2) == "/":
                    continue
                registered = (tag in self._registered_msg_tags
                              or tag in self._registered_root_tags
                              or tag in self.no_wrap_tags)
                if registered:
                    if open_counts.get(tag, 0) <= close_counts.get(tag, 0):
                        if self._find_matching_close(tag, xml_str, m.end()) is not None:
                            continue
                elif close_counts.get(tag, 0) != 0:
                    if self._find_matching_close(tag, xml_str, m.end()) is not None:
                        continue
                if self._inside_msg(xml_str[:m.start()]):
                    continue
                target = (m, tag)
                break
            if target is None:
                break
            m, tag = target
            if tag in self._registered_msg_tags or tag in self._registered_root_tags or tag in self.no_wrap_tags:
                # 每轮只补一个闭合；同名嵌套时逐层补齐
                logger.debug(f"已补全 root 级未闭合标签 <{tag}>")
                xml_str = xml_str + f"</{tag}>"
                close_counts[tag] = close_counts.get(tag, 0) + 1
            else:
                # 未注册标签：优先在它自己的闭合标签处封口，保全其后内容
                last_close = xml_str.rfind(f"</{tag}>")
                if last_close != -1:
                    insert_at = last_close + len(tag) + 3
                    logger.debug(f"已在末尾闭合处补全未闭合的未注册标签 <{tag}>")
                    xml_str = xml_str[:insert_at] + f"</{tag}>" + xml_str[insert_at:]
                else:
                    # 完全没有闭合标签：**在下一个真消息（`<msg`）之前补上闭合**，
                    # 让它仍是一个完整的未注册标签块。
                    # 为什么不是简单删掉开标签：删掉后里面的思考文字会变成裸文本，
                    # 总开关打开时会被当消息发出（泄漏）；也不是"剥到末尾"，
                    # 那会把后面紧跟的真消息一起删掉。
                    nxt_msg = xml_str.find("<msg", m.end())
                    insert_at = nxt_msg if nxt_msg != -1 else len(xml_str)
                    logger.debug(f"已在下一个消息前补全未闭合的未注册标签 <{tag}>")
                    xml_str = xml_str[:insert_at] + f"</{tag}>" + xml_str[insert_at:]
                close_counts[tag] = close_counts.get(tag, 0) + 1
        return xml_str

    def _protect_stray_blocks(self, xml_str: str) -> str:
        """前置保护：处理文本中成对的非 msg 标签块，防止其内部干扰切块器与框架解析。

        - msg 块：不动；
        - 已注册/no_wrap 标签（file/record/mimo_tts 等 handler 会真正消费内容的）：
          只中和 <msg、</msg> 边界字面量，内容字节级保留，绝不转义；
        - 未注册标签（reasoning/think/foo 等框架本来就静默跳过的）：
          内部先反转义再整体转义——<msg> 草稿失效化、裸特殊字符无害化，
          框架 ET 解析不会被炸掉，且转义经 ET 往返无损。
        """
        def _repl(m):
            tag, attrs, inner = m.group(1), m.group(2), m.group(3)
            if tag == "msg":
                return m.group(0)
            if tag in self._registered_msg_tags or tag in self._registered_root_tags or tag in self.no_wrap_tags:
                inner = inner.replace("</msg>", "&lt;/msg&gt;").replace("<msg", "&lt;msg")
                return f"<{tag}{attrs}>{inner}</{tag}>"
            inner = xml_unescape(inner, {"&quot;": '"', "&apos;": "'"})
            return f"<{tag}{attrs}>{xml_escape(inner)}</{tag}>"
        return self._STRAY_PAIR_RE.sub(_repl, xml_str)

    @staticmethod
    def _stray_block_tag(seg: str) -> Optional[str]:
        """若散段是单个标签块，返回其标签名；否则 None。"""
        m = XmlTagFixerPlugin._STRAY_SINGLE_BLOCK_RE.match(seg)
        return (m.group(1) or m.group(2)) if m else None

    def _passes_through_when_off(self, seg: str) -> bool:
        """关闭总开关时，该散段是否应当保留（而不是丢弃）。

        该散段是「不应被丢弃的功能性内容」吗。

        关闭「处理 msg 外杂散内容」时，旧行为会把 msg 之间的散段整体丢弃。
        但其中两类散段是**真实的修复目标**，丢掉等于功能静默失效：

        1. **忘带 msg 的已注册功能标签** —— 模型忘了给语音/图片/@/表情包
           `<msg>`（如 `<record url="a.silk"/><msg>…</msg>`）。丢掉它用户
           发了语音却没声音。
        2. **含 `[xxx]` 式标记的文本** —— 折扇留穗等插件靠 `[3p]…[/3p]`
           这类**跨消息**标记对工作（README 已列为支持的互操作）。
           标记被丢弃会让下游插件无法识别。

        这两类与"模型心声"的区别很明确：前者是框架会真正消费的结构化内容，
        后者是其他插件约定的协议标记；而裸文本（旁白/规划）正是总开关要挡的。
        所以只放行前两类，裸文本仍按旧行为丢弃。
        """
        tag = self._stray_block_tag(seg)
        if tag:
            if self._is_root_tag(tag):
                return True
            if self._is_msg_tag(tag):
                return True
            # 未注册标签块（reasoning/think 等）：**也保留**，但处理方式不同 ——
            # 由调用方原样透传（框架对其"静默跳过"：用户看不到，原文进记忆），
            # 让模型在历史里仍能看到自己包规划的范例。
            # ⚠ 安全性由 _protect_stray_blocks 保证：它已把块内的 <msg> 草稿
            #    转义成 &lt;msg&gt;，所以透传不会被误当真消息发送。
            return True
        # 含 [xxx] / [/xxx] 协议标记的文本（折扇留穗等插件依赖）
        if self.merge_marker_span_msgs and self._BBCODE_MARKER_RE.search(seg):
            return True
        return False

    def _looks_like_tool_syntax(self, seg: str) -> bool:
        """粗略判断散段是否像「写成文本的工具调用」（永不当普通消息包出去）。

        只用于防止误把 Harmony/DSML/已知工具标签当聊天内容包成 <msg>；
        真正的搭救由 ToolRescue 在响应边界处理（先于本插件运行）。
        """
        if not seg:
            return False
        # 必须是「带尖括号的标记形态」才算工具语法：正文里单纯出现
        # tool_calls / DSML 这类词（聊代码、聊框架）不得影响消息补包。
        if "<" not in seg and "&lt;" not in seg:
            return False
        low = seg.lower()
        if "<|channel|>" in seg or "<｜" in seg or "dsml" in low:
            return True
        if ("<invoke" in low or "</invoke" in low or "<parameter" in low
                or "<tool_calls" in low or "</tool_calls" in low
                or "<function_calls" in low or "</function_calls" in low):
            return True
        try:
            names = self._known_tool_names()
        except Exception:
            names = set()
        for name in names:
            needle = "<" + name
            pos = seg.find(needle)
            while pos != -1:
                nxt = seg[pos + len(needle): pos + len(needle) + 1]
                if nxt == "" or nxt in " \t\r\n>/\"'":
                    return True
                pos = seg.find(needle, pos + 1)
        return False

    def _keep_text_parseable(self, seg: str) -> str:
        """stray_text_policy=keep：原样保留文本，仅在会破坏整段 XML 解析时做最小转义。"""
        if self._is_parseable(seg):
            return seg
        # 反转义已有实体后整段转义为纯文本，保证内容语义不变且不拖垮同轮其它 <msg>。
        # 同时剔除 XML 1.0 非法控制字符：裸文本里出现 \x03 这类字符会让 ET 解析失败，
        # 若不剔除，keep 原样返回就会拖垮整轮（框架解析失败 ⇒ 本轮零消息）。
        text = xml_unescape(seg, {"&quot;": '"', "&apos;": "'"})
        text = self._sanitize_illegal_chars(text)
        return xml_escape(text)

    # 散段里的自闭合标签块（`<record url="a"/>` / `<think/>`）
    # ★ 属性部分容忍引号：`<record url="a/>b"/>` 里的 `/>` 在引号内，不是自闭合结尾
    _STRAY_SELF_CLOSE_RE = re.compile(
        r"""<([a-zA-Z][\w-]*)((?:\s(?:[^>"']|"[^"]*"|'[^']*')*?)?/)>""")

    def _partition_stray_segment(self, seg: str) -> list:
        """把散段按原顺序拆成 [(is_tag_block, text), ...]。

        成对块复用 `_STRAY_PAIR_RE`（同名嵌套时走最外层配对），自闭合块用
        `_STRAY_SELF_CLOSE_RE`。重叠/病态嵌套的块（起点早于上一块终点）保守
        跳过，绝不切割标签内部。
        """
        spans = []
        for m in self._STRAY_PAIR_RE.finditer(seg):
            if m.group(1) == "msg":
                continue
            spans.append((m.start(), m.end()))
        for m in self._STRAY_SELF_CLOSE_RE.finditer(seg):
            if m.group(1) == "msg":
                continue
            spans.append((m.start(), m.end()))
        if not spans:
            return [(False, seg)]
        spans.sort()
        pieces = []
        pos = 0
        for s, e in spans:
            if s < pos:
                continue
            if s > pos:
                pieces.append((False, seg[pos:s]))
            pieces.append((True, seg[s:e]))
            pos = e
        if pos < len(seg):
            pieces.append((False, seg[pos:]))
        return pieces

    def _apply_stray_text_policy(self, seg: str, meta) -> list:
        policy = self.stray_text_policy
        if policy == "drop":
            logger.debug(f"已丢弃 msg 外的散段（stray_text_policy=drop）: {seg[:80]}")
            return []
        if policy == "reasoning":
            if meta is not None:
                meta.append(seg)
                logger.debug(
                    f"已把 msg 外散段转入 reasoning_content（stray_text_policy=reasoning）: {seg[:80]}")
            return []
        kept = self._keep_text_parseable(seg)
        if kept != seg:
            logger.debug("msg 外散段含非法标记，已做最小转义以保证整段可解析")
        return [kept]

    def _wrap_stray_preserving_roots(self, seg: str, prewrapped: bool = False) -> list:
        """把散段包成消息时，已注册 root 标签块原样留在 root 级。

        「补全缺失的msg标签=true」或「处理 msg 外杂散内容=true」的旧行为会把
        带 root 标签（<ignore>/<wake_extend>/<poke_ignore>）的多块散段整段塞进
        <msg>，root 标签降级成 msg 子元素，丢失 RootTagAction 在发送阶段按序
        执行的语义。这里按原顺序拆分：文本块照旧包消息，root 标签块留在 root。
        """
        pieces = self._partition_stray_segment(seg)
        if not any(is_block for is_block, _ in pieces):
            return self._fix_single_msg(f"<msg>{seg}</msg>" if prewrapped else seg)
        out = []
        buf = []

        def flush():
            if not buf:
                return
            text = "".join(buf).strip()
            buf.clear()
            if text:
                out.extend(self._fix_single_msg(f"<msg>{text}</msg>" if prewrapped else text))

        for is_block, text in pieces:
            if is_block:
                m = self._STRAY_SINGLE_BLOCK_RE.match(text)
                tag = (m.group(1) or m.group(2)) if m else None
                if tag and self._is_root_tag(tag):
                    # root 标签块永远留 root：内容里有裸 & 等不可解析字符时只做转义，
                    # 绝不降级成文本塞进 <msg>（那会丢掉 RootTagAction 语义）
                    flush()
                    out.append(text if self._is_parseable(text) else self._escape_specials(text))
                    continue
            buf.append(text)
        flush()
        # ★ 绝不返回未处理的原始段：那会绕过逐块可解析闸门，把不可解析内容塞回结果
        #   （框架 ET 解析失败 ⇒ 本轮 0 条消息）。无有效内容时按旧语义丢弃。
        return out

    def _resolved_tag_set(self):
        """把 _live_tag_set（可能是弱引用对象或可调用）解析成 TagSet 或 None。"""
        ts = self._live_tag_set
        return ts() if callable(ts) else ts

    def _is_root_tag(self, name: str) -> bool:
        """是否已注册的 root 级标签。

        三级查询：本请求快照 → 本请求 tag_set 活引用（覆盖 MEDIUM 之后才注册的
        动态标签，如 gamehub 的 `play_*`）→ 全局 tag_registry 兜底。
        """
        if name in self._registered_root_tags:
            return True
        ts = self._resolved_tag_set()
        if ts is not None:
            try:
                if ts.get_root(name=name) is not None:
                    return True
            except Exception:
                pass
        reg = _get_tag_registry()
        if reg is None:
            return False
        try:
            return reg.get_root(name=name) is not None
        except Exception:
            return False

    def _is_msg_tag(self, name: str) -> bool:
        """是否已注册的 msg 级标签（或 no_wrap 名单成员）。同样带全局表兜底。"""
        if name in self._registered_msg_tags or name in self.no_wrap_tags:
            return True
        ts = self._resolved_tag_set()
        if ts is not None:
            try:
                t = ts.get(name)
                if t is not None and getattr(t, "parent", None) is not None:
                    return True
            except Exception:
                pass
        reg = _get_tag_registry()
        if reg is None:
            return False
        try:
            return reg.get(name=name) is not None
        except Exception:
            return False

    def _passthrough_or_escape_block(self, seg: str) -> list:
        """标签块原样透传，但前提是它本身可解析；否则按纯文字转义。

        病态块（如 `<text>a<x</text>`）若原样留在 root，会让框架整段
        `ET.fromstring` 失败 ⇒ 本轮一条消息都发不出去。转义成文字后内容仍在
        历史里、且不拖垮同轮其它消息。
        """
        if self._is_parseable(seg):
            # 本来就合法（含 CDATA / 注释 / PI）⇒ 逐字节原样，绝不动它
            return [seg]
        escaped = self._escape_specials(seg)
        if escaped != seg and self._is_parseable(escaped):
            # 只是裸 & / 裸 < 的问题：最小转义，保留标签结构（RootTagAction 仍生效）
            logger.debug("标签块含裸特殊字符，已做最小转义并保留标签结构")
            return [escaped]
        logger.debug("散段标签块本身不可解析，已按纯文字转义（避免拖垮整轮）")
        return [self._keep_text_parseable(seg)]

    def _root_blocks_only(self, seg: str) -> list:
        """只取散段里的已注册 root 标签块（其余内容丢弃），保持原顺序。"""
        out = []
        for is_block, text in self._partition_stray_segment(seg):
            if not is_block:
                continue
            m = self._STRAY_SINGLE_BLOCK_RE.match(text)
            tag = (m.group(1) or m.group(2)) if m else None
            if tag and self._is_root_tag(tag):
                blocks = self._passthrough_or_escape_block(text)
                out.extend(blocks)
        return out

    def _apply_stray_policy_preserving_blocks(self, seg: str, meta) -> list:
        """只处置散段里的**裸文字**，绝不连带删掉/转义标签块。

        纯标签块（`<reasoning>…</reasoning>`、`<my_plugin>…</my_plugin>`、
        `<ignore>…</ignore>`、`<record/>` 等）在前面 `_stray_block_tag` 分支已经
        原样透传；这里是「标签块 + 裸文字」混在一起的散段：
          - keep：整段本来就可解析 ⇒ 逐字节不动（不做无谓的换行/转义）；
            不可解析 ⇒ 保留标签块、只转义裸文字，既不丢协议内容又保证整段可解析。
          - drop / reasoning：保留标签块，只把裸文字丢弃 / 转入 reasoning_content。
        """
        if self.stray_text_policy == "keep" and self._is_parseable(seg):
            return [seg]
        pieces = self._partition_stray_segment(seg)
        if not any(is_block for is_block, _ in pieces):
            return self._apply_stray_text_policy(seg, meta)
        out = []
        for is_block, text in pieces:
            if is_block and self._is_parseable(text):
                out.append(text)
                continue
            bare = text.strip()
            if not bare:
                continue
            out.extend(self._apply_stray_text_policy(bare, meta))
        logger.debug(
            f"散段含标签块，已只处置裸文字（保留 {sum(1 for b, _ in pieces if b)} 个标签块）")
        return out

    def _handle_stray_when_off(self, seg: str, idx: int, last_idx: int, meta) -> list:
        """关闭「处理 msg 外杂散内容」时的散段分流（1.7.0 语义）。

        - 已注册 root 标签块：原样留在 root（框架按 RootTagAction 执行）；
        - 已注册 msg 级 / no_wrap 标签块：仅当 fix_missing_msg=true 才补包 <msg>，
          否则原样留 root（不隐藏补包，尊重开关）；
        - 未注册单标签块（reasoning/think 等）：原样透传（用户不可见、历史保留）；
        - 含 [xxx] 标记的文本：按既有协议补包（merge_marker_span_msgs 控制）；
        - 工具语法文本：永不包成消息（走 stray_text_policy）；
        - fix_missing_msg=true：恢复 1.6.0 旧行为（仅末尾散段救回/兜底）；
        - fix_missing_msg=false：裸文本走 stray_text_policy（keep 默认原样保留）。
        """
        tag = self._stray_block_tag(seg)
        if tag:
            if self._is_root_tag(tag):
                # 与 _root_blocks_only/_wrap_stray_preserving_roots 对齐：root 块里的
                # 裸 & / < 只做最小转义，不把整块降级成文字（否则 RootTagAction 失效）。
                return self._passthrough_or_escape_block(seg)
            if self._is_msg_tag(tag):
                if self.fix_missing_msg:
                    return self._fix_single_msg(f"<msg>{seg}</msg>")
                return self._passthrough_or_escape_block(seg)
            return self._passthrough_or_escape_block(seg)
        if self.merge_marker_span_msgs and self._BBCODE_MARKER_RE.search(seg):
            # [xxx] 是折扇留穗等插件的跨消息协议标记，由「合并跨消息的 [xxx] 标记对」
            # 单独控制（默认开）；即使 fix_missing_msg 关闭也照旧补包（1.6 行为，可配置）。
            return self._wrap_stray_preserving_roots(seg, prewrapped=True)
        if self._looks_like_tool_syntax(seg):
            return self._apply_stray_policy_preserving_blocks(seg, meta)
        if self.fix_missing_msg:
            if idx == last_idx:
                return self._wrap_stray_preserving_roots(seg, prewrapped=False)
            return self._root_blocks_only(seg)
        return self._apply_stray_policy_preserving_blocks(seg, meta)

    def _fix_stray_segment(self, seg: str) -> list:
        """处理 msg 之外的散段，按内容身份分流（对齐框架原生语义）：

        - 已注册 root 标签：原样透传（框架按 RootTagAction 执行）；
        - 已注册 msg 级/no_wrap 标签：包进 <msg> 走正常修复（模型忘包 msg 的
          语音/图片/表情等得以生效，内容零转义）；
        - 未注册标签块（reasoning/think/foo 等）：内部已在前置保护转义，
          原样留在 root 级——框架静默跳过（用户不可见），原文形态进记忆；
        - 松散文字：包 <msg><text> 发出（修掉消息）。
        """
        m = self._STRAY_SINGLE_BLOCK_RE.match(seg)
        if m:
            tag = m.group(1) or m.group(2)
            if self._is_root_tag(tag):
                # 原样透传；内容里的裸 & 由助手做最小转义（合法 CDATA/注释不动）
                return self._passthrough_or_escape_block(seg)
            if self._is_msg_tag(tag):
                return self._fix_single_msg(f"<msg>{seg}</msg>")
            # 未注册：成对块内部已在前置保护转义；这里补上 attrs 与自闭合块的裸 &
            return self._passthrough_or_escape_block(self._escape_specials(seg))
        # 多块/文字混排：root 标签块留 root，其余按本开关语义包成消息
        return self._wrap_stray_preserving_roots(seg, prewrapped=True)

    # ========== 裸特殊字符转义 ==========

    # 非 XML 实体的 & （如 URL 参数里的 &）转义为 &amp;
    _RAW_AMP_RE = re.compile(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)")
    # 不构成标签开头的 < （后面不是字母或 / ），如 <?= 、a<b 、<3 转义为 &lt;
    _RAW_LT_RE = re.compile(r"<(?![a-zA-Z/])")

    def _escape_specials(self, s: str) -> str:
        if not self.escape_special_chars:
            return s
        return self._RAW_LT_RE.sub("&lt;", self._RAW_AMP_RE.sub("&amp;", s))

    # ========== 原有修复逻辑 ==========

    def _fix_at_tags(self, elem: ET.Element) -> bool:
        """`<at user_id="123"/>` → `<at>123</at>`。返回是否有改动。

        ⚠ 旧版的分支写法有死代码（`elif` 条件与 `if` 完全相同，永远进不去），
        且当 `<at>` 同时带 user_id 和文本时**静默丢弃原文本**。
        现在两者都带上时优先保 user_id（id 才是 @ 的目标），
        但把原文本记录到 debug 日志便于排查。
        """
        if not self.fix_at_tag_format:
            return False
        modified = False
        for child in elem.iter():
            if child.tag != "at":
                continue
            qq = child.attrib.pop("user_id", None)
            if qq is None:
                continue
            if child.text and child.text.strip() and child.text.strip() != qq:
                # 形如 <at user_id="123">456</at>：模型给了两个目标，以 user_id 为准
                logger.debug(f"at 标签同时含 user_id={qq} 与文本 {child.text!r}，取 user_id")
            child.text = qq
            modified = True
        return modified

    def _flatten_no_wrap(self, elem: ET.Element) -> bool:
        """把 no_wrap_tags 名单内标签里被模型错误嵌套的子标签剥成纯文本。

        常见错误输出：<mimo_tts><text>要说的话</text></mimo_tts>
        框架解析器只取标签的直接文本，嵌套会导致内容静默丢失。
        与 mimo 插件自带的摊平逻辑幂等，两边都开不冲突。
        """
        if not self.flatten_no_wrap_tags:
            return False
        modified = False
        for child in list(elem):
            if child.tag in self.no_wrap_tags:
                if len(child):
                    text = "".join(child.itertext())
                    for sub in list(child):
                        child.remove(sub)
                    child.text = text
                    modified = True
            else:
                if self._flatten_no_wrap(child):
                    modified = True
        return modified

    def _wrap_text_in_element(self, elem: ET.Element, wrap_here: bool = True) -> bool:
        """把松散文字包进 <text>。

        wrap_here: 当前元素是否是包裹上下文（是则处理其直接文本与子元素的 tail）。
        - whitelist（旧行为）：所有非 IGNORE/豁免标签都是包裹上下文，递归全包；
        - blacklist（默认）：仅 msg 根与 force_wrap_tags 内标签是包裹上下文，
          其余标签的内容保持原样、信任模型/插件的输出。
        """
        if elem.tag in self.IGNORE_TAGS or elem.tag in self.no_wrap_tags:
            return False

        modified = False

        if wrap_here and elem.text and elem.text.strip() and elem.tag != "text":
            text_elem = ET.Element("text")
            text_elem.text = elem.text
            elem.text = None
            if len(elem):
                elem.insert(0, text_elem)
            else:
                elem.append(text_elem)
            modified = True

        children = list(elem)
        # ⚠ 旧版用 `elem.insert(i + 1, ...)` 就地插入，但 i 来自插入前拍下的
        # children 快照 —— 每插一个 tail，后面所有子元素的真实下标就 +1，
        # 于是后续 tail 被插到错误位置，**消息内容顺序被打乱**
        # （实测 <msg><foo>x</foo>t1<bar>y</bar>t2</msg> → [foo, text(t1), text(t2), bar]，
        # t2 跑到了 <bar> 前面）。改为重建子列表，顺序严格保持。
        rebuilt = []
        for child in children:
            if not self.fix_at_tag_format and child.tag in self.IGNORE_TAGS:
                rebuilt.append(child)
                continue

            if child.tag not in self.IGNORE_TAGS and child.tag not in self.no_wrap_tags:
                if self.wrap_mode == "whitelist":
                    child_wrap = True
                else:
                    child_wrap = child.tag in self.force_wrap_tags
                if self._wrap_text_in_element(child, child_wrap):
                    modified = True

            rebuilt.append(child)

            if wrap_here and child.tail and child.tail.strip():
                tail_text = ET.Element("text")
                tail_text.text = child.tail
                child.tail = None
                rebuilt.append(tail_text)
                modified = True

        if rebuilt != children:
            for c in children:
                elem.remove(c)
            for c in rebuilt:
                elem.append(c)

        return modified

    def _lift_nested_text_content(self, root: ET.Element) -> bool:
        """把 <text> 内部嵌着的子元素"提出来"，让它们的内容能真正发出去。

        框架 _parse_xml_msg 只读 msg **直接子元素**的**直接文本**
        （`value = child.text.strip() if child.text else ""`），
        所以嵌在 <text> 里的子元素及其 tail 用户完全看不到。实测：

            <msg><text>要写成 <msg><text>你好</text></msg> 这样</text></msg>
            → 用户只看到「要写成」（"你好" 和 " 这样" 都丢了）

        模型解释标签用法时会写出这种嵌套，属于真实场景。

        两个关键点：
        1. 嵌套的 **<msg> 必须"拆壳"**：msg 不是注册标签，框架遍历 msg 的
           子元素时遇到 <msg> 会整块跳过 ⇒ 里面的文字照样丢。所以要把嵌套 msg
           的**内容**（text / 子元素 / tail）原样摊平进外层，而不是保留这层壳。
        2. 顺序与 tail 都要保：按文档顺序重建，原 <text> 自身的 tail 也接住。

        仅对 <text> 生效 —— 其他标签的子元素可能有语义（如 img 的 path），不能动。
        """
        modified = False
        for child in list(root):
            if child.tag != "text" or not len(child):
                continue
            outer_tail = child.tail
            pieces = []          # ("text", str) 或 ("elem", Element)

            def emit_elem(el):
                """把子元素加入片段流；可"拆壳"的标签递归摊平。"""
                # msg：非注册标签，框架遍历 msg 子元素时遇到它会整块跳过
                # text：框架只读它的直接文本，嵌套内容同样看不到
                # 两者都必须拆壳，把内容按序摊平进外层
                if el.tag in ("msg", "text"):
                    if el.text and el.text.strip():
                        pieces.append(("text", el.text))
                    for sub in list(el):
                        # ⚠ 必须先取出 sub.tail：emit_elem 对非拆壳元素会清空它，
                        # 之后再也读不到（曾漏掉 "A<msg><text>B</text>C</msg>D" 里的 C）
                        sub_tail = sub.tail
                        sub.tail = None
                        emit_elem(sub)
                        if sub_tail:
                            pieces.append(("text", sub_tail))
                    return
                el.tail = None
                pieces.append(("elem", el))

            buf = child.text or ""

            def flush():
                if buf.strip():
                    pieces.append(("text", buf))

            for sub in list(child):
                flush()
                sub_tail = sub.tail or ""
                emit_elem(sub)
                buf = sub_tail
            flush()

            if not pieces:
                continue

            idx = list(root).index(child)
            root.remove(child)
            node_idx = idx
            for kind, val in pieces:
                if kind == "text":
                    te = ET.Element("text")
                    te.text = val
                    root.insert(node_idx, te)
                else:
                    root.insert(node_idx, val)
                node_idx += 1
            if outer_tail:
                # 原 <text> 的 tail 接到最后一个新节点，内容不丢
                root[node_idx - 1].tail = outer_tail
            modified = True
            logger.debug(f"已提升 <text> 内部嵌套元素（{len(pieces)} 个片段）")

        # 子元素提升后可能出现相邻的 <text>，合并以免碎片化
        if modified:
            self._merge_adjacent_text(root)
        return modified

    @staticmethod
    def _merge_adjacent_text(root: ET.Element) -> None:
        """合并相邻的 <text> 子元素（仅当它们都没有子元素时），避免消息碎裂。"""
        prev = None
        for child in list(root):
            if (prev is not None and prev.tag == "text" and child.tag == "text"
                    and not len(prev) and not len(child)):
                prev.text = (prev.text or "") + (child.text or "")
                prev.tail = child.tail
                root.remove(child)
                continue
            prev = child

    def _extract_at_from_text(self, root: ET.Element) -> bool:
        """把 text 内嵌套的 <at> 提升为 msg 直接子元素。

        模型经常把 at 写进 text 内部（如 <text>那这样 <at>123</at> 能收到不</text>），
        而框架只认 msg 直接子元素的 at，导致 at 失效、消息里出现不了真@。
        这里把 text 按 at 拆分：at 提升为 msg 直接子元素，其余文字按原顺序
        拆成多个 text 包回原位置，顺序不变。
        仅处理 text 直接子级的 at；更深层嵌套（如 text > foo > at）不动。

        ⚠ 旧版把 text 元素自身的 tail（`<text>...</text>后面这段`）丢了 ——
        拆分后只搬 text/at 子节点，没搬外层 tail ⇒ 内容静默丢失。
        这里把 tail 一起搬到最后一个新节点上。
        """
        modified = False
        for child in list(root):
            if child.tag != "text" or not len(child):
                continue
            if not any(sub.tag == "at" for sub in child):
                continue
            outer_tail = child.tail
            new_nodes = []
            text_buf = child.text or ""
            at_count = 0
            for sub in list(child):
                if sub.tag == "at":
                    at_count += 1
                if text_buf.strip():
                    te = ET.Element("text")
                    te.text = text_buf
                    new_nodes.append(te)
                tail = sub.tail or ""
                sub.tail = None  # 清掉 tail，避免序列化时重复
                new_nodes.append(sub)
                text_buf = tail
            if text_buf.strip():
                te = ET.Element("text")
                te.text = text_buf
                new_nodes.append(te)
            if not new_nodes or not at_count:
                continue
            idx = list(root).index(child)
            root.remove(child)
            for j, node in enumerate(new_nodes):
                root.insert(idx + j, node)
            if outer_tail:
                # 把原 text 的 tail 接到最后一个新节点，保持内容不丢
                new_nodes[-1].tail = outer_tail
            modified = True
        return modified

    def _convert_text_at_in_element(self, elem: ET.Element, parent: ET.Element = None) -> bool:
        """
        递归处理元素及其子元素，将 text 节点中的 @纯数字 替换为 at 标签。
        返回是否有改动。
        规则：
        - @ 前后不能是字母、数字、下划线、点号
        - 数字至少 4 位（避免误转换短数字）
        - 排除邮箱地址（@数字.后缀）

        ⚠ 旧版用 `re.split` 切段后**对每一段单独跑含 lookbehind 的正则**，
        上下文在切分处被切断 ⇒ 边界判据失效。实测：
        `@12345678 和 abc@12345678 都在这` → 两个都转成 at，
        第二个本该被 `abc` 挡住；邮箱 `x@12345678.com` 也会被误转。
        现在改为一次 `finditer` 扫描原文，**在原文位置做全部判据**，
        再按匹配区间切段重建，上下文不再丢失。
        """
        if not self.convert_text_at_to_tag:
            return False

        modified = False
        # 先处理子节点（深度优先）
        for child in list(elem):
            if self._convert_text_at_in_element(child, elem):
                modified = True

        if elem.tag != "text" or not elem.text:
            return modified

        txt = elem.text
        domains = [d for d in (self.text_at_exclude_domains or []) if d]
        domains_pattern = '|'.join(re.escape(d) for d in domains) if domains else None

        # 前边界：不能是字母数字下划线点号（避免 abc@ / a.b@）
        # 后边界：不能是字母数字下划线点号（避免 @12345678x）
        # 邮箱排除：@数字 后面若紧跟 .顶级域 则不是 at
        def _is_email_like(end: int) -> bool:
            if not domains_pattern:
                return False
            rest = txt[end:]
            m = re.match(rf'\.(?:{domains_pattern})(?:\b|$)', rest, re.IGNORECASE)
            return bool(m)

        matches = []
        for m in re.finditer(r'@(\d{4,})', txt):
            start, end = m.start(), m.end()
            if start > 0 and re.match(r'[A-Za-z0-9_.]', txt[start - 1]):
                continue
            if _is_email_like(end):
                continue
            matches.append((start, end, m.group(1)))

        if not matches:
            return modified

        new_nodes = []
        cursor = 0
        for start, end, num in matches:
            if start > cursor:
                seg = ET.Element("text")
                seg.text = txt[cursor:start]
                new_nodes.append(seg)
            at_elem = ET.Element("at")
            at_elem.text = num
            new_nodes.append(at_elem)
            cursor = end
        if cursor < len(txt):
            seg = ET.Element("text")
            seg.text = txt[cursor:]
            new_nodes.append(seg)

        if len(new_nodes) == 1 and new_nodes[0].tag == "text":
            return modified

        if parent is not None:
            idx = list(parent).index(elem)
            parent.remove(elem)
            for node in reversed(new_nodes):
                parent.insert(idx, node)
            modified = True
        return modified

    # ========== 空行分段拆消息 ==========

    _BLANK_LINE_RE = re.compile(r"\n[ \t]*\n+")
    # [xxx] 或 [/xxx] 式文本标记（其他插件可能用其做自定义协议，如折扇留穗 [3p]）
    _BBCODE_MARKER_RE = re.compile(r"\[/?[a-zA-Z0-9_]+\]")

    def _split_blank_lines(self, root: ET.Element) -> Optional[list]:
        """空行分段拆消息（默认关闭）。

        仅当 msg 内全是 text 且无其他功能标签时生效；
        文本含代码围栏 ``` 时整条不拆（避免代码和解释分家）；
        只认空行（两个以上连续换行），单换行不拆。
        """
        if not self.split_blank_line_messages:
            return None
        children = list(root)
        if not children or any(c.tag != "text" for c in children):
            return None
        paragraphs = []
        for c in children:
            txt = c.text or ""
            if "```" in txt:
                return None
            if self._BBCODE_MARKER_RE.search(txt):
                # 含 [xxx] 式文本标记（如折扇留穗的 [3p]...[/3p]），整条不拆，
                # 避免标记对被打散到其他消息导致其他插件无法识别
                return None
            for p in self._BLANK_LINE_RE.split(txt):
                p = p.strip()
                if p:
                    paragraphs.append(p)
        if len(paragraphs) < 2:
            return None
        results = []
        for p in paragraphs:
            msg = ET.Element("msg")
            for k, v in root.attrib.items():
                msg.set(k, v)
            te = ET.SubElement(msg, "text")
            te.text = p
            results.append(ET.tostring(msg, encoding="unicode", method="xml"))
        logger.debug(f"空行分段：单条消息拆为 {len(paragraphs)} 条发送")
        return results

    # ========== 跨消息标记对合并 ==========

    def _try_merge_text_blocks(self, blocks: list) -> Optional[str]:
        """尝试把多个 msg 块合并为一条纯文本 msg；任一块含非 text 子元素或无法解析则放弃。

        ⚠ 旧版只取 `c.text`，丢了每个 text 子元素的 `tail`（块内散落文字）
        ⇒ 合并后内容静默丢失。这里把 text 与 tail 一并收集，并保留 msg 属性。
        """
        texts = []
        attrs = {}
        for b in blocks:
            try:
                root = ET.fromstring(b)
            except ET.ParseError:
                return None
            if root.tag != "msg":
                return None
            children = list(root)
            if not children or any(c.tag != "text" for c in children):
                return None
            parts = []
            for c in children:
                if c.text:
                    parts.append(c.text)
                if c.tail:
                    # 块内 tail 也是消息内容，不能丢
                    parts.append(c.tail)
            texts.append("".join(parts).strip())
            if not attrs:
                attrs = dict(root.attrib)
        # 合并后 message_id 已无意义（会由框架重新分配），剔除旧值避免误导
        attrs.pop("message_id", None)
        msg = ET.Element("msg")
        for k, v in attrs.items():
            msg.set(k, v)
        te = ET.SubElement(msg, "text")
        te.text = "\n\n".join(t for t in texts if t)
        return ET.tostring(msg, encoding="unicode", method="xml")

    def _merge_marker_spanning_blocks(self, blocks: list) -> list:
        """合并被 [xxx]...[/xxx] 标记对横跨的连续纯文本消息。

        模型有时会把 [3p] 写在一条消息、[/3p] 写在另一条，
        而折扇留穗等插件只在单条消息内匹配标记对，导致无法触发。
        这里在输出前把横跨的消息合并为一条（仅限纯文本消息），
        让标记对落在同一消息中。
        """
        if not self.merge_marker_span_msgs or len(blocks) < 2:
            return list(blocks)
        # 快路径：整段没有任何 [ 就不可能有 [xxx] 标记（clean 多消息常见路径）
        if not any("[" in b for b in blocks):
            return list(blocks)
        result = []
        i = 0
        n = len(blocks)
        while i < n:
            block = blocks[i]
            opener = None
            for m in re.finditer(r"\[([a-zA-Z0-9_]+)\]", block):
                tag = m.group(1)
                if f"[/{tag}]" not in block:
                    opener = tag
                    break
            if opener is None:
                result.append(block)
                i += 1
                continue
            closer_idx = None
            for j in range(i + 1, n):
                if f"[/{opener}]" in blocks[j]:
                    closer_idx = j
                    break
            if closer_idx is None:
                result.append(block)
                i += 1
                continue
            merged = self._try_merge_text_blocks(blocks[i:closer_idx + 1])
            if merged is None:
                result.append(block)
                i += 1
                continue
            logger.debug(f"检测到 [{opener}] 标记对横跨 {closer_idx - i + 1} 条消息，已合并为一条")
            result.append(merged)
            i = closer_idx + 1
        return result

    # ========== 终极兜底 ==========

    def _strip_structural_tags(self, s: str) -> str:
        """剥离已知结构性标签（框架标签 + 不包裹名单），只保留文本内容。

        仅用于兜底清洗；用户有意写的未知字面标签（如 <div>）不受影响。
        """
        tags = self.IGNORE_TAGS | {"msg", "text"} | self.no_wrap_tags
        pattern = r"</?(?:" + "|".join(sorted(tags, key=len, reverse=True)) + r")(?:\s[^>]*)?/?>"
        return re.sub(pattern, "", s, flags=re.IGNORECASE)

    def _strip_outside_fences(self, s: str) -> str:
        """只剥离代码围栏 ``` 之外的结构标签，围栏内的代码逐字保留。

        按 ``` 分段，偶数段在围栏外、奇数段是代码；
        围栏未闭合时剩余内容保守地全部当代码保留。
        """
        parts = s.split("```")
        for i in range(0, len(parts), 2):
            parts[i] = self._strip_structural_tags(parts[i])
        return "```".join(parts)

    def _is_orphan_debris_line(self, line: str) -> bool:
        """整行是否只由孤儿闭合标签/工具截断 token 组成。

        任意 `</xxx>` 都可判定为孤儿残片；`calls>` 这类没有 `<` 的形态
        只接受明确的工具协议词。多个 token 可位于同一行，但不允许夹杂任何
        普通文字、标点或比较表达式，从判据上避免行内误删。
        """
        body = line.rstrip("\r\n").strip(" \t")
        if not body:
            return False
        pos = 0
        found = False
        while pos < len(body):
            m = _VISIBLE_DEBRIS_TOKEN_RE.match(body, pos)
            if not m:
                return False
            close_name, fragment_name = m.groups()
            name = (close_name or fragment_name).lower()
            if fragment_name is not None and not self.strip_tool_debris:
                return False
            if close_name is not None and not self.strip_tool_debris \
                    and name in _VISIBLE_TOOL_DEBRIS_NAMES:
                return False
            found = True
            pos = m.end()
            if pos < len(body):
                if body[pos] not in " \t":
                    return False
                while pos < len(body) and body[pos] in " \t":
                    pos += 1
        return found

    @staticmethod
    def _orphan_debris_code_spans(text: str) -> list:
        """返回代码围栏与行内代码的保护区；未闭合围栏保护到文本末尾。"""
        spans = []
        i = 0
        n = len(text)
        while i < n:
            if text.startswith("```", i):
                end = text.find("```", i + 3)
                stop = n if end == -1 else end + 3
                spans.append((i, stop))
                i = stop
                continue
            if text[i] == "`":
                j = i + 1
                while j < n and text[j] == "`":
                    j += 1
                ticks = text[i:j]
                end = text.find(ticks, j)
                if end != -1:
                    stop = end + len(ticks)
                    spans.append((i, stop))
                    i = stop
                else:
                    i = j
                continue
            i += 1
        return spans

    def _clean_orphan_debris_text(self, text: str) -> str:
        """仅删除代码区外、独立成行的残片，其他字符与原换行保持不变。"""
        if not text or ">" not in text:
            return text
        spans = self._orphan_debris_code_spans(text)
        parts = []
        changed = False
        pos = 0
        for line in text.splitlines(keepends=True):
            end = pos + len(line)
            in_code = any(pos < b and end > a for a, b in spans)
            if not in_code and self._is_orphan_debris_line(line):
                changed = True
            else:
                parts.append(line)
            pos = end
        return "".join(parts) if changed else text

    @staticmethod
    def _remove_text_preserve_tail(root: ET.Element, child: ET.Element) -> None:
        """删除空 text 节点时保留格式化 tail，避免改变后续节点位置。"""
        children = list(root)
        idx = children.index(child)
        tail = child.tail or ""
        if tail:
            if idx:
                prev = children[idx - 1]
                prev.tail = (prev.tail or "") + tail
            else:
                root.text = (root.text or "") + tail
        root.remove(child)

    @staticmethod
    def _block_may_have_debris(block: str) -> bool:
        """低成本预检：块里是否可能出现孤儿闭合符/工具截断 token。"""
        if not block:
            return False
        folded = block.lower()
        return ("</" in block or "&lt;/" in block or "&#" in block
                or any(x in folded for x in _VISIBLE_TOOL_FRAGMENT_MARKERS))

    def _clean_orphan_debris_blocks(self, blocks: list) -> list:
        """在最终可见 `<text>` 层清理孤儿残片；未命中块逐字节原样返回。

        真正的功能标签仍是 XML 元素，不在清理面上。只有已经退化为正文、
        且独立成行的残片才会命中。显式保真模式优先，不做这层内容清理。
        """
        if not self.fallback_strip_tags:
            return blocks
        result = []
        for block in blocks:
            # 低成本预检：只有可能出现孤儿闭合符/工具截断 token 时才进入 ET 解析。
            # （&gt; 单独出现不触发；常见正文里的 &gt; 不再被无谓 parse）
            if not self._block_may_have_debris(block):
                result.append(block)
                continue
            try:
                root = ET.fromstring(block)
            except ET.ParseError:
                result.append(block)
                continue
            if root.tag != "msg":
                result.append(block)
                continue

            original_children = list(root)
            text_only = bool(original_children) and all(c.tag == "text" for c in original_children)
            changed = False
            for child in original_children:
                if child.tag != "text":
                    continue
                before = child.text or ""
                after = self._clean_orphan_debris_text(before)
                if after != before:
                    child.text = after
                    changed = True
            if not changed:
                result.append(block)
                continue

            # 纯残片消息整块省略；含其他功能元素的消息只删空 text，功能不受影响。
            if text_only and not any(
                    (c.text or "").strip() or (c.tail or "").strip() for c in root):
                logger.debug("已省略仅含孤儿标签残片的消息块")
                continue
            for child in list(root):
                if child.tag == "text" and not (child.text or "").strip():
                    self._remove_text_preserve_tail(root, child)
            result.append(ET.tostring(root, encoding="unicode", method="xml"))
            logger.debug("已清理最终可见文本中的独立孤儿标签残片")
        return result

    def _fallback_wrap(self, original_block: str, allow_original: bool = False) -> list:
        """所有修复手段都失败时，清洗为纯文本消息。

        两种模式（fallback_strip_tags 控制）：
        - 开（默认）：反转义后剥离结构性标签、只留干净文本，
          用户不会看到 <msg>/<text> 原文；适合日常聊天。
        - 关：整段转义保留所有内容（包括标签原文），
          适合 payload/注入测试等要求逐字保真的场景。
        保证消息能发出去，且进入记忆的永远是良构 XML。
        注意基于未转义的原始块处理，避免双重转义。

        ⚠ allow_original 默认 False：旧实现在"清洗后为空"时把**原始坏块**
        原样返回，等于把不可解析的残片（如 `</text></msg>`）直接塞回结果
        ⇒ 拖垮整轮解析 ⇒ 本轮一条消息都发不出去。现在改为返回空列表丢弃；
        若整轮都被丢弃，外层总闸门 _last_resort 还会兜一次。
        """
        if not self.fallback_wrap_text:
            return [original_block]
        inner = original_block.strip()
        # 先反转义已有实体，后续两种模式都基于还原后的文本处理
        inner = xml_unescape(inner, {"&quot;": '"', "&apos;": "'"})
        if self.fallback_strip_tags:
            # 剥离结构性标签，只留文本；代码围栏内的内容逐字保留，不吃代码里的标签
            if "```" in inner:
                inner = self._strip_outside_fences(inner).strip()
            else:
                inner = self._strip_structural_tags(inner).strip()
        else:
            # 保真模式：只去掉最外层 msg 包裹，其余原样保留
            inner = re.sub(r"^<msg[^>]*>", "", inner)
            inner = re.sub(r"</msg>\s*$", "", inner).strip()
        # XML 1.0 非法控制字符会让框架解析整体失败，必须剔除
        inner = self._sanitize_illegal_chars(inner)
        if not inner:
            if allow_original:
                return [original_block]
            logger.debug(f"兜底清洗后无内容，丢弃该块（避免残片拖垮整轮）: {original_block[:80]}")
            return []
        logger.debug(f"触发终极兜底，清洗为纯文本消息: {original_block[:80]}")
        return [f"<msg><text>{xml_escape(inner)}</text></msg>"]

    def _fix_single_msg(self, msg_str: str) -> list:
        if self.fix_double_brackets:
            msg_str = self._fix_double_brackets_safe(msg_str)

        original = msg_str
        msg_str = self._escape_specials(msg_str)
        changed = (msg_str != original)

        has_poke = "<poke" in msg_str and "</poke>" in msg_str
        has_text = "<text" in msg_str and "</text>" in msg_str
        if has_poke and has_text:
            logger.debug("检测到同时包含 poke 和 text 的 msg，进行拆分")
            try:
                root = ET.fromstring(msg_str)
                if root.tag != "msg":
                    return [msg_str]
                # 与主路径保持一致：先提升 <text> 内嵌套内容，避免被拆分后丢失
                self._lift_nested_text_content(root)
                poke_elem = None
                text_elems = []
                for child in root:
                    if child.tag == "poke":
                        poke_elem = child
                    elif child.tag == "text":
                        text_elems.append(child)
                result = []
                if poke_elem is not None:
                    poke_msg = ET.Element("msg")
                    poke_msg.append(poke_elem)
                    for k, v in root.attrib.items():
                        poke_msg.set(k, v)
                    poke_str = ET.tostring(poke_msg, encoding="unicode", method="xml")
                    result.append(poke_str)
                if text_elems:
                    text_msg = ET.Element("msg")
                    for te in text_elems:
                        text_msg.append(te)
                    for k, v in root.attrib.items():
                        text_msg.set(k, v)
                    text_str = ET.tostring(text_msg, encoding="unicode", method="xml")
                    result.append(text_str)
                return result
            except Exception as e:
                logger.debug(f"拆分失败: {e}")
                return self._fallback_wrap(original)
        else:
            if self.fix_missing_msg:
                stripped = msg_str.strip()
                if not stripped.startswith("<msg"):
                    msg_str = f"<msg>{msg_str}</msg>"
                    changed = True
            try:
                root = ET.fromstring(msg_str)
                if root.tag == "msg":
                    modified = changed
                    if self._fix_at_tags(root):
                        modified = True
                    # ★ 必须早于 _extract_at_from_text / _wrap_text_in_element：
                    # 后两者会调整子元素顺序，届时已无法重建正确的文本顺序
                    if self._lift_nested_text_content(root):
                        modified = True
                    if self.extract_at_from_text and self._extract_at_from_text(root):
                        modified = True
                    if self._flatten_no_wrap(root):
                        modified = True
                    if self._wrap_text_in_element(root):
                        modified = True
                    if self._convert_text_at_in_element(root, None):
                        modified = True
                    split_results = self._split_blank_lines(root)
                    if split_results is not None:
                        return split_results
                    # ★ 无命中字节保真：没有任何改动时返回原始字符串，不重序列化
                    if not modified:
                        return [original]
                    fixed = ET.tostring(root, encoding="unicode", method="xml")
                    return [fixed]
                else:
                    return [msg_str if changed else original]
            except ET.ParseError as e:
                logger.debug(f"解析单个 msg 失败: {e}")
                return self._fallback_wrap(original)

    def _known_tool_names(self) -> set:
        """当前注册工具名 − 注册标签名（撞名时按标签保护优先，绝不剥）。"""
        names = set()
        try:
            tm = getattr(self.ctx, "tool_mgr", None)
            ts = getattr(tm, "tool_set", None)
            tools = getattr(ts, "tools", None) or []
            if isinstance(tools, dict):
                names = set(tools.keys())
                names |= {getattr(t, "name", None) for t in tools.values()}
                names.discard(None)
            else:
                names = {getattr(t, "name", None) for t in tools} - {None}
        except Exception:
            pass
        return names - set(self._registered_msg_tags) - set(self._registered_root_tags)

    def fix_xml(self, xml_str: str) -> str:
        """入口：反斜杠形态有歧义时跑两条路径，选更能保住消息的那条。"""
        return self.fix_xml_with_meta(xml_str)[0]

    def fix_xml_with_meta(self, xml_str: str):
        """同 fix_xml，但额外返回被移出 text_response 的裸文本（stray_text_policy=reasoning 用）。"""
        meta: list = []
        if self.strip_tool_debris:
            try:
                try:
                    from .tool_rescue import strip_tool_debris
                except ImportError:
                    from tool_rescue import strip_tool_debris
                xml_str = strip_tool_debris(xml_str, known_tools=self._known_tool_names())
            except Exception:
                logger.exception("[xml_tag_fixer] 工具碎片清理异常（忽略，继续后续修复）")
        xml_str = self._escape_code_fences(xml_str)
        if self.fix_backslash_tags and _BACKSLASH_TAG_RE.search(xml_str):
            restored_raw = self._apply_backslash_tags(xml_str)
            if restored_raw != xml_str:
                keep_meta: list = []
                tag_meta: list = []
                keep_token = self._fix_xml_core(xml_str, keep_meta)   # 当作正文，保留 token
                as_tag = self._fix_xml_core(restored_raw, tag_meta)   # 当作真标签
                chosen = self._pick_backslash_interpretation(keep_token, as_tag, raw=xml_str)
                if chosen == keep_token:
                    return chosen, keep_meta
                return chosen, tag_meta
        return self._fix_xml_core(xml_str, meta), meta

    @staticmethod
    def _count_msgs(xml_text: str) -> int:
        try:
            return len(ET.fromstring(f"<root>{xml_text}</root>").findall("msg"))
        except Exception:
            return -1

    def _backslash_is_literal(self, raw: str) -> bool:
        r"""按 token 在**原文**里的位置判断它更像「正文里讨论的字面量」还是「打错的真标签」。

        与配置无关（不再看策略处理后的结果，避免 fix_missing_msg / strip_reasoning_block
        把散文字包进 <msg> 后判据失效）：

        - 闭合 `<\/x>`：后面紧跟同一段文字（到下一个 `<` 之前还有非空白）
          ⇒ 是在讨论这个写法，例如 `讨论 <\/msg> 的写法` ⇒ 字面量。
          后面直接是标签或结尾 ⇒ 是忘写闭合的打错，例如 `你好<\/msg>`、`</text><\/msg>\n<msg>`。
        - 开口 `<\x>`：前面是普通文字（不是标签结尾 `>`、也不是开头）
          ⇒ 是在正文里提到它，例如 `使用 <\msg> 标记` ⇒ 字面量。
          位于开头或紧跟 `>` ⇒ 是模型把新消息的开口写错了，例如 `<\msg><text>hi</text></msg>`。
        """
        for m in _BACKSLASH_TAG_RE.finditer(raw):
            prefix = raw[:m.start()]
            suffix = raw[m.end():]
            nxt = suffix.find("<")
            after = (suffix if nxt == -1 else suffix[:nxt]).strip()
            if m.group(1):                      # 闭合 <\/x>
                if after:
                    return True
            else:                               # 开口 <\x>
                stripped = prefix.rstrip()
                if stripped and not stripped.endswith(">"):
                    return True
        return False

    def _pick_backslash_interpretation(self, keep_token: str, as_tag: str, raw: str = None) -> str:
        r"""`<\/msg>`、`<\msg>` 有两种解释：模型打错的真标签 / 正文里讨论的术语。

        判据（按优先级，全部与配置无关）：
        1. 「当作真标签」不可解析而「保留 token」可解析 ⇒ 保留 token；
        2. token 位置是**字面量形态**（见 _backslash_is_literal）⇒ 保留 token；
        3. 还原后把内容切到 msg 外（有实质散文字）⇒ 保留 token（切碎）；
        4. 否则 ⇒ 按真标签处理（用户截图里的现象：末尾冒 <\/msg> 乱码、
           或第二条消息开口写成 <\msg>）。
        """
        keep_ok = self._is_parseable(keep_token)
        tag_ok = self._is_parseable(as_tag)
        if keep_ok and not tag_ok:
            logger.debug("反斜杠标签还原后不可解析，按正文处理（保留 token）")
            return keep_token
        if raw and self._backslash_is_literal(raw):
            logger.debug("反斜杠 token 出现在正文语境（位置判据），按字面量保留")
            return keep_token
        if keep_ok and tag_ok:
            # 只有「keep 路径本来就有消息」时，还原把内容切到消息外才算切碎；
            # keep 路径一条消息都没有时（默认不补 msg 的裸文本 + <\/msg> 尾巴），
            # 没有可切的东西，应当还原（1.6.0 也是还原的）。
            if "<msg" in keep_token and self._has_meaningful_stray(as_tag):
                logger.debug("反斜杠标签还原会把内容切到消息外，按正文处理（保留 token）")
                return keep_token
            n_keep = self._count_msgs(keep_token)
            n_tag = self._count_msgs(as_tag)
            if n_tag > max(n_keep, 0):
                logger.debug("反斜杠标签还原为真标签（新增干净消息，无内容外泄）")
                return as_tag
        return as_tag

    def _has_meaningful_stray(self, xml_text: str) -> bool:
        """msg 外是否有**实质散文字**（会被策略包出去或丢掉的文字）。

        排除：仅由标签残片构成的尾巴、以及已注册 root 标签块（`<ignore>` /
        `<wake_extend>` 等）——它们是合法结构，不是「被切碎的内容」。
        """
        try:
            root = ET.fromstring(f"<root>{xml_text}</root>")
        except Exception:
            return True
        parts = []
        if root.text:
            parts.append(root.text)
        for child in root:
            if child.tag != "msg" and not self._is_root_tag(child.tag):
                parts.append("".join(child.itertext()))
            if child.tail:
                parts.append(child.tail)
        text = "".join(parts)
        cleaned = re.sub(r"</?[A-Za-z][^<>]*>", "", text)
        return bool(cleaned.strip())

    def _fix_xml_core(self, xml_str: str, meta=None) -> str:
        orig_input = xml_str
        input_parseable = self._is_parseable(xml_str)
        # ★ 结构保护无条件执行，不能受总开关影响：
        #   - 已可解析时跳过 _handle_unclosed_tail（合法 XML 不存在未闭合标签）
        #   - _protect_stray_blocks 防止 reasoning 里的草稿被当真消息
        if not input_parseable:
            xml_str = self._handle_unclosed_tail(xml_str)
        xml_str = self._protect_stray_blocks(xml_str)
        xml_str = self._fix_double_brackets_safe(xml_str)
        pre_changed = (xml_str != orig_input)

        if xml_str.strip().startswith("[") and ("Error" in xml_str or "error" in xml_str):
            return xml_str

        # 位置感知 + 嵌套深度感知切块：msg 块与散段（msg 前/之间/之后的内容）
        # 都保留，顺序不乱；嵌套 <msg> 由 _split_msg_segments 按深度配对处理
        segments = self._split_msg_segments(xml_str)

        fixed_blocks = []
        noop = not pre_changed
        last_idx = len(segments) - 1
        for i, (is_msg, seg_raw) in enumerate(segments):
            seg = seg_raw.strip()
            if not seg:
                continue
            if is_msg:
                out_blocks = self._fix_single_msg(seg)
                if out_blocks != [seg]:
                    noop = False
                fixed_blocks.extend(out_blocks)
            elif self.handle_stray_content:
                out_blocks = self._fix_stray_segment(seg)
                if out_blocks != [seg]:
                    noop = False
                fixed_blocks.extend(out_blocks)
            else:
                out_blocks = self._handle_stray_when_off(seg, i, last_idx, meta)
                if out_blocks != [seg]:
                    noop = False
                fixed_blocks.extend(out_blocks)

        # ★ 跨消息 [xxx] 标记对合并：必须在 noop 判定之前做 ——
        #   两端都是良构 <msg> 时 noop=True，若先走字节保真捷径，折扇留穗依赖的
        #   合并会被静默跳过（1.6.0 是每次都合并的）。
        _merged_blocks = self._merge_marker_spanning_blocks(fixed_blocks)
        if _merged_blocks != fixed_blocks:
            fixed_blocks = _merged_blocks
            noop = False

        # ★ 无命中字节保真：没有任何修复动作时原样返回（不改写块间空白/不重序列化）。
        #   但输入本身不可解析时绝不能走这条捷径 —— 段内 strip() 会吃掉
        #   \x0b/\x0c 这类非法字符，逐段比较看不出差异，原样返回会拖垮整轮。
        if noop and input_parseable:
            if not any(self._block_may_have_debris(b) for b in fixed_blocks):
                return orig_input
            cleaned_blocks = self._clean_orphan_debris_blocks(fixed_blocks)
            if cleaned_blocks == fixed_blocks:
                return orig_input
            fixed_blocks = cleaned_blocks
            result = "\n".join(fixed_blocks)
            if not self._is_parseable(result):
                logger.warning("最终结果仍不可解析，启用总闸门兜底")
                result = self._last_resort(result)
                if result:
                    result = "\n".join(self._clean_orphan_debris_blocks([result]))
            return result

        # ---- 逐块闸门：任何单块不可解析都不能进入最终结果 ----
        # 框架只有一次 ET.fromstring 机会，一块坏 = 整轮零消息。
        # 抢救（剥壳清洗）→ 仍不行则丢弃。
        gated = []
        for b in fixed_blocks:
            if self._is_parseable(b):
                gated.append(b)
            else:
                logger.debug(f"闸门拦截不可解析块，尝试抢救: {b[:80]}")
                gated.extend(self._salvage_block(b))
        # 最终可见文本闸门：覆盖合法实体文本、末尾散段救回与 fallback 三条来路。
        # 放在结构修复之后，真正的功能闭合标签已被 XML 元素消费，不会被误当残片。
        fixed_blocks = self._clean_orphan_debris_blocks(gated)

        result = "\n".join(fixed_blocks)

        # ---- 总闸门：整轮级别的不变量 ----
        if not self._is_parseable(result):
            logger.warning("最终结果仍不可解析，启用总闸门兜底")
            result = self._last_resort(result)
            if result:
                # 总闸门自身也必须遵守同一可见残片约定，不能从后门重新带出残片。
                result = "\n".join(self._clean_orphan_debris_blocks([result]))
        return result

    @on.llm_response(priority=Priority.HIGH)
    async def on_llm_response(self, event: KiraMessageBatchEvent, resp: LLMResponse):
        if not self.enabled:
            return
        # 子代理文本不是 IM 输出契约，任何来源的子代理事件都跳过：
        #  - 市场 `subagent` 插件会把子代理结果广播到 ON_LLM_RESPONSE（带 is_subagent_stub 标记）；
        #  - 框架官方 `SubAgentEvent`（KiraMessageBatchEvent 子类，多一个 agent_session 字段）
        #    目前不经插件钩子派发，但若将来（或第三方）派发，也不应改写子代理纯文本结论里的 < / &。
        try:
            extra = getattr(event, "extra", None) or {}
            if getattr(event, "is_subagent_stub", False) or extra.get("_subagent_stub"):
                return
            if type(event).__name__ == "SubAgentEvent" or (
                    getattr(event, "agent_session", None) is not None):
                return
        except Exception:
            pass
        try:
            sid = getattr(event, "sid", None)
            if sid is not None:
                cached = self._tag_cache.get(str(sid))
                if cached:
                    self._registered_msg_tags = set(cached[0])
                    self._registered_root_tags = set(cached[1])
                    ref = cached[2] if len(cached) > 2 else None
                    self._live_tag_set = ref() if callable(ref) else ref
                else:
                    # 没缓存（新会话 / 被淘汰）：不能沿用上一次请求的 tag_set
                    self._live_tag_set = None
            else:
                self._live_tag_set = None       # 事件没有 sid：同样不沿用
        except Exception:
            pass
        self._try_attach_stream_peers()
        if self.only_final and resp.tool_calls:
            return
        if not resp.text_response:
            return
        original = resp.text_response
        fixed, meta = self.fix_xml_with_meta(original)
        if fixed != original:
            resp.text_response = fixed
            logger.debug("已修复 XML 输出（转义/补包/摊平/拆分按需执行）")
        if meta and self.stray_text_policy == "reasoning":
            try:
                extra = "\n".join(t for t in meta if t and t.strip())
                if extra:
                    current = getattr(resp, "reasoning_content", "") or ""
                    resp.reasoning_content = (current + ("\n" if current else "") + extra)
                    logger.debug("已把 %d 段 msg 外裸文本转入 reasoning_content", len(meta))
            except Exception:
                logger.debug("[xml_tag_fixer] 裸文本转入 reasoning_content 失败（忽略）",
                             exc_info=True)

    # ========== 语音消息格式自动修复（移植自 MiMo TTS 插件）==========

    @on.after_xml_parse()
    async def fix_voice_format(self, event, actions, *_):
        """发送前把混在消息里的语音拆成单条干净消息（不带 @ 和回复）。

        QQ 上语音与 @/回复等内容混在同一条消息里会无法正常显示。
        在 after_xml_parse 阶段操作的是解析后的 MessageChain，
        官方 <record> 与 <mimo_tts> 此时都是 Record 元素，天然一并覆盖。
        """
        if not self.enabled or not self.fix_record_split:
            return
        self._try_takeover_mimo()
        try:
            new_actions = []
            changed = False
            for action in actions:
                if not isinstance(action, MessageChain):
                    new_actions.append(action)
                    continue
                if not any(isinstance(e, Record) for e in action.message_list):
                    new_actions.append(action)
                    continue
                changed = True
                parts = self._split_voice_chain(action)
                if parts:
                    # 复用原始 MessageChain 对象承载第一段：框架只给「解析器创建的
                    # 原始链」回写平台 message_id（output_parser._nodes 按对象身份）。
                    # 全部新建对象会让语音消息在历史里丢掉 message_id（引用回复/对账失效）。
                    try:
                        action.message_list[:] = parts[0].message_list
                        parts[0] = action
                    except Exception:
                        logger.debug("语音拆分复用原链失败（忽略，按新建链处理）", exc_info=True)
                new_actions.extend(parts)
            if changed:
                actions[:] = new_actions
                logger.debug("已自动修复语音消息格式（语音单条发送，不带@/回复）")
        except Exception:
            logger.exception("语音消息格式修复异常")

    @staticmethod
    def _split_voice_chain(chain: MessageChain) -> list:
        """把含 Record 的消息链按顺序拆分：每个 Record 单独成链，其余内容保持原顺序成链。

        仅含 @/回复的碎片链会并入首个有实际内容的链（回复保持最前）；
        若整条消息只有语音，则 @/回复直接丢弃，保证语音消息绝对干净。
        """
        runs = []  # 按原始顺序的元素分组：语音单独一组，其余连续成组
        run = []
        if not any(isinstance(e, Record) for e in chain.message_list):
            # 没有语音：原样返回原链（不制造空列表，避免误用方丢消息）
            return [chain]
        for e in chain.message_list:
            if isinstance(e, Record):
                if run:
                    runs.append(run)
                    run = []
                runs.append([e])
            else:
                run.append(e)
        if run:
            runs.append(run)

        def has_real_content(elems) -> bool:
            return any(not isinstance(x, (At, Reply)) for x in elems)

        real_runs = [r for r in runs if not (len(r) == 1 and isinstance(r[0], Record)) and has_real_content(r)]
        stray = [e for r in runs
                 if not (len(r) == 1 and isinstance(r[0], Record)) and not has_real_content(r)
                 for e in r]

        if real_runs and stray:
            # 回复需保持在消息最前，@ 其次，其余按原相对顺序
            stray.sort(key=lambda x: 0 if isinstance(x, Reply) else 1)
            real_runs[0] = stray + real_runs[0]
        elif stray:
            # 这是**刻意的取舍**（见 README：只有语音时丢弃 @/回复，
            # 保证语音消息绝对干净 —— QQ 侧语音与 @/回复混在同条会显示异常）。
            # 只补一条 debug 日志，让"@ 消失"这件事可观测、可排查，
            # 不改变既有行为。
            logger.debug(f"消息仅含语音，按既有约定丢弃 {len(stray)} 个 @/回复元素")

        # 按原顺序重组：文字链和语音链的先后关系保持不变
        ordered = []
        for r in runs:
            if len(r) == 1 and isinstance(r[0], Record):
                ordered.append(r)
            elif has_real_content(r):
                # 首个内容链可能已并入 stray，用 real_runs 里对应版本
                ordered.append(real_runs.pop(0) if real_runs else r)
        # real_runs 若有剩余（理论上不会），追加到末尾
        ordered.extend(real_runs)

        return [MessageChain(list(r)) for r in ordered]
