"""Drive Being Computer Use via its built-in --headless localhost WebSocket IPC.

Usage:
  1) Self-contained (run in your desktop PowerShell; starts headless engine + runs all 10 tasks):
       .venv\\Scripts\\python.exe scripts\\run_office_batch.py --spawn

  2) Connect to an already-running `python -m being_cu --headless --ipc-port 8765 --ipc-token <token>`:
       .venv\\Scripts\\python.exe scripts\\run_office_batch.py --url "ws://127.0.0.1:8765/ws?token=<token>"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp

OFFICE_TASKS: list[dict[str, str]] = [
    {
        "id": "01_web_search_to_doc",
        "title": "多源信息检索 + 写入文档",
        "prompt": (
            "打开 Chrome，搜索“2026年全球AI大模型最新进展”，打开前两个靠谱的网页浏览要点，"
            "然后打开 Word 或 WPS 文字新建文档，整理成 5 条带标题的要点总结并保存到桌面命名为 AI进展汇总.docx。"
        ),
    },
    {
        "id": "02_web_table_to_excel",
        "title": "网页表格数据提取 + 写入表格",
        "prompt": (
            "在 Chrome 里搜索“世界人口排名前10的国家”，把国家名和人口数整理到 Excel 或 WPS 表格的新建工作簿里，"
            "加好表头并按人口从高到低排好，保存到桌面命名为 人口统计.xlsx。"
        ),
    },
    {
        "id": "03_multi_tab_compare",
        "title": "跨网页信息对比",
        "prompt": (
            "打开 Chrome，分别在两个标签页搜索并打开“MacBook Air M4 参数”和“ThinkPad X1 Carbon 最新款 参数”，"
            "新建一个记事本或 Word 文档，分点对比两者的重量、屏幕尺寸和续航。"
        ),
    },
    {
        "id": "04_excel_format_formula",
        "title": "表格排版 + 公式",
        "prompt": (
            "打开桌面的 人口统计.xlsx（若桌面没有则新建一个 5 行示例数据表格），把首行表头设为加粗、居中、浅灰色背景，"
            "自动调整所有列宽和行高，并在最后一行或最后一列用公式算出总计，然后保存。"
        ),
    },
    {
        "id": "05_doc_style_pdf",
        "title": "文档样式排版 + 导出 PDF",
        "prompt": (
            "打开桌面的 AI进展汇总.docx（若桌面没有则新建一篇带标题和 3 条要点的文档），"
            "把标题设为居中加粗大号字，正文设为清晰易读字号和 1.5 倍行距，给要点加上项目符号，再导出或另存为 PDF 到桌面。"
        ),
    },
    {
        "id": "06_feishu_doc_table",
        "title": "在线文档表格编辑",
        "prompt": (
            "打开飞书云文档（如果未登录则改用本地 Word/WPS 新建文档），新建一篇名为“本周工作周报测试”的文档，"
            "插入一个 3 行 4 列的表格，填入“事项/负责人/进度/备注”四列表头及 2 条示例任务，并把“进度”列加粗。"
        ),
    },
    {
        "id": "07_web_filter_sort",
        "title": "复杂网页筛选与排序",
        "prompt": (
            "打开 Chrome，搜索并进入携程或京东等网站（无需登录和下单），搜索“27寸 4K 显示器”或“上海到北京 明天 高铁”，"
            "依次勾选两个筛选条件并按价格从低到高排序，把前 3 条结果总结给我。"
        ),
    },
    {
        "id": "08_github_repo_nav",
        "title": "GitHub 仓库导航与总结",
        "prompt": (
            "打开 Chrome 访问 https://github.com/wpyNJU/being-computer-use，先查看仓库 README 内容，"
            "再切到 Commits 页面，总结最近 3 次提交改了什么。"
        ),
    },
    {
        "id": "09_file_explorer_organize",
        "title": "本地文件整理与归类",
        "prompt": (
            "打开文件资源管理器进入桌面，新建一个名为 办公测试归档 的文件夹，"
            "把桌面上的 AI进展汇总.docx、人口统计.xlsx 以及相关 PDF 文件移动进去，并按修改时间排序展示给我看。"
        ),
    },
    {
        "id": "10_calc_notepad_split",
        "title": "计算器 + 记事本多窗口协同",
        "prompt": (
            "同时打开系统计算器和记事本，用计算器依次计算 (1280 * 720) / 1024 和 3574 / 178，"
            "把两个计算结果和公式写进记事本，并将两个窗口左右并排摆放在屏幕上。"
        ),
    },
]


async def run_one_task(
    ws: aiohttp.ClientWebSocketResponse,
    req_id: int,
    task: dict[str, str],
    timeout_s: float,
) -> dict[str, Any]:
    started = time.monotonic()
    print(f"\n[{req_id}] START {task['id']} | {task['title']}", flush=True)
    await ws.send_json({"id": req_id, "command": "submit", "text": task["prompt"]})

    seen_busy = False
    outcome = "done"
    last_message = ""
    activities = 0
    deadline = started + timeout_s

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            outcome = "timeout"
            print(f"[{req_id}] TIMEOUT ({timeout_s:.0f}s) -> sending stop", flush=True)
            await ws.send_json({"id": req_id * 1000 + 9, "command": "stop"})
            # Drain briefly until idle
            try:
                async with asyncio.timeout(6.0):
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        ev = json.loads(msg.data)
                        if ev.get("type") == "status" and not ev.get("busy"):
                            break
            except Exception:
                pass
            break

        try:
            msg = await ws.receive(timeout=min(remaining, 2.0))
        except asyncio.TimeoutError:
            continue

        if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
            outcome = "disconnected"
            break
        if msg.type != aiohttp.WSMsgType.TEXT:
            continue

        ev = json.loads(msg.data)
        etype = ev.get("type")
        if etype == "status":
            busy = bool(ev.get("busy"))
            text = ev.get("text", "")
            print(f"  [status] busy={busy} text={text}", flush=True)
            if busy:
                seen_busy = True
            elif seen_busy and not busy:
                break
        elif etype == "activity":
            activities += 1
        elif etype == "message":
            role = ev.get("role", "")
            txt = str(ev.get("text", "")).strip()
            if role in ("assistant", "system") and txt:
                last_message = txt
                print(f"  [{role}] {txt[:140]}", flush=True)
        elif etype == "intervention":
            reason = str(ev.get("reason", "")).strip()
            outcome = f"intervention: {reason[:80]}"
            print(f"  [intervention] {reason[:120]} -> stopping task to keep batch moving", flush=True)
            await ws.send_json({"id": req_id * 1000 + 8, "command": "stop"})
        elif etype == "error":
            last_message = str(ev.get("error", ""))
            outcome = f"error: {last_message[:80]}"
            print(f"  [error] {last_message}", flush=True)
            break

    elapsed_s = round(time.monotonic() - started, 1)
    print(f"[{req_id}] END {task['id']} | outcome={outcome} | activities={activities} | {elapsed_s}s", flush=True)
    return {
        "id": task["id"],
        "title": task["title"],
        "outcome": outcome,
        "activities": activities,
        "elapsed_s": elapsed_s,
        "last_message": last_message[:200],
    }


async def run_batch(url: str, tasks: list[dict[str, str]], timeout_s: float, pause_s: float, out_path: Path) -> int:
    results = []
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(url, heartbeat=20.0) as ws:
            hello = await ws.receive_json(timeout=10.0)
            settings = hello.get("settings") or {}
            print(
                f"Connected to Being IPC | model={settings.get('model')} "
                f"plan_model={settings.get('plan_model')} resolution={settings.get('resolution')} "
                f"control_enabled={settings.get('control_enabled')}",
                flush=True,
            )
            for idx, task in enumerate(tasks, 1):
                res = await run_one_task(ws, idx, task, timeout_s=timeout_s)
                results.append(res)
                out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
                if idx < len(tasks) and pause_s > 0:
                    await asyncio.sleep(pause_s)

    print("\n=== BATCH SUMMARY ===", flush=True)
    for r in results:
        print(f"  {r['id']:26s} | {r['outcome']:18s} | acts={r['activities']:3d} | {r['elapsed_s']:5.1f}s", flush=True)
    print(f"Saved report -> {out_path}", flush=True)
    return 0


def spawn_headless(port: int, token: str) -> tuple[subprocess.Popen[str], str]:
    cmd = [sys.executable, "-m", "being_cu", "--headless", "--ipc-port", str(port)]
    if token:
        cmd.extend(["--ipc-token", token])
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.stdout is not None
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                raise RuntimeError(f"being_cu --headless exited early with code {proc.returncode}")
            time.sleep(0.1)
            continue
        line = line.strip()
        if line.startswith("{"):
            try:
                ev = json.loads(line)
                if ev.get("event") == "ipc_ready" and ev.get("url"):
                    return proc, str(ev["url"])
            except json.JSONDecodeError:
                pass
    proc.terminate()
    raise TimeoutError("Timed out waiting for being_cu --headless ipc_ready")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 10 office/desktop tasks via Being Computer Use IPC.")
    parser.add_argument("--url", default="", help="Existing IPC ws://127.0.0.1:<port>/ws?token=<token> URL.")
    parser.add_argument("--spawn", action="store_true", help="Spawn `python -m being_cu --headless` automatically.")
    parser.add_argument("--port", type=int, default=18765, help="IPC port when using --spawn.")
    parser.add_argument("--token", default="office-batch", help="IPC token when using --spawn.")
    parser.add_argument("--tasks", default="", help="Comma-separated 1-based indices (e.g. 1,2,3). Default: all 10.")
    parser.add_argument("--timeout", type=float, default=180.0, help="Per-task timeout in seconds (default: 180).")
    parser.add_argument("--pause", type=float, default=3.0, help="Pause between tasks in seconds (default: 3).")
    parser.add_argument("--out", default="office_batch_report.json", help="Output JSON report path.")
    parser.add_argument("--list", action="store_true", help="List tasks and exit.")
    args = parser.parse_args(argv)

    if args.list:
        for i, t in enumerate(OFFICE_TASKS, 1):
            print(f"{i:2d}. [{t['id']}] {t['title']}: {t['prompt']}")
        return 0

    selected = OFFICE_TASKS
    if args.tasks.strip():
        idxs = [int(x.strip()) for x in args.tasks.split(",") if x.strip()]
        selected = [OFFICE_TASKS[i - 1] for i in idxs]

    proc = None
    url = args.url.strip()
    try:
        if args.spawn or not url:
            if not args.spawn:
                parser.error("Provide --url <ws://...> or pass --spawn.")
            proc, url = spawn_headless(args.port, args.token)
            print(f"Spawned headless engine -> {url}", flush=True)
        return asyncio.run(run_batch(url, selected, args.timeout, args.pause, Path(args.out)))
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
