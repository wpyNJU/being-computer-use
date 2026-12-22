# Being Computer Use

一个常驻桌面的悬浮窗，支持 Windows 和 macOS。输入问题或任务，或切换到语音说话。用户输入、转写文字、助手答复和操作进度都显示在悬浮窗内。应用默认关闭屏幕采集和键鼠控制。

<p>
  <img src="docs/overlay.png" width="360" alt="Being 文字输入悬浮窗">
  <img src="docs/voice.png" width="360" alt="语音输入和对话示例">
</p>

上图为界面示例，使用模拟对话。应用通过一个 WSS 地址连接自部署的 Qwen4 视觉模型。语音由桌面端单独调用 ASR，网关不接收音频。项目不包含模型权重、托管服务、账号或密钥。

## 打开应用

从 [Desktop builds](https://github.com/wpyNJU/being-computer-use/actions/workflows/desktop.yml) 中成功的构建下载对应平台的压缩包。macOS 解压后打开 Being.app，Windows 解压整个目录后运行 Being.exe。构建产物未经发行证书签名或公证，系统可能限制运行。也可以用 Python 3.12 从源码启动。

**macOS**

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -m being_cu
```

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -m being_cu
```

首次打开时点击齿轮。先填写网关地址和网关密钥，保存后即可用文字提问。若原先的服务只支持二进制画面和动作消息，请先部署[统一网关](gateway/README.md)。它还需要处理慢脑的 plan 消息。

| 设置 | 示例或用途 |
| --- | --- |
| Qwen4 快慢脑网关 | `wss://your-host.example/ws/cua`。本机调试可用 `ws://127.0.0.1:8790/ws/cua` |
| 网关密钥 | 对应网关的 `GATEWAY_TOKEN`，与模型上游的密钥分开 |
| 模型 | 默认 `qwen4-35b-a3b`。自带网关以服务端 `QWEN_MODEL` 的部署别名为准 |
| 转写地址 | 可选。填写完整的 HTTPS 接口或本机 `http://127.0.0.1:8001/v1/audio/transcriptions` |
| 允许桌面控制 | 打开后，每次输入都可能发送主屏截图，包括普通提问。执行期间可发送连续画面并操作鼠标和键盘 |

桌面端在系统凭证库保存密钥，其他设置放在 Qt 的用户配置目录。也可通过环境变量提供 `BEING_FAST_URL` 和 `BEING_FAST_KEY`、`BEING_ASR_URL` 和 `BEING_ASR_KEY`、`BEING_MODEL`、`BEING_ASR_MODEL`。为避免向其他地址转发密钥，环境密钥仅与对应的环境地址一起使用。

## 操作与停止

- 文字输入按 Enter 发送。语音模式持续监听，界面显示音量。讲话停顿后分段转写，每段最长约 20 秒。切回文字会关闭采音。转写成功的新指令或新文本会打断旧任务，结合最近对话重新判断意图。
- 按 **Esc** 或点停止按钮可结束当前任务和监听。语音停止指令在转写完成后生效，紧急情况优先按 Esc。普通提问不需要开启桌面控制。
- macOS 根据实际启动程序授予录屏、辅助功能、输入监控和麦克风权限。Windows 请开启桌面应用麦克风权限，普通权限的程序不能控制更高权限的窗口。无需单独编译 Swift 工具。
- 目前支持主显示器。悬浮窗区域在截图里遮挡，鼠标动作会避开它。可拖动标题栏或收起悬浮窗。文字粘贴会使用剪贴板并尝试还原原有文字，无法保留所有非文本格式。
- 仅连接可信服务，在无敏感内容的桌面试用。模型可能出错，按键过滤和提示词不能保证敏感操作一定会被阻止。不要在付款、密码或重要文件窗口中无人看管地运行。

## 一条连接如何完成任务

1. 每轮输入建立一条 `/ws/cua` 连接。慢脑先识别对话、追问、停止或操作任务。语音和文字共用意图识别与上下文。
2. 快脑接收目标、JPEG 帧和动作回执。普通模式目标约 3 FPS，实时模式目标 8 FPS。采集频率和实际推理频率不同。按键可独立续时或释放，wait 不提前松键，单次按住最长 3 秒。
3. 慢脑在同一连接按帧号复用画面，检查进展和模式，必要时更新策略。局部放大和最终验收另取高清截图。快慢脑均调用自部署 Qwen4，默认关闭 thinking，不回退到外部模型。
4. 快脑报告完成后先释放按键。慢脑根据原始目标、操作记录和最新全屏图验收。缺少证据不能通过，允许两次补做。最终结果显示在对话区。最近对话与画面只在内存中保留，关闭应用后不支持恢复历史任务。

## 转写适配

[asr.py](being_cu/asr.py) 暂按 OpenAI 兼容的 HTTP multipart 约定实现。字段 `file` 为 16 kHz 单声道 PCM16 WAV，`model` 为独立转写模型名，默认占位 `whisper-1`。配置了转写密钥时发送 Bearer 请求头。预期返回 `{"text":"转写结果"}`。没有默认外部地址。实际接口如果使用不同字段、签名或流式协议，在此适配器对接。

## 开发与验证

[悬浮窗](being_cu/ui.py) · [会话控制](being_cu/runtime.py) · [桌面适配](being_cu/desktop.py) · [快慢脑](being_cu/brain.py) · [WSS 客户端](being_cu/wire.py) · [服务端协议](gateway/README.md)

在已安装依赖的虚拟环境中执行以下命令。测试使用模拟桌面、合成音频与本机回环服务，不需要真实密钥。

```sh
python -m unittest discover -s tests -v
python -m pip install "pyinstaller>=6.12,<7"
python -m PyInstaller --noconfirm Being.spec
```

打包需要在目标操作系统上运行，输出在 `dist/`。
