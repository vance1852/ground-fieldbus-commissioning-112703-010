"""采集端接入服务：当前归属、待查状态与历史读数解释。

只在本机回环地址侦听。数据来自本地回放资料（bench.py 的场景文件），
也可用 --from 指向正在运行的回放台，按其 /devices 与 /events 重建世界观。

  GET /ownership   每个端口的当前归属、核对状态与迟到补录（采集端据此入账）
  GET /points      各线路通道当前是否开放；?at=<秒> 可回看任一时刻
  GET /history     各线路的归属沿革与测点开放区间（改造前后对比）
  GET /readings    历史脉冲按记录时的物理接线与配置解释；?line=<线路> 过滤
  GET /intents     并行调试意向的分类：无关施工 / 已换接 / 未确认写入
  GET /conflicts   地址重号窗口与作用对象不明的 ack
  GET /swaps       每次接换是否已核对到可以交付
  GET /topology    当前可达组、同组对象与各端口下发前核对
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from bench import load_scene
from commission import ROOT, World, load_json


def fetch_rows(base):
    """从运行中的回放台接续拉取全部观测。"""
    rows, cursor = [], 0
    while True:
        with urlopen(f"{base}/events?after={cursor}&limit=100", timeout=4) as reply:
            page = json.load(reply)
        rows.extend(page["events"])
        if page["cursor"] <= cursor:
            break
        cursor = page["cursor"]
    return rows


def build_world(args):
    if args.from_url:
        base = args.from_url.rstrip("/")
        with urlopen(f"{base}/devices", timeout=4) as reply:
            devices = json.load(reply)
        rows = fetch_rows(base)
    else:
        devices = load_json(args.devices or ROOT / "devices.json")
        rows = load_scene(args.scene)
    policy = load_json(args.policy or ROOT / "policy.json")
    return World(rows, devices, policy)


def make_service(world, port):
    class Handler(BaseHTTPRequestHandler):
        def output(self, status, contents):
            data = json.dumps(contents, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            routes = {
                "/ownership": lambda: world.ownership(),
                "/points": lambda: self._points(query),
                "/history": lambda: {"now": world.now, "lines": {
                    line: world.line_history(line)
                    for line in world.policy.get("lines", {})}},
                "/readings": lambda: self._readings(query),
                "/intents": lambda: {"now": world.now,
                                     "intents": world.classify_intents()},
                "/conflicts": lambda: {"now": world.now,
                                       "windows": world.conflicts,
                                       "acks": [world.ack_scope(a) for a in
                                                world.by_kind.get("ack", [])]},
                "/swaps": lambda: {"now": world.now, "swaps": world.swaps()},
                "/topology": lambda: world.topology(),
            }
            handler = routes.get(url.path)
            if handler is None:
                self.output(404, {"error": "路径不存在"})
                return
            try:
                self.output(200, handler())
            except ValueError as exc:
                self.output(400, {"error": str(exc)})

        def _points(self, query):
            if "at" not in query:
                return {"now": world.now, "points": world.points()}
            try:
                at = int(query["at"][0])
            except ValueError:
                raise ValueError("at 须为场站秒整数")
            return {"now": world.now, "at": at, "points": world.points(at)}

        def _readings(self, query):
            rows = world.readings()
            if "line" in query:
                rows = [r for r in rows if r["line"] == query["line"][0]]
            return {"now": world.now, "readings": rows}

        def log_message(self, fmt, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    cli = argparse.ArgumentParser(description="采集端接入服务")
    cli.add_argument("--listen", type=int, default=8766, help="侦听的本机端口")
    cli.add_argument("--scene", type=Path, help="其他符合协议的观测记录")
    cli.add_argument("--devices", type=Path, help="设备表（默认随场景）")
    cli.add_argument("--policy", type=Path, help="业务约定（默认随场景）")
    cli.add_argument("--from", dest="from_url",
                     help="改从运行中的回放台（如 http://127.0.0.1:8765）取数")
    args = cli.parse_args()
    world = build_world(args)
    with make_service(world, args.listen) as server:
        print(f"接入服务监听 127.0.0.1:{server.server_port}（资料时刻 t={world.now}）",
              flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
