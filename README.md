# Being Computer Use

Windows 和 macOS 上的单行悬浮输入栏。左侧切换语音，中间输入任务，右侧打开设置或退出。输入栏只显示最近一次输入，助手的最新回复单独出现在右下角，点击即可关闭。应用默认关闭屏幕采集和键鼠控制。

<p>
  <img src="docs/overlay.png" width="324" alt="Being 单行文字输入栏">
  <img src="docs/voice.png" width="324" alt="语音输入栏">
</p>

上图为界面示例。本仓库只提供桌面客户端。应用通过 WSS 连接已部署的 Qwen4 网关。语音由桌面端单独调用 ASR，网关不接收音频。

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

首次打开时点击齿轮，粘贴完整的 Being 链接（例如 `https://example.test/alice/?token=demo-token`），核对识别出的 ID 后点击「保存」即可同时配置执行、规划与语音转写，无需在本机启动服务。

| 设置 | 示例或用途 |
| --- | --- |
| Being 链接 | 粘贴 Portal Desktop 使用的完整 Being 链接（含 `token`）。一个链接即可统一配置执行、规划和语音转写；留空保存会保留当前配置 |
| 自定义接口 | 点击「自定义接口」可分别填写自定义的执行与规划网关（如 `wss://your-host.example/ws/cua` 或本机 `ws://127.0.0.1:8790/ws/cua`）、转写地址（WSS 或 HTTPS）、对应密钥与模型 |
| 执行模型 | 在设置面板下拉选择 `qwen4-35b-a3b`（默认）、`deepseek-v4.1-flash` 或 `qwen4-cua-grpo`，用于实时操作执行 |
| 规划模型 | 在设置面板下拉选择 `deepseek-v4.1-flash`（默认）、`qwen4-35b-a3b` 或 `qwen4-cua-grpo`，用于意图识别、规划纠偏与验收（可与执行模型分别选择） |
| 规划模型思考 | 可选 `关闭`（默认）或 `低 (low)`；开启后规划请求会启用低档思考 |
| 画面分辨率 | 可选 `低 (768p)`、`中 (960p)`、`高 (1280p)`（默认），按档位控制推流与规划的编码宽度上限及 JPEG 质量 |
| 转写资源 ID 或模型 | WSS 默认使用 `volc.seedasr.sauc.duration`，HTTPS 默认模型是 `whisper-1`（使用 Being 链接时由服务端接管，无需手动填写） |
| 允许桌面控制 | 打开后，每次输入都可能发送主屏截图，包括普通提问。执行期间可发送连续画面并操作鼠标和键盘 |

客户端在本地从 Being 链接路径提取 Being ID、从查询参数 `token` 提取凭据，分别通过 `Authorization: Bearer` 连接执行与规划代理 `wss://101.132.86.87/skydive/{being_id}/cua/ws/cua` 和语音转写代理 `wss://101.132.86.87/voice/{being_id}/api/v3/sauc/bigmodel_async`。客户端不会访问粘贴的原链接，也不会保存原链接或中继密钥。

## 操作与停止

- 已配置网关和转写地址时，应用**启动默认进入语音模式**；手动点击左侧按钮可切换为文字输入模式（或切回语音）。文字输入按 Enter 发送。语音模式在本地检测说话声，界面显示音量。检测到语音后，WSS 边说边上传，HTTPS 等停顿后上传。每段最长约 20 秒。切回文字会关闭采音。只有最终转写结果和新文本指令能打断旧任务，结合最近对话重新判断意图。
- AI 接管时，主屏顶部居中显示当前操作、实时按键状态、任务和执行时长。按 **Esc**、点击 **停止接管** 或语音说“停止 / 停一下 / 取消任务”仅停止当前桌面操作、**保持语音监听不断开**；点击左侧切换按钮或说“退出语音”才会关闭语音监听。语音停止指令在转写完成后生效，紧急情况优先按 Esc。
- 在执行期间点击悬浮窗输入框编辑新指令时，客户端会暂时暂停向桌面注入键鼠并等待输入完成，不会立即中止原任务；回车提交后才切换为新任务。
- 需要手动处理时，客户端停止推流、释放按键并暂停计时和语音监听。可拖动提示框给网页让出空间。点击 **已经处理** 后重新连接，采集新画面继续原任务。点击 **停止接管** 或按 Esc 会结束任务。
- macOS 桌面控制需要给实际运行的 Being.app 授予「录屏与系统录音」「输入监控」和「系统与 App 保护覆盖」（旧版叫「辅助功能」）。语音另需麦克风权限。缺少桌面授权时仍可文字对话，不会采集画面或执行操作。Windows 请开启桌面应用麦克风权限，普通权限的程序不能控制更高权限的窗口。
- 采集主显示器时，macOS 只合成其他进程的窗口，Windows 使用窗口捕获排除标记，系统不支持时改用遮罩。遇到小窗挡住目标时，会拒绝该次操作并移动小窗，不会自动重放点击。文字粘贴会使用剪贴板并尝试还原原有文字，无法保留所有非文本格式。
- 仅连接可信服务，在无敏感内容的桌面试用。模型可能出错，按键过滤和提示词不能保证敏感操作一定会被阻止。不要在付款、密码或重要文件窗口中无人看管地运行。

## 执行与规划如何协作

执行与规划共用一条 WSS 连接。执行通过 `start_task` 启动，客户端发送 JPEG 帧，接收 `action` 后回传 `action_ack`。规划通过 `plan` 发送意图识别、策略、放大和验收请求，按 `request_id` 匹配 `plan_result`。模型推理参数由远端网关配置。

1. 每轮输入建立连接后，规划模块先判断用户想对话、追问、停止还是操作桌面。语音和文字共用意图识别与上下文。
2. 执行模块根据目标、JPEG 帧和动作回执决定下一步操作。默认「高」档分辨率下，普通模式全屏宽度上限为 1280 像素（目标约 3 FPS），游戏模式优先截取游戏区域、宽度上限为 768 像素（目标 8 FPS），意图识别、局部放大和最终验收的宽度上限为 1440 像素，JPEG 质量为 85。「低」档对应 `768 / 480 / 960`（质量 72），「中」档对应 `960 / 576 / 1080`（质量 80）。采集频率和实际推理频率不同。按键可独立续时或释放，`wait` 不提前松键，单次按住最长 3 秒。
3. 每轮规划独立采集最新全屏，若有可用的较早执行帧，则按帧号引用一张作为对照，并标明裁剪范围。本地不做加载态吞动作、步数上限或失焦/重复策略硬截断，统一交由慢脑判断；慢脑的最新进展判断、操作指导与纠偏时的无效坐标会合并下发给执行模块。
4. 执行模块报告完成后，客户端先释放按键。规划模块根据原始目标、操作记录和最新全屏图验收。缺少证据不能通过，允许两次补做。最新结果显示在可关闭的回复卡片中。

客户端按原比例缩小图片，保留小图原始尺寸。日志中 `capture` 的 `jpeg_width` 和 `jpeg_height` 记录实际编码像素，`width` 和 `height` 记录鼠标坐标所用的显示器尺寸。

客户端在内存中保留最近 12 条对话，识别新指令时最多参考其中 10 条。任务上下文保留最近 24 条动作及反馈。关闭回复卡片不会清除对话记忆。重启后可回查执行轨迹，不能直接恢复任务。

## 本地任务日志

点击齿轮里的 **任务日志** 打开本机记录目录。每次文字或语音请求单独生成一个 JSONL 文件，保留最近 10 次。人工处理后继续使用同一份日志。按 Esc 停止的任务也会留下记录。

麦克风或转写失败时，即使还没有生成桌面任务，也会单独保留最近 10 次错误（`asr-*.jsonl`）。查看 `asr_error` 的 `stage`、`code`、`outcome`，以及可用的 HTTP 状态、服务码和耗时。不会记录音频、识别正文、密钥或服务端原始消息。

每行包含 UTC 时间、相对开始时间（毫秒）和事件。记录覆盖规划、帧号和大小、动作类别、坐标与时长、回执、重试、人工接管、验收、网关错误及断线。排查失败时先看 `wire_error`、`plan_error` 和 `task_error`。`code_source` 区分服务端明确给出的错误码、按已知格式推断的类别和无法分类的错误。游戏模式会记录 AI 实际按下、保持和释放的游戏控制键，便于复查转向及长按问题。日志不保存截图、语音、任务正文、用户的键盘输入、文本粘贴内容、密钥或原始网关响应。

## 转写适配

[asr.py](being_cu/asr.py) 按地址选择协议，不自动切换服务。麦克风音频只发给配置的转写服务。转写文字交给 Qwen4。

- **WSS** 使用[豆包流式语音识别 SAUC](https://docs.volcengine.com/docs/doubao-voice/large-model-streaming-automatic-speech-recognition-api-1?lang=zh) 的二进制协议，本地采用 **Silero VAD v5 (ONNX)** 过滤键盘/环境噪音并按双门限切句，开启标点、ITN（数字/英文标准化）与 DDC（语义顺滑）。每段语音单独建连，优先原生 16 kHz 单声道 PCM16 采音，每包最多 200 毫秒。只提交最终包的 `result.text`。空结果不触发任务。临时断连、超时或服务繁忙会丢弃整句并提示重说，不重传录音。连续 3 句临时失败或遇到鉴权、参数错误时停止监听。持续静音时不建连，语音片段包含短暂的前后缓冲。
- **HTTPS** 使用 multipart 字段 `file`（16 kHz 单声道 PCM16 WAV）和 `model`。预期返回 `{"text":"转写结果"}`。

客户端不建立语音对话或语音合成会话。旧版 Loom 的 `/v1/realtime/...` 和豆包 `/api/v3/duplex/...` 地址会被拒绝。请使用独立的语音识别凭据，勿将原来的 Being Token 填入第三方服务。

## 可插拔 UI 壳与无头模式

底层核心（[engine.py](being_cu/engine.py)）不依赖 Qt，所有 UI 壳通过统一的命令与事件协议驱动引擎：

- **默认单行悬浮条**：`python -m being_cu --shell bar`（默认）
- **悬浮球示例壳**：`python -m being_cu --shell orb`（左键切语音、双击输指令、右键菜单）
- **无头引擎 + 本机 WebSocket IPC**（供 Web / Electron / 桌宠等外部前端接入）：
  ```sh
  python -m being_cu --headless --ipc-port 8765
  ```
  仅监听 `127.0.0.1` 并要求启动 token 鉴权（`ws://127.0.0.1:8765/ws?token=...`），支持 JSON 命令（`submit`、`stop`、`set_voice`、`handled`、`save_settings`、`get_settings`、`update_bounds`）与实时事件推送（`status`、`level`、`voice`、`message`、`takeover`、`activity`、`keys`、`intervention`、`resume`、`takeover_end`）。

## 开发与验证

[引擎核心](being_cu/engine.py) · [本机 IPC](being_cu/ipc.py) · [UI 壳注册表](being_cu/shells/__init__.py) · [悬浮窗](being_cu/ui.py) · [会话控制](being_cu/runtime.py) · [桌面适配](being_cu/desktop.py) · [执行与规划](being_cu/brain.py) · [WSS 客户端](being_cu/wire.py)

在已安装依赖的虚拟环境中执行以下命令。测试使用模拟桌面、合成音频与本机回环服务，不需要真实密钥。

```sh
python -m unittest discover -s tests -v
python -m pip install "pyinstaller>=6.12,<7"
python -m PyInstaller --noconfirm Being.spec
```

打包需要在目标操作系统上运行，输出在 `dist/`。

### macOS 本地开发更新与 Hardened Runtime 签名

在有 Apple Development 证书的 Mac 上，请退出小窗，在完成上述依赖安装后执行 `./build-local-macos.command`。该脚本先打包、带 [macos/entitlements.plist](macos/entitlements.plist) 签名、校验权限与 `--smoke-test`（含 Intel x86_64 下 PyObjC / `libffi` 闭包自检），再替换 `dist/Being.app`。只有一张有效的开发证书时会自动选择它。有多张时通过环境变量 `BEING_SIGN_IDENTITY` 指定要沿用的证书指纹。请固定使用同一证书和包标识，避免更新后旧授权失效。

- **发行/公证（Hardened Runtime `--options runtime`）必须签入 [macos/entitlements.plist](macos/entitlements.plist)**：其中 `com.apple.security.cs.allow-unsigned-executable-memory` 对 **Intel x86_64 macOS** 至关重要；若缺失该权限，`PyObjC` 在启动导入阶段调用 Apple 系统 `libffi` 分配可执行闭包会触发 `dlmmap_locked` 死循环，导致进程卡死并持续刷写临时文件。本地验证 Hardened Runtime 可执行 `BEING_HARDENED_RUNTIME=1 ./build-local-macos.command`。
- **外部宿主拉起（如 Portal Desktop 内嵌）**：可传入 `--parent-pid <PID>`（或环境变量 `BEING_PARENT_PID`），在宿主退出时自动回收子进程；同时宿主侧仍应对启动阶段设置超时并在超时时 `SIGKILL` 兜底，防止底层 C 扩展阻塞导致孤儿进程滞留。

临时签名与开发证书签名的应用身份不同。首次切换时，若系统开关与应用实际检测的结果不一致，请核对完整路径，移除该应用的旧授权条目，再添加本次构建的 `dist/Being.app` 并重启。请勿更改其他同名应用的权限。
