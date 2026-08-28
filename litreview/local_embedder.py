"""本地 Qwen3-Embedding 推理，接口与 embedder.Embedder 对齐（文档侧 / 查询侧）。

只给夜间入库任务 nightly_index.py 用。依赖 torch + sentence-transformers，这两个装在
系统 python(/usr/bin/python3)里；.venv_lit 里没有也不必装——这台机器没显卡，装 CUDA 版
torch 白占 3G 系统盘。

已实证（2026-07-29）：本地推理产出的向量与 SiliconFlow 线上同名模型**是同一个向量空间**
（同文本余弦最小 0.9998，16/16 top-1 命中自己），可与库里存量向量自由混用，因此
embedding_model 仍写同一个标识。验证脚本 /mnt/ripe/models/bench/vec_compat.py，
**换模型或换服务商后必须重跑**——向量空间不兼容是静默失效，检索质量会悄悄退化而不报错。

性能（Xeon E5-2678 v3，无 AVX-512/显卡）：冷启动约 195 秒，热态约 60 秒/千字 chunk。
batch 从 1 加到 8 只快 9%，已贴着算力屋顶，别指望调批量能提速。
"""
import sys
import numpy as np

_MAX_CHARS = 7000  # 与 embedder.Embedder 保持一致


class LocalEmbedder:
    """懒加载：构造时不碰权重，第一次 embed 才把 15G 读进来。"""

    def __init__(self, model_path: str, dim: int, batch_size: int = 4,
                 threads: int = 12, query_instruction: str = "", device: str = "auto"):
        self.model_path = model_path
        self.dim = dim
        self.batch_size = batch_size
        self.threads = threads          # 12 = 物理核数，实测最优（24 是超线程后的逻辑核）
        self.query_instruction = query_instruction
        self.device = device            # "auto" | "cuda" | "cpu"
        self._model = None
        self._warn_callback = None      # 可选：零向量/异常告警回调（如打日志）

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _resolve_device(self):
        import torch
        if self.device != "auto":
            return self.device
        return "cuda" if torch.cuda.is_available() else "cpu"

    def _ensure_loaded(self):
        if self._model is not None:
            return
        import torch
        from sentence_transformers import SentenceTransformer

        dev = self._resolve_device()
        if dev == "cpu":
            torch.set_num_threads(self.threads)
            # CPU 上用 bfloat16 省内存（速度本就不快，主要省 RAM）
            try:
                self._model = SentenceTransformer(
                    self.model_path, model_kwargs={"dtype": torch.bfloat16})
            except TypeError:
                self._model = SentenceTransformer(
                    self.model_path, model_kwargs={"torch_dtype": torch.bfloat16})
        else:
            # GPU：不传 dtype。实测传 bfloat16/fp16 会把加载导到一条 CPU 慢路径
            #（逐权重转换、数十倍慢），而默认 fp32 加载 9 秒内 398 个权重全部进显存。
            # 7.6B fp32 ≈ 15GB，RTX 5060 Ti 16GB 能容纳。
            self._model = SentenceTransformer(self.model_path, device=dev)

    def embed_texts(self, texts, progress_cb=None) -> np.ndarray:
        """文档侧嵌入：不加 instruction 前缀（与线上 embed_texts 一致）。"""
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        self._ensure_loaded()
        texts = [t[:_MAX_CHARS] for t in texts]
        mat = np.asarray(
            self._model.encode(texts, batch_size=self.batch_size,
                               show_progress_bar=False),
            dtype=np.float32)
        if mat.ndim != 2 or mat.shape[0] != len(texts):
            raise ValueError(f"本地嵌入形状不符：期望 {(len(texts), self.dim)}，实得 {mat.shape}")
        if mat.shape[1] > self.dim:
            # MRL 截断，等价于线上 Embedder 传给服务端的 dimensions=self.dim。
            # 两条路的向量要能混在同一张 review_chunks 表里用，这里就不能只做形状断言
            # 然后硬崩——截断后下面的重新归一化是必须的（MRL 规范要求）。
            mat = mat[:, :self.dim]
        elif mat.shape[1] < self.dim:
            raise ValueError(f"本地嵌入维度 {mat.shape[1]} 小于配置的 EMBEDDING_DIM "
                             f"{self.dim}，无法补齐，请检查模型或配置。")
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        zero_rows = np.count_nonzero(norms == 0)
        if zero_rows:
            # 全零向量（模型退化/输入异常）会污染检索：与任何查询余弦都≈0，语义失真。
            # 不静默放行——打明显告警 + 记入日志；由调用方决定整批失败还是跳过。
            msg = (f"本地嵌入检测到 {zero_rows}/{len(texts)} 条全零向量"
                   f"（模型退化或输入异常），这些向量与任意查询相似度≈0，不应入库。")
            print(f"[WARN] {msg}", file=sys.stderr)
            if self._warn_callback:
                self._warn_callback(msg)
        norms[norms == 0] = 1.0
        if progress_cb:
            progress_cb(len(texts))
        return mat / norms

    def embed_query(self, text: str) -> np.ndarray:
        """查询侧嵌入：按官方规范加 Instruct 前缀（仅查询侧，文档侧不加）。"""
        if self.query_instruction:
            text = f"Instruct: {self.query_instruction}\nQuery: {text}"
        return self.embed_texts([text])[0]

    def close(self):
        """放掉权重。15G 常驻会把 page cache 挤爆，跑完就还回去。"""
        self._model = None
        import gc
        gc.collect()
