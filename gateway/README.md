# 自部署 Qwen4 网关

桌面端通过一条 `/ws/cua` 连接接收执行动作、发送规划请求。执行与规划共用你部署的视觉语言模型，网关不包含模型权重。语音由桌面端直接发给单独配置的转写服务，网关只会收到转写后的文字。

所有推理请求都发送 `chat_template_kwargs.enable_thinking=false`，上游需使用支持此参数的 OpenAI 兼容接口及 Qwen4 模板。网关只解析最终 JSON，不接受截断的输出。

## 部署

准备 Python 3.11 或更高版本，在仓库根目录执行。网关本身只依赖 aiohttp。

```sh
python -m pip install 'aiohttp>=3.11,<4'
export QWEN_BASE_URL=http://127.0.0.1:8000/v1
export QWEN_MODEL=qwen4-35b-a3b
# 将密钥管理器生成的随机密钥填在此处和桌面端的网关密钥栏
export GATEWAY_TOKEN='replace-with-random-secret'
python -m gateway --host 127.0.0.1 --port 8790
```

- `GATEWAY_TOKEN` 为必填项。每条连接都需要 `Authorization: Bearer <GATEWAY_TOKEN>`。请通过安全渠道将同一密钥配置到桌面端。
- `QWEN_BASE_URL` 必填。上游需支持 `POST /chat/completions`、多图输入和 JSON 对象输出。模型名填实际部署别名。建议在推理服务上关闭长推理输出，并为执行与规划预留并发容量。可通过 `QWEN_API_KEY` 提供上游密钥。
- 客户端传来的模型名不会覆盖服务端设置。网关不配置备用模型，也不会将输入画面、对话或模型输出写入日志。请另外核查推理服务和代理的日志策略。

跨设备使用时，在反向代理上配置 TLS 和 WebSocket 升级，转发到上述回环地址。也可以用有效证书直接提供 WSS 服务。

```sh
python -m gateway --host 0.0.0.0 --port 8790 --cert /path/fullchain.pem --key /path/privkey.pem
```

证书和私钥也可由 `TLS_CERT`、`TLS_KEY` 指定。只允许本机回环地址无 TLS 监听。跨主机上游也建议使用 HTTPS。请将监听范围限制在可信网络。

桌面端填写 `wss://your-host.example:8790/ws/cua`，同机开发可用 `ws://127.0.0.1:8790/ws/cua`。网关不会直接操作电脑，模型动作仍需桌面端执行。

## 同一连接上的执行与规划协议

### 执行

桌面端发送 `start_task`，带上 `task_id`、`goal_version`、`goal`、`mode`、`os` 和屏幕尺寸，网关回复 `ready`。二进制帧由大端头 `!BBHHIH` 和 JPEG 组成，依次是类型 1、标志、宽、高、帧序号和保留值。同一任务内帧序号递增。坐标范围为当前画面的 0 到 1000。

网关每次返回一个 `action` 对象，包含 `action_id`、`goal_version`、`seq` 和 `frame_seq`。桌面端以 `action_ack` 回传动作 ID 和结果，之后用新画面继续。网关跳过旧帧以避免重复点击。

策略变化时用 `interrupt` 传入 `hint`。切换目标时重新发送 `start_task`，重置执行状态并清空旧帧。发送 `stop_task` 可停止执行，保留连接以便验收和重新规划。最近 16 帧仅保留在内存中，直到被替换、启动新任务或断开连接。

### 规划

可在任务开始前、执行期间或停止后发送 `plan`。每个请求用唯一的 `request_id` 关联回复，可与执行期间的画面帧交错发送。网关按收到请求时的状态读取引用帧，无需再次上传画面。

```json
{
  "type": "plan",
  "request_id": "p1",
  "kind": "plan",
  "system": "根据画面评估当前进展，返回 JSON",
  "context": {"goal": "检查任务是否完成"},
  "frame_seqs": [42, 44]
}
```

- `kind` 支持 `intent`、`plan`、`review`、`zoom`。`frame_seqs` 可引用最近 16 帧中的最多两帧，包括执行模块跳过的帧。
- 也可通过 `images` 传递 Base64 JPEG 数组，适合首次意图理解、局部放大和最终验收。引用帧排在显式图片之前，总计最多三张，每张不超过 3 MiB。
- 成功返回 `plan_result` 和 JSON 对象 `result`，失败返回 `error` 和 `message`，两者均携带原请求 ID。引用失效时可改用最新帧或重新附图。
- 每条连接最多同时处理 4 个规划请求。发送 `{"type":"cancel_plan","request_id":"p1"}` 单独取消一个请求，取消后不再回复。上游执行请求限时 8 秒，规划请求限时 10 秒，均含排队时间。
