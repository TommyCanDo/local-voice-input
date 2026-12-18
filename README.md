# Local Voice Input（Windows 本地离线语音输入工具） `v1.0.4`

轻量级 Windows 10/11 后台离线语音输入工具，基于 `sherpa-onnx` + `SenseVoice-Small (INT8)` 运行，**无需独立显卡、无需联网、不占用剪贴板**，按下快捷键即可快速完成中文与中英混读语音输入。

## 核心特性

- **完全离线 · 毫秒级响应**：基于 `SenseVoice-Small (INT8 ONNX)`，纯 CPU 推理（Intel Core Ultra 5 225H 实测短句 ~35–85 ms），默认限定中英混读并严格屏蔽日/韩语误识别。
- **不占剪贴板直出上屏**：采用 Windows 原生 `SendInput (KEYEVENTF_UNICODE)` 直接键入当前光标处，**不读写剪贴板、不污染 `Win+V` 剪贴板历史**。
- **顺手的单键切换（Toggle）**：默认按一下 **右 Alt** 开始录音，再按一下结束并上屏，录音中按 **Esc** 取消；底层键盘钩子自动拦截右 Alt 防止激活菜单栏抢焦点，并带漏 `KEYUP` 自愈机制。
- **AI 圈中英词库 + 中文拼音同音纠错**：内置 170+ 常见 AI 术语与谐音映射（[hotwords.json](hotwords.json)），中文热词支持拼音同音自动纠错（无需穷举错别字）与防误伤黑名单，保存文件后**热加载即时生效**。
- **智能排版**：自动在中英文及 `Qwen3` / `35B` / `16GB` 等词之间加空格（不拆散 `早上9点`、`2026年`）；简短单句回复自动去除末尾生硬句号，保留问号、感叹号与长句标点。
- **后台稳速不降频**：自动关闭 Windows 11 后台进程 EcoQoS 电源节流、提升进程优先级，并在闲置后趁说话间隙自动预热模型，避免久置变慢。
- **无黑框托盘常驻**：独立无窗后台运行，带多屏自适应底部不抢焦点状态胶囊，支持开机自启。

---

## 一键安装（无需预装 Python）

1. 点击右上角 **Code → Download ZIP** 下载并解压（或 `git clone` 本仓库）。
2. 双击项目根目录的 **`install.bat`**，脚本会自动完成：
   - 安装轻量包管理器 `uv` 及隔离的 Python 3.12 虚拟环境（不污染系统）
   - 下载 `SenseVoice-Small (INT8)` 离线模型（约 228 MB，国内自动优先走 `hf-mirror` 镜像加速）
   - 在项目目录、桌面和 Windows 开始菜单创建带图标的无黑框 **“本地语音输入”** 快捷方式
3. 双击桌面的 **“本地语音输入”** 即可启动到右下角系统托盘。

---

## 日常使用

- **开始 / 结束录音**：按一下 **右 Alt** 开始说话，说完再按一下 **右 Alt** 自动上屏。
- **取消录音**：录音过程中按 **Esc** 直接作废。
- **右下角托盘图标右键菜单**（如被系统收起，可点任务栏右下角 `^` 箭头拖出常驻）：
  - 切换快捷键：`右 Alt` / `右 Ctrl` / `F8` / `F9` / `Alt + \``
  - 切换识别语言：`中英混读 (推荐，屏蔽日韩)` / `英文优先` / `自动检测 (仅输出中英)`
  - 切换麦克风设备（默认跟随系统默认麦克风）
  - 查看最近 10 条识别记录（点击复制）
  - 开关：AI 词库纠错、智能排版、底部悬浮提示条、按键提示音、开机自动启动
  - 一键打开 `hotwords.json` 词库或 `config.json` 配置文件

---

## 自定义中英热词（`hotwords.json`）

在托盘右键点击 **“编辑 AI 词库 (hotwords.json)”**，修改保存后下一句话立即生效，无需重启：

- `zh_terms`：填标准中文专有名词（人名、项目名、术语），自动按拼音同音纠错，无需穷举错别字。
- `zh_excludes`：防误伤黑名单（如 `同意`、`统一`、`请问` 不会被误改）。
- `terms`：标准英文术语，自动规范大小写。
- `aliases`：常见拆词或谐音映射（如 `"Grokbot": ["groke boat", "grok bot"]`）。

---

## 项目结构与开发测试

```text
local-voice-input/
├── install.bat              # Windows 一键安装入口
├── run_app.pyw              # 无黑框启动入口
├── download_model.py        # 离线模型自动下载脚本（支持镜像回退）
├── hotwords.json            # 可热加载的 AI 圈中英词库与中文拼音热词
├── app/
│   ├── main.py              # 主调度器与单实例唤醒
│   ├── asr_engine.py        # sherpa-onnx SenseVoice-Small 推理引擎
│   ├── audio_recorder.py    # 独立会话录音与零阻塞异步关流
│   ├── text_postprocess.py  # 拼音同音热词、别名替换与中英智能排版
│   ├── win_hotkey.py        # Win32 WH_KEYBOARD_LL 低级键盘钩子
│   ├── win_paste.py         # Win32 KEYEVENTF_UNICODE 无剪贴板上屏
│   ├── win_perf.py          # Per-Monitor V2 DPI 与关闭 EcoQoS 节流
│   ├── overlay.py           # 多屏自适应不抢焦点底部状态胶囊
│   ├── tray.py              # 系统托盘与有序合并更新队列
│   ├── config.py            # 原子写盘配置与开机自启注册表管理
│   └── runtime.py           # 状态枚举与滚动文件日志（logs/app.log）
├── scripts/
│   ├── install.ps1          # 自动安装环境、下载模型与创建快捷方式
│   └── debug_console.bat    # 带终端日志的调试启动脚本
└── tests/
    └── test_smoke.py        # 单元测试与端到端识别验证
```

运行测试与调试：

```powershell
# 运行全量单元测试与中英识别端到端验证
.\.venv\Scripts\python.exe -m tests.test_smoke

# 带终端日志运行（或双击 scripts/debug_console.bat）
.\.venv\Scripts\python.exe -m app.main
```

## 致谢与协议

- 语音识别推理引擎：[k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)
- 开源语音模型：[FunAudioLLM/SenseVoice](https://github.com/FunAudioLLM/SenseVoice)
- 本项目采用 [MIT License](LICENSE) 开源。
