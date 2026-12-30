#!/usr/bin/env python3
"""Send the latest Horizon daily digest to Telegram with clickable titles and safe chunking."""

from __future__ import annotations

import glob
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

PAGES_BASE = "https://infinitalarosa.github.io/Horizon"
MAX_VISIBLE_CHARS = 3500
MAX_RAW_CHARS = 10000


def parse_heading(raw_h3: str) -> tuple[str, str, str]:
    m = re.match(r"^\[(.+?)\]\((https?://[^)]+)\)(.*)$", raw_h3)
    if m:
        title = m.group(1).strip()
        url = m.group(2).strip()
        tail = m.group(3).strip()
    else:
        title = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", raw_h3).strip()
        url = ""
        tail = ""
    sm = re.search(r"(\d+(?:\.\d+)?)/10", tail or title)
    score = sm.group(1) if sm else ""
    title = re.sub(r"\s*(?:⭐|⭐️)?\s*\d+(?:\.\d+)?/10\s*$", "", title).strip()
    title = re.sub(r"\\([\\`*_{}\[\]()<>#!|])", r"\1", title)
    return title, url, score


def visible_len(html_str: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", html_str)))


def parse_summary_markdown(md_text: str) -> list[dict]:
    sections: list[dict] = []
    cur: dict | None = None
    for raw in md_text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            sec = line[3:].strip()
            if "每日精简雷达" in sec:
                continue
            cur = {"name": sec, "items": []}
            sections.append(cur)
        elif line.startswith("### "):
            title, url, score = parse_heading(line[4:].strip())
            if not title:
                continue
            if cur is None:
                cur = {"name": "精选资讯", "items": []}
                sections.append(cur)
            cur["items"].append((title, url, score))
    return sections


def build_chunks(sections: list[dict], date_label: str) -> tuple[int, list[str]]:
    total = sum(len(s["items"]) for s in sections)
    header_lines = [
        f"<b>INFINITALAROSA 每日早报（{html.escape(date_label)} · {total} 条）</b>",
        "来源：Horizon AI 硬件与科技雷达（50 条均衡精选）",
        "",
    ]

    entry_lines: list[str] = []
    idx = 1
    for sec in sections:
        if not sec["items"]:
            continue
        entry_lines.append(f"<b>【{html.escape(sec['name'])}】</b>")
        for title, url, score in sec["items"]:
            esc_title = html.escape(title)
            score_tag = f" ({score})" if score else ""
            if url:
                esc_url = html.escape(url, quote=True)
                entry_lines.append(f'{idx}. <a href="{esc_url}">{esc_title}</a>{score_tag}')
            else:
                entry_lines.append(f"{idx}. {esc_title}{score_tag}")
            idx += 1
        entry_lines.append("")

    chunks: list[str] = []
    cur_lines = list(header_lines)
    for ln in entry_lines:
        candidate = "\n".join(cur_lines + [ln]).strip()
        if cur_lines and (visible_len(candidate) > MAX_VISIBLE_CHARS or len(candidate) > MAX_RAW_CHARS):
            chunks.append("\n".join(cur_lines).strip())
            cur_lines = [ln] if ln else []
        else:
            cur_lines.append(ln)

    if any(x.strip() for x in cur_lines):
        chunks.append("\n".join(cur_lines).strip())
    if not chunks:
        chunks = ["\n".join(header_lines).strip()]

    if len(chunks) > 1:
        for i in range(1, len(chunks)):
            chunks[i] = f"<b>INFINITALAROSA 每日早报（续 {i + 1}/{len(chunks)}）</b>\n\n" + chunks[i]

    return total, chunks


def main() -> int:
    token = (os.getenv("TG_TOKEN") or "").strip()
    chat_id = (os.getenv("TG_CHAT_ID") or "").strip()
    if not token or not chat_id:
        print(
            "[telegram] ERROR: INFINITALAROSA_TG_BOT_TOKEN or INFINITALAROSA_TG_CHAT_ID is empty.",
            file=sys.stderr,
        )
        return 1

    wait_sec = int(os.getenv("TG_PAGES_WAIT_SEC", "30"))
    if wait_sec > 0:
        time.sleep(wait_sec)

    files = sorted(glob.glob("docs/_posts/*-summary-zh.md"))
    sections: list[dict] = []
    if files:
        latest = files[-1]
        base = os.path.basename(latest)
        dm = re.match(r"^(\d{4})-(\d{2})-(\d{2})-summary-zh\.md$", base)
        if dm:
            yyyy, mm, dd = dm.groups()
            page_url = f"{PAGES_BASE}/{yyyy}/{mm}/{dd}/summary-zh.html"
            date_label = f"{yyyy}-{mm}-{dd}"
        else:
            page_url = f"{PAGES_BASE}/"
            date_label = os.getenv("DATE", "")
        with open(latest, "r", encoding="utf-8") as f:
            sections = parse_summary_markdown(f.read())
    else:
        page_url = f"{PAGES_BASE}/"
        date_label = os.getenv("DATE", "")

    total, chunks = build_chunks(sections, date_label)
    if total == 0:
        print("[telegram] WARNING: 0 parsed items in latest summary; sending fallback link.")

    keyboard = {
        "inline_keyboard": [[
            {"text": f"打开今日完整深度日报 ({total} 条)", "url": page_url},
            {"text": "日报首页", "url": f"{PAGES_BASE}/"},
        ]]
    }

    for i, chunk_text in enumerate(chunks):
        body: dict = {
            "chat_id": chat_id,
            "text": chunk_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if i == len(chunks) - 1:
            body["reply_markup"] = keyboard

        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
                print(
                    f"[telegram] Chunk {i + 1}/{len(chunks)} sent: HTTP {resp.status} "
                    f"(vis={visible_len(chunk_text)}, raw={len(chunk_text)}) -> {page_url}"
                )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            print(
                f"[telegram] HTTP {exc.code} on chunk {i + 1}/{len(chunks)}: {err_body}",
                file=sys.stderr,
            )
            return 1
        if i < len(chunks) - 1:
            time.sleep(1)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
