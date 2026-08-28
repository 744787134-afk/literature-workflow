"""自动备份：将 literature-workflow 的两个输出目录增量同步到 G盘(T3)。

源：
  F:\\个人知识库             → G:\\文献工作流_备份\\个人知识库
  F:\\literature-workflow-data（关键数据）→ G:\\文献工作流_备份\\literature-data

用 Windows 自带 robocopy 做增量镜像（/E 含子目录）。可手动运行，也可注册为
开机自启 / 计划任务。日志写到 F:\\literature-workflow-data\\backup.log。

用法：
  python auto_backup.py          # 备份并打印结果
  python auto_backup.py --dry    # 演练，不实际复制
"""
import argparse
import datetime
import os
import subprocess
import sys

# 源目录
KB_SRC = r"F:\个人知识库"
DATA_SRC = r"F:\literature-workflow-data"

# 目标目录（G盘 T3）
BACKUP_ROOT = r"G:\文献工作流_备份"
KB_DST = os.path.join(BACKUP_ROOT, "个人知识库")
DATA_DST = os.path.join(BACKUP_ROOT, "literature-data")

# data 下要同步的子项（跳过可重建的大中间产物 mineru_output）
# 相对 DATA_SRC 的路径 → 是否目录
DATA_ITEMS = [
    ("batch_tracking.db", False),
    ("batch_tracking.db-wal", False),
    ("batch_tracking.db-shm", False),
    ("source_import_manifest.json", False),
    ("pipeline_history.jsonl", False),
    ("word_exports", True),
    ("processed_pdfs", True),     # PDF 归档（1.4G）——保留已处理原文件
    ("reviews_jobs", True),
]
# 显式跳过：mineru_output(2.3G 中间产物，可重建)、failed_pdfs(1.8G 失败件)、
# stale_queue、legacy、input_books、input_pdfs、book_output

LOG = os.path.join(DATA_SRC, "backup.log")


def log(msg: str):
    line = f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def robocopy(src, dst, dry_run: bool) -> int:
    """robocopy 增量镜像，返回退出码(0=成功,1=有文件复制,其它=错误)。"""
    os.makedirs(dst, exist_ok=True)
    args = ["robocopy", src, dst, "/E", "/R:2", "/W:3", "/NFL", "/NDL", "/NJH", "/NP"]
    if dry_run:
        args.append("/L")  # 只列出，不复制
    p = subprocess.run(args, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode


def main():
    parser = argparse.ArgumentParser(description="增量备份 literature-workflow 输出到 G盘(T3)")
    parser.add_argument("--dry", action="store_true", help="演练模式，不实际复制")
    args = parser.parse_args()

    if not os.path.isdir(BACKUP_ROOT):
        os.makedirs(BACKUP_ROOT, exist_ok=True)
    log(f"=== 备份开始 {'(演练)' if args.dry else ''} ===")

    # 1. 整库知识库（个人知识库 374M）
    if os.path.isdir(KB_SRC):
        log(f"同步知识库: {KB_SRC} -> {KB_DST}")
        rc = robocopy(KB_SRC, KB_DST, args.dry)
        log(f"  知识库 robocopy 退出码={rc} (0/1=成功)")
    else:
        log(f"⚠️ 源目录不存在: {KB_SRC}")

    # 2. data 关键数据
    log(f"同步关键数据 -> {DATA_DST}")
    for rel, is_dir in DATA_ITEMS:
        src = os.path.join(DATA_SRC, rel)
        dst = os.path.join(DATA_DST, rel)
        if not os.path.exists(src):
            log(f"  ⚠️ 不存在，跳过: {rel}")
            continue
        if is_dir:
            rc = robocopy(src, dst, args.dry)
            log(f"  目录 {rel}: robocopy 退出码={rc}")
        else:
            # 单文件：直接复制（带时间戳防覆盖前丢失）
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                if args.dry:
                    log(f"  [演练] 将复制文件: {rel}")
                else:
                    import shutil
                    shutil.copy2(src, dst)
                    log(f"  文件 {rel}: 已复制")
            except Exception as e:
                log(f"  ❌ 文件 {rel} 复制失败: {e}")

    log("=== 备份完成 ===\n")


if __name__ == "__main__":
    main()
