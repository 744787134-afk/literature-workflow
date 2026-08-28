#!/bin/bash
# MinerU GPU 常驻服务 —— 使用独立 CUDA 配置，不与 CPU 服务冲突
cd /c/Users/admin/literature-workflow
export MAGIC_PDF_CONFIG="C:/Users/admin/literature-workflow/magic-pdf-gpu.json"
python mineru_service.py "$@"
