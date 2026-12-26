#!/usr/bin/env python3
"""性质测试（固定种子，随机畸形输入 × 多配置）。

断言的是插件的**硬不变量**，不是具体文案：
  1) 输出永远能被框架 `ET.fromstring("<root>"+x+"</root>")` 解析
     （框架只有一次解析机会，一块坏 = 本轮 0 条消息）；
  2) 输入里**顶层**的已注册 root 标签（ignore/wake_extend/poke_ignore）
     不会被我们塞进 <msg>（嵌套在 <text> 里的不算，那是模型自己的结构）；
  3) 输入里已有的合法 <msg> 不会被整体弄没
     （未闭合代码围栏 ⇒ 余下内容按设计当代码，属例外）；
  4) 不抛异常。
幂等率只统计不判失败（正常管线每轮只跑一次，二次处理既有形态差异不影响线上）。

用法： PYTHONPATH=<KiraAI 框架目录> python3 tests/test_property.py
"""
import os
import random
import re
import sys
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from main import XmlTagFixerPlugin  # noqa: E402

BS = chr(92)
MSG_TAGS = {"text", "at", "record", "image", "emoji", "reply", "poke", "json"}
ROOT_TAGS = {"ignore", "wake_extend", "poke_ignore"}
PIECES = [
    "<msg>", "</msg>", "<text>", "</text>", "<at>123</at>",
    f"<{BS}/msg>", f"<{BS}msg>", f"<{BS}/text>", f"<{BS}record>",
    "<ignore>内心</ignore>", f"<ignore>内心&</ignore>", "<wake_extend>开关</wake_extend>",
    '<record url="a"/>', "<reasoning>草稿</reasoning>", "[3p]", "[/3p]",
    "```", "正文片段", "&", "<", ">", "\x0b", f"`<{BS}/msg>`", "<msg/>",
    "<msg><text>正常消息</text></msg>",
]
CONFIGS = [
    ("默认", {}),
    ("补msg", {"fix_missing_msg": True}),
    ("处理散段", {"strip_reasoning_block": True}),
    ("丢弃裸文字", {"stray_text_policy": "drop"}),
    ("转存思考区", {"stray_text_policy": "reasoning"}),
]
N_PER_CONFIG = int(os.environ.get("XMLFIX_PROPERTY_N", "3000"))

PASS = 0
FAIL = []


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(f"{name}: {detail}")


def _root(x):
    try:
        return ET.fromstring("<root>" + x + "</root>")
    except Exception:
        return None


def _parseable(x):
    return _root(x) is not None


def _top(x):
    r = _root(x)
    return [c.tag for c in r] if r is not None else []


def _inside_msg_xml(x):
    return "".join(re.findall(r"<msg[^>]*>(.*?)</msg>", x or "", re.S))


def _mk(cfg):
    p = XmlTagFixerPlugin(None, {"enabled": True, **cfg})
    p._registered_msg_tags = set(MSG_TAGS)
    p._registered_root_tags = set(ROOT_TAGS)
    return p


def main():
    random.seed(2026)
    for label, cfg in CONFIGS:
        p = _mk(cfg)
        unparse = rootlost = msgdrop = exc = nonidem = 0
        samples = []
        for _ in range(N_PER_CONFIG):
            raw = "".join(random.choice(PIECES) for _ in range(random.randint(1, 10)))
            try:
                out = p.fix_xml(raw)
            except Exception as e:
                exc += 1
                if len(samples) < 3:
                    samples.append(("EXC", raw[:60], repr(e)[:60]))
                continue
            if not _parseable(out):
                unparse += 1
                if len(samples) < 3:
                    samples.append(("UNPARSE", raw[:60], out[:60]))
                continue
            tin, tout = _top(raw), _top(out)
            for t in ROOT_TAGS:
                if tin.count(t) > tout.count(t) and f"<{t}" in _inside_msg_xml(out):
                    rootlost += 1
                    if len(samples) < 3:
                        samples.append(("ROOTLOST", raw[:60], out[:60]))
            fence = "```" in raw                      # 未闭合围栏按设计把余下内容当代码
            if (tin.count("msg") > 0 and tout.count("msg") == 0
                    and cfg.get("stray_text_policy", "keep") == "keep"
                    and not cfg.get("strip_reasoning_block") and not fence):
                msgdrop += 1
                if len(samples) < 3:
                    samples.append(("MSGDROP", raw[:60], out[:60]))
            try:
                if p.fix_xml(out) != out:
                    nonidem += 1
            except Exception:
                nonidem += 1
        n = N_PER_CONFIG
        print(f"[{label}] {n} 例｜异常 {exc}｜不可解析 {unparse}｜root 被包进 msg {rootlost}"
              f"｜消息整轮丢失 {msgdrop}｜（参考）二次处理差异 {nonidem} ({nonidem / max(n, 1):.1%})")
        for s in samples:
            print("   ", s)
        check(f"{label}：不抛异常", exc == 0, f"{exc} 例异常")
        check(f"{label}：输出永远可解析", unparse == 0, f"{unparse} 例不可解析")
        check(f"{label}：顶层 root 标签不被包进 <msg>", rootlost == 0, f"{rootlost} 例")
        check(f"{label}：已有 <msg> 不被整轮弄没", msgdrop == 0, f"{msgdrop} 例")

    print("=" * 60)
    if FAIL:
        print(f"性质测试失败 {len(FAIL)} 项：")
        for f in FAIL:
            print("  -", f)
        return 1
    print(f"性质测试通过：{PASS} 项断言（{len(CONFIGS)} 配置 × {N_PER_CONFIG} 例）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
