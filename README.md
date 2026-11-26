# BlockPilot

BlockPilot 是一个自托管的 Minecraft 服务器管理面板。它在同一台机器上运行和管理服务器，具备实时性能诊断、多实例切换、热备份、文件和玩家管理，以及一个只能操作这台服务器的 AI 运维 Agent。

面板只依赖 Python 3.9 及以上版本的标准库，前端是不需要构建的原生 HTML、CSS 和 JavaScript。支持 **macOS**（launchd、APFS 克隆）和 **Linux**（systemd、`/proc`）。Linux 路径目前只通过单元测试和模拟环境验证过，欢迎反馈实机问题。

## 功能

- **卡顿诊断**：每 2 秒采样一次，分别判断服务端 tick、网络和穿透、主机资源三方面。数据包括：
  - MSPT 的 P50、P95、P99，以及各维度每 tick 耗时
  - 实体统计、线程 CPU、GC 停顿、玩家延迟和公网入口探测
  - 历史曲线和事件时间线
- **卡顿快照**：用 `jcmd` 连续采样主线程调用栈，按逻辑类别、模组和方法统计耗时占比；也可以一键运行 Spark profiler。
- **多实例**：Paper、Fabric、原版和 NeoForge 可以在线安装，版本列表来自官方源，下载后会校验，缺少对应 Java 时自动下载 Azul Zulu JRE。也能导入已有的服务端目录。切换实例时会先通知玩家，再保存并关闭当前服务器，世界存档完整保留。
- **世界备份**：服务器运行时可以热备份，流程为 `save-off`、`save-all flush`、复制存档、`save-on`。macOS 使用 APFS 克隆，Linux 优先使用 reflink 复制。支持定时备份，回档前会自动再备份一次。
- **崩溃处理**：服务器无响应时依次发送 `stop`、SIGTERM、SIGKILL；崩溃后自动重启，并设有频率上限。
- **管理页面**：
  - 玩家：白名单、OP、踢出和封禁
  - 文件：浏览、在线编辑（敏感字段脱敏）、上传、下载，以及启用或停用模组和插件
  - 控制台：默认过滤面板自身的采样输出
- **MC Agent**：可选，基于 [Pi](https://github.com/badlogic/pi-mono) 编码代理。Agent 只能使用面板提供的 MC 工具，能诊断卡顿、定位实体、读日志、改配置和备份。删除文件必须由网页确认。
- **远程访问**：可选 Tailscale Serve，或通过反向代理接入的“公网网关”。网关带密码登录、按 IP 锁定和登录邮件通知。

## 快速开始

```sh
git clone https://github.com/911zsz/blockpilot.git
cd blockpilot
./scripts/install.sh            # 检查 Python，创建 blockpilot.json 和数据目录
python3 app.py serve --config ./blockpilot.json
```

打开 <http://127.0.0.1:18080>，在“服务器”页新建一个服务端。要让面板启动和停止 Minecraft，需要安装系统服务，完整步骤见 **[部署指南](docs/DEPLOY.md)**。

## 文档

- [部署指南](docs/DEPLOY.md)：在 Linux 或 macOS 上从零部署，包括系统服务、sudo 授权、内网穿透、远程访问和 Agent。
- [配置参考](docs/CONFIG.md)：所有配置项、环境变量和默认值。
- [安全说明](docs/SECURITY.md)：威胁模型和加固建议。

## 测试

```sh
python3 -m unittest discover -s tests
```

## 许可证

[MIT](LICENSE)
