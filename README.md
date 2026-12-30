# openi-bridge

[![tests](https://github.com/lvyufeng/openi-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/lvyufeng/openi-bridge/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

[OpenI 启智社区](https://openi.pcl.ac.cn)（鹏城云脑普惠算力）的 [MCP](https://modelcontextprotocol.io)
服务器。装上之后，在 **Claude Code / Codex / dsh / Cursor** 里直接说人话就能开卡、
跑训练、取产物，不用记住任何工具名。

> `www.openi.org.cn` 只是社区门户，真正的算力平台是
> [openi.pcl.ac.cn](https://openi.pcl.ac.cn)，本工具对接的是后者。

## 能做什么

- **查**：账号、积分余额、实时可开的规格与镜像、平台在线的算力中心
- **开**：调试 / 训练 / 批量推理 / 在线推理任务；也能在卡上直接跑一段代码并取回 stdout
- **看**：任务状态、日志、调度时间线、loss 曲线、Jupyter / TensorBoard / 服务地址
- **收**：产物列清单、下载、整包打 zip、转存成数据集或模型库长期留存
- **代码仓**：建仓、读写文件、提交历史、issue、tag/release/label/collaborator
- **数据**：建数据集/模型库、上传（>64MB 自动分片续传）、检索、拉回本地
- **积分**：每日算力积分自动领取（零净消耗），可挂定时任务

共 **137 个工具**，完整列表见 [`docs/tools.md`](docs/tools.md)。提交前可用 `openi_task_preflight` 检查规格、挂载和预算。运行后可等待、监控、诊断任务，在已有调试环境执行脚本和 Notebook，或预览克隆与批量操作。

## 0.2.0 更新日志

- 工具从 86 个增至 137 个，新增已有任务交互、代码仓、数据集与模型库、任务模板等能力，完整列表见 [`docs/tools.md`](docs/tools.md)。
- 新增独立 CLI，可列出工具、查看参数并用 JSON 调用，与 MCP 共用同一套工具。桥接基于 `openi==4.0.0` 的 Python SDK，自身不调用官方 `openi` CLI。
- 工作流覆盖预检、创建、监控诊断、执行和产物转存。升级请运行 `pip install -U openi-bridge`，最低要求 `mcp>=1.26.0`，升级后重启客户端。

## 安装

需要 Python ≥ 3.10。安装或升级：

```bash
pip install -U openi-bridge
```

从 PyPI 安装会一并安装 `mcp>=1.26.0` 与 `openi==4.0.0`。旧环境若仍固定在 `mcp==1.9.0`，请先解除固定再升级。

**1. 拿一个令牌。** 打开 https://openi.pcl.ac.cn/user/settings/applications 新建访问令牌，
写进 `~/.openi/token.json`（注意权限，见下）：

```json
{ "endpoint": "https://openi.pcl.ac.cn", "token": "你的令牌" }
```

**2. 装一份不依赖当前目录的运行时。**

```bash
python3 -m venv ~/.local/share/openi-bridge/venv
# 发布版
~/.local/share/openi-bridge/venv/bin/pip install -U openi-bridge
# 或从本地源码安装
~/.local/share/openi-bridge/venv/bin/pip install -e /path/to/openi-bridge
```

**3. 注册到你的客户端。** 自带的安装器会把启动命令算成绝对路径，一次写进四个客户端
（装了几个就配几个），改前自动备份：

```bash
# 先干跑，看会写什么
~/.local/share/openi-bridge/venv/bin/python -m openi_bridge.install_mcp
# 确认无误再真写
~/.local/share/openi-bridge/venv/bin/python -m openi_bridge.install_mcp --apply
```

| 客户端 | 配置位置 |
| --- | --- |
| Claude Code | `~/.claude.json`（走 `claude mcp add -s user`） |
| Codex | `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`；多份 home 都写） |
| dsh | `$DSH_HOME/profiles/<profile>/cordis.patch.yml`（每个 profile 一份） |
| Cursor | 用户 profile（走 `cursor --add-mcp`） |

**4. 重启客户端并验证。** `claude mcp list` 应显示 `openi-bridge ✔ Connected`，
然后随便找个目录问一句"OpenI 上现在有哪些卡能开、我还剩多少积分"。

配置里**只有启动命令、没有令牌**，运行时从 `~/.openi/token.json` 读，所以换令牌不用改配置。
要手工配某一个客户端（四个客户端的配置形状互不相同，其中两个会拒绝最直觉的写法），
见 [`docs/install.md`](docs/install.md)。

## 用法

大多数时候不用记工具名，直接说需求：

```
用一张 910B 开个调试任务，代码仓选我的 xxx，跑完给我 Jupyter 地址
在云脑上跑 print(torch.cuda.is_available()) 看看有没有卡
把 ./data 传成一个数据集叫 my-corpus
这个任务跑完了，把输出里的 ckpt 转成模型库存起来
我还剩多少积分，能开多久？
```

### 终端用法

不带参数运行 `openi-bridge` 会启动 MCP stdio 服务。命令行由桥接自己解析，与 MCP 共用同一套工具；加入参数后可以列出工具、查看参数，或用 JSON 调用工具。下面的 123 是示例任务 ID。

```bash
openi-bridge tools
openi-bridge tools openi_task_kernel_run
openi-bridge call openi_task_remote_shell '{"task_id":123,"command":"pwd"}'
openi-bridge call openi_task_kernel_list '{"task_id":123}' --whoami 2
```

`call` 也接受 `-` 从标准输入读 JSON。业务失败退出码为 1，参数错误为 2。
还可以直接使用桥接命令，例如 `openi-bridge login`、`openi-bridge whoami`、
`openi-bridge task specs --json`。
桥接使用 `openi==4.0.0` 的 Python SDK。pip 安装 SDK 时也会带上官方 `openi` 命令，
但桥接自身不调用官方 CLI。业务命令默认输出缩进 JSON，`--json` 输出单行 JSON。
用 `openi-bridge login` 保存多个账号，`--whoami` 只影响当前调用，
`openi-bridge whoami --switch 2` 会修改默认账号。
保存镜像会公开环境。确认可以公开后，给 `openi-bridge image save` 传入
`--confirm-public`。使用 MCP 或 `call` 调用 `openi_image_save` 时，需传入 `confirm_public=true`。

要自动开卡、执行再清理，或查询每日积分，可直接用原有入口。

```bash
python -m openi_bridge.exec_on_card --code "!npu-smi info"
python -m openi_bridge.autopoint --status --whoami 2
```

更多说法与背后的工具、以及从零开一次任务的固定顺序，见
[`docs/usage.md`](docs/usage.md)。

## 工具

按用途分八组，完整参数与说明见 [`docs/tools.md`](docs/tools.md)。

| 分组 | 用途 | 数量 |
| --- | --- | --- |
| 账号与积分 | 选择账号、查组织权限、看余额、领每日积分、离线诊断、通知 | 13 |
| 算力与规格 | 按镜像和节点数选规格、估算机时、保存镜像与查询进度 | 11 |
| 开卡与跑代码 | 预检、创建、找回和克隆任务、批量操作 | 13 |
| 已有任务交互 | Shell、脚本、文件、Python Kernel 和 Notebook | 17 |
| 看任务 | 等待、监控、诊断、日志、产物下载与转存 | 25 |
| 代码仓 | 个人与组织仓、读写、issue、仓库治理面、找别人的仓 | 30 |
| 数据集与模型库 | 创建、组织筛选、README、多文件传输 | 24 |
| 任务模板 | 别人配好的一键开任务模板 | 4 |

通过 MCP 或 `openi-bridge call` 调用 `openi_task_clone` 或批量变更时，默认只预览。
传入 `confirm=true` 才提交。单任务操作遵循各自的执行规则。

用 `openi-bridge doctor` 检查本机依赖和工具数量，或用 `openi-bridge follow 123` 跟踪日志。
任务对比、费用守护、目录同步和 YAML 批量创建的示例见[使用指南](docs/usage.md)。

改状态的工具（停 / 重启 / 删）都会**回读确认**状态真的变了——任务在 RUNNING 时按分钟
计费，把"请求已受理"当成"已经停了"是要花钱的。

## 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/tools.md`](docs/tools.md) | 137 个工具的完整表格与参数 |
| [`docs/usage.md`](docs/usage.md) | 常见说法与典型流程（自然语言 → 工具） |
| [`docs/install.md`](docs/install.md) | 四个客户端的手工配置片段 |
| [`docs/compute.md`](docs/compute.md) | 算力与镜像：有哪些卡、怎么选镜像 |
| [`docs/billing.md`](docs/billing.md) | 计费规则与用量约束 |
| [`docs/points.md`](docs/points.md) | 积分规则与每日自动领取 |
| [`docs/run-on-card.md`](docs/run-on-card.md) | 在卡上跑一段代码的原理与限制 |
| [`docs/limits.md`](docs/limits.md) | 参数上限与防呆 |
| [`docs/platform-notes.md`](docs/platform-notes.md) | 平台接口行为、字段与踩坑记录（改代码前先看） |
| [`docs/verified-outputs/`](docs/verified-outputs/) | 各厂商卡的 SMI 原始输出与端到端实测记录 |

## 开发

```bash
pip install -e ".[dev]"
pytest
```

测试**不依赖网络与令牌**，覆盖的是"错了会悄悄报成功"的那几处逻辑：

- `tests/test_resources.py` —— 镜像可信度闸门（未核实/形态不对的 `image_id` 不得覆盖
  平台默认镜像）、离线算力目录与实测清单的一致性、README 与工具表的一致性、四个客户端的
  配置片段形状
- `tests/test_safety_rails.py` —— 分片续传编号校验（稀疏编号必须报错而不是跳片）、
  任务停止/删除的回读确认、内核执行状态（`abort` 不得算成功）、翻页终止、下载覆盖保护、
  清理失败不得报成功
- `tests/test_v4.py`、`tests/test_cli.py`、`tests/test_card_accounts.py` 覆盖 SDK 请求与回执找回、文件传输、Kernel、镜像公开确认、账号隔离和命令行参数检查。

## 已知限制

- **同时只能有 1 个 running DEBUG 任务**；在线推理同样只能 1 个（平台限制）
- **在线推理只支持 GPU**。原有 `openi_start_task` 按 8000 端口配置。通过 `openi_task_create` 可同时指定 `service_endpoint` 和 `port`，SDK 接受 8000 到 8800，实际可用范围取决于平台。
- **METAX-GPGPU 至今未验证**：连测 9 次都没调度到卡，看不出真有沐曦资源池
- 平台对任务输出是**异步索引**的，刚跑完可能还列不到文件，等一两分钟再试
- 细节与更多约束见 [`docs/limits.md`](docs/limits.md) 与
  [`docs/platform-notes.md`](docs/platform-notes.md)

## License

[MIT](LICENSE)
