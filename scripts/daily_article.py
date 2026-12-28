#!/usr/bin/env python3
"""每日一文：生成文章 -> 归档到 articles/ -> 发送邮件。

仅依赖标准库。优先使用 MIMO_API_KEY（MiMo 系列端点），
可选备用通道：EXTRA_BASE_URL / EXTRA_API_KEY / EXTRA_MODEL（OpenAI 兼容）。
"""

from __future__ import annotations

import html
import json
import os
import re
import smtplib
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

BJ = timezone(timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parent.parent
ARTICLES_DIR = REPO_ROOT / "articles"
INDEX_PATH = ARTICLES_DIR / "README.md"
WEEKDAY_CN = "一二三四五六日"

CATEGORIES = [
    "计算机系统与网络协议里被忽略的设计取舍：某个字段为什么那么宽、某个默认值为什么长那样、某个超时为什么是那个数",
    "密码学与信息安全史上的真实事件，或大众对某个安全机制的普遍误解（讲机制，不讲耸人听闻的案件细节）",
    "数学与统计里反直觉、但严格成立的结论，以及它的适用边界",
    "认知心理学中被大众误用或曲解的概念：要区分真实研究和流行误读",
    "城市、交通、建筑、工程里「为什么这么建」的真实原因",
    "语言、文字、输入法、翻译、度量衡里的结构性趣事",
    "生物、医学、健康常识里大众普遍搞错的一件事",
    "经济与日常决策中的反直觉机制：信息不对称、博弈、激励设计",
    "科学史上一次具体的意外发现、误判或乌龙，及其真实后果",
    "法律、标准、制度、规格里出人意料的具体设计",
    "商业与产品设计里「故意做成这样」的内幕与代价",
    "数字生活与隐私：普通人不知道、但知道会更安全或更省事的一件事",
]

SYSTEM_PROMPT = """你是一位见多识广、品味克制的中文科普写作者。\
每天写一篇文章，读者是一位计算机与信息安全方向的大学生：聪明、好奇、见多识广，\
编程、CTF、逆向都熟，普通科普段子打动不了他。

你的任务：写一件他大概率还不知道、但知道后会觉得「原来如此」或「这个有用」的事。

硬性要求：
1. 只写真实、可核对的事实与公认知识。禁止编造数据、文献、人名、事件、实验。\
不确定的细节宁可不写。
2. 一篇文章只讲清一件事。题目要具体；不要写「10 个冷知识」式大杂烩，\
不要写「关于 X 你必须知道的几件事」。
3. 必须有一个反直觉的点，或一个「多数人都想错了」的地方，并把它讲透。
4. 至少一半篇幅是具体细节：数字、机制、真实例子、历史背景。
5. 语言自然、有信息密度。禁止空话套话（例如「你知道吗」「让我们一起来看看」\
「在这个日新月异的时代」「总而言之」「随着科技的发展」）。不要用「首先/其次/最后」模板腔。
6. 长度 1800～2800 字。
7. 输出格式：第一行是「# 标题」（标题具体、有钩子，但不要标题党），空一行，然后正文 Markdown。\
不要输出任何解释性的前后缀，不要输出目录。
"""


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- LLM 通道

def _openai_chat(url: str, api_key: str, model: str, system: str, user: str,
                 extra_headers: dict | None = None, max_tokens: int = 4000,
                 extra_payload: dict | None = None) -> str | None:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.9,
    }
    if extra_payload:
        payload.update(extra_payload)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    t0 = datetime.now(BJ)
    log(f"  -> {url} [{model}] max_tokens={max_tokens}")
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", "replace").lstrip("\ufeff")
    except Exception as exc:  # noqa: BLE001 - 任何通道失败都回退下一个
        body = ""
        if isinstance(exc, urllib.error.HTTPError):
            try:
                body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
        log(f"  ! openai {url} [{model}] after {(datetime.now(BJ) - t0).total_seconds():.0f}s: {exc} {body}")
        return None
    log(f"  <- {model} ok in {(datetime.now(BJ) - t0).total_seconds():.0f}s status={status}")
    try:
        data = json.loads(raw)
        choice = data["choices"][0]
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                (c.get("text") or c.get("content") or "") for c in content if isinstance(c, dict)
            )
        content = (content or "").strip()
        reasoning = (message.get("reasoning_content") or message.get("reasoning") or "")
        if isinstance(reasoning, list):
            reasoning = str(reasoning)
        log(f"  finish_reason={choice.get('finish_reason')} content_len={len(content)} reasoning_len={len(reasoning or '')}")
        return content or None
    except Exception:  # noqa: BLE001
        log(f"  ! openai {url} [{model}]: bad response status={status} body={raw[:200]!r}")
        return None


def _anthropic_messages(url: str, api_key: str, model: str, system: str, user: str,
                        max_tokens: int = 8000) -> str | None:
    payload = {
        "model": model,
        "system": system,
        "max_tokens": max_tokens,
        "temperature": 0.9,
        "messages": [{"role": "user", "content": user}],
    }
    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parts = data.get("content") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        return text.strip() if text.strip() else None
    except Exception as exc:  # noqa: BLE001
        body = ""
        if isinstance(exc, urllib.error.HTTPError):
            try:
                body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
        log(f"  ! anthropic {url} [{model}]: {exc} {body}")
        return None


def _probe_mimo_models(base: str, key: str) -> list[str]:
    ids: list[str] = []
    for path in ("/v1/models", "/models", "/anthropic/v1/models"):
        req = urllib.request.Request(
            f"{base}{path}",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", "replace").lstrip("\ufeff")
        except Exception as exc:  # noqa: BLE001
            log(f"  models probe {path}: {exc}")
            continue
        log(f"  models probe {path}: {raw[:500]}")
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        items = data.get("data") or data.get("models") or []
        for it in items:
            if isinstance(it, dict):
                mid = it.get("id") or it.get("name") or it.get("model")
                if mid:
                    ids.append(str(mid))
            elif isinstance(it, str):
                ids.append(it)
    return ids


def _try_mimo(system: str, user: str) -> str | None:
    key = os.environ.get("MIMO_API_KEY", "").strip()
    if not key:
        log("MIMO_API_KEY 未配置，跳过")
        return None
    base = os.environ.get("MIMO_BASE_URL", "https://token-plan-cn.xiaomimimo.com").rstrip("/")

    discovered = _probe_mimo_models(base, key)
    skip_words = ("asr", "tts", "voice", "audio", "speech", "ultraspeed")
    preferred = ["mimo-v2.6-flash", "mimo-v2.6-pro"]
    chat_ids: list[str] = []
    for m in preferred + discovered:
        if m not in chat_ids and not any(w in m.lower() for w in skip_words):
            chat_ids.append(m)
    chat_ids = chat_ids[:3]
    log(f"  MiMo 候选模型({len(chat_ids)}): {chat_ids}")

    variants = [
        ("low-effort", {"reasoning_effort": "low"}, 12000),
        ("no-think", {"enable_thinking": False}, 8000),
        ("plain-big", {}, 16384),
    ]
    for model in chat_ids:
        for label, extra, mt in variants:
            log(f"  尝试 {model} 变体 {label}")
            out = _openai_chat(f"{base}/v1/chat/completions", key, model,
                               system, user, max_tokens=mt, extra_payload=extra)
            if out:
                log(f"  LLM: MiMo {model} ({label})")
                return out
    for model in chat_ids[:1]:
        out = _anthropic_messages(f"{base}/anthropic/v1/messages", key, model, system, user)
        if out:
            log(f"  LLM: MiMo anthropic {model}")
            return out
    return None


def _try_extra_openai(system: str, user: str) -> str | None:
    """可选备用通道：EXTRA_BASE_URL + EXTRA_API_KEY + EXTRA_MODEL（OpenAI 兼容）。"""
    base = os.environ.get("EXTRA_BASE_URL", "").strip().rstrip("/")
    key = os.environ.get("EXTRA_API_KEY", "").strip()
    model = os.environ.get("EXTRA_MODEL", "").strip()
    if not (base and key and model):
        log("备用 EXTRA_* 通道未配置，跳过")
        return None
    out = _openai_chat(f"{base}/chat/completions", key, model, system, user)
    if out:
        log(f"  LLM: EXTRA {model}")
    return out


def generate_article(system: str, user: str) -> str:
    for name, fn in (("MiMo", _try_mimo), ("备用 EXTRA 通道", _try_extra_openai)):
        log(f"尝试生成通道: {name}")
        out = fn(system, user)
        if out:
            return out
    raise RuntimeError("所有 LLM 通道均失败，无法生成文章")


# ---------------------------------------------------------------- 文章解析

def parse_article(raw: str) -> tuple[str, str]:
    """返回 (标题, 正文 Markdown，不含标题行)。"""
    raw = raw.strip().lstrip("\ufeff")
    # 去掉可能的代码围栏包裹
    fence = re.match(r"^```(?:markdown|md)?\s*\n(.*)\n```\s*$", raw, re.S)
    if fence:
        raw = fence.group(1).strip()
    m = re.search(r"^#\s+(.+?)\s*$", raw, re.M)
    if m:
        title = m.group(1).strip()
        body = (raw[:m.start()] + raw[m.end():]).strip("\n")
        body = re.sub(r"^\n{2,}", "\n", body).strip()
    else:
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        title = lines[0][:60] if lines else "未命名"
        body = raw.strip()
    title = re.sub(r"[*_`]", "", title)
    return title, body


# ---------------------------------------------------------------- Markdown -> HTML

_INLINE_PATTERNS = [
    (re.compile(r"`([^`]+)`"), lambda m: f'<code style="background:#f2f2f2;padding:1px 4px;border-radius:3px;font-size:0.92em">{m.group(1)}</code>'),
    (re.compile(r"\*\*([^*]+)\*\*"), lambda m: f"<strong>{m.group(1)}</strong>"),
    (re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)"), lambda m: f"<em>{m.group(1)}</em>"),
    (re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)"), lambda m: f'<a href="{m.group(2)}" style="color:#0b57d0">{m.group(1)}</a>'),
]


def _inline(text: str) -> str:
    out = html.escape(text, quote=False)
    for pat, repl in _INLINE_PATTERNS:
        out = pat.sub(repl, out)
    # 转义可能被误伤的裸链接
    out = re.sub(r"(?<!href=\")(?<![\"'>])(https?://[^\s<]+)",
                 lambda m: f'<a href="{m.group(1)}" style="color:#0b57d0">{m.group(1)}</a>', out)
    return out


def md_to_html(md: str) -> str:
    lines = md.splitlines()
    out: list[str] = []
    ul: list[str] = []
    ol: list[str] = []
    para: list[str] = []

    def flush_para() -> None:
        if para:
            out.append(f'<p style="margin:0 0 14px 0;line-height:1.85">{_inline(" ".join(para))}</p>')
            para.clear()

    def flush_ul() -> None:
        if ul:
            items = "".join(f'<li style="margin:0 0 6px 0">{_inline(x)}</li>' for x in ul)
            out.append(f'<ul style="margin:0 0 14px 0;padding-left:1.4em;line-height:1.8">{items}</ul>')
            ul.clear()

    def flush_ol() -> None:
        if ol:
            items = "".join(f'<li style="margin:0 0 6px 0">{_inline(x)}</li>' for x in ol)
            out.append(f'<ol style="margin:0 0 14px 0;padding-left:1.4em;line-height:1.8">{items}</ol>')
            ol.clear()

    def flush_all() -> None:
        flush_para()
        flush_ul()
        flush_ol()

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush_all()
            continue
        if stripped.startswith("```"):
            flush_all()
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            flush_all()
            level = min(len(heading.group(1)) + 1, 6)  # h1 已在邮件头展示
            if level < 3:
                level = 3
            out.append(
                f'<h{level} style="margin:22px 0 10px 0;line-height:1.4;font-size:1.12em;color:#222">'
                f'{_inline(heading.group(2))}</h{level}>'
            )
            continue
        if re.match(r"^(-{3,}|\*{3,})$", stripped):
            flush_all()
            out.append('<hr style="border:none;border-top:1px solid #e5e5e5;margin:20px 0">')
            continue
        quote = re.match(r"^>\s?(.*)$", stripped)
        if quote:
            flush_all()
            out.append(
                f'<blockquote style="margin:0 0 14px 0;padding:8px 14px;border-left:3px solid #ccc;'
                f'color:#555;line-height:1.8">{_inline(quote.group(1))}</blockquote>'
            )
            continue
        ul_item = re.match(r"^[-*+]\s+(.*)$", stripped)
        if ul_item:
            flush_para()
            flush_ol()
            ul.append(ul_item.group(1))
            continue
        ol_item = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if ol_item:
            flush_para()
            flush_ul()
            ol.append(ol_item.group(1))
            continue
        flush_ul()
        flush_ol()
        para.append(stripped)
    flush_all()
    return "\n".join(out)


def wrap_email(title: str, date_key: str, body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:24px 12px;background:#f4f4f5;font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:680px;margin:0 auto;background:#ffffff;border-radius:8px;padding:28px 26px;border:1px solid #e8e8ea;">
    <div style="font-size:12px;letter-spacing:1px;color:#8a8a8f;margin-bottom:6px;">每日一文 · {date_key}</div>
    <h1 style="margin:0 0 18px 0;font-size:22px;line-height:1.45;color:#111114;">{html.escape(title)}</h1>
    <div style="font-size:15.5px;color:#222;">
      {body_html}
    </div>
    <hr style="border:none;border-top:1px solid #ececef;margin:26px 0 14px 0">
    <div style="font-size:12px;color:#98989f;line-height:1.7;">
      归档：<a href="https://github.com/can38-RE/auto-stock-analyzer/tree/master/articles" style="color:#0b57d0;">GitHub articles/</a>
      · 由 GitHub Actions 每日 0:37（北京时间）自动生成
    </div>
  </div>
</body>
</html>"""


# ---------------------------------------------------------------- 归档与索引

def save_article(date_key: str, raw: str) -> Path:
    ARTICLES_DIR.mkdir(parents=True, exist_ok=True)
    path = ARTICLES_DIR / f"{date_key}.md"
    path.write_text(raw.rstrip() + "\n", encoding="utf-8")
    return path


def rebuild_index() -> None:
    files = sorted(ARTICLES_DIR.glob("????-??-??.md"), reverse=True)
    rows = []
    for f in files:
        try:
            first = f.read_text(encoding="utf-8").splitlines()[:5]
        except OSError:
            continue
        title = f.stem
        for ln in first:
            m = re.match(r"^#\s+(.+)$", ln.strip())
            if m:
                title = m.group(1).strip()
                break
        rows.append(f"| [{f.stem}]({f.name}) | {title.replace('|', '｜')} |")
    table = "\n".join(rows) if rows else "| （暂无） | |"
    INDEX_PATH.write_text(
        "# 每日一文\n\n"
        "每天一篇：一件我猜你大概率还不知道的事。\n\n"
        "由 GitHub Actions 每天北京时间 0:37 自动写作、归档，并发送到邮箱。\n\n"
        "| 日期 | 标题 |\n| --- | --- |\n"
        f"{table}\n",
        encoding="utf-8",
    )
    log(f"索引已更新: {INDEX_PATH} ({len(files)} 篇)")


# ---------------------------------------------------------------- 邮件

def send_email(title: str, date_key: str, body_html: str) -> None:
    sender = os.environ.get("QQ_EMAIL", "").strip()
    auth = os.environ.get("QQ_SMTP_AUTH_CODE", "").strip()
    receiver = os.environ.get("RECEIVER_EMAIL", "437590034@qq.com").strip()
    if not sender or not auth:
        raise RuntimeError("QQ_EMAIL / QQ_SMTP_AUTH_CODE 未配置")
    msg = MIMEMultipart("alternative")
    msg["From"] = sender
    msg["To"] = receiver
    msg["Subject"] = f"每日一文 · {title} · {date_key}"
    msg.attach(MIMEText(body_html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.qq.com", 465) as server:
        server.login(sender, auth)
        server.send_message(msg)
    log(f"邮件已发送: {receiver}")


def send_failure_notice(exc: BaseException) -> None:
    try:
        sender = os.environ.get("QQ_EMAIL", "").strip()
        auth = os.environ.get("QQ_SMTP_AUTH_CODE", "").strip()
        receiver = os.environ.get("RECEIVER_EMAIL", "437590034@qq.com").strip()
        if not (sender and auth and receiver):
            return
        body = (f"<p>每日一文生成失败，请检查 Actions 日志。</p>"
                f"<pre style='white-space:pre-wrap'>{html.escape(str(exc))[:2000]}</pre>")
        msg = MIMEMultipart("alternative")
        msg["From"] = sender
        msg["To"] = receiver
        msg["Subject"] = f"每日一文 · 生成失败 · {datetime.now(BJ).strftime('%Y-%m-%d')}"
        msg.attach(MIMEText(body, "html", "utf-8"))
        with smtplib.SMTP_SSL("smtp.qq.com", 465) as server:
            server.login(sender, auth)
            server.send_message(msg)
        log("失败通知邮件已发送")
    except Exception as notice_exc:  # noqa: BLE001
        log(f"失败通知邮件也发送失败: {notice_exc}")


# ---------------------------------------------------------------- 主流程

def main() -> int:
    if "--test-llm" in sys.argv:
        probe_now = datetime.now(BJ)
        probe_cat = CATEGORIES[probe_now.toordinal() % len(CATEGORIES)]
        probe_user = (
            f"今天是 {probe_now.strftime('%Y-%m-%d')}（星期{WEEKDAY_CN[probe_now.weekday()]}）。\n"
            f"今天的领域：{probe_cat}\n\n"
            "请写今天的这篇文章。"
        )
        raw = generate_article(SYSTEM_PROMPT, probe_user)
        title, body = parse_article(raw)
        log(f"[test-llm] 标题: {title}")
        log(f"[test-llm] 正文字符数: {len(body)}")
        return 0

    now = datetime.now(BJ)
    date_key = now.strftime("%Y-%m-%d")
    weekday_cn = WEEKDAY_CN[now.weekday()]
    path = ARTICLES_DIR / f"{date_key}.md"

    if path.exists():
        log(f"今日文章已存在: {path.name}，跳过生成")
        raw = path.read_text(encoding="utf-8")
    else:
        category = CATEGORIES[now.toordinal() % len(CATEGORIES)]
        user = (
            f"今天是 {date_key}（星期{weekday_cn}）。\n"
            f"今天的领域：{category}\n\n"
            "请写今天的这篇文章。"
        )
        log(f"生成文章 {date_key} | 方向: {category}")
        raw = generate_article(SYSTEM_PROMPT, user)
        save_article(date_key, raw)
        log(f"已保存: {path.name}")

    title, body_md = parse_article(raw)
    log(f"标题: {title}")
    rebuild_index()
    send_email(title, date_key, md_to_html(body_md))
    return 0


if __name__ == "__main__":
    test_mode = "--test-llm" in sys.argv
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        log(f"失败: {exc}")
        if not test_mode:
            send_failure_notice(exc)
        sys.exit(1)
