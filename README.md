# 管理入口试改台（本地 HTTP 网关）

值班员远程改网关时，最怕的是管理入口断线后改不回来。这个项目提供一个本地
Flask 网关 + 网页控制台：先在**限时试改**里把管理入口临时指向新目标，只有经
本次试改路径探测成功，才能在限时内确认并落库；超时、取消或进程重启都会自动
恢复上次已确认的目标。

## 快速开始

```bash
docker compose up --build -d
# 打开 http://localhost:8000
```

首次启动会在 SQLite 中写入两个默认目标（`http://mock-normal:8080`）。数据保存
在命名卷 `gateway-data` 的 `/data/gateway.db` 中，重建容器不会丢失已确认配置。

预置的转发目标：

| 预置 | 容器地址 | 行为 |
| --- | --- | --- |
| 正常 | `http://mock-normal:8080` | 立即返回 200 |
| 慢响应 | `http://mock-slow:8080` | 约 5 秒后返回 |
| 不可达 | `http://mock-unreachable:8080` | 该端口无监听，连接被拒绝 |
| 故障注入 | `http://mock-faulty:8080` | 按请求路径制造断流/半截错误页/分块截断/慢发 |

`mock-faulty` 用路径选择故障类型，便于在浏览器或 curl 里经 `/app` 验证转发健壮性
（先把业务目标保存为 `http://mock-faulty:8080`，再访问对应路径）：

| 路径 | 上游行为 | 网关正确应答 |
| --- | --- | --- |
| `/truncated` | 200 + Content-Length，正文只发一半后断开 | 502 |
| `/truncated-404` | 404 + Content-Length，错误页只发一半后断开 | 502（不是空正文 404） |
| `/chunked-cut` | 200 + 分块传输，缺少结束块即断开 | 502 |
| `/slow-drip` | 200 + Content-Length，每 0.5 秒发 1 字节、数据不停 | 到达转发时限即 502 |
| `/not-found` | 完整规范的 404（含完整正文） | 原样 404 |
| `/server-error` | 完整规范的 500（含完整正文） | 原样 500 |
| 其他路径 | 普通 200 | 原样 200 |

在网页“发起试改”里点预置按钮即可填入地址。确认时限默认 60 秒，可通过
`DEADLINE_MIN_SECONDS` / `DEADLINE_MAX_SECONDS` 调整范围。

## 网页与接口

打开 `/` 是控制台，包含：

- 当前“已保存”和“实际生效”的管理入口目标，以及业务入口目标；
- 发起试改（目标 + 确认时限，同一时间只允许一笔试改）；
- 进行中试改的倒计时、探测框和“确认并保存 / 取消试改”；
- 业务入口独立保存；
- 最近的配置审计记录。

网关转发路径：

| 路径 | 用途 |
| --- | --- |
| `/mgmt/...` | 管理入口流量。试改期间临时指向候选目标，确认前不落库 |
| `/app/...` | 业务入口流量，使用已保存的业务目标 |
| `/mgmt-trial/<试改编号>/probe?path=/x` | 唯一计入确认的探测路径，绑定当前试改并转发到候选目标 |

JSON 接口（控制台使用，也可用 curl）：

```bash
curl -s localhost:8000/api/status
curl -s -X POST localhost:8000/api/trials -H 'Content-Type: application/json' \
  -d '{"target":"http://mock-normal:8080","deadline_seconds":60}'
curl -s 'localhost:8000/mgmt-trial/<id>/probe?path=/health'
curl -s -X POST localhost:8000/api/trials/<id>/confirm
curl -s -X POST localhost:8000/api/trials/<id>/cancel
curl -s -X POST localhost:8000/api/config/business -H 'Content-Type: application/json' \
  -d '{"target":"http://mock-slow:8080"}'
curl -s 'localhost:8000/api/history?limit=20'
```

## 安全规则（代码中的实现位置）

| 规则 | 实现 |
| --- | --- |
| 同一时间只开一笔试改 | `TrialManager._trial` 单槽位 + 状态锁；第二笔返回 409 |
| 确认前候选目标不落库 | 候选只存在进程内存的 `Trial` 中；SQLite 只写确认值 |
| 只有本次试改路径的探测成功才能确认 | `/mgmt-trial/<id>/probe` 绑定当前试改编号；探测结果必须 `ok`、属于同一试改、且在时限内完成（`TrialManager.probe`） |
| 确认须在限时内 | `TrialManager.confirm` 用单调时钟校验 `expires_mono` |
| 超时回退 | 每次读取路由/状态时 `_expire_locked` 丢弃过期试改；管理入口回到已保存值 |
| 重启回退 | 试改状态只在内存；启动时 `ConfigStore.discard_open_trial` 清掉上次未确认的标记并记审计 |
| 晚到的探测不能用于下一笔 | 探测结果带发起时的试改编号，完成时编号或时限不匹配即丢弃（`counts_for_confirmation=False`） |
| 试改期间可改业务入口 | 业务目标直接写 SQLite，独立于管理试改快照 |
| 管理回退保留业务改动 | 回退/超时/确认都只操作 `management_target` 键 |

另外：

- 单进程约束：试改状态在进程内存中，因此同一数据库只允许一个网关进程。
  `gateway/instance_lock.py` 用 `flock` 拒绝第二个进程；Dockerfile 固定
  `--workers 1`。
- 目标地址校验：只允许 `http`/`https`，拒绝带用户名密码、片段和空白的目标；
  探测路径只能是相对路径，防止绕过候选目标。
- 探测与转发都不自动跟随上游 3xx，真实应答（含 4xx/5xx）原样返回；只有 2xx/3xx
  才算探测成功。
- **上游正文完整性与转发时限**（`gateway/forwarding.py`）：收到上游响应头后开始
  计时，整份正文必须在 `FORWARD_TIMEOUT_SECONDS` 内收完。实现用单调时钟维护总
  截止时间并在每次底层读取前校验，同时把 socket 空闲超时收紧为剩余预算——因此
  上游即使持续不断地慢速发小字节，也无法靠“每次读都有数据”无限续命。声明的
  Content-Length 未收齐、分块响应缺少结束零块、或正文超过总时限，都会停止读取、
  关闭本次上游连接并返回 502（不会把半截正文或空正文的错误状态透传出去）；完整
  应答（含 4xx/5xx）按原状态码和正文转发。
- 每次试改开始、探测、确认、超时、取消、重启丢弃都会写审计记录。

## 本地开发与自测

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q                       # 44 个自测
python wsgi.py                  # 开发时直接跑（默认 :8000，数据库 /data）
```

自测使用真实的 Flask 应用、真实 SQLite 文件和本地真实 HTTP 上游，没有 mock
转发路径；覆盖正常确认、失败/500/超时探测、单笔试改、超时回退、进程重启回退、
晚到探测隔离、业务改动保留、网关路由、输入校验、单实例锁，以及上游正文完整性：
Content-Length 截断、半截 404、分块缺结束块、持续慢发触发正文总时限、完整
4xx/5xx 原样转发（故障上游用裸 socket 精确控制字节流，见 `tests/helpers.py`）。

## 配置项

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `GATEWAY_DB` | `/data/gateway.db` | SQLite 路径 |
| `DEFAULT_MANAGEMENT_TARGET` | `http://mock-normal:8080` | 首次启动的默认管理目标 |
| `DEFAULT_BUSINESS_TARGET` | `http://mock-normal:8080` | 首次启动的默认业务目标 |
| `PRESET_TARGETS` | 三个预置 | JSON 数组，覆盖网页预置按钮 |
| `DEADLINE_MIN_SECONDS` | `5` | 确认时限下限 |
| `DEADLINE_MAX_SECONDS` | `300` | 确认时限上限 |
| `PROBE_TIMEOUT_SECONDS` | `10` | 单次探测超时 |
| `FORWARD_TIMEOUT_SECONDS` | `10`（compose 内默认） | 转发请求超时；响应头到达后，整份正文也必须在该秒数内收完 |

## 目录

```
gateway/
  app.py             Flask 路由、网页、转发
  trial.py           单笔试改状态机（确认/回退/晚到隔离）
  config_store.py    SQLite 配置与审计
  forwarding.py      HTTP 转发与探测
  validation.py      输入校验
  instance_lock.py   单进程锁
  templates/panel.html, static/
mocks/app.py         预置正常/慢/不可达/故障注入上游（后者按路径制造断流等）
tests/               自测
docker-compose.yml   gateway + 三个预置上游
```

## 已知限制与余项

- **本环境没有 Docker**，`docker compose up --build` 与镜像构建未在本机实测；
  compose 文件经过 YAML 结构校验。改动已用与容器内一致的 gunicorn +
  `mocks/app.py` 真实上游做端到端验证（正常下载、断流、半截 404、分块截断、
  慢发超时、完整 4xx/5xx 透传），但请在有 Docker 的机器上再跑一次
  `docker compose up --build`，然后在浏览器经 `/app` 访问上表里的故障路径复核。
- 试改状态在单进程内存中，不支持多副本/多 worker 横向扩展（设计如此，且有
  启动锁保护）。
- 网页没有身份认证，定位为“本地值班台”，不要直接暴露到公网；生产使用应在
  前面加认证/反代。
- 网关按普通反向代理转发，不重写上游返回的 `Location`/HTML 内绝对链接；若
  目标应用本身依赖绝对 URL，需要额外配置。
- 未实现：多用户并发操作锁、试改历史列表（只保留最近审计）、WebSocket 实时
  推送（网页用 2 秒轮询）。
