# 采集板的现场总线调试与测点接续

回放目录使用本地合成设备和事件。约定见 [设备资料](protocol.md)，其中说明实体、事件以及如何解释相应的现场观测。

需要 Python 3.11 标准库。运行 `python3 bench.py` 查看设备与观测数量，运行 `python3 -m unittest discover -s tests -v` 核验资料关联和本地 HTTP 往返。用 `python3 bench.py --listen 8765` 启动回放台，终止进程即可关停。可用 `--scene` 指定同格式的另一份回放。

## 现场调试与重新投用

`commission.py` 在回放资料上建立归属与核对模型，回答：一条采样当时挂在哪块物理板、哪条线路、按什么配置解释；哪次换板已经能交付；并行提交的调试意向是无关施工、已发生的物理换接还是尚未确认的写入。归属代次只随已观测的物理接换划分，旧板离线补来的脉冲仍归旧归属。

运行 `python3 commission.py` 打印检修报告，`--json` 输出机器可读结果。核对规则：板上回应确认板号，双向线路探测确认接妥，配置回读与线路约定一致确认通道解释，同一可达组内地址唯一才允许下发；修改后回读与线路观察相互印证才开放测点。

`service.py` 是给采集端的接入服务，只在本机回环侦听：`GET /ownership`（当前归属与待查状态）、`GET /points`（测点开放，`?at=` 可回看）、`GET /history`（改造前后测点沿革）、`GET /readings`（历史读数按记录时的物理接线解释）、`GET /intents`、`GET /conflicts`、`GET /swaps`、`GET /topology`（可达组与下发前核对）。用 `python3 service.py --listen 8766` 启动；加 `--from http://127.0.0.1:8765` 可改从运行中的回放台取数。
