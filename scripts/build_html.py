#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 llvm-mlir-study/ 下的 19 篇 markdown 打成一个自包含的单文件 HTML 书。"""
import json, os, re, html as htmlmod
from pathlib import Path
from datetime import datetime
from markdown_it import MarkdownIt

STAMP = datetime.now().strftime("%Y-%m-%d %H:%M")
ROOT = str(Path(__file__).resolve().parent.parent / "study")
MERMAID = str(Path(__file__).resolve().parent / "vendor" / "mermaid-11.4.1.min.js")
OUT = str(Path(__file__).resolve().parent.parent / "dist" / "llvm-mlir-study.html")

# 自动发现：README + llvm/NN-*.md + mlir/NN-*.md，按编号排序
DOCS = [("readme", "README.md", "指南", "", "总览与阅读路线")]
for group, disp in (("llvm", "LLVM"), ("mlir", "MLIR")):
    d = os.path.join(ROOT, group)
    if not os.path.isdir(d):
        continue
    files = sorted(f for f in os.listdir(d) if f.endswith(".md") and f[:2].isdigit())
    for f in files:
        num = f[:2]
        title = f[3:-3] if f[3] == "-" else f[:-3]
        DOCS.append((group + "-" + num, group + "/" + f, disp, num, title))

BASE2ID = {os.path.basename(path): did for did, path, *_ in DOCS}

md = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": False})
md.enable(["table", "strikethrough"])

TAG = re.compile(r"<[^>]+>")


def slug(text, used):
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text).strip("-").lower() or "sec"
    n, base = 1, s
    while s in used:
        n += 1
        s = f"{base}-{n}"
    used.add(s)
    return s


def rewrite_links(tokens, doc_id):
    for t in tokens:
        if t.type in ("link_open",):
            href = t.attrGet("href") or ""
            if href.startswith("http") or href.startswith("mailto:"):
                t.attrSet("target", "_blank")
                t.attrSet("rel", "noopener")
                continue
            m = re.match(r"^(?:\.\./)?([\w\-]+(?:/[\w\-.]+)*\.md)(#.*)?$", href)
            if m:
                path, frag = m.group(1), (m.group(2) or "")
                did = FILE2ID.get(path) or BASE2ID.get(os.path.basename(path))
                if did:
                    t.attrSet("href", f"#/{did}" + (frag if did == doc_id else ""))
                    continue
            if href.startswith("#"):
                continue
            if href.endswith(".md"):
                t.attrSet("href", "#")


def build_doc(doc_id, path, group, num, title):
    src = open(os.path.join(ROOT, path), encoding="utf-8-sig").read().lstrip("\ufeff")
    tokens = md.parse(src)
    rewrite_links(tokens, doc_id)
    used, headings, sections = set(), [], []

    # 给 h2/h3 抽 id，并顺带切出（供搜索用的）段落文本
    cur = None
    buf = []
    for i, t in enumerate(tokens):
        if t.type in ("heading_open",) and t.tag in ("h2", "h3", "h4"):
            inline = tokens[i + 1]
            text = htmlmod.unescape(TAG.sub("", md.renderer.render([inline], md.options, {}))).strip()
            if cur:
                sections.append({**cur, "text": " ".join(buf)[:6000]})
            sid = slug(text, used)
            t.attrSet("id", sid)
            if t.tag in ("h2", "h3"):
                headings.append({"id": sid, "text": text, "level": 2 if t.tag == "h2" else 3})
            cur = {"h": text, "id": sid}
            buf = []
        elif t.type == "inline" and cur is not None:
            buf.append(htmlmod.unescape(TAG.sub("", md.renderer.render([t], md.options, {}))))
    if cur:
        sections.append({**cur, "text": " ".join(buf)[:6000]})


    body = md.renderer.render(tokens, md.options, {})
    # 每篇自己的 H1 保留作为页面标题；开头的 "NN " 抽成章号徽标（longform 式）
    if num:
        def _h1(m):
            inner = re.sub(r"^\s*" + re.escape(num) + r"\s*[·.。、]?\s*", "", m.group(1))
            return ('<h1><span class="ch-num">' + num + '</span>'
                    '<span class="ch-title">' + inner + "</span></h1>")
        body = re.sub(r"<h1>(.*?)</h1>", _h1, body, count=1, flags=re.S)

    # mermaid 源码先抽出来（renderer 已把 < 转义成 &lt;）
    mermaids = []

    def take(m):
        raw = escape_mermaid(htmlmod.unescape(m.group(1)))
        idx = len(mermaids)
        mermaids.append(raw)
        return f'<div class="mermaid" data-i="{idx}"></div>'

    body = re.sub(r'<pre><code class="language-mermaid">(.*?)</code></pre>',
                  take, body, flags=re.S)
    body = body.replace("<table>", '<div class="tbl"><table>').replace("</table>", "</table></div>")
    body = re.sub(r'<pre><code class="language-([\w+-]+)">', r'<pre data-lang="\1"><code>', body)
    body = body.replace("<pre><code>", '<pre data-lang="text"><code>')

    return {
        "id": doc_id, "group": group, "num": num, "title": title,
        "html": body, "headings": headings, "mermaids": mermaids,
        "sections": [{"doc": doc_id, "id": s["id"], "h": s["h"], "t": s["text"]} for s in sections],
    }


SAFE_TAG = r"(?:br|b|i|code|span|strong|em|div|p|u|s|sup|sub)"


def esc_label(s):
    """标签文本里把裸 < > 转成实体，保留 <br/> <b> 等安全标签。"""
    safe = []

    def keep(m):
        safe.append(m.group(0))
        return "\x00%d\x00" % (len(safe) - 1)

    s2 = re.sub(r"</?" + SAFE_TAG + r"\s*/?>", keep, s)
    s2 = s2.replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"\x00(\d+)\x00", lambda m: safe[int(m.group(1))], s2)


def escape_mermaid(src):
    """flowchart/graph 里裸 < > 会被 htmlLabels 吃掉，转实体；其他图类型原样返回。"""
    head = ""
    for line in src.splitlines():
        if line.strip():
            head = line.strip()
            break
    if not re.match(r"(flowchart|graph)\b", head):
        return src

    def fix_quoted(m):
        return '"' + esc_label(m.group(1)) + '"'

    def fix_bracket(m):
        inner = m.group(2)
        if '"' in inner:
            return m.group(0)
        return m.group(1) + esc_label(inner) + m.group(3)

    out = []
    for line in src.splitlines():
        line = re.sub(r'"([^"\n]*)"', fix_quoted, line)
        line = re.sub(r"(\[)([^\[\]\"\n]*)(\])", fix_bracket, line)
        line = re.sub(r"(\{)([^\{\}\"\n]*)(\})", fix_bracket, line)
        out.append(line)
    return "\n".join(out)


docs = [build_doc(*d) for d in DOCS]
index = [s for d in docs for s in d["sections"]]
mermaid_js = open(MERMAID, encoding="utf-8").read()

DATA = json.dumps({"docs": docs, "index": index}, ensure_ascii=False, separators=(",", ":"))
total_lines = sum(open(os.path.join(ROOT, d[1]), encoding="utf-8").read().count("\n") + 1 for d in DOCS)
n_mermaid = sum(len(d["mermaids"]) for d in docs)

SKIN = r"""
/* ============ longform 皮肤：纸感、衬线正文、无衬线标题、青色主调 ============ */
:root{
  --paper:#f6f2e8; --paper2:#fffdf7; --card:#ffffff;
  --bg:#f6f2e8; --bg2:#fffdf7; --ink:#1d2025; --ink2:#4b5158; --ink3:#6f675b;
  --rule:#e4ddcf; --rule2:#efe9dc; --accent:#0e7490; --accent2:#b45309;
  --accent-soft:#e6f4f7; --warn-soft:#fdf6e7; --mark:#fbe8bd; --sidebar:#f2eee2;
  --code-block:#111820; --code-block-ink:#dce6f0;
  --shadow:0 1px 2px rgba(40,35,25,.05),0 8px 24px -12px rgba(40,35,25,.18);
  --serif:"Noto Serif SC","Source Han Serif SC","Songti SC",SimSun,"Times New Roman",serif;
  --sans:"Inter","Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
  --mono:"JetBrains Mono","Cascadia Code","SFMono-Regular",Consolas,monospace;
}
[data-theme="dark"]{
  --bg:#14161a; --bg2:#1a1d22; --card:#1d2127; --sidebar:#171a20;
  --ink:#e9e5dc; --ink2:#b8b3a9; --ink3:#8d887f;
  --rule:#2c3138; --rule2:#242830; --accent:#3fb6c9; --accent2:#e0a458;
  --accent-soft:#12262b; --warn-soft:#251f14; --mark:#3a2f12; --paper2:#22262d;
  --code-block:#0d1116; --code-block-ink:#e3ebf3;
  --shadow:0 1px 2px rgba(0,0,0,.45),0 12px 30px -16px rgba(0,0,0,.7);
}
body{
  font:17px/1.86 var(--serif);
  background-color:var(--bg);
  background-image:radial-gradient(color-mix(in srgb,var(--ink3) 22%,transparent) 1px,transparent 1px);
  background-size:22px 22px; background-attachment:fixed;
}
/* 顶栏 */
#top{height:58px;background:color-mix(in srgb,var(--bg) 82%,transparent);
  border-bottom:1px solid var(--rule2);font-family:var(--sans)}
#top .brand{font:800 15px/1 var(--sans);letter-spacing:-.01em}
#top .sub{font-family:var(--sans);font-size:12px;letter-spacing:.02em}
#q{border-radius:11px;background:var(--paper2);border-color:var(--rule);font-family:var(--sans);font-size:13.5px}
.btn{border-radius:999px;background:var(--paper2);font-family:var(--sans);font-size:12.5px}
/* 侧栏（横向基准：品牌 / 目录标题 / 目录项 左缘统一 24px） */
#side{top:58px;width:288px;background:var(--bg);border-right:1px solid var(--rule2);
  font-family:var(--sans);padding:20px 10px 60px 24px}
@media (min-width:1041px){ #main{margin:58px 40px 0 288px;padding-left:34px} }
@media (max-width:1040px){ #main{margin:58px 0 0 0;padding-left:0} }
#side .grp{font-size:10.5px;letter-spacing:.2em;color:var(--ink3);margin-left:0}
#side a.doc{border-radius:8px;font-size:13px;padding:6px 8px 6px 0}
#side a.doc:hover{background:var(--accent-soft);color:var(--accent)}
#side a.doc.on{background:var(--accent-soft);color:var(--accent)}
#side a.doc.on b{color:var(--accent)}
#side .toc{border-left:0;margin-left:0}
#side .toc a{border-radius:6px;font-size:12.5px}
#side .toc a:hover{background:var(--accent-soft);color:var(--accent)}
/* 正文（左缘 = 目录栏宽 + 栏间距 34px；右缘 = 视口 − 40px） */
article{max-width:none;margin:0;padding:40px 0 90px}
article .kicker{display:inline-flex;align-items:center;gap:10px;margin-bottom:16px;
  font:600 11.5px/1 var(--sans);letter-spacing:.2em;text-transform:uppercase;color:var(--accent)}
article .kicker::before{content:"";width:34px;height:1px;background:var(--accent)}
article h1{font-family:var(--sans);font-size:clamp(30px,3.3vw,40px);font-weight:800;
  letter-spacing:-.024em;line-height:1.2;margin:0 0 26px;padding-bottom:18px;
  border-bottom:1px solid var(--rule2);display:flex;align-items:baseline;gap:14px;flex-wrap:wrap}
article h1 .ch-num{flex-shrink:0;font:700 13px/1 var(--mono);letter-spacing:.08em;
  color:var(--accent);background:var(--accent-soft);border:1px solid color-mix(in srgb,var(--accent) 28%,transparent);
  border-radius:8px;padding:6px 10px;transform:translateY(-.28em)}
article h1 .ch-title{flex:1;min-width:0}
article h2{font-family:var(--sans);font-size:clamp(20px,1.6vw,23px);font-weight:740;
  letter-spacing:-.008em;line-height:1.45;margin:56px 0 14px;padding-top:22px;
  border-top:1px solid var(--rule2)}
article h2::before{content:"";position:absolute;left:-17px;top:34px;width:7px;height:7px;
  background:var(--accent2);border-radius:2px;transform:rotate(45deg);opacity:.9}
article h3{font-family:var(--sans);font-size:17.5px;font-weight:700;margin:34px 0 10px;letter-spacing:-.004em}
article h4{font-family:var(--sans);font-size:14.5px;font-weight:600;letter-spacing:.01em;margin:24px 0 8px;color:var(--ink3)}
article p{margin:0 0 1.12em;text-align:justify;text-justify:inter-ideograph}
article li{margin:.3em 0}
article li::marker{color:var(--accent);font-family:var(--sans);font-weight:600}
article a{border-bottom:1px solid color-mix(in srgb,var(--accent) 40%,transparent)}
article a:hover{border-bottom-color:var(--accent)}
article blockquote{margin:1.7em 0;padding:16px 22px;background:var(--warn-soft);
  border-left:3px solid var(--accent2);border-radius:0 10px 10px 0;color:var(--ink2);font-size:16.5px}
article blockquote p{margin:0;text-align:left}
article hr{border-top:1px solid var(--rule2);margin:40px 0}
/* 复现包折叠块（<details>） */
article details{margin:1.2em 0;border:1px solid var(--rule2);border-radius:10px;overflow:hidden}
article details summary{cursor:pointer;padding:9px 14px;font-family:var(--mono);font-size:13px;color:var(--ink2);list-style:none}
article details summary::-webkit-details-marker{display:none}
article details summary::before{content:"▸ ";color:var(--accent)}
article details[open] summary::before{content:"▾ "}
article details[open] summary{border-bottom:1px solid var(--rule2)}
article details pre{margin:0;border-radius:0;border:0}
/* 行内码 / 代码块 */
article code{font-family:var(--mono);font-size:.855em;background:var(--accent-soft);color:var(--accent);
  padding:.1em .36em;border-radius:4px;border:1px solid color-mix(in srgb,var(--accent) 14%,transparent)}
[data-theme="dark"] article code{color:#7fd4e2}
article pre{margin:1.6em 0;padding:40px 18px 16px;border-radius:12px;
  background:var(--code-block);border:1px solid rgba(255,255,255,.07);box-shadow:var(--shadow)}
article pre code{font-family:var(--mono);font-size:13px;line-height:1.5;color:var(--code-block-ink);
  background:none;border:0;padding:0}
article pre[data-lang]::after{top:13px;left:18px;right:auto;font:600 10.5px/1 var(--sans);
  letter-spacing:.14em;color:#7c8b9a;opacity:1}
article pre .copy{top:10px;right:12px;border-radius:6px;background:rgba(255,255,255,.05);
  border:1px solid rgba(255,255,255,.16);color:#9fb0bf;font:600 11px/1 var(--sans);padding:4px 9px}
article pre:hover .copy{opacity:1}
article pre .copy:hover{color:#fff;border-color:rgba(255,255,255,.42)}
/* 表格 */
.tbl{margin:1.7em 0;border:1px solid var(--rule);border-radius:13px;background:var(--card);
  box-shadow:var(--shadow);overflow:auto}
article table{font-family:var(--sans);font-size:13.8px;line-height:1.62}
article th{background:var(--paper2);color:var(--ink);font-size:12.8px;letter-spacing:.01em;font-weight:700;
  border-bottom:1px solid var(--rule);padding:11px 14px}
article td{padding:10px 14px;border-bottom:1px solid var(--rule2);color:var(--ink2)}
article tbody tr:last-child td{border-bottom:0}
article tbody tr:hover td{background:var(--accent-soft)}
/* 架构图 / 翻页 / 搜索 */
.mermaid{margin:1.9em 0;padding:18px 16px;border:1px solid var(--rule);border-radius:16px;
  background:var(--card);box-shadow:var(--shadow)}
.mermaid svg{max-width:100%;height:auto;display:block;margin:0 auto}
.mermaid.bad{box-shadow:none;background:var(--warn-soft);border-color:var(--accent2)}
#pager{gap:14px;border-top:1px solid var(--rule2);padding-top:26px;margin-top:60px;font-family:var(--sans)}
#pager a{border-radius:12px;padding:14px 16px;background:var(--card);box-shadow:var(--shadow);
  border:1px solid var(--rule);font-size:14px;font-weight:600;color:var(--ink)}
#pager a:hover{border-color:var(--accent);box-shadow:0 8px 22px -14px rgba(14,116,144,.5)}
#pager a span{font-size:10.5px;letter-spacing:.14em;color:var(--ink3)}
#hits{border-radius:14px;background:var(--card);box-shadow:var(--shadow);padding:8px;font-family:var(--sans)}
#hits .hit{border-radius:9px}
#hits .hit:hover,#hits .hit.sel{background:var(--accent-soft)}
#hits .hit b{font-size:13.5px}
mark{background:var(--mark);border-radius:3px;padding:0 2px}
footer{max-width:none;font-family:var(--sans);font-size:12px;color:var(--ink3);letter-spacing:.01em;padding:0 0 60px}
#bar{height:3px;background:linear-gradient(90deg,var(--accent),#5eb3c4)}
@media (max-width:1040px){ article{padding:34px 20px 80px} }
@media (max-width:640px){
  article{padding:26px 20px 70px}
  article h1{display:block;font-size:26px;line-height:1.3}
  article h1 .ch-num{display:inline-block;transform:none;margin:0 10px 10px 0;padding:4px 8px;font-size:12px}
  article h2{font-size:21px}
  article h2::before{left:-12px}
  article pre{padding:36px 14px 14px}
}
@media print{
  body{background:#fff;background-image:none}
  article pre{background:#f5f3ee;color:#1d2025;border:1px solid #ddd;box-shadow:none}
  article pre code,#pre code{color:#1d2025}
  article pre[data-lang]::after{color:#888}
  .mermaid,.tbl,#pager a{box-shadow:none}
}
/* 封面摘要段（对应 longform 的 --lede） */
article .lede{
  font-size:17.5px;line-height:1.9;color:var(--ink2);margin:0 0 26px;max-width:76ch;
}
article h1 + .lede{margin-top:-6px}
"""

HTML = f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8"/>
<meta name="dsh-build" content="{STAMP}"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>LLVM / MLIR 源码学习手册 · 23.1.7</title>
<style>
:root{{
  --bg:#fbfaf7; --bg2:#ffffff; --ink:#22201d; --ink2:#5b564d; --ink3:#8b8478;
  --rule:#e7e2d8; --rule2:#f1ede5; --accent:#0b6b62; --accent2:#0e857a;
  --mark:#fff3c4; --code-bg:#f6f3ec; --code-ink:#2f2b25; --shadow:0 1px 2px rgba(30,25,15,.06),0 8px 24px rgba(30,25,15,.06);
  --ok:#1f7a4d; --warn:#9a5b00; --sidebar:#f5f2ea;
}}
[data-theme="dark"]{{
  --bg:#12141a; --bg2:#171a21; --ink:#dcd6ca; --ink2:#a8a294; --ink3:#7b7568;
  --rule:#282c35; --rule2:#20242c; --accent:#4fd1c5; --accent2:#7ee0d6;
  --mark:#3f2f00; --code-bg:#1b1f27; --code-ink:#d8d2c6; --shadow:0 1px 2px rgba(0,0,0,.4),0 8px 24px rgba(0,0,0,.35);
  --ok:#5cc98b; --warn:#e0a54a; --sidebar:#151821;
}}
*{{box-sizing:border-box}}
script,style,noscript{{display:none!important}}
html,body{{margin:0;padding:0;overflow-x:hidden}}
body{{
  background:var(--bg); color:var(--ink); -webkit-font-smoothing:antialiased;
  font:16px/1.78 "Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
  font-feature-settings:"liga" 1;
}}
a{{color:var(--accent);text-decoration:none;border-bottom:1px solid transparent}}
a:hover{{border-bottom-color:var(--accent)}}
#top{{
  position:fixed;top:0;left:0;right:0;height:56px;z-index:40;display:flex;align-items:center;gap:14px;
  padding:0 40px 0 24px;background:color-mix(in srgb,var(--bg) 86%,transparent);
  backdrop-filter:blur(10px);border-bottom:1px solid var(--rule);
}}
#bar{{position:fixed;top:0;left:0;height:2px;background:linear-gradient(90deg,var(--accent),var(--accent2));z-index:50;width:0%}}
#top .brand{{font-weight:650;letter-spacing:.02em;white-space:nowrap}}
#top .brand em{{font-style:normal;color:var(--accent)}}
#top .sub{{color:var(--ink3);font-size:12.5px;white-space:nowrap}}
#q{{
  flex:1;max-width:520px;margin-left:auto;height:34px;padding:0 12px;border-radius:9px;
  border:1px solid var(--rule);background:var(--bg2);color:var(--ink);font:inherit;font-size:14px;outline:none;
}}
#q:focus{{border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 16%,transparent)}}
.btn{{
  height:34px;padding:0 11px;border-radius:9px;border:1px solid var(--rule);background:var(--bg2);
  color:var(--ink2);font:inherit;font-size:13px;cursor:pointer;white-space:nowrap
}}
.btn:hover{{color:var(--ink);border-color:var(--accent)}}
#side{{
  position:fixed;top:56px;bottom:0;left:0;width:288px;overflow:auto;padding:16px 10px 60px 24px;
  background:var(--sidebar);border-right:1px solid var(--rule);z-index:30;
}}
#side .grp{{font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--ink3);margin:18px 0 6px}}
#side .grp:first-child{{margin-top:4px}}
#side a.doc{{
  display:flex;gap:9px;align-items:baseline;padding:6px 8px 6px 0;border-radius:8px;color:var(--ink2);
  font-size:13.5px;line-height:1.45;border:0
}}
#side a.doc b{{font:600 11px/1 ui-monospace,SFMono-Regular,Consolas,monospace;color:var(--ink3);min-width:16px}}
#side a.doc:hover{{background:var(--rule2);color:var(--ink)}}
#side a.doc.on{{background:color-mix(in srgb,var(--accent) 12%,transparent);color:var(--ink);font-weight:600}}
#side a.doc.on b{{color:var(--accent)}}
#side .toc{{margin:2px 0 6px 0;border-left:0;padding-left:0}}
#side .toc a{{display:block;padding:3px 8px 3px 0;font-size:12.5px;color:var(--ink3);border:0;border-radius:6px;line-height:1.5}}
#side .toc a:hover{{color:var(--ink);background:var(--rule2)}}
#side .toc a.h3{{padding-left:14px;font-size:12px}}
#main{{margin:56px 40px 0 288px;padding-left:34px}}
article{{max-width:none;margin:0;padding:40px 0 90px}}
article h1,article h2,article h3,article h4{{
  font-family:"Iowan Old Style","Palatino Linotype",Georgia,"Songti SC","Microsoft YaHei",serif;
  line-height:1.35;letter-spacing:.01em;scroll-margin-top:76px
}}
article h1{{font-size:34px;margin:0 0 6px}}
article h2{{
  font-size:25px;margin:52px 0 14px;padding-top:22px;border-top:1px solid var(--rule);
  position:relative
}}
article h2::before{{
  content:"";position:absolute;left:-18px;top:26px;width:4px;height:20px;border-radius:2px;
  background:linear-gradient(var(--accent),var(--accent2))
}}
article h3{{font-size:19px;margin:34px 0 10px;color:var(--ink)}}
article h4{{font-size:16px;margin:24px 0 8px;color:var(--ink2)}}
article p{{margin:12px 0}}
article ul,article ol{{margin:12px 0;padding-left:24px}}
article li{{margin:5px 0}}
article li::marker{{color:var(--ink3)}}
article blockquote{{
  margin:16px 0;padding:10px 16px;border-left:3px solid var(--accent);
  background:color-mix(in srgb,var(--accent) 6%,transparent);border-radius:0 8px 8px 0;color:var(--ink2)
}}
article blockquote p{{margin:4px 0}}
article code{{
  font:13.5px/1.5 ui-monospace,SFMono-Regular,"Cascadia Code",Consolas,monospace;
  background:var(--code-bg);padding:.12em .38em;border-radius:5px;border:1px solid var(--rule2);color:var(--code-ink)
}}
article pre{{
  position:relative;margin:16px 0;padding:14px 16px;overflow:auto;border-radius:10px;
  background:var(--code-bg);border:1px solid var(--rule);line-height:1.62
}}
article pre code{{background:none;border:0;padding:0;font-size:13px;color:var(--code-ink);white-space:pre}}
article pre[data-lang]::after{{
  content:attr(data-lang);position:absolute;top:6px;right:10px;font:600 10.5px/1 ui-monospace,monospace;
  letter-spacing:.08em;text-transform:uppercase;color:var(--ink3);opacity:.75;pointer-events:none
}}
article pre .copy{{
  position:absolute;top:6px;right:8px;opacity:0;transition:.15s;font:600 11px/1 system-ui;
  padding:4px 7px;border-radius:6px;border:1px solid var(--rule);background:var(--bg2);color:var(--ink2);cursor:pointer
}}
article pre:hover .copy{{opacity:1}}
.tbl{{overflow:auto;margin:18px 0;border:1px solid var(--rule);border-radius:10px;background:var(--bg2)}}
article table{{border-collapse:collapse;width:100%;font-size:13.6px}}
article th,article td{{padding:8px 12px;text-align:left;vertical-align:top;border-bottom:1px solid var(--rule2)}}
article th{{background:color-mix(in srgb,var(--accent) 7%,transparent);font-weight:650;white-space:nowrap;color:var(--ink)}}
article tr:last-child td{{border-bottom:0}}
article tbody tr:hover{{background:color-mix(in srgb,var(--accent) 4%,transparent)}}
article hr{{border:0;border-top:1px solid var(--rule);margin:34px 0}}
article img{{max-width:100%}}
.mermaid{{
  margin:20px 0;padding:14px;border:1px solid var(--rule);border-radius:12px;background:var(--bg2);
  text-align:center;overflow:auto
}}
.mermaid svg{{max-width:100%;height:auto}}
.mermaid.bad{{text-align:left;color:var(--warn);font-size:13px}}
.mermaid.bad pre{{margin:8px 0 0}}
#pager{{display:flex;gap:12px;margin-top:56px;padding-top:20px;border-top:1px solid var(--rule)}}
#pager a{{
  flex:1;padding:12px 14px;border:1px solid var(--rule);border-radius:10px;background:var(--bg2);
  color:var(--ink2);font-size:13px;border-bottom:1px solid var(--rule);line-height:1.5
}}
#pager a:hover{{border-color:var(--accent);color:var(--ink)}}
#pager a span{{display:block;font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--ink3);margin-bottom:3px}}
#pager a.next{{text-align:right}}
#pager a.off{{visibility:hidden}}
#hits{{
  position:fixed;top:56px;left:50%;transform:translateX(-50%);width:min(680px,92vw);max-height:70vh;overflow:auto;
  background:var(--bg2);border:1px solid var(--rule);border-radius:12px;box-shadow:var(--shadow);
  z-index:60;padding:8px;display:none
}}
#hits.on{{display:block}}
#hits .hit{{display:block;padding:10px 12px;border-radius:9px;color:var(--ink2);border:0;font-size:13.5px}}
#hits .hit:hover,#hits .hit.sel{{background:var(--rule2)}}
#hits .hit b{{display:block;color:var(--ink);font-size:13.8px;margin-bottom:2px}}
#hits .hit i{{font-style:normal;color:var(--ink3);font-size:12px}}
#hits .hit em{{background:var(--mark);color:inherit;font-style:normal;border-radius:3px;padding:0 2px}}
#hits .none{{padding:14px;color:var(--ink3);font-size:13px}}
mark{{background:var(--mark);color:inherit;border-radius:3px;padding:0 2px}}
footer{{max-width:none;margin:0;padding:0 0 60px;color:var(--ink3);font-size:12.5px}}
#stat{{color:var(--ink3);font-size:12px;white-space:nowrap}}
@media (max-width:1040px){{
  #side{{transform:translateX(-100%);transition:.22s;box-shadow:var(--shadow)}}
  body.nav #side{{transform:none}}
  #main{{margin:56px 0 0 0;padding-left:0}}
  article{{padding:26px 20px 70px}}
  #top .sub{{display:none}}
}}
@media (max-width:640px){{
  #top{{gap:8px;padding:0 12px}}
  #top .brand{{font-size:14px}}
  #q{{min-width:0;padding:0 10px;font-size:13px}}
  .btn{{padding:0 9px}}
  article{{padding:22px 20px 64px}}
  article h1{{font-size:26px}}
  article h2{{font-size:22px}}
  footer{{padding:0 16px 40px}}
}}
@media print{{
  #top,#side,#bar,#pager,#hits,article pre .copy{{display:none!important}}
  #main{{margin:0}} article{{max-width:none;padding:0}}
  .mermaid{{break-inside:avoid}} article h2{{break-after:avoid}}
}}
{SKIN}
</style>
</head>
<body>
<div id="bar"></div>
<header id="top">
  <div class="brand">LLVM <em>/</em> MLIR 源码学习手册</div>
  <div class="sub">23.1.7dev · {len(docs)} 篇 · {total_lines} 行 · {n_mermaid} 张架构图</div>
  <input id="q" placeholder="搜索全文（按 / 聚焦，↑↓ 选择，Enter 跳转）" autocomplete="off" spellcheck="false"/>
  <span id="stat"></span>
  <button class="btn" id="navbtn" title="目录">目录</button>
  <button class="btn" id="themebtn" title="切换深浅色">◐</button>
</header>

<nav id="side"></nav>
<main id="main"><article id="doc"></article>
  <div id="pager"></div>
  <footer>源码基线：<b>LLVM 23.1.7dev</b>（/home/admin/llvm）· 所有 <code>文件:行号</code> 均按此版本核对 · 本页为单文件离线版，双击即可用。 · 构建：{STAMP}</footer>
</main>
<div id="hits"></div>

<script src="https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.min.js"></script>
<script id="mermaid-local" type="text/plain">{mermaid_js}</script>
<script>
const DATA = {DATA};
</script>
<script>
(function () {{
  "use strict";
  // ---------- 内置 mermaid（离线优先） ----------
  if (!window.mermaid) {{
    var s = document.createElement("script");
    s.textContent = document.getElementById("mermaid-local").textContent;
    document.body.appendChild(s);
  }}
  var docs = DATA.docs;
  var byId = {{}};
  docs.forEach(function (d, i) {{ d.i = i; byId[d.id] = d; }});

  // ---------- 自检模式：#/__audit 逐个渲染全部架构图 ----------
  if (location.hash.indexOf("__audit") >= 0) {{
    document.title = "audit-start";
    var res = [];
    try {{ mermaid.initialize(mermaidTheme()); }} catch (e) {{ res.push("INIT-FAIL " + e.message); }}
    var chain = Promise.resolve();
    var bad = function (tag, e) {{ res.push("FAIL " + tag + " :: " + String((e && (e.str || e.message)) || e).slice(0, 220)); }};
    docs.forEach(function (d) {{
      d.mermaids.forEach(function (src, k) {{
        chain = chain.then(function () {{
          try {{
            return mermaid.render("au" + d.id.replace(/-/g, "_") + "_" + k, src).then(function () {{
              res.push("OK   " + d.id + " #" + k);
            }}).catch(function (e) {{ bad(d.id + " #" + k, e); }});
          }} catch (e) {{ bad(d.id + " #" + k + " (sync)", e); return null; }}
        }});
      }});
    }});
    chain.then(function () {{
      var pre = document.createElement("pre");
      pre.id = "audit";
      pre.textContent = "AUDIT-BEGIN\\n" + res.join("\\n") + "\\nAUDIT-END";
      document.body.appendChild(pre);
      document.title = "audit: " + res.filter(function (x) {{ return x.indexOf("FAIL") === 0; }}).length + " fail / " + res.length;
    }}, function (e) {{
      var pre = document.createElement("pre");
      pre.id = "audit";
      pre.textContent = "AUDIT-BEGIN\\nCHAIN-ERROR " + String(e) + "\\n" + res.join("\\n") + "\\nAUDIT-END";
      document.body.appendChild(pre);
      document.title = "audit-chain-error";
    }});
    return;
  }}

  // ---------- 侧栏 ----------
  var side = document.getElementById("side");
  var lastGroup = null, groupEl = null;
  docs.forEach(function (d) {{
    if (d.group !== lastGroup) {{
      lastGroup = d.group;
      groupEl = document.createElement("div");
      groupEl.className = "grp";
      groupEl.textContent = d.group === "readme" ? "开始" : d.group;
      side.appendChild(groupEl);
    }}
    var a = document.createElement("a");
    a.className = "doc"; a.href = "#/" + d.id; a.dataset.id = d.id;
    a.innerHTML = "<b>" + (d.num || "—") + "</b><span>" + d.title + "</span>";
    side.appendChild(a);
    var toc = document.createElement("div");
    toc.className = "toc"; toc.dataset.for = d.id; toc.style.display = "none";
    d.headings.forEach(function (h) {{
      if (h.level !== 2) return;
      var t = document.createElement("a");
      t.href = "#/" + d.id + "/" + h.id; t.textContent = h.text;
      toc.appendChild(t);
    }});
    side.appendChild(toc);
  }});

  // ---------- 渲染 ----------
  var docEl = document.getElementById("doc");
  var pager = document.getElementById("pager");
  var theme = localStorage.getItem("llvm-theme") || "light";
  var forcedTheme = new URLSearchParams(location.search).get("theme");
  if (forcedTheme === "dark" || forcedTheme === "light") theme = forcedTheme;
  document.documentElement.dataset.theme = theme;

  function mermaidTheme() {{
    var dark = document.documentElement.dataset.theme === "dark";
    return dark ? {{
      startOnLoad: false, theme: "base", securityLevel: "loose", fontFamily: "Inter, Segoe UI, PingFang SC, sans-serif",
      themeVariables: {{ background: "#14161a", primaryColor: "#1d2127", primaryTextColor: "#e9e5dc",
        primaryBorderColor: "#3fb6c9", lineColor: "#5b6673", secondaryColor: "#1a1d22",
        tertiaryColor: "#242830", noteBkgColor: "#251f14", noteTextColor: "#e9e5dc",
        edgeLabelBackground: "#14161a", fontSize: "13.5px" }},
      flowchart: {{ htmlLabels: false, curve: "basis", nodeSpacing: 34, rankSpacing: 44, wrappingWidth: 900 }},
      sequence: {{ useMaxWidth: true, actorBkg: "#1d2127", actorBorder: "#3fb6c9", actorTextColor: "#e9e5dc",
        signalColor: "#b8b3a9", signalTextColor: "#e9e5dc", labelBoxBkgColor: "#12262b" }}, gantt: {{ useMaxWidth: true }}
    }} : {{
      startOnLoad: false, theme: "base", securityLevel: "loose", fontFamily: "Inter, Segoe UI, PingFang SC, sans-serif",
      themeVariables: {{ background: "#f6f2e8", primaryColor: "#ffffff", primaryTextColor: "#1d2025",
        primaryBorderColor: "#0e7490", lineColor: "#8a8478", secondaryColor: "#fffdf7",
        tertiaryColor: "#efe9dc", noteBkgColor: "#fdf6e7", noteTextColor: "#1d2025",
        edgeLabelBackground: "#f6f2e8", fontSize: "13.5px" }},
      flowchart: {{ htmlLabels: false, curve: "basis", nodeSpacing: 34, rankSpacing: 44, wrappingWidth: 900 }},
      sequence: {{ useMaxWidth: true, actorBkg: "#ffffff", actorBorder: "#0e7490", actorTextColor: "#1d2025",
        signalColor: "#5b564d", signalTextColor: "#1d2025", labelBoxBkgColor: "#e6f4f7" }}, gantt: {{ useMaxWidth: true }}
    }};
  }}

  function renderMermaid(scope) {{
    if (!window.mermaid) return;
    var nodes = Array.prototype.slice.call(scope.querySelectorAll(".mermaid:not([data-done])"));
    if (!nodes.length) return;
    try {{ mermaid.initialize(mermaidTheme()); }} catch (e) {{ console.warn(e); }}
    var seq = Promise.resolve();
    nodes.forEach(function (n, k) {{
      n.dataset.done = "1";
      var src = current && current.mermaids[+n.dataset.i];
      if (!src) return;
      seq = seq.then(function () {{
        return mermaid.render("mm" + Date.now() + "_" + k, src).then(function (r) {{
          n.innerHTML = r.svg;
          n.setAttribute("data-svg", "1");
          if (r.bindFunctions) r.bindFunctions(n);
        }}).catch(function (e) {{ fail(n, src, e); }});
      }});
    }});
  }}
  function fail(box, src, e) {{
    box.classList.add("bad");
    var msg = (e && (e.str || e.message)) || "未知错误";
    box.innerHTML = "Mermaid 渲染失败：" + String(msg).slice(0, 300) +
      "<pre><code>" + src.replace(/</g, "&lt;") + "</code></pre>";
    console.warn("mermaid error", e);
  }}

  var current = null;

  function setActive(id) {{
    side.querySelectorAll("a.doc").forEach(function (a) {{
      var on = a.dataset.id === id;
      a.classList.toggle("on", on);
      var toc = side.querySelector('.toc[data-for="' + a.dataset.id + '"]');
      if (toc) toc.style.display = on ? "block" : "none";
    }});
  }}

  function show(id, anchor, opts) {{
    var d = byId[id] || docs[0];
    current = d;
    docEl.innerHTML = d.html;
    var kick = document.createElement("div");
    kick.className = "kicker";
    kick.textContent = d.id === "readme" ? "导读 · 怎么用这套文档" : (d.group + (d.num ? " · " + d.num : ""));
    docEl.insertBefore(kick, docEl.firstChild);
    docEl.querySelectorAll("pre").forEach(function (pre) {{
      var b = document.createElement("button");
      b.className = "copy"; b.textContent = "复制";
      b.onclick = function () {{
        navigator.clipboard.writeText(pre.querySelector("code").innerText).then(function () {{
          b.textContent = "已复制"; setTimeout(function () {{ b.textContent = "复制"; }}, 1200);
        }});
      }};
      pre.appendChild(b);
    }});
    setActive(d.id);
    renderMermaid(docEl);
    var k = d.i;
    var prev = docs[k - 1], next = docs[k + 1];
    pager.innerHTML = "";
    [["prev", prev, "上一篇"], ["next", next, "下一篇"]].forEach(function (t) {{
      var a = document.createElement("a");
      a.className = t[0] + (t[1] ? "" : " off");
      if (t[1]) {{
        a.href = "#/" + t[1].id;
        a.innerHTML = "<span>" + t[2] + "</span>" + (t[1].num ? t[1].num + " · " : "") + t[1].title;
      }}
      pager.appendChild(a);
    }});
    document.title = d.title + " · LLVM / MLIR 学习手册";
    if (!opts || !opts.keep) window.scrollTo({{ top: 0 }});
    if (anchor) {{
      var el = document.getElementById(anchor);
      if (el) setTimeout(function () {{ el.scrollIntoView({{ block: "start" }}); }}, 60);
    }}
    localStorage.setItem("llvm-doc", d.id);
  }}

  // ---------- 路由 ----------
  function route() {{
    var h = decodeURIComponent(location.hash.replace(/^#\\/?/, ""));
    var parts = h.split("/");
    var id = parts[0], anchor = parts[1];
    if (!byId[id]) id = localStorage.getItem("llvm-doc") || "readme";
    show(id, anchor, {{ keep: false }});
    document.body.classList.remove("nav");
  }}
  window.addEventListener("hashchange", route);

  // ---------- 主题 ----------
  document.getElementById("themebtn").onclick = function () {{
    var t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = t;
    localStorage.setItem("llvm-theme", t);
    if (current) {{
      docEl.querySelectorAll(".mermaid").forEach(function (n) {{
        n.removeAttribute("data-done"); n.innerHTML = ""; n.classList.remove("bad");
      }});
      renderMermaid(docEl);
    }}
  }};
  document.getElementById("navbtn").onclick = function () {{ document.body.classList.toggle("nav"); }};

  // ---------- 阅读进度 ----------
  window.addEventListener("scroll", function () {{
    var h = document.documentElement;
    var p = h.scrollTop / Math.max(1, h.scrollHeight - h.clientHeight);
    document.getElementById("bar").style.width = (p * 100).toFixed(2) + "%";
  }}, {{ passive: true }});

  // ---------- 搜索 ----------
  var q = document.getElementById("q"), hits = document.getElementById("hits");
  var sel = 0, results = [];
  var CN = {{ "：": ":", "（": "(", "）": ")", "，": "," }};
  function esc(s) {{ return s.replace(/[&<>"]/g, function (c) {{ return {{ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }}[c]; }}); }}
  function hi(text, terms) {{
    var out = esc(text);
    terms.forEach(function (t) {{
      if (!t) return;
      var re = new RegExp("(" + t.replace(/[.*+?^${{}}()|[\\]\\\\]/g, "\\\\$&") + ")", "gi");
      out = out.replace(re, "<em>$1</em>");
    }});
    return out;
  }}
  function search(s) {{
    var terms = s.toLowerCase().split(/\\s+/).filter(Boolean);
    if (!terms.length) return [];
    var scored = [];
    DATA.index.forEach(function (sec) {{
      var h = sec.h.toLowerCase(), t = sec.t.toLowerCase(), score = 0;
      var ok = true;
      terms.forEach(function (term) {{
        var inH = h.indexOf(term) >= 0, inT = t.indexOf(term) >= 0;
        if (!inH && !inT) ok = false;
        score += (inH ? 40 : 0) + (inT ? Math.min(12, 2 + (t.split(term).length - 1)) : 0);
      }});
      if (!ok) return;
      var pos = t.indexOf(terms[0]);
      var frag = sec.t.slice(Math.max(0, pos - 50), Math.max(0, pos - 50) + 170);
      scored.push({{ d: byId[sec.doc], id: sec.id, h: sec.h, frag: (pos > 50 ? "…" : "") + frag + "…", score: score }});
    }});
    scored.sort(function (a, b) {{ return b.score - a.score; }});
    return scored.slice(0, 24);
  }}
  function drawHits() {{
    if (!results.length) {{
      hits.innerHTML = '<div class="none">没有匹配。试试更短的关键词，如 <b>PassBuilder</b>、<b>DialectConvert</b>、<b>DenseMap</b>、<b>锚点</b>。</div>';
      hits.classList.add("on"); return;
    }}
    var terms = q.value.toLowerCase().split(/\\s+/).filter(Boolean);
    hits.innerHTML = results.map(function (r, i) {{
      return '<a class="hit' + (i === sel ? " sel" : "") + '" href="#/' + r.d.id + "/" + r.id + '">' +
        "<b>" + hi(r.h, terms) + "</b><i>" + (r.d.num ? r.d.num + " · " : "") + esc(r.d.title) + "</i><br/>" +
        hi(r.frag, terms) + "</a>";
    }}).join("");
    hits.classList.add("on");
    var s = hits.querySelector(".sel");
    if (s) s.scrollIntoView({{ block: "nearest" }});
  }}
  q.addEventListener("input", function () {{
    sel = 0;
    if (!q.value.trim()) {{ hits.classList.remove("on"); results = []; updateStat(); return; }}
    results = search(q.value);
    drawHits();
  }});
  q.addEventListener("keydown", function (e) {{
    if (e.key === "Escape") {{ hits.classList.remove("on"); q.blur(); return; }}
    if (!results.length) return;
    if (e.key === "ArrowDown") {{ sel = (sel + 1) % results.length; drawHits(); e.preventDefault(); }}
    if (e.key === "ArrowUp") {{ sel = (sel - 1 + results.length) % results.length; drawHits(); e.preventDefault(); }}
    if (e.key === "Enter") {{
      var r = results[sel];
      if (r) {{ location.hash = "#/" + r.d.id + "/" + r.id; hits.classList.remove("on"); q.blur(); }}
    }}
  }});
  document.addEventListener("click", function (e) {{
    if (!hits.contains(e.target) && e.target !== q) hits.classList.remove("on");
  }});
  function updateStat() {{ document.getElementById("stat").textContent = ""; }}
  document.addEventListener("keydown", function (e) {{
    if (e.key === "/" && document.activeElement !== q) {{ q.focus(); e.preventDefault(); }}
    if (e.key === "ArrowLeft" && document.activeElement === document.body && current && current.i > 0) location.hash = "#/" + docs[current.i - 1].id;
    if (e.key === "ArrowRight" && document.activeElement === document.body && current && current.i < docs.length - 1) location.hash = "#/" + docs[current.i + 1].id;
  }});

  // ---------- 站内锚点平滑 ----------
  document.addEventListener("click", function (e) {{
    var a = e.target.closest("a[href^='#/']");
    if (!a) return;
    var parts = a.getAttribute("href").slice(2).split("/");
    if (current && parts[0] === current.id && parts[1]) {{
      var el = document.getElementById(parts[1]);
      if (el) {{ e.preventDefault(); el.scrollIntoView({{ behavior: "smooth", block: "start" }}); history.replaceState(null, "", a.getAttribute("href")); }}
    }}
  }});

  route();
}})();
</script>
</body>
</html>
"""

open(OUT, "w", encoding="utf-8").write(HTML)
size = os.path.getsize(OUT)
print(f"docs={len(docs)} sections={len(index)} mermaid={n_mermaid} lines={total_lines}")
print(f"OUT={OUT}  {size/1024/1024:.2f} MB")
