# 个人 GPU 任务台

启动授权、队列顺序和调度服务都在本人服务器，通过 Inspire Queue app 的「任务」页查看与操作。**网页端已下线**：访问旧的本地地址只会看到下线说明，任务数据不受影响。代码快照、输入校验和逐步执行规则继续有效。

## macOS 桌面小面板

运行 `python3 scripts/package-widget.py` 生成 `~/results/gpuq-launcher/GPU任务台-桌面小组件-macOS.zip`。在 Mac 解压并双击“安装桌面小组件.command”，由系统自带 `osacompile` 将源码编译为 `~/Applications/GPU 任务台小组件.app`，使用本机临时签名，创建桌面入口，并启用登录 Mac 后自动打开。无需安装 Python、Node 或 Xcode。

已安装的小面板可直接双击新版包中的“开启开机自启动.command”；关闭用“关闭开机自启动.command”。自启动使用本人的 `~/Library/LaunchAgents/work.markflow.gpuqueue.widget.linlishuo.autostart.plist`，仅在图形桌面登录时打开一次应用，没有 KeepAlive，不会在手动退出后反复拉起。关闭自启动不退出面板、不停止服务器任务。卸载前先关闭自启动，再删除应用和桌面入口。自动打开只连接、显示状态，GPU 任务继续等待本人在 app 中点击“开始”。实现依据见 [Apple LaunchAgent 说明](https://github.com/apple-oss-distributions/launchd/blob/main/man/launchd.plist.5)。

面板可拖动、记忆位置，默认位于普通窗口下方的桌面层，可勾选“置顶”。显示连接状态、运行/排队/待启动数量与当前任务；提供打开 app、连接/断开及选择 SSH 配置。SSH 在后台使用本人已有 agent/keychain 凭据；需要本人登录时，点“完成登录”才打开登录窗口。面板读取共享的配置路径/端口偏好，不保存密码或私钥。

状态每约 5 秒从任务台读取，断开仅终止本面板创建的 SSH 子进程，不能关闭由其他窗口维护的连接；退出面板不停止服务器任务。HTTP 请求使用临时私有文件接收，避免大日志响应填满管道卡住窗口。连接状态模型测试覆盖身份核对、已有通道复用、端口冲突、登录回退、断开后的迟到响应与子进程归属。

从 1.1.0 起，面板有“检查更新”按钮，打开独立的更新窗口，显示当前版本、新版说明和下载/安装状态。启动时和每隔 6 小时检查公开 GitHub 更新信息；发现新版本只提示，由用户点击“下载并安装”。更新器核对版本、受信任下载地址、文件大小、SHA-256 和 ZIP 文件清单后，在本机编译并签名新版；准备好后才请求当前面板退出。独立更新器等待旧面板关闭，再替换和重开，保留旧版备份、SSH/位置/自启动偏好。更新器仅更新 Mac 客户端，不启动服务器 GPU 任务。进程识别按本人应用路径和 bundle ID，使用 [Apple NSRunningApplication](https://developer.apple.com/documentation/appkit/nsrunningapplication) 请求退出。

发布更新时，递增 `launchers/macos/widget/release.json` 的三段版本号并写更新说明，运行 `python3 scripts/package-widget.py`。将产出的 `~/results/gpuq-launcher/github-profile/` 下列文件在同一次提交中发布到 `Ferryyer/Ferryyer` 的 `main`：`downloads/GPU-Queue-Widget-<版本>-macOS.zip`、`downloads/GPU-Queue-Widget-macOS.zip`、`downloads/SHA256SUMS`、`updates/gpu-queue-widget.json`。每个已发布的版本文件保持不变，新内容须增加版本号；不要只推源代码而遗漏安装包和更新信息。`--output-dir` 可指定其他打包目录。首次从旧版升级需要下载并安装一次 1.1.0，之后即可通过更新窗口升级。

当前开发服务器为 Linux；已检查脚本语法并测试连接状态逻辑，Mac AppKit 窗口、原生编译与安装仍需首次在 Mac 上验证。原生实现使用 Apple AppKit 与 JavaScript for Automation，开发依据见 [Apple JXA 文档](https://devstreaming-cdn.apple.com/videos/wwdc/2014/306xxjtg7uz13v0/306/306_javascript_for_automation.pdf)。

从 1.1.5 起，面板的“打开 Inspire Queue”按钮启动 Mac app，不再提供仅用于网页的 Edit / Auto 切换。旧版面板的状态显示与连接仍可使用，打开按钮会进入下线说明。

### 安装包路径无效的修复（1.1.2）

旧更新器可能把 Info-ZIP 输出的中文路径转义当作无效路径。1.1.2 兼容该清单表示，并固定清单命令的 UTF-8 环境，继续执行严格路径白名单和校验和检查。若旧版本已出现此错误，请从 GitHub 下载新版 ZIP，完整解压后双击“安装桌面小组件.command”覆盖安装一次；旧更新器本身无法通过尚未通过的安装流程更新。保留 SSH、位置和自启动偏好。

## 在 app 中查看与操作

在「服务器」添加本人的 CPU SSH 配置，在「任务」选择运行任务服务的服务器并连接。app 经已有 SSH 会话访问本人的私有 socket，无需本地端口转发或网页密码。关闭 app 或断线不会停止已经启动的任务，也不会重新运行失败步骤。

- **编辑模式**：手动启动准备好的任务、调整已授权队列的顺序。
- **Auto 模式（自动同意）**：开启时确认一次，此后准备好的任务由服务器直接授权开始，包括开启时已经准备好的任务。编辑和排序锁定；手动开始、日志、结果和停止入口继续可用。
  - 开关保存在任务服务器，所有 app 显示同一个状态。关闭 app 或 Mac 不影响它，直到本人切回编辑模式。
  - 默认关闭。从 2.0.2026 升级后需重新开启一次；旧版保存在 Mac 上的开关不会带过来。
  - 每个版本只授权一次，授权记录在 `queue_audit` 中以 `auto_start` 标明。

## 提交与执行

```sh
gpuq validate --manifest /绝对路径/task.json
gpuq submit --manifest /绝对路径/task.json --source Codex
# Claude 使用 --source Claude
gpuq status
gpuq doctor
```

提交不申请 GPU。本人可在 app 中对固定版本点击“开始”、开启 Auto 模式自动同意，或使用下文的飞书对话确认。授权后由调度服务申请或复用资源。多步任务顺序执行，失败即停。已批准且尚未投放的任务可在 app 中拖动排序。设备 UUID 互不重叠，并持续满足负载、显存和资源类型要求时，最多并行两个 GPU 任务。H 卡和 4090 各有一个队头，分别申请和复用资源：一种卡在等申请、回执或核查时，另一种卡的任务照常进行，两种卡合计仍最多并行两个任务。预计小时用于申请规划，平台回收规则仍适用。

### 通过 gpuq-submit 准备短时只读任务

使用 `gpuq short-task run` 为自定义命令生成可复用的任务 JSON。填写固定的代码文件、只读输入、预期输出、实际卡数、预计时长和运行硬时限。保存生成的 JSON，下次可复制并只改动有变化的字段。同一版本重复提交返回原任务。如需更新尚未启动的草稿，可沿用 `gpuq submit --replaces`。

在 `--` 后填写命令及参数，首项为可执行文件的绝对路径。`{code}` 指向固定的代码快照，`{input:1}`、`{input:2}` 按 `--input` 的顺序提供普通文件的独立只读副本，`{outputs}` 指向本任务输出目录。输入占位符须作为独立参数传入。使用可重复的 `--output` 声明输出目录内的相对文件路径。工作空间须能容纳当前步骤引用的输入副本。

在仓库根目录准备合成样例。使用支持 `schema_version=3` 的 CLI 和调度服务。候选仓库中可用 `python3 -m gpuqueue.cli` 替换下方的 `gpuq` 进行本地校验。

```sh
umask 077
example_dir=$(mktemp -d "$HOME/short-task-example.XXXXXX")
cp examples/short_task.py "$example_dir/"
printf 'synthetic input\n' > "$example_dir/input.txt"

gpuq short-task run --project "$example_dir" --code-file short_task.py \
  --input input.txt --output result.json --gpus 1 --estimated-minutes 10 --limit-minutes 15 \
  -- /usr/bin/python3 '{code}/short_task.py' --input '{input:1}' --output '{outputs}/result.json' \
  > "$example_dir/short.json"
gpuq validate --manifest "$example_dir/short.json"
gpuq submit --manifest "$example_dir/short.json" --source Codex
```

校验回执列出资源、输入指纹、硬时限和实际输出目录。将提交回执中的任务编号传给 `gpuq status`，即可查看 `state` 和 `approved_at`。本人确认后才会派发。资源不足时，状态中的 `phase` 和 `gpu.reason` 显示等待原因。硬时限从 GPU 监督程序启动起算，包含准备和输入复制时间，到期后清理任务进程并保留已有文件与日志。GPU 归还按现有回执流程核验。带整任务硬时限的清单仅运行 GPU 步骤。

已有 Python 入口的工作流也可选用下列命令。它们接收可重复的 `--input` 和一个 `--output` 路径，评测命令额外通过 `--weight` 接收本步骤的独立权重副本。用 `--gpus` 填写实际卡数，用 `--python` 指定现有 GPU 环境解释器。

| 模板 | 默认预计时长 | 默认硬时限 | 结果 |
| --- | --- | --- | --- |
| `gpuq short-task verify` | 10 分钟 | 15 分钟 | `validation.json` |
| `gpuq short-task evaluate` | 45 分钟 | 50 分钟 | `weight-01.json`、`weight-02.json` 等 |

### 自动续跑

平台在 GPU 就绪 18 小时后回收实例。能从检查点恢复的任务可在清单中声明 `"schema_version": 4` 和 `resume`，到期后由任务服务自动申请新 GPU 并继续，无需 app 或 Agent 在线。

```json
"schema_version": 4,
"resume": {"checkpoints": ["{project}/runs/*/last.pt"], "max_attempts": 5, "expires_days": 7}
```

- `checkpoints` 是本人 HOME 子目录内的检查点文件，可用 `*` 匹配，不支持 `**`。每一段有自己的 `{outputs}`，检查点须写到固定目录，程序启动时自行从中恢复。不要把检查点直接写进 `inputs` 所列目录，否则输入会被判定为已变化。
- `max_attempts` 为 1–5，默认 5。`expires_days` 为 1–7，默认 7，从本人授权开始计算。
- 授权来自启动：点击开始、飞书确认或 Auto 模式同意这一版时，同时授权按上述上限继续同一份代码、输入和资源。任务中可点击“停止自动续跑”，当前这一段不受影响。

只有以下条件全部满足，服务才认定旧的一段已经结束：GPU 就绪已满 18 小时，执行心跳停止超过 15 分钟，其后的只读探测没有回应。结案前先写入停止标记，旧实例即使恢复也会自行退出，不会与新的一段同时写检查点。平台明确通知回收且已接近 18 小时的任务同样会继续。

以下情况停止续跑并写明原因：次数用完，授权过期，连续两段没有写入新的检查点，固定输入已变化，或任务在平台时限之前中断。执行失败、手动停止、移出队列和人工结案的任务从不自动续跑。

### 失败通知

在私有的 `~/.config/gpuq/connection.json` 中设置 `event_command` 后，服务会为每个新结束的任务最多成功通知一次，参数以数组传递，不经过 shell：

```json
"event_command": ["/绝对路径/程序", "{type}", "{id}", "{task}", "{summary}"]
```

`gpu.failed` 表示任务失败、需要诊断。`gpu.attention` 表示自动续跑已停止，或连续修复 2 次仍失败，需要本人决定。通知不带任何启动权限，修复后的新版本仍须本人点击开始或由 Auto 模式同意。程序返回非零时每 5 分钟重试，24 小时后放弃。

### 在飞书对话一次确认多个任务

首次启用时，由成员为队列配置专用飞书私有群。在私有的 `~/.config/gpuq/connection.json` 中保留已核对的 `feishu_open_id`，并设置 `approval_chat_id` 为该群的 `oc_…` ID。用现有的 `gpuq auth` 更新“众解深算”Profile 的本人授权。其中新增的 `im:message.group_msg:get_as_user` 用于读取确认消息。该入口只接受队列所需的授权范围，包含代本人发送消息等额外权限的登录会被拒绝。app 继续可用。

1. 在成员的 CPU 服务器执行 `gpuq chat prepare GQ-0000000000000001 GQ-0000000000000002`，示例编号须换成实际待启动任务。将结果中的任务名称、ID、版本摘要、GPU 型号类别、卡数、预计小时和每卡显存逐项展示给成员。一次可列 1 至 20 项。
2. 成员核对清单后，在配置的飞书群中亲自发送返回的完整 `confirmation_text`，例如 `确认启动 GQB-00000000000000000000000000000000`。批次自准备完成起有效五分钟。
3. 执行 `gpuq chat confirm <批次编号>` 核验发送者、群、原始消息、有效期和每个任务的固定版本及预算。调度仍由现有队列处理。成功时每项返回独立回执，可用 `gpuq chat receipt <回执编号>` 查询，用 `gpuq status <任务编号>` 查看实际执行进度。

整批核验成功后才写入授权。有任务已在 app 中启动、被取消或版本及预算变化时，重新准备待启动清单。重复查询或核验已确认批次会返回原回执。回执记录队列授权时间和飞书消息编号，GPU 申请与执行进度由任务状态记录。

### GPU 验证与 CPU 收尾

步骤默认由 GPU 执行器运行。需要 GPU 的验证、导出或打包保留默认设置。可独立执行的打包步骤可在清单末尾添加 `"executor": "cpu"`。CPU 步骤须连续放在 GPU 步骤之后，GPU 阶段须声明用于交接的 `outputs`。CPU 收尾在队列服务所在的成员 CPU 节点使用相同的固定快照和共享输出目录。请使用 CPU 节点可运行的依赖和绝对可执行路径，把收尾的新产物写到独立路径。

执行器清理任务进程并写入归还记录后，队列还会核对 `mf-gpu` 的退出回执。声明了 CPU 收尾的任务还会核验共享产物。下一张已批准任务须等到归还后采集的新样本确认对应设备空闲，才可复用它们。缺少回执、设备或申请归属待核查、共享产物校验失败时，页面显示具体等待原因。

`gpuq status <任务编号>` 仍输出任务 JSON 数组。新增的 `gpu.reason` 来自队列记录，`gpu.admission` 记录调度放行时使用的设备 UUID 和采样时间。`gpu.allocations` 显示当前关联申请与等待任务可见的在途资源，以及队列占用、归属、最后一份执行器回执、释放意图和平台回收回执。字段为 `null` 时表示队列尚无相应证据。查看状态只读取已有记录。

### 在已批准的任务内运行限时预检

通过 `gpuq-submit` 准备任务时，可在清单中设置 `schema_version: 2` 并添加顶层 `smoke`，参照 [两卡任务模板](../examples/smoke.task.template.json)。预检命令由任务提供，沿用 `steps` 的 `argv`、`cwd`、`env` 和 `outputs` 字段，并随代码一同固定。本人在 app 中点击“开始”或在飞书对话确认后，预检在 GPU 阶段的开头执行，与后续 GPU 步骤共用同一次投放、已批准的卡和预计时长。准备阶段可在 CPU 使用 `gpuq validate`。`timeout_seconds` 默认为 60 秒，可设为 1–120 秒，覆盖预检中所有 rank 的启动和检查。仅识别版本 1 的旧版 `gpuq` 会拒绝版本 2 的清单。

预检命令会按已批准的设备顺序为每张卡启动一个前台进程，传入 `RANK`、`LOCAL_RANK`、`WORLD_SIZE`、`LOCAL_WORLD_SIZE`，以及同一节点的临时目录 `GPUQ_SMOKE_DIR`。使用与正式负载相同的 CUDA Python 环境，将 `LOCAL_RANK` 用作 `CUDA_VISIBLE_DEVICES` 中的逻辑索引。附带的 [PyTorch 样例](../examples/gpu_smoke.py) 验证 CUDA 设备与张量、生成并读回合成微型缓存，多卡时执行一次 NCCL `all_reduce` 并检查结果。接入项目时可在缓存阶段调用正式代码的小样本入口，并把临时数据写入 `GPUQ_SMOKE_DIR`。所有 rank 成功退出且声明的输出齐全后，执行器才进入正式步骤。某个 rank 失败或达到时限时，执行器终止本次预检的进程组，不重新投放或申请卡。用 `gpuq status <任务编号>` 查看 `failureReason` 和 `step_records` 中的日志，定位首个检测到的失败 rank 或超时阶段。

有 CPU 收尾时，仍须在 GPU 阶段声明用于交接的 `outputs`。预检声明的输出也会参与交接核验。GPU 阶段成功、执行器退还设备并且交接产物通过核验后，队列才启动 CPU 收尾。

## 服务与数据

### 已点击开始却没有新申请

任务台显示“等待飞书本人授权”时，在同一 CPU 网关以任务所属成员身份运行 `gpuq auth`。现有飞书 CLI 负责登录和保存凭据。队列核验身份和权限后会自动处理已批准的原任务。部署时由维护者在本人私有的 `~/.config/gpuq/connection.json` 中配置 `feishu_open_id`，值为已核对的成员在“众解深算”Profile 对应应用下的 Open ID。

`gpuq-submit` 负责固定任务并入队，`markflow-gpu` 的表单适配器由 CPU 调度服务调用；skill 本身不向运行中的服务发送启动命令。先用 `gpuq status <任务编号>` 核对授权时间、申请 UUID 与 `phase`。用户已授权将个人 `resource_policy.replace_timed_out_gpu` 设为 `true`：已有 GPU 的只读探测超时后，任务服务可直接为已启动但尚未投放计算的任务补申请一次，无需再确认旧卡已回收。旧资源仍标记 `unknown`，不把超时报告为已释放。

补申请沿用任务卡数和规划时长，保存旧、新申请 UUID 的关联，每个任务最多自动补申请一次，重启也不重置。已有申请排队、申请提交回执不明、普通网络错误或实际计算执行状态未知，均不能触发补申请；有可复用资源时仍优先复用。新卡再次失联时停止自动补申请，避免无限循环。未开启该个人偏好的环境继续核查旧资源。

旧启动通知只消费一次，不能把探测超时的实例重新标成就绪。表单提交超时保留同一 UUID 与 `submission_unknown`，app 显示“提交回执待核查”，不能当作已受理；不生成新 UUID 重试。服务每轮结束同步真实错误与任务阶段，查询飞书失败也会显示在 app。测试 `tests/test_request_diagnostics.py` 覆盖这些路径，所有平台写入均为隔离模拟。


- `gpuq`：CPU 调度服务；`gpuq-web`：供 app 使用的任务接口（沿用旧服务名，不提供网页），均由 `mf-services` 管理。
- 私有接口 socket：`/tmp/gpuq-21005/web.sock`，所属目录 0700、socket 0600；不监听公网 TCP。
- 持久任务库：`~/.local/state/gpuq/queue.sqlite3`。`tasks` 保存固定任务，`controls` 独立保存启动授权、顺序和领取状态，`queue_audit` 记录控制操作，`chat_start_batches` 和 `chat_start_receipts` 保存对话确认及回执。排序与领取通过 SQLite 事务和队列版本防止竞争。
- 日志：`~/.local/state/markflow-services/gpuq.log` 和 `gpuq-web.log`。
- 配置：`~/.config/gpuq/connection.json`，只需本人身份和平台工具路径；没有 Sites 凭据。
- 迁移前数据库一致性备份与最后一份云端控制记录保存在 `~/.local/state/gpuq/migration-backup-20261023/`，保持私有。迁移只导入一次，不覆盖之后的决策。

旧 Sites 入口和网页端均已移除。写操作校验本地 Host、同源 Origin 和操作标记；提交、调度领取不通过该接口开放。停用 `gpuq-web` 会使 app 无法读取任务，网页下线不需要停用它。

## 验证

```sh
python3 -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/*.cjs
```

测试使用隔离的临时数据库，不启动调度器、不申请 GPU。

## 用完释放的偏好

当前成员工具 `mf-gpu` 提供提交、状态、轮询与执行入口。已批准任务全部完成 GPU 阶段并确认归还后，服务将释放意图保存到 `~/.local/state/gpuq/release-intents/`，页面显示等待平台回收回执。独立 CPU 收尾可以继续。平台仍按空闲和最长存活规则回收，实例回收状态以匹配的平台注册记录或平台通知为准。

仅记录本服务新申请资源的释放意图；复用的其他资源不自动处理。排队中、执行状态未知或提交回执不明时，不将队列视为已用完。未点击开始的准备任务不占用释放等待。

## 显存单位

任务 `resources.memory_gb` 使用十进制 GB（1 GB = 10^9 字节），`nvidia-smi` 的数值使用 MiB，调度时先换算再比较。串行任务额外预留 2 GiB；增加并行时额外预留至少 2 GiB 或整卡 10%（取大值），同时继续检查已有进程、持续低占用及并行数量。单卡 80 GB 的任务可在空闲 80 GB GPU（例如上报 81559 MiB 的设备）上通过串行资源检查，空闲不足时仍等待。

## ServerBox 自动同步

任务服务将已发现的本人实例生命周期和只读 GPU 查询结果写入
`~/.local/state/serverbox-gpu/registry.json`（原子更新，0600）。ServerBox
继续使用同一个 CPU SSH 入口；实例申请编号、主机和 GPU 型号变化由注册表传递，
不需要改 Mac 上的连接地址。新实例就绪后的现有探测会同时采集负载、显存、温度
和 GPU 端的真实采样时间，通常约 30–45 秒刷新一次，不新增常驻 GPU 采集任务。

每次实际投放计算并保存计算回执后，服务会为这一任务和原申请登记采样启动，
立即触发只读采样；复用已有 GPU 也执行同一流程，不依赖新的“实例就绪”通知。
已有查询在途时继续核对该查询，并确保后续取得任务启动之后的新采样。重复的
启动处理不会重复创建计算或采样查询。采样失败不撤销已投放计算；等待分配、
未开始及已结束的任务不因此申请 GPU 或启动计算。

任务队列空闲后仍检查已发现实例的状态，平台确认回收或关闭后同步清除实时读数。
通知最多每 60 秒检查一次；网络和平台延迟可能延长同步时间。执行或查询超时只
标记状态未知，不宣称实例已销毁。待释放意图仍表示“尚未确认销毁”。新采样超过
90 秒不再供 ServerBox 显示为实时；CPU 端重写注册表不会刷新 GPU 采样时间。

通知查询以最多四个并发、单次八秒超时处理，避免多条历史申请串行阻塞采样。
查询超过 100 秒未返回时保留原查询编号及规格，继续核对同一回执，不删除后
重复提交。兼容旧版本已丢弃的查询：只有同一已授权任务仍在运行、设备已核验，
且执行心跳未超过 90 秒时，才允许恢复只读采样；连续失败最多重试三次。
已停止、已关闭、执行状态未知及仅有旧 running 回执的任务不触发恢复。
恢复等待期间仍隐藏过期指标，只有 GPU 实际返回的新采样才能重新显示为实时。
GPU 执行入口不领取只读查询而生成日志仍更新时，应核查平台执行入口，不能
把它等同于生成失败、实例释放或自动重跑模型的依据。

Mac 的 `serverbox-gpu-status` helper 需要支持此注册表协议。注册表存在后它具有
优先权，不会回退到旧申请的独立采集文件。此同步不会创建申请、授权模型任务、
自动重跑失败任务或调用尚不存在的销毁接口。计算启动沿用队列授权流程。

## 原任务执行状态待核查

心跳失联时，从任务详情复制申请和作业编号，在 CPU 运行 `mf-gpu status <申请 UUID>`
核对原作业，并在飞书查找同一申请的正式回收通知。预计时长已过或只读探测超时
时，队列仍等待原作业终态或匹配的实例回收回执，防止重复投放。

平台确认原实例已回收且投放身份匹配后，任务记录为中断，后续已批准任务恢复调度。
原任务的日志和任务快照下的 `outputs/` 保留，续训前请根据原日志确认最近一次
成功写入的检查点。服务会补录同一次执行迟到的最终结果。

## 撤单、停止与异常结案

任务详情通过本人的 SSH 会话提供撤单、停止和异常结案。确认窗口显示任务、固定版本、当前状态、已知执行尝试和服务账号。客户端提交服务器提供的 `confirmation` 和 `digest`，服务在同一事务中核对任务状态与执行尝试。若任务已被领取或回执已变化，需要刷新详情后重新确认。请求继续检查同源 Origin 与操作标记。原生客户端与个人服务需使用支持该确认流程的版本。

- `POST /api/tasks/<任务ID>/withdraw` 撤销未被领取的任务。撤单成功后，先前读取队列的执行器不能再领取该任务。
- `POST /api/tasks/<任务ID>/stop` 为已领取或执行状态待核查的任务保存停止请求。页面先显示“已请求停止”，核实原执行退出或收到原资源的权威关闭回执后才显示“已证实终止”。正常完成的任务保留完成状态和结果。
- `POST /api/tasks/<任务ID>/close` 为已核实的异常终态记录本人提供的核查依据 `evidence`。任务详情的事件中可查看结案回执。执行尚待核查时，现有调度约束继续生效。
- 同一确认的重复提交返回原回执。回执记录操作者、确认时的任务版本、状态、已知执行身份和时间。撤单、停止与结案保留原执行记录、日志和产物。
- 新投放任务由独立控制层监督，不修改已批准的计算代码或冻结 runner；停止标记可在执行入口启动前阻止计算，也可停止运行中的步骤。
- 兼容升级前已运行的任务：在原申请上提交一次控制命令，核对原 job、命令行、UID、启动时间及任务环境标记，再用 pidfd 定向停止进程树。普通终止无效时结束残留进程；不使用用户级广泛匹配或整张卡的进程组停止。旧入口可能要等待一次 GPU 队列轮询后才处理。
- 停止任务不等于释放实例，也不能撤回已在途的 GPU 申请。进程退出证据与资源释放回执分开；平台主动释放接口仍未开放。

测试使用隔离目录和 CPU 假进程验证进程树终止、无关进程保留、产物保留、版本/来源校验、队列竞争与停止确认，不用真实 GPU 任务做取消测试。
