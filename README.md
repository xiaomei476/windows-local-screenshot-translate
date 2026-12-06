# Windows 本地截图翻译

按 `Ctrl+Shift+D` 框选屏幕，把译文贴回原选区。适合阅读论文、文档和应用界面。支持原文对照、复制原文或译文，以及复制识别出的公式 LaTeX。

## 快速开始

需要 Windows 10/11、带 Tk 的 64 位 Python 3.12，以及已启动的 Ollama。在仓库根目录打开 PowerShell。

```powershell
py -3.12 -m pip install Pillow numpy opencv-python rapidocr-onnxruntime==1.4.4
ollama pull qwen3:1.7b
ollama pull qwen3-vl:4b-instruct
pwsh -File ./source/local_translate/run.ps1 -Action Launch
```

1. 按 `Ctrl+Shift+D`，拖出选区后松开。
2. 用工具栏切换原文对照或复制。右键或按 Esc 退出。
3. 右键托盘图标修改快捷键、设置开机启动或退出。若热键被占用，先释放冲突绑定。

框选中文、数字等无需翻译的内容时，可直接复制识别出的原文，无需调用翻译模型。翻译失败或译文校验未通过时，也可通过「复制 → 原文」复制整段，或用「复制 → 选取文字」选取一部分。

也可用 Python 的无控制台入口 `source/local_translate/Local-Screenshot-Translate.pyw`。Windows OCR 提供本机回退，识别语言取决于系统已安装的语言包。

## 隐私与限制

默认 OCR 和翻译在本机完成。可在托盘设置启用 OpenAI 兼容服务，云端仅收到待翻译文字，公式仍走本地视觉模型。云端凭据由进程内存或环境变量提供。诊断日志可能含识别到的文字，请在分享前检查。

公式输出为 LaTeX 文本。复杂公式、小字号和低对比度截图应人工复核。

## 验证

```powershell
pwsh -File ./source/local_translate/run.ps1 -Action Plan
pwsh -File ./source/local_translate/run.ps1 -Action Verify
```

验证涉及桌面捕获和本地模型。配置、日志及运行产物在 `work/local-translate/`。需离线安装 OCR 时，可按 `source/local_translate/requirements-ocr.txt` 准备对应平台的 wheel，放到 `inputs/local-translate/ocr-wheels/` 后运行 `-Action PrepareOCR`。
