#!/usr/bin/env python3
"""classify_books.py — 将书籍 PDF 解析的 Markdown 按 G:\\知识库 分类归档。

规则:
- 输入: 书籍版源目录的 .mineru.md（解析结果）
- 分类依据: G:\\知识库 里同名 PDF 所在的目录（"文档类"下取二级子目录）
- 输出: F:\\literature-workflow-data\\book_output\\<分类>\\<书名>.md
- 未匹配: 归入 book_output\\未分类\\

用法:
  python classify_books.py --dry-run   # 预演，只统计不写盘
  python classify_books.py             # 实际执行
"""
import argparse, os, re, shutil
from collections import Counter

G_ROOT = r"G:\知识库"
OUT_ROOT = r"F:\literature-workflow-data\book_output"
SOURCES = [r"E:\obsidian知识库-书籍版2\02_原始资料", r"E:\obsidian知识库-书籍版3\02_原始资料"]


def norm_key(name: str) -> str:
    n = name.lower()
    n = n.replace("（已压缩）", "").replace("(已压缩)", "")
    n = re.sub(r"[()（）\[\]【】]", "", n)
    n = re.sub(r"\s+", "", n)
    n = n.replace(".pdf", "")
    return n


def effective_cat(root_path: str) -> str:
    rel = os.path.relpath(root_path, G_ROOT)
    parts = rel.split(os.sep)
    if parts[0] == "文档类" and len(parts) >= 2:
        return parts[1]
    return parts[0]


def build_g_map() -> dict:
    """G:\知识库 文件名(规范化) -> 分类。"""
    g_map = {}
    for root, dirs, files in os.walk(G_ROOT):
        for f in files:
            if f.lower().endswith(".pdf"):
                cat = effective_cat(root)
                g_map.setdefault(norm_key(f), []).append((f, cat))
    return g_map


def collect_md() -> list:
    md_files = []
    for src in SOURCES:
        for root, dirs, files in os.walk(src):
            for f in files:
                if f.endswith(".mineru.md"):
                    md_files.append(os.path.join(root, f))
    return md_files


def sanitize(name: str) -> str:
    """清理文件名中的非法字符。"""
    for ch in '<>:"/\\|?*':
        name = name.replace(ch, " ")
    return name.strip()


# 未匹配书籍的关键词兜底分类（书名关键词 → G:\知识库 分类）
_KEYWORD_CATS = [
    (["具身", "心智", "认知科学", "延展心智", "认知延展"], "EduCognition"),
    (["孤独症", "阿斯伯格", "自闭", "谱系"], "孤独症"),
    (["双相", "躁郁"], "情绪"),
    (["自体"], "自体心理学主体间性心理学"),
    (["认知行为", "认知疗法", "CBT", "贝克"], "Psychology"),
    (["情绪障碍", "情绪", "情緒"], "情绪"),
    (["情感操纵", "情感虐待", "隐性虐待"], "DarkPersuasion_PUA"),
    (["薩提爾", "萨提亚", "对话练习"], "表达与沟通"),
    (["社会情感学习", "情感学习"], "EduCognition"),
    (["主体间性", "主体间"], "自体心理学主体间性心理学"),
    (["共情", "心智化", "心智成熟"], "心智化"),
    (["大脑认知", "认知"], "认知觉醒"),
    (["心理治疗", "治疗实战"], "Psychology"),
    (["能量", "营养", "代谢"], "FunctionalNutrition"),
    (["迷走神经", "神经"], "VagusNerve"),
    (["ADHD", "多动", "注意力"], "ADHD"),
    (["创伤"], "心理创伤痊愈"),
    (["催眠"], "催眠"),
]


def keyword_cat(title: str) -> str:
    """根据书名关键词推断分类，找不到返回 None。"""
    for kws, cat in _KEYWORD_CATS:
        for kw in kws:
            if kw.lower() in title.lower():
                return cat
    return None


def classify(dry_run: bool = False):
    g_map = build_g_map()
    md_files = collect_md()

    mapping = {}   # md_path -> 分类
    unmatched = []
    intermediates = []
    for md_path in md_files:
        pdf_name = os.path.basename(md_path)[:-len(".mineru.md")] + ".pdf"
        key = norm_key(pdf_name)
        if key in g_map:
            mapping[md_path] = g_map[key][0][1]
        elif "_layout" in pdf_name or "_origin" in pdf_name or "_span" in pdf_name:
            intermediates.append(md_path)  # MinerU 中间产物，排除
        else:
            unmatched.append(md_path)

    # 未匹配的用关键词兜底
    kw_mapped = {}
    still_unmatched = []
    for md_path in unmatched:
        title = os.path.basename(md_path)[:-len(".mineru.md")]
        cat = keyword_cat(title)
        if cat:
            kw_mapped[md_path] = cat
        else:
            still_unmatched.append(md_path)

    print(f"总 Markdown: {len(md_files)}")
    print(f"G:\\知识库 精确匹配: {len(mapping)}")
    print(f"关键词推断: {len(kw_mapped)}")
    print(f"中间产物(排除): {len(intermediates)}")
    print(f"未分类: {len(still_unmatched)}")

    if dry_run:
        all_map = {**mapping, **kw_mapped}
        dist = Counter(all_map.values())
        print(f"\n分类分布（{len(dist)} 个分类）:")
        for cat, cnt in dist.most_common():
            print(f"  {cnt:4d}  {cat}")
        if still_unmatched:
            print(f"\n仍未匹配:")
            for p in still_unmatched[:20]:
                print(f"  {os.path.basename(p)[:60]}")
        return

    # 实际执行（按内容哈希去重，同名不同内容加后缀保留）
    import hashlib
    from collections import defaultdict
    copied = 0
    skipped_dup = 0
    all_map = {**mapping, **kw_mapped}
    seen_hashes = set()            # 全局内容去重
    title_seq = defaultdict(int)   # (cat, title) -> 已写入数量

    for md_path, cat in all_map.items():
        title = sanitize(os.path.basename(md_path)[:-len(".mineru.md")])
        with open(md_path, "rb") as f:
            h = hashlib.md5(f.read()).hexdigest()
        if h in seen_hashes:
            skipped_dup += 1
            continue  # 内容完全重复，去重跳过
        seen_hashes.add(h)

        dst_dir = os.path.join(OUT_ROOT, sanitize(cat))
        os.makedirs(dst_dir, exist_ok=True)
        title_seq[(sanitize(cat), title)] += 1
        n = title_seq[(sanitize(cat), title)]
        dst = os.path.join(dst_dir, title + ".md") if n == 1 else os.path.join(dst_dir, f"{title}_{n}.md")
        try:
            shutil.copy2(md_path, dst)
            copied += 1
        except Exception as e:
            print(f"❌ {title}: {e}")

    # 未分类
    un_dir = os.path.join(OUT_ROOT, "未分类")
    for md_path in still_unmatched:
        title = sanitize(os.path.basename(md_path)[:-len(".mineru.md")])
        with open(md_path, "rb") as f:
            h = hashlib.md5(f.read()).hexdigest()
        if h in seen_hashes:
            skipped_dup += 1
            continue
        seen_hashes.add(h)
        os.makedirs(un_dir, exist_ok=True)
        title_seq[("未分类", title)] += 1
        n = title_seq[("未分类", title)]
        dst = os.path.join(un_dir, title + ".md") if n == 1 else os.path.join(un_dir, f"{title}_{n}.md")
        try:
            shutil.copy2(md_path, dst)
            copied += 1
        except Exception as e:
            print(f"❌ {title}: {e}")

    # 统计输出
    total_out = 0
    cat_count = {}
    for entry in os.listdir(OUT_ROOT):
        p = os.path.join(OUT_ROOT, entry)
        if os.path.isdir(p):
            n = sum(1 for _ in os.listdir(p) if _.endswith(".md"))
            cat_count[entry] = n
            total_out += n

    print(f"\n✅ 复制完成: {copied} 个 Markdown")
    print(f"输出目录: {OUT_ROOT}")
    print(f"分类数: {len(cat_count)}")
    print(f"\n前15个分类:")
    for cat, cnt in sorted(cat_count.items(), key=lambda x: -x[1])[:15]:
        print(f"  {cnt:4d}  {cat}")


def main():
    parser = argparse.ArgumentParser(description="书籍 Markdown 分类归档")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    classify(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
