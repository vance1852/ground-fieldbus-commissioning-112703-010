# 设备资料

`devices.json` 记录端点和设备能力。`policy.json` 记录已约定的业务配置。`observations.ndjson` 是按回放顺序逐行保存的原始记录。每行有 `seq`、`device`、`kind`。从 1 开始的 `seq` 只标识回放顺序，独立于设备时间。`refs` 是原始记录间已知的引用，用来定位同批材料。

回放台只在回环地址侦听。`GET /devices` 读取设备表。`GET /events?after=0&limit=16` 取 `seq` 大于游标的接续记录，返回事件和新游标。`POST /commands` 接收含设备、动作与命令标识的 JSON 对象，字段为 `device`、`action`、`id`，其他字段随动作约定。它返回的是回放通道的收件凭据，设备物理动作由回放中的设备观测给出。接收任意命令不会改变记录。

probe 的 bus、direction、unit、address 与真实 connection 只确认指定时间看到的路径。bus bridge 开启时两段成为同一可达范围。board id 为厂家稳定板号，patch 表示有接换事实，install 是每次物理关系的独立代次。intent 是离线手持提出的改线或配置尝试，字段 base 是它先前看到的安装代次。ack 可以来自短地址，不证明命令确实只给预期主板。readback 按板号、端口、代次、地址和 measurement 支持确认配置。pulse retaining install 经旧机缓存后仍可补交。设备有效性的历史区间随已观测的物理变化划分，不使用任务抵达服务器的时间。各时间均为场站秒。
