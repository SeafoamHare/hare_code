import asyncio
import json

# 把一個 dict 序列化成一行 JSON 寫回
async def send(writer: asyncio.StreamWriter, obj: dict) -> None:
    writer.write(json.dumps(obj).encode() + b"\n")
    await writer.drain()

# 每行解析成 JSON；壞掉的行回錯誤，但不斷線
async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while line := await reader.readline():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            await send(writer, {"error": f"parse error: {e}"})
            continue
        if msg.get("cmd") == "ping":
            await send(writer, {"ok": True, "reply": "pong"})
        else:
            await send(writer, {"error": "unknown cmd"})
    writer.close()

# 啟動伺服器並永遠等待
async def main() -> None:
    server = await asyncio.start_server(handle, "127.0.0.1", 7437)
    async with server:
        await server.serve_forever()

asyncio.run(main())