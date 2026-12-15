## Inspire Queue 与 ServerBox 融合

基线为 Inspire Queue `main` 的 `77255d9`；导入来源提交 `05c7015e29a58e3046be72871afadee12701fcda` 中完整 `serverbox/`，保留其源码、依赖、来源清单和 AGPL-3.0 许可证。

app 的任务页沿用暖纸色、衬线标题和陶土色按钮，「GPU 监控」提供逐实例生命周期与逐卡利用率/显存/温度、按采样时间判断有效期、本次连接期间最近 30 分钟趋势、JSON 导出。GiB 由 MiB / 1024 换算。趋势按实际采样时间去重，不把轮询当新采样。关闭、未知、过期或明显未来时间的实时指标均隐藏。

每个实例默认采用 180 秒的有效期。只汇总当前有效的卡。同一指标缺少任何一张卡的有效值时，总览显示横线，其他完整指标仍可查看。趋势图不会把部分卡的利用率当作整台机器的平均值。导出时重新核对有效期和 30 分钟历史窗口。

账号线程占用在服务器详情的线程卡片中查看，与任务状态分开读取；该采样限定本人 UID，不读取命令行或凭据。旧网页使用的 `GET /api/host` 已随网页端移除。

原生界面同步暖纸色与陶土色，支持暖灰深色模式。构建选项见 `serverbox/README.gpu-console.md`。此融合保留原生 SSH/SFTP、进程查看、账号线程卡片、GPU XML 桥接和 Mac 唤醒/网络恢复重连；不会安装或启动这些个人服务。

## 付费内容核对

检查范围：原生应用 `lib/`、`pubspec.yaml`、`pubspec.lock` 以及随包共享库的功能入口。未发现内购 SDK、订阅/购买校验或付费功能开关。关于页捐赠按钮和其他产品推广已移除；上游作者、贡献者、数据来源和许可证保留。没有购买状态模拟，也没有解锁调用。

本地监控、趋势、导出、线程统计、SSH/SFTP 和重连不依赖订阅。可选 AI 模型服务、iCloud/WebDAV 等第三方服务仍由用户自行配置，其外部费用不会因源码构建消失。本改动未实现免费的远程模型服务。

## 验证

```sh
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.cjs
python3 scripts/test_queue_dart.py --widgets --flutter <flutter可执行文件>
python3 -m unittest discover -s serverbox/scripts/gpu-task-monitor -v
python3 -m unittest discover -s serverbox/scripts/thread-monitor -v
```

以下为融合初期的历史记录。

Linux 环境没有 Flutter 和 Swift 编译器，尚未执行新原生 Dart 测试、Flutter 静态分析/macOS 完整构建或 6 项 Swift 重连测试。完整构建还需 README 中列出的 IronRDP，iOS 另需 ShellBox；这两个依赖未随快照提供。没有复用用户的旧运行时生成新安装包，也没有部署线上服务。

GPU 查询重试：导入的桥接器可以显示生产者提供的 `monitor` 恢复状态，但当前根目录生产者保留原有查询失败行为。本次未启用源码说明中提到、未包含在该分支里的诊断重试/归档变更，不宣称已解决线上查询恢复问题。
