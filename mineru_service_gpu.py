#!/usr/bin/env python3
"""GPU MinerU 服务（独立 CUDA 12.8 环境：torch 2.11.0+cu128 + magic-pdf 1.3.12）。

用法:  python mineru_service_gpu.py [--once] [--batch-size N]
"""
import os, sys, shutil, atexit, subprocess

CUDA_VENV = r"C:\Users\admin\Documents\obsidian知识库-书籍版3\tools\mineru-cuda"
CUDA_PYTHON = os.path.join(CUDA_VENV, "Scripts", "python.exe")
GPU_CONFIG = os.path.join(os.path.dirname(__file__), "magic-pdf-gpu.json")
CONFIG_MAIN = os.path.expanduser("~/magic-pdf.json")
CONFIG_CPU_BACKUP = os.path.expanduser("~/magic-pdf-cpu.json")


def main():
    if not os.path.exists(CUDA_PYTHON):
        print(f"❌ CUDA venv 不存在: {CUDA_PYTHON}")
        sys.exit(1)

    # 1. 备份 CPU 配置
    if os.path.exists(CONFIG_MAIN):
        shutil.copy2(CONFIG_MAIN, CONFIG_CPU_BACKUP)
        atexit.register(
            lambda: shutil.move(CONFIG_CPU_BACKUP, CONFIG_MAIN)
            if os.path.exists(CONFIG_CPU_BACKUP) else None
        )

    # 2. 激活 GPU 配置
    shutil.copy2(GPU_CONFIG, CONFIG_MAIN)

    # 3. 用独立 CUDA venv 启动服务
    env = os.environ.copy()
    env["PYTHONPATH"] = ""  # 隔离，只用 venv 自己的包
    args = [CUDA_PYTHON,
            os.path.join(os.path.dirname(__file__), "mineru_service.py")]
    args.extend(sys.argv[1:])
    print(f"[GPU Launcher] {CUDA_PYTHON}")
    sys.exit(subprocess.call(args, env=env))


if __name__ == "__main__":
    main()
