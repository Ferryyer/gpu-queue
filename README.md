# Inspire Queue

[![skills.sh](https://skills.sh/b/Ferryyer/gpu-queue?style=flat-square)](https://skills.sh/Ferryyer/gpu-queue)

原名 GPU Queue。当前应用、网页和发行包统一使用 Inspire Queue；旧版更新地址、数据目录与仓库地址保留兼容。

个人 GPU 任务台：网页、CPU 调度服务、ServerBox 原生统一工作台与兼容旧版的 macOS 小组件。

> **English Summary**: Personal SSH-backed GPU task queue, web console, macOS native desktop widget, and Flutter/ServerBox unified desktop workbench—enforcing strict submission-vs-approval separation, snapshot digest verification, single-logical-execution guarantees, and integrated SSH/SFTP server monitoring.

本项目采用每位成员独立服务与独立 SSH 身份的方式接入，适用于公司内部已有 Markflow 账号。首次使用需按员工指南配置个人服务；它不是跨组织的通用调度平台。

## 修订任务、撤回草稿与重试

`gpuq status <任务ID>` 只读取本地快照，显示完整摘要、上一版本、最新版本与已记录的 GPU 占用和交接回执。网页与桌面任务详情可打开关联记录。历史中的旧快照、日志和产物仍可查看。

| 场景 | 操作 |
| --- | --- |
| 未启动的草稿需要修订 | `gpuq submit --manifest <新清单> --replaces <旧任务ID>` |
| 暂时撤回未启动的草稿 | 在任务详情确认「撤回草稿」，或从 `gpuq status <任务ID>` 核对状态并执行 `gpuq withdraw <任务ID> --digest <完整摘要> --confirmation <control_action.token>`。还可用 `--replaces` 继续修订该草稿。 |
| 恢复已确认失败的任务 | `gpuq submit --manifest <修复后的清单> --retry-of <失败任务ID>` |

修订成功后，旧草稿移入历史。修订和失败重试都会生成新摘要，成员须在任务台对新版点击「开始」，或通过已配置的飞书对话重新确认。已获启动授权的任务继续按原队列处理。执行状态待核查时，先确认原执行结果。

## 安装 Agent Skill（开发与运维辅助）

```sh
npx skills add Ferryyer/gpu-queue
```

## 统一桌面应用

[下载最新 Inspire Queue Mac 版本](https://github.com/Ferryyer/gpu-queue/releases/latest) · [完整发布记录与校验和](https://github.com/Ferryyer/gpu-queue/releases)

适用 Apple Silicon、macOS 13+。客户端安装不会替换服务器调度服务，版本源码以相应 Release 标签为准。

## ServerBox 融合

`serverbox/` 为带 GPU 桥接、账号线程卡片和 Mac 自动重连的完整原生客户端源码。
原生客户端提供总览、任务、服务器、终端与设置，任务详情在应用内打开关联服务器的 SSH 终端和 SFTP 目录。复用已有安全连接配置；Edit/Auto 与重连不会批准任务。网页同步修复焦点、断线读数与任务入口布局。

当前统一桌面版 **2.0.2018 / build 2018**：[Release 与安装包](https://github.com/Ferryyer/gpu-queue/releases/tag/v2.0.2018)。终端入口已固定到左侧，总览仍是默认首页。当前包为 ad-hoc 签名内部版，**未完成 Apple 公证**；开发者账号与验收要求见 [Apple 公证准备](docs/APPLE-NOTARIZATION.md)。
关于页捐赠与产品推广已移除；源码中未发现内购或功能订阅锁。

详见 [融合范围与验证](docs/SERVER-MONITOR.md) 和 [原生构建说明](serverbox/README.gpu-console.md)。
原生构建仍需 Flutter/Xcode/Rust 及所列依赖；安装包由 macOS 发布工作流构建，使用 ad-hoc 签名，未做 Apple 公证。

## 许可 / License

Inspire Queue 的原创代码与文档采用 [MIT 许可证](LICENSE)。[ServerBox](serverbox/LICENSE) 采用 AGPL-3.0，随附的第三方组件保留各自的许可和来源声明。

Original Inspire Queue code and documentation are available under the [MIT License](LICENSE).
[ServerBox](serverbox/LICENSE) is licensed under AGPL-3.0. Bundled third-party components retain their own licenses and notices.

## 组成

- `gpuqueue/`：任务固定版本、启动授权、队列控制、平台资源适配及本地网页服务。
- `web/`：任务台前端，支持 Edit / Auto 和 Shift+Tab。
- `launchers/macos/widget/`：桌面小组件及独立更新器，当前版本 1.1.3。
- `scripts/`：安装包生成工具。
- `tests/`：CPU 单元测试、安装回滚测试及浏览器验证脚本。
- `downloads/`、`updates/`：1.1.3 安装包、校验和及兼容现有更新器的更新信息。
- `worker/`、`drizzle/`、`.openai/`：旧 Sites 发布实现及配置记录；现用服务通过个人 SSH 通道访问。

[下载 macOS 桌面小组件 1.1.3](https://raw.githubusercontent.com/Ferryyer/gpu-queue/main/downloads/GPU-Queue-Widget-1.1.3-macOS.zip) · [校验和](downloads/SHA256SUMS)

## 1.1.2 更新报“安装包文件清单不符”

可手动安装 [1.1.4 修复包](https://raw.githubusercontent.com/Ferryyer/gpu-queue/codex/mf-8-widget-update-fix/downloads/GPU-Queue-Widget-1.1.4-macOS.zip)。
退出小组件及更新窗口，完整解压 ZIP，双击“安装桌面小组件.command”覆盖安装。
安装保留 SSH 配置、窗口位置和偏好；服务器任务继续运行。旧更新器在安装新版前就会报错，因此需要这一次手动覆盖。

1.1.4 直接校验 ZIP 中央目录与文件头，保留下载大小、SHA-256、精确文件白名单和文件类型/大小检查，不再解析 macOS `unzip` 输出。
修复包目前在上述审阅分支和 issue 附件，正式更新入口仍为 1.1.3；未改动已发布的旧版包。
验证与限制见 [更新修复说明](docs/widget-update-1.1.4.md)。

## 安装桌面小组件

完整解压 `downloads/GPU-Queue-Widget-1.1.3-macOS.zip`，双击“安装桌面小组件.command”。如果旧更新器报“安装包文件路径无效”，先退出旧面板和更新窗口，再覆盖安装一次。

仅支持 macOS。原生 AppKit 运行效果仍需 Mac 实机验证，安装保留 SSH 配置等偏好。本人可在任务网页点击“开始”，也可在配置后使用飞书对话确认。详见[对话确认步骤](docs/OPERATIONS.md#在飞书对话一次确认多个任务)。

## 本地验证

发往 `main` 的 PR 会在新提交推送后重新运行 `inspire-queue-review-baseline`。这个检查针对 PR 的当前提交检查差异中的空白错误，并运行 `tests/test_gpuqueue.py` 的隔离测试。测试使用临时任务数据和模拟的平台响应，不会申请 GPU。[PR 审查规则](REVIEW.md)说明了哪些改动需要额外验证。

```sh
python3 -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/*.cjs tests/cloud.test.js
```

浏览器验证另需 Playwright 及 Chromium。单元测试不申请真实 GPU。

```sh
node scripts/build.mjs
python3 tests/browser_typography_check.py
```

排版检查会启动并在结束后关闭本地 CPU 测试服务，使用合成任务，覆盖 320–1440px、长中英文标题、搜索空态、模式切换、输入框焦点与弹窗。报告及前后截图生成在 `build/typography/`。对比度检查针对可见文字与纯色背景，不等同于完整可访问性审计。

## 1.1.3 排版与字体修复

保留暖纸色与衬线标题，网页正文 14px，辅助文字最低 12px。加深辅助文字及状态标签，长任务名完整换行；宽度不足时详情移到列表下方，避免拥挤和横向滚动。macOS 小组件与更新器使用统一浅色外观，避免固定浅色背景与系统深色控件混用。

**桌面插件更新不会更新服务器网页。** 服务器维护者需拉取本仓库代码，并让现有网页服务使用新版 `web/`；网页刷新后加载。当前交付不涉及后台部署。Mac 原生显示、Safari 全屏仍需实机验收。

## 打包

```sh
python3 scripts/package-widget.py --output-dir ./build/widget
```

详细部署、平台限制及发布约定见 [运行说明](docs/OPERATIONS.md)。安装包校验值见 `downloads/SHA256SUMS`。

## 更新入口迁移

现有安装版本仍从 `Ferryyer/Ferryyer` 获取更新。本项目暂保留该地址，主页仓库同时保留原安装包和更新信息，确保旧客户端仍能检查更新。后续发布可将新版本迁往独立仓库，同时在主页仓库继续维护旧客户端更新信息。

本源码包不包含本地任务数据库、连接凭据、运行日志、未跟踪备份或 Git 历史。
