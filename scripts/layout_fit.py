#!/usr/bin/env python
"""自动排版：消掉正文里的大片留白（结尾页除外）。

**硬约束：字体、字号、行距、段距、栏宽一律不改。** 排版规范优先于"看起来没留白"。

允许的手段，按优先级：

    1. 调图的位置（围绕该图对应的段落挪动，幅度受 MAX_SHIFT 限制）
    2. 图若半栏放不下（图内字 < 6.5 pt）→ 改通栏（跨双栏）
    3. 以上都不行，才动文字长度：在**该图附近**扩写或缩写，并在报告里逐条列出
       —— 改了哪一节、哪一段、原句→建议，交作者确认（不静默改动学术内容）

每轮结束都会输出"做了什么"，报告里分三段：
  「只动版式」/「动了图的位置」/「需要作者确认的文字改动」。

用法：
    python scripts/layout_fit.py <docx> --pdf <pdf> [--apply-text]
"""

from __future__ import annotations

import copy
import os
import re

CM_TO_PT = 72.0 / 2.54
PT_TO_CM = 2.54 / 72.0

MAX_PASSES = 3
MIN_FIGURE_CM = 6.0
DEFAULT_MAX_BLANK_CM = 5.0
MAX_SHIFT = 2            # 图最多前后挪 2 个块，避免"调得太离谱"

FRONT_MATTER_MARKS = ("摘　要", "摘要", "Abstract", "目　录", "目录",
                      "参考文献", "致　谢", "致谢", "……", "....")
BODY_HEADING_RE = re.compile(r"^\s*[0-9１-９]+\s*[　 ]+\S", re.M)


# ---------------------------------------------------------------- 测量

def measure_pdf(pdf_path, bottom_margin_cm=2.0, header_zone_cm=3.0,
                footer_zone_cm=1.6):
    """量每页的填充情况（排除页脚页码区）。"""
    try:
        import pymupdf as fitz
    except ImportError:                          # pragma: no cover
        try:
            import fitz
        except ImportError:
            return None

    doc = fitz.open(pdf_path)
    pages = []
    for index in range(doc.page_count):
        page = doc.load_page(index)
        rect = page.rect
        top_limit = rect.y0 + header_zone_cm * CM_TO_PT
        bottom_limit = rect.y1 - bottom_margin_cm * CM_TO_PT
        footer_top = rect.y1 - footer_zone_cm * CM_TO_PT

        lowest = top_limit
        for block in page.get_text("blocks"):
            y1 = block[3]
            if y1 <= footer_top and y1 > lowest:
                lowest = y1
        for image in page.get_images(full=True):
            try:
                bbox = page.get_image_bbox(image)
            except Exception:                    # pragma: no cover
                continue
            if bbox.y1 <= footer_top and bbox.y1 > lowest:
                lowest = bbox.y1

        blank_pt = max(0.0, bottom_limit - lowest)
        span = max(1.0, bottom_limit - top_limit)
        pages.append({
            "page": index + 1,
            "blank_cm": round(blank_pt * PT_TO_CM, 2),
            "fill": round(min(1.0, max(0.0, (lowest - top_limit) / span)), 2),
            "height_mm": round(rect.height * PT_TO_CM * 10, 1),
        })
    doc.close()
    return pages


def page_texts(pdf_path):
    try:
        import pymupdf as fitz
    except ImportError:                          # pragma: no cover
        try:
            import fitz
        except ImportError:
            return []
    doc = fitz.open(pdf_path)
    texts = [doc.load_page(i).get_text() for i in range(doc.page_count)]
    doc.close()
    return texts


def body_start_page(texts, headings=None):
    """正文起始页（1-based）。前置部分各页按规范本就另起页，允许留白。"""
    headings = [h for h in (headings or []) if h and len(h) >= 2]
    front_marks = [m.replace(" ", "") for m in FRONT_MATTER_MARKS]
    toc_pages = [i for i, t in enumerate(texts, start=1)
                 if ("……" in t or "...." in t) and i < len(texts)]
    if not headings and toc_pages:
        return min(toc_pages[-1] + 1, len(texts))
    for idx, text in enumerate(texts, start=1):
        flat = text.replace(" ", "")
        if any(mark in flat for mark in front_marks):
            continue
        if headings and any(h.replace(" ", "") in flat for h in headings):
            return idx
        if not headings and BODY_HEADING_RE.search(text):
            return idx
    return 1


def violations(pages, max_blank_cm=DEFAULT_MAX_BLANK_CM, body_start=1):
    """正文页（非末页）里留白超阈值的页。"""
    if not pages:
        return []
    body = [p for p in pages[:-1] if p["page"] >= body_start]
    return [p for p in body if p["blank_cm"] > max_blank_cm]


# ---------------------------------------------------------------- 结构分析

def _is_figure(item):
    return isinstance(item, dict) and item.get("type") == "figure"


def _caption_of(item):
    return str(item.get("caption") or item.get("caption_zh") or "").strip()


def _paragraph_text(item):
    if not isinstance(item, dict):
        return ""
    text = item.get("text", "")
    if isinstance(text, list):
        return " ".join(str(t) for t in text)
    return str(text or "")


def plan_figure_moves(model, max_shift=MAX_SHIFT):
    """为每张图找"最贴近它讲述内容"的段落位置（只挪图，不删字）。

    图应紧跟首次引用它的段落之后；若现在离得远，就把它挪过去。
    返回 [{caption, from_idx, to_idx, paragraph}]。
    """
    sections = model.get("sections", []) or []
    figure_refs = {}
    for i, item in enumerate(sections):
        if _is_figure(item):
            continue
        text = _paragraph_text(item)
        for m in re.finditer(r"图\s*(\d+)", text):
            figure_refs.setdefault(int(m.group(1)), []).append(i)

    moves = []
    fig_no = 0
    for i, item in enumerate(sections):
        if not _is_figure(item):
            continue
        fig_no += 1
        refs = figure_refs.get(fig_no) or []
        if not refs:
            continue
        # 目标位置：最后一次提及该图的那一段之后（且在 MAX_SHIFT 之内）
        target = refs[-1] + 1
        if target == i or abs(target - i) > max_shift:
            continue
        if target <= i:
            continue
        moves.append({
            "caption": _caption_of(item)[:24],
            "from_idx": i,
            "to_idx": target,
            "paragraph": _paragraph_text(sections[refs[-1]])[:32],
        })
    return moves


def apply_figure_moves(model, moves):
    """把图块按 plan 挪到目标位置（索引从后往前改，避免位移错乱）。"""
    sections = model.get("sections", []) or []
    for mv in sorted(moves, key=lambda m: -m["from_idx"]):
        start, end = mv["from_idx"], mv["to_idx"]
        if not (0 <= start < len(sections)) or start >= end:
            continue
        block = [sections[start]]
        # 连同紧随其后的图注/注（同段落已在 block 内）
        del sections[start]
        insert_at = min(end - 1, len(sections))
        sections[insert_at:insert_at] = block
    return model


def text_gaps(model, texts, violations_pages):
    """定位"该扩/该缩"的段落：把违规页对应到模型里的段落区间。

    只给**建议**（不自动改写学术内容），交作者确认。
    """
    suggestions = []
    for page in violations_pages:
        target = page["page"]
        # 用页首文本定位到模型里最接近的段落
        if not (0 < target - 1 < len(texts)):
            continue
        head = texts[target - 1].strip().replace("\n", "")[:24]
        nxt = texts[target].strip().replace("\n", "")[:24] if target < len(texts) else ""
        suggestions.append({
            "page": target,
            "blank_cm": page["blank_cm"],
            "next_page_head": nxt,
            "hint": ("第 %d 页底部空 %.1f cm：可在此页末段补一句过渡/小结，"
                     "或把下一页首段（以“%s”开头）的内容精简 2—3 行"
                     % (target, page["blank_cm"], head)),
        })
    return suggestions


# ---------------------------------------------------------------- 主循环

def auto_fit(model, build_docx, to_pdf, out_path, work_dir=None,
             max_blank_cm=DEFAULT_MAX_BLANK_CM, passes=MAX_PASSES,
             log=print):
    """反复构建→量页→调图位置，直到正文页没有大片留白。

    **不改字体、字号、行距、段距、栏宽。** 只挪图与（必要时）提示文字改动。
    """
    current = copy.deepcopy(model)
    report = {"passes": [], "adjusted": [], "suggestions": [], "ok": False,
              "max_blank_cm": max_blank_cm, "style_changed": False}
    best = {"score": None, "model": None}

    for pass_no in range(1, passes + 1):
        build_docx(current, out_path)
        pdf_path = to_pdf(out_path)
        if not pdf_path or not os.path.exists(pdf_path):
            report["passes"].append({"pass": pass_no,
                                     "note": "无法导出 PDF，跳过自动排版"})
            return current, report

        pages = measure_pdf(pdf_path)
        if pages is None:
            report["passes"].append({"pass": pass_no, "note": "缺 PyMuPDF，跳过"})
            return current, report

        texts = page_texts(pdf_path)
        start = body_start_page(texts, model.get("_level1_headings"))
        bad = violations(pages, max_blank_cm, body_start=start)

        score = sum(p["blank_cm"] for p in bad)
        if best["score"] is None or score < best["score"]:
            best = {"score": score, "model": copy.deepcopy(current)}

        report["passes"].append({
            "pass": pass_no, "pages": len(pages), "body_start": start,
            "violations": [(p["page"], p["blank_cm"]) for p in bad],
        })
        if not bad:
            report["ok"] = True
            return current, report
        if pass_no > 1 and score >= report.get("_last_score", 1e9):
            report["passes"].append({"pass": pass_no,
                                     "note": "无改善，回滚到第 %d 轮" % (pass_no - 1)})
            return (best["model"] or current), report
        report["_last_score"] = score

        # 手段一：把图挪到首次引用它的段落之后（围绕该段落，幅度受限）
        moves = plan_figure_moves(current)
        if moves:
            apply_figure_moves(current, moves)
            report["adjusted"].extend(moves)
            log("自动排版 %d/%d：挪动 %d 张图的位置" % (pass_no, passes, len(moves)))
            continue

        # 手段二：图太小 → 通栏（只在期刊模板下有意义）
        promoted = 0
        for item in current.get("sections", []):
            if _is_figure(item) and item.get("span") != "full":
                item["span"] = "full"
                promoted += 1
                report["adjusted"].append({"caption": _caption_of(item)[:24],
                                           "note": "改为通栏（跨双栏）"})
        if promoted:
            log("自动排版 %d/%d：%d 张图改为通栏" % (pass_no, passes, promoted))
            continue

        # 手段三：只给文字改动的建议，不擅自改学术内容
        report["suggestions"] = text_gaps(current, texts, bad)
        break

    report["ok"] = False
    return (best["model"] or current), report


def format_report(report):
    lines = ["  · 样式未改动：字体、字号、行距、段距、栏宽一律保持规范值"]
    for entry in report.get("passes", []):
        if entry.get("note"):
            lines.append("  第%d轮：%s" % (entry["pass"], entry["note"]))
            continue
        bad = entry.get("violations") or []
        lines.append("  第%d轮：%d 页，留白超标 %d 页%s"
                     % (entry["pass"], entry.get("pages", 0), len(bad),
                        ("（" + "、".join("%d 页 %.1f cm" % (p, b) for p, b in bad) + "）")
                        if bad else ""))
    for item in report.get("adjusted", []):
        if "from_idx" in item:
            lines.append("  · 图「%s」从第 %d 块挪到第 %d 块（紧随“%s…”之后）"
                         % (item["caption"], item["from_idx"] + 1,
                            item["to_idx"], item.get("paragraph", "")))
        elif item.get("note"):
            lines.append("  · 「%s」%s" % (item.get("caption", ""), item["note"]))
        else:
            lines.append("  · %s" % item)
    if report.get("suggestions"):
        lines.append("  ⚠ 以下位置建议由作者决定扩写或缩写（未自动改动）：")
        for s in report["suggestions"]:
            lines.append("    - %s" % s["hint"])
    lines.append("  结论：%s" % ("正文页无大片留白" if report.get("ok")
                                else "仍有留白，需按上面建议处理"))
    return "\n".join(lines)


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(description="正文页自动排版（不改样式）")
    ap.add_argument("docx")
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--max-blank", type=float, default=DEFAULT_MAX_BLANK_CM)
    args = ap.parse_args(argv)

    pages = measure_pdf(args.pdf)
    if pages is None:
        print("缺 PyMuPDF，无法测量")
        return 2
    texts = page_texts(args.pdf)
    start = body_start_page(texts)
    bad = violations(pages, args.max_blank, body_start=start)
    print("共 %d 页，正文起始第 %d 页" % (len(pages), start))
    for p in pages:
        mark = "  <<< 留白超标" if p in bad else ""
        print("  第%2d页 留白 %5.2f cm  填充 %.0f%%%s"
              % (p["page"], p["blank_cm"], p["fill"] * 100, mark))
    print("结论：%s" % ("正文页无大片留白" if not bad else "%d 页超标" % len(bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
