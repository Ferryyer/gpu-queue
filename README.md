# Inspire Queue

[![skills.sh](https://skills.sh/b/Ferryyer/gpu-queue?style=flat-square)](https://skills.sh/Ferryyer/gpu-queue)

原名 GPU Queue。当前应用和发行包统一使用 Inspire Queue；旧版更新地址、数据目录与仓库地址保留兼容。

个人 GPU 任务台：CPU 调度服务、ServerBox 原生统一工作台与兼容旧版的 macOS 小组件。

**网页端已下线。** 启动、排序、日志、结果与 GPU 监控都在 Inspire Queue app 的「任务」页完成，任务记录与队列不受影响。

> **English Summary**: Personal SSH-backed GPU task queue, macOS native desktop widget, and Flutter/ServerBox unified desktop workbench—enforcing strict submission-vs-approval separation, snapshot digest verification, single-logical-execution guarantees, and integrated SSH/SFTP server monitoring.

本项目采用每位成员独立服务与独立 SSH 身份的方式接入，适用于公司内部已有 Markflow 账号。首次使用需按员工指南配置个人服务；它不是跨组织的通用调度平台。

## 统一桌面应用

| 需要什么 | 入口 | 如何核对 |
| --- | --- | --- |
| 完整 Mac 客户端，含任务、服务器与终端 | [最新正式版](https://github.com/Ferryyer/gpu-queue/releases/latest) | 选择同一次发布中的 `Inspire-Queue-*.dmg`、`SHA256SUMS` 和 `unified-release.json` |
| 旧版桌面小组件 | [1.1.3 安装包](https://raw.githubusercontent.com/Ferryyer/gpu-queue/main/downloads/GPU-Queue-Widget-1.1.3-macOS.zip) | [更新清单](updates/gpu-queue-widget.json)与 [ZIP 校验和](downloads/SHA256SUMS) |
| 1.1.2 更新器报“安装包文件清单不符” | [1.1.4 手动修复包](https://raw.githubusercontent.com/Ferryyer/gpu-queue/main/downloads/GPU-Queue-Widget-1.1.4-macOS.zip) | [手动修复步骤](docs/widget-update-1.1.4.md)，自动更新入口仍为 1.1.3 |

For the full Mac client, open the [latest release](https://github.com/Ferryyer/gpu-queue/releases/latest) and use its DMG, checksums and source tag together. The widget ZIP is a separate legacy download. Installing either client leaves the server scheduler unchanged.

### 校验下载 · Verify a download

以 [v2.0.2027](https://github.com/Ferryyer/gpu-queue/releases/tag/v2.0.2027) 为例，在保存 DMG 和同版 `SHA256SUMS` 的目录运行以下命令。其他版本请替换文件名。

```sh
name=Inspire-Queue-macos-arm64-2025-unsigned.dmg
grep -F "  $name" SHA256SUMS | shasum -a 256 -c -
```

```text
Inspire-Queue-macos-arm64-2025-unsigned.dmg: OK
```

该版本面向 Apple Silicon、macOS 13 及以上，采用 ad-hoc 签名，**未经 Apple 公证**。校验和只核对下载内容。详见 [Apple 公证准备](docs/APPLE-NOTARIZATION.md)。

For another release, substitute its exact file name. A matching digest confirms the bytes match the published checksum. The example build targets Apple Silicon on macOS 13 or later and uses an ad-hoc signature without Apple notarization.

## 修订任务、撤回草稿与重试

`gpuq status <任务ID>` 只读取本地快照，显示完整摘要、上一版本、最新版本与已记录的 GPU 占用和交接回执。app 的任务详情可打开关联记录。历史中的旧快照、日志和产物仍可查看。

| 场景 | 操作 |
| --- | --- |
| 未启动的草稿需要修订 | `gpuq submit --manifest <新清单> --replaces <旧任务ID>` |
| 暂时撤回未启动的草稿 | 在任务详情确认「撤回草稿」，或从 `gpuq status <任务ID>` 核对状态并执行 `gpuq withdraw <任务ID> --digest <完整摘要> --confirmation <control_action.token>`。还可用 `--replaces` 继续修订该草稿。 |
| 恢复已确认失败的任务 | `gpuq submit --manifest <修复后的清单> --retry-of <失败任务ID>` |

修订成功后，旧草稿移入历史。修订和失败重试都会生成新摘要，成员须在任务台对新版点击「开始」（开启 Auto 模式时由服务器自动同意），或通过已配置的飞书对话重新确认。已获启动授权的任务继续按原队列处理。执行状态待核查时，先确认原执行结果。

## 查看步骤日志与 GPU 监控

在任务详情的「执行步骤」中点一个步骤，会打开它最近同步的输出末尾。向上滚动时，刷新会保留阅读位置；如果新返回的日志不再包含原来的开头，日志框会标出「旧片段」。点「查看最新」回到末尾。

任务页顶部的 GPU 卡片打开「GPU 监控」：逐卡利用率、显存与温度、最近 30 分钟趋势，并可导出 JSON。

In the app, select a step to open the end of its recent output. Scroll up to read at your own pace. When the service rotates the log excerpt, **旧片段** marks the earlier text still on screen; **查看最新** returns to the latest output. The GPU tile on the task page opens per-card readings, a 30-minute trend and JSON export.

## 安装 Agent Skill（开发与运维辅助）

```sh
npx skills add Ferryyer/gpu-queue
```

## ServerBox 融合

`serverbox/` 为带 GPU 桥接、账号线程卡片和 Mac 自动重连的完整原生客户端源码。
原生客户端提供总览、任务、服务器、终端与设置，任务详情在应用内打开关联服务器的 SSH 终端和 SFTP 目录。复用已有安全连接配置；编辑模式下只有点击开始才会批准任务；Auto 模式须由本人确认开启，状态保存在服务器，关闭 app 后继续自动同意准备好的任务。任务清单声明 `resume` 时，到达平台时限后会[自动续跑](docs/OPERATIONS.md#自动续跑)。升级与重连不会自行开启 Auto 模式。

主分支 `serverbox/` 中的 [版本声明](serverbox/pubspec.yaml) 为 2.0.2027（build 2027）。构建或排查已发布的客户端时，请按[发布记录](https://github.com/Ferryyer/gpu-queue/releases)选用对应标签和 `unified-release.json` 中的 `sourceCommit`。安装客户端不会替换服务器调度服务。
关于页捐赠与产品推广已移除；源码中未发现内购或功能订阅锁。

详见 [融合范围与验证](docs/SERVER-MONITOR.md) 和 [原生构建说明](serverbox/README.gpu-console.md)。
原生构建仍需 Flutter/Xcode/Rust 及所列依赖；安装包由 macOS 发布工作流构建，使用 ad-hoc 签名，未做 Apple 公证。

## 许可 / License

Inspire Queue 的原创代码与文档采用 [MIT 许可证](LICENSE)。[ServerBox](serverbox/LICENSE) 采用 AGPL-3.0，随附的第三方组件保留各自的许可和来源声明。

Original Inspire Queue code and documentation are available under the [MIT License](LICENSE).
[ServerBox](serverbox/LICENSE) is licensed under AGPL-3.0. Bundled third-party components retain their own licenses and notices.

## 组成

- `gpuqueue/`：任务固定版本、启动授权、队列控制、平台资源适配及供 app 使用的本地接口。
- `launchers/macos/widget/`：桌面小组件及独立更新器，[源码版本](launchers/macos/widget/release.json)为 1.1.5（尚未打包发布），「打开」按钮启动 Mac app。
- `scripts/`：安装包生成工具。
- `tests/`：CPU 单元测试与安装回滚测试。
- `downloads/`、`updates/`：保留旧版 ZIP、校验和及兼容现有更新器的 1.1.3 更新信息。

[下载 macOS 桌面小组件 1.1.3](https://raw.githubusercontent.com/Ferryyer/gpu-queue/main/downloads/GPU-Queue-Widget-1.1.3-macOS.zip) · [校验和](downloads/SHA256SUMS)

## 1.1.2 更新报“安装包文件清单不符”

可手动安装 [1.1.4 修复包](https://raw.githubusercontent.com/Ferryyer/gpu-queue/main/downloads/GPU-Queue-Widget-1.1.4-macOS.zip)。
退出小组件及更新窗口，完整解压 ZIP，双击“安装桌面小组件.command”覆盖安装。
安装保留 SSH 配置、窗口位置和偏好；服务器任务继续运行。旧更新器在安装新版前就会报错，因此需要这一次手动覆盖。

1.1.4 直接校验 ZIP 中央目录与文件头，保留下载大小、SHA-256、精确文件白名单和文件类型/大小检查，不再解析 macOS `unzip` 输出。
1.1.4 手动修复包已随主分支提供，正式更新入口和无版本号的 ZIP 仍指向 1.1.3。
验证与限制见 [更新修复说明](docs/widget-update-1.1.4.md)。

## 安装桌面小组件

完整解压 `downloads/GPU-Queue-Widget-1.1.3-macOS.zip`，双击“安装桌面小组件.command”。如果旧更新器报“安装包文件路径无效”，先退出旧面板和更新窗口，再覆盖安装一次。

仅支持 macOS。原生 AppKit 运行效果仍需 Mac 实机验证，安装保留 SSH 配置等偏好。本人可在 app 的任务页点击“开始”或开启 Auto 模式自动同意，也可在配置后使用飞书对话确认。详见[对话确认步骤](docs/OPERATIONS.md#在飞书对话一次确认多个任务)。

## 本地验证

发往 `main` 的 PR 会在新提交推送后重新运行 `inspire-queue-review-baseline`。这个检查针对 PR 的当前提交检查差异中的空白错误，并运行 `tests/test_*.py` 的隔离测试。测试使用临时任务数据和模拟的平台响应，不会申请 GPU。[PR 审查规则](REVIEW.md)说明了哪些改动需要额外验证。

```sh
python3 -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/*.cjs
python3 scripts/test_queue_dart.py --widgets --flutter <flutter可执行文件>
```

单元测试不申请真实 GPU。

## 1.1.3 排版与字体修复

保留暖纸色与衬线标题，macOS 小组件与更新器使用统一浅色外观，避免固定浅色背景与系统深色控件混用。

**更新桌面插件或 app 不会更新服务器上的任务服务。**

## 打包

```sh
python3 scripts/package-widget.py --output-dir ./build/widget
```

详细部署、平台限制及发布约定见 [运行说明](docs/OPERATIONS.md)。安装包校验值见 `downloads/SHA256SUMS`。

## 更新入口迁移

现有安装版本仍从 `Ferryyer/Ferryyer` 获取更新。本项目暂保留该地址，主页仓库同时保留原安装包和更新信息，确保旧客户端仍能检查更新。后续发布可将新版本迁往独立仓库，同时在主页仓库继续维护旧客户端更新信息。

本源码包不包含本地任务数据库、连接凭据、运行日志、未跟踪备份或 Git 历史。
