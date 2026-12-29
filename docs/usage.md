# 用法与典型流程

大多数时候你不需要记工具名——直接用自然语言交代任务，助手会去调对应的工具。
这份文档把常见的说法和它们背后的工具列出来，也给出从零开一次任务的固定顺序。
下面这几类说法都能直接生效：

**看家底。** “我还剩多少积分，能开多久？”“今天拿满每日积分了吗？”助手会调
`openi_points` / `openi_points_today` / `openi_estimate_runtime`，最后这个用实时单价和
余额算出每个规格还能开多少机时。

**开卡。** “用一张 910B 开个调试任务，代码仓选 `scratch-repo-8`，跑完给我 Jupyter 地址。”
助手先 `openi_list_creation_options(job_type="DEBUG", compute_source="NPU")` 拿实时
`spec_id` 和镜像，再 `openi_start_task` 建任务，`openi_get_task` 跟状态，
`openi_task_debug_url` 取入口。

**起一个在线服务。** “把这个仓里的 `serve.py` 起成在线推理，给我一个外网地址。”
助手用 `openi_start_task(job_type="ONLINEINFERENCE", compute_source="GPU", boot_file="serve.py")`
建任务（在线推理只支持 GPU，当前账号同时只能开一个），等它 RUNNING 后用
`openi_task_service_url` 拿到 `https://<hex>.mlunotebook.openi.org.cn` 这样的地址。
容器里的服务要监听 8000 端口——平台默认把外部流量转到这个端口，且不会往容器注入
`PORT` / `SERVICE_PORT` 之类的环境变量，服务自己写死或按自己的约定读端口。这个地址在
服务预热好之前会返回 `code 99`（“The service is loading”），隔一会儿再取即可。在线
推理任务不会自动停，会一直计费，用完记得 `openi_stop_task` / `openi_delete_task`。

**临时跑一段代码。** “在云脑上跑 `print(torch.cuda.is_available())` 看看有没有卡”，或者
“开张 GCU 跑一下 `efsmi`”。助手调 `openi_run_on_card`，建任务、连 Jupyter 内核执行、
把 stdout 带回来、顺手清理，全过程你不用管任务 ID。

**传数据集和 ckpt。** “把 `./data` 传成一个数据集叫 `my-corpus`”，“把这个 20G 的
`ckpt/` 传到模型库 `llama-ft` 下”。助手先用 `openi_create_dataset` /
`openi_create_model` 建库（库名固定的 `当前账号/name` 形式），再用
`openi_upload_dataset_files` / `openi_upload_model_files` 传文件——小文件走直传、
超过 64MB 自动按 64MB 分片续传。传完返回里的 UUID 直接就是 `openi_start_task` 的
`dataset_uuid_str` / `pretrain_model_id_str`。“这个数据集还剩多少空间”用
`openi_storage_usage` 看。传文件时最好给绝对路径——`paths` 相对的是 MCP 服务进程的
工作目录，不一定是当前对话所在的目录。传之前可以 `dry_run=True` 先看一眼清单和总量。

**用平台上现成的东西。** “OpenI 上有没有能直接用的 llama 权重？”“给我找个图像分类的
数据集，拉到本地看看”。助手用 `openi_search_models` / `openi_search_datasets` 搜平台
托管的模型与数据集（关键词、类别、任务、按下载量/收藏数排序、只看官方推荐都可以），
返回里每项都带 `subject`（`owner/name`）、UUID 和体积；`openi_list_subject_files`
可以继续看某个库里的文件清单，`openi_pull_model` / `openi_pull_dataset` 把它拉到本地
（支持只拉单个文件、`dry_run` 先看体积、按大小跳过已完成文件、`max_bytes` 上限）。

如果不打算下载到本地，直接把库挂到云脑任务上更省事：`openi_start_task` 的
`dataset_uuid_str` / `pretrain_model_id_str` 既能填 UUID，也能直接填 `owner/name`
（逗号分隔多个），工具会自动换成 UUID——也就是说搜到一个公开 ckpt 后可以直接
`openi_start_task(..., pretrain_model_id_str="FoundationModel/llama_model_7B")`，
不用先把十几 GB 的权重拖下来。

**改代码再开卡。** “把这个目录传成一个新仓 `my-train`，把 `train.py` 里
`epochs=10` 改成 `epochs=1`，然后拿一张 V100 跑一遍。”助手用
`openi_create_repository` 建仓，`openi_push_repo_files` 把本地目录按原结构提交上去
（每个文件一个提交，不需要本地 git），`openi_read_repo_file` / `openi_write_repo_file`
读改写代码，再 `openi_start_task` 指定这个仓和分支。`openi_list_repo_files` 传
`path` 可以翻子目录。建仓和删仓在平台上都要跑几十秒，工具已经放宽了超时；超时不代表
失败，回查 `openi_list_my_repositories` 确认即可。想一次看全仓结构用 `openi_repo_tree`，
确认提交落地用 `openi_list_repo_commits`，整份备份到本地用 `openi_download_repo_archive`，
报问题用 `openi_create_repo_issue` / `openi_comment_repo_issue`。用完
`openi_delete_repository` 删仓。

**收拾现场。** “把我的调试任务都停掉/删掉。”助手用 `openi_list_tasks` 找到任务，再
`openi_stop_task` / `openi_delete_task`。

**收产出、查为什么排队。** “任务跑完了，把 output 里的结果拿下来”“这个任务怎么一直排队？”
助手用 `openi_task_output_dir` / `openi_task_output_files` 列任务产出的文件，
`openi_task_download_output` 把文件取下来（小文件直接读进返回，大文件给 `save_to` 流式
落盘），`openi_task_download_log` 取整份日志；任务排队、被抢占或失败时用
`openi_task_events` 看调度时间线（分配节点→拉镜像→建容器→启动→结束），
`openi_task_nodes` 看跑在哪些节点上，`openi_task_loss` 读训练 loss 曲线。注意任务输出在
平台侧是异步索引的，刚 SUCCEEDED 时可能还列不到文件，隔一两分钟重试。

想手动调工具或写脚本，命令行入口和 MCP 工具是一一对应的：

~~~bash
python -m openi_bridge.exec_on_card --code "print(1+1)"
python -m openi_bridge.exec_on_card --source GCU --code "!efsmi"
python -m openi_bridge.autopoint --status
python -m openi_bridge.install_mcp --apply
~~~

完整的 137 个工具见[工具全表](tools.md)。使用原有仓库接口时，常用流程是 `openi_whoami`
→ `openi_list_creation_options` → 选代码仓和分支 → `openi_start_task` →
`openi_get_task` / `openi_task_debug_url` → 用完 `openi_stop_task`，必要时
`openi_delete_task`。想省掉“自己找仓、自己配 spec、自己挂数据集”这几步，就先用
`openi_list_task_templates` 挑一个别人跑通的模板，再 `openi_start_task_from_template`。

调试任务 RUNNING 后，可以直接在它上面执行命令、传文件和管内核，下面示例用虚构任务 ID `123`。
`openi-bridge call openi_task_remote_shell '{"task_id":123,"command":"pwd"}'` 在容器里执行
shell 命令，`openi_task_remote_upload(task_id, path, target)` 把本地文件传到任务，
`openi_task_kernel_create` / `openi_task_kernel_run` / `openi_task_kernel_delete` 分别创建、
运行、关闭内核（`run` 要 `task_id`、`kernel_id`、`code`）。关闭 Kernel 与停止计费任务是两步。
`openi_task_kernel_delete` 只关内核，停止计费还要 `openi_stop_task`，必要时再
`openi_delete_task`。通过 `openi_accounts` 查看用户名和序号，调用业务工具时传 `whoami` 指定本次使用的账号。

## 使用 OpenI 4.0 查询和预检

`openi-bridge` 的命令行参数由桥接自己解析，与 MCP 共用同一批工具和参数；底层使用
Python API（OpenI SDK），不调用官方可执行程序。`openi-bridge task specs --json` 查询
实时规格，用 `openi-bridge tools openi_task_preflight` 可查完整签名。示例中的组织、资源和
任务 ID 均为虚构值。

```bash
openi-bridge call openi_org_list '{"can_create":"dataset"}'
openi-bridge call openi_model_list '{"owner_name":"team","visibility":"private","engine":"pytorch"}'
openi-bridge call openi_dataset_info '{"full_name_or_id":"12345678-abcd-4def-a987-123456789abc","include_readme":true}'
openi-bridge call openi_repo_info '{"full_name":"team/project","branches":true}'
openi-bridge call openi_task_specs '{"job_type":"TRAIN","compute_source":"GPU","work_server_number":2,"internet_required":true}'
openi-bridge call openi_task_preflight '{"job_type":"TRAIN","compute_source":"GPU","spec_id":71,"image_id":"demo","repo_full_name":"team/project","repo_boot_file":"train.py","datasets":["team/samples"],"work_server_number":2,"hours":3,"budget":100}'
```

用 `openi_repo_create`、`openi_dataset_create` 或 `openi_model_create` 创建资源时，
将 `org` 设为上一步确认的组织名。创建接口默认公开，创建私有资源请传 `private=true`。
需要多文件传输时，`openi_dataset_download` 和 `openi_model_download` 接受
`filename` 列表与 `max_workers`，省略文件名会下载整个资源。上传用
`file_or_folder_path` 列表，单文件允许设置 `upload_name`。路径均相对于运行工具的机器，
请在允许存放相应文件的计算端或存储端执行。已有服务端资源可直接挂载。

预检按实时规格单价、卡数、节点数和预计时长估算积分，并核对仓库分支、提交和启动文件是否存在，
以及可见性与平台返回的条件。它不会验证外部镜像实际可拉取、脚本可以成功启动或队列一定有空位。提交使用
`openi_task_create`，只传创建字段，去掉 `hours`、`budget`。请在提交前保存新的
`idempotency_key`，丢失回执时用 `openi_task_create_retrieve` 找回。预检兼容
`openi_task_create` 的创建参数，可以直接复用同一份参数；TRAIN 任务重启请用
`openi_task_clone` 克隆并指定新的幂等键，DEBUG 与 ONLINEINFERENCE 重启后跟踪返回的
`new_task_id`。

保存镜像（`image save`）会生成公开镜像，确认环境不含令牌、私有数据和权重后，须传
`--confirm-public`。

## 等待、监控和批量操作

```bash
openi-bridge call openi_list_tasks '{"query":"demo","job_type":"TRAIN","phase":["WAITING","RUNNING"]}'
openi-bridge call openi_task_wait '{"task_id":123,"until":"TERMINAL","timeout":60,"interval":5}'
openi-bridge call openi_task_monitor '{"task_id":123,"lines":50}'
openi-bridge call openi_task_diagnose '{"task_id":"123"}'
openi-bridge call openi_task_clone '{"task_id":123,"overrides":{"spec_id":72}}'
openi-bridge call openi_task_batch '{"task_ids":[123,124],"action":"query"}'
openi-bridge call openi_task_batch '{"task_ids":[123,124],"action":"stop"}'
```

任务 ID 可传数字或字符串。等待 `TERMINAL` 成功只代表已经结束，请另看 `status` 和
`task_succeeded`。等待超时不会停止计费。监控返回一次快照，检查 `partial` 与
`errors` 了解缺失项。诊断只根据已有证据给出可能原因。

克隆与批量变更默认预览。核对目标后才传 `confirm=true`，克隆时请指定新的幂等键。
批量最多 50 项，按任务 ID 去重。操作会逐项执行并回读，部分失败时请检查
`results`，只处理仍需操作的任务。重启可能计费，删除不可恢复。

## 跟随、守护、对比与同步

下面的任务 ID、仓库和路径均为合成演示，请先预览核对，避免直接对真实任务执行变更。

```bash
openi-bridge call openi_task_follow '{"task_id":123}'
openi-bridge call openi_task_guard '{"task_id":123,"budget":100,"max_hours":3,"confirm":false,"timeout":60}'
openi-bridge call openi_task_compare '{"task_ids":[123,124]}'
openi-bridge call openi_task_sync '{"task_id":123,"local_dir":"./demo","remote_dir":"output","direction":"upload","exclude":["*.tmp"],"overwrite":false,"confirm":false}'
```

`openi_task_follow` 在本次调用期间轮询任务。首次调用省略 `cursor`，响应会返回游标供下次续读；
`gap_possible=true` 表示日志可能因轮转或漏行而不连续。`openi_task_guard` 同样只在本次调用
期间轮询，`timeout=0` 时只读取一次快照。费用按平台已扣费用统计，存在结算滞后；超过
`budget` 或 `max_hours` 时不会自动停止，只有传 `confirm=true` 才实际停止任务。
`openi_task_compare` 接收 2 到 10 个任务 ID。`openi_task_sync` 的 `direction` 取
`upload` 或 `download`，可用 `exclude` 排除路径；代码同步单次最多 1000 项、单文件最大
100MB，且只写入有差异的内容。冲突默认终止，`overwrite=true` 才会覆盖；默认只预览，
传 `confirm=true` 才传输，且不会删除文件。

## 版本、诊断与配方

下面的命令和配置均为合成演示，请先预览，避免对真实任务执行变更。

```bash
openi-bridge --version
openi-bridge doctor
openi-bridge follow 123 --lines 50
openi-bridge follow 123 --cursor 42 --lines 50
openi-bridge recipe --save demo.yaml < train.yaml
openi-bridge recipe train.yaml
openi-bridge recipe train.yaml --confirm --run-id trialA
```

`--version` 输出版本，`doctor` 检查本机环境。`follow 123` 在本次调用期间轮询示例任务
`123`，支持 `--lines` 和 `--cursor`：续读时把上次返回的游标传给 `--cursor`。
`recipe` 读取 YAML 配方，默认只预览，传 `--confirm --run-id trialA` 才实际提交，
`--run-id` 标识这次运行。`recipe --save demo.yaml < train.yaml` 从标准输入读取配方并保存，
目标文件已存在时拒绝覆盖。配方最大 64KiB，`task` 字段与 `openi_task_create` 相同，
`matrix` 形如 `{spec_id: [1, 2]}`，展开的组合不可重复，最多 20 项；相同 `--run-id`
以相同参数重复提交是幂等的。`train.yaml` 示例：

```yaml
task:
  job_type: TRAIN
  compute_source: GPU
  spec_id: 71
  image_id: demo
  repo_full_name: team/project
  repo_boot_file: train.py
matrix:
  spec_id: [1, 2]
```

## 在已有任务上运行 Python 和 Notebook

以下示例用于运行中的调试或在线推理任务。路径相对 Jupyter 根目录。代码在云端执行，
其中的文件写入等副作用会保留。

```bash
openi-bridge call openi_task_remote_exec '{"task_id":123,"path":"scripts/check.py"}'
openi-bridge call openi_notebook_list '{"task_id":123}'
openi-bridge call openi_notebook_info '{"task_id":123,"path":"demo.ipynb","cell":2}'
openi-bridge call openi_notebook_run '{"task_id":123,"path":"demo.ipynb","through":3}'
```

`openi_task_remote_exec` 的 `path`、`local` 和 `code` 三选一。
执行云端 Notebook 时用 `openi_notebook_run`，`cell` 和 `through` 从 1 起算，
Markdown 单元也计入编号。默认不回写远端 Notebook，`save_remote=true` 会保存运行结果。
本地 `output` 默认不覆盖。登录账号可通过 `--whoami` 指定，或在 MCP 参数中传 `whoami`。
