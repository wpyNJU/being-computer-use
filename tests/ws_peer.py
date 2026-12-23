"""Scripted replies for client tests using aiohttp's loopback TestServer."""

import struct

from aiohttp import WSMsgType, web


async def reply_to_client(request, plan, act):
    if request.headers.get("Authorization") != "Bearer fake":
        raise web.HTTPUnauthorized()
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    task = pending = None
    header = struct.Struct("!BBHHIH")
    async for msg in ws:
        if msg.type == WSMsgType.BINARY:
            if task is None or pending is not None:
                continue
            kind, _, width, height, seq, _ = header.unpack_from(msg.data)
            assert kind == 1 and width > 0 and height > 0
            jpeg = msg.data[header.size:]
            assert jpeg.startswith(b"\xff\xd8")
            reply = act(task, jpeg)
            version = task["goal_version"]
            if reply.get("type") == "error":
                await ws.send_json(dict(reply, goal_version=version, frame_seq=seq))
                break
            pending = f"{version}-{seq}"
            await ws.send_json(dict(type="action", action=reply, action_id=pending,
                                    goal_version=version, seq=seq, frame_seq=seq))
        elif msg.type == WSMsgType.TEXT:
            data = msg.json()
            match data["type"]:
                case "plan":
                    await ws.send_json(dict(type="plan_result", request_id=data["request_id"],
                                            result=await plan(data)))
                case "start_task":
                    task, pending = data, None
                    await ws.send_json({"type": "ready"})
                case "interrupt":
                    task = dict(task, guidance=data["hint"])
                case "action_ack":
                    assert data["action_id"] == pending and data["goal_version"] == task["goal_version"]
                    pending = None
                case "stop_task":
                    task = pending = None
    return ws
