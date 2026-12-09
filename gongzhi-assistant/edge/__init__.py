"""边缘推理层 —— **只跑在盒子上**。

这个包里的东西全部依赖 numpy / onnxruntime / tokenizers / Pillow，
而开发机上刻意不装这些（见 `pyproject.toml` 的 `dev` extra）。

★ 因此有一条硬纪律：**模型依赖只在函数内部 import，顶层不许出现。**
`edge/parse.py` 调用系统的 `pdftotext` / `soffice`，那是子进程，不受此限。

这条纪律不是洁癖。`interfaces/kb_service.py` 靠 `ImportError` 判定
「这台机器没有模型栈」，然后退回 `UnavailableKBService`。顶层一旦
import 了 onnxruntime，这个判定就会在**应用启动时**炸掉整个服务，
而不是优雅地显示「知识库不可用」。

对应地，`edge/chunk.py` / `edge/store.py` 顶层只依赖标准库，
它们能在开发机上直接测；`edge/index.py` 只在函数里 import numpy。
"""
