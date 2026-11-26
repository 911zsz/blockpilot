# BlockPilot 配置参考

BlockPilot 需要 Python 3.9 或更高版本。面板本身使用标准库，仅凭默认配置即可打开本机界面。安装和运行游戏实例还需要 Java 与系统服务。Pi、公网网关、Tailscale 和邮件通知均可选。

```sh
./scripts/install.sh
python3 app.py serve --config ./blockpilot.json
```

在运行面板的主机上打开 `http://127.0.0.1:18080`。默认实例目录为空时，可在面板安装一个服务端，或放入可信的现有实例。安装脚本接受配置文件路径作为第一个参数，并保留同名的现有文件。

## 配置来源

默认读取程序目录的 `blockpilot.json`，可用 `--config` 或 `BLOCKPILOT_CONFIG` 改变。优先级从高到低为命令行参数、对应的 `BLOCKPILOT_*` 环境变量、JSON 文件、内置默认值。例如 `BLOCKPILOT_LISTEN_PORT=19001` 和 `BLOCKPILOT_TAILSCALE_ENABLED=true`。环境变量的端口和字节数用十进制整数，布尔值用 JSON 的 `true` 和 `false`。可选字符串或路径用 JSON `null` 或空环境变量清除。相对配置路径以配置文件所在目录为基准，支持 `~`。未显式指定配置文件且默认文件不存在时使用内置值。显式指定的文件缺失会报错。

面板支持 `--state`、`--listen`、`--port`、`--root`、`--pi`。旧参数 `--root` 指定默认实例路径，其父目录成为服务器根目录。部署时建议在面板和游戏启动器上指定同一个配置文件。启动器 `scripts/run-server.sh` 另支持 `--instance` 选择允许范围内的实例，以及 `BLOCKPILOT_PYTHON` 选择 Python。

## 面板与实例

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `panel_name` | `BlockPilot` | 面板对外显示名称，用于浏览器标题、公网登录页、邮件与启动日志 |
| `listen_address` | `127.0.0.1` | 本机入口，仅接受环回 IPv4 或 IPv6，例如 `::1` |
| `listen_port` | `18080` | 本机 HTTP 端口 |
| `state_dir` | macOS 为 `~/Library/Application Support/BlockPilot`，Linux 为 `${XDG_STATE_HOME:-~/.local/state}/blockpilot` | 面板数据库、凭据、Pi 会话、文件回收站和配置历史。目录须由面板账号持有，权限为 700 |
| `server_root` | 程序目录中的 `data` | 实例、运行时及备份各目录的默认基准 |
| `default_instance_path` | `<server_root>/server` | 默认实例目录。该实例受保护，面板不会删除整个实例 |
| `default_instance_name` | `默认服务器` | 初始化默认实例时使用的名称，已有注册表保留自己的名称 |
| `instances_dir` | `<server_root>/instances` | 安装和导入实例的基目录，也是 `instances.json` 和 `active-path` 的位置 |
| `runtimes_dir` | `<server_root>/runtimes` | Azul JRE 的下载及安装目录 |
| `backups_dir` | `<server_root>/backups` | 世界存档与备份计划目录 |
| `game_port` | `25565` | 新装和导入实例的游戏端口。已有实例以 `server.properties` 为准 |
| `rcon_port` | `25575` | 新装和导入实例的 RCON 端口。已有实例以 `server.properties` 为准 |
| `upload_max_bytes` | `1073741824` | 单次上传字节上限。设为 0 禁用上传 |
| `disk_reserve_bytes` | `268435456` | 上传和安装器下载开始前保留的可用字节数。单独的世界备份检查可用空间至少为 3 GiB |

默认实例、实例基目录、状态目录、备份目录与运行时目录须互不重叠。文件回收使用原子重命名，状态目录和实例跨文件系统时会拒绝移动。新装及导入的游戏实例监听 IPv4 环回地址，请通过可信的 TCP 转发发布游戏端口。已有实例的监听地址需核对，尤其是启用 RCON 时。备份计划可在面板设置，默认每 6 小时检查，保留最近 8 份定时备份。定时任务要求活动服就绪，并曾在上一份备份后观察到有玩家在线。

## 服务和 Java

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `service_manager` | macOS 为 `launchd`，Linux 为 `systemd`，其他平台为 `none` | Minecraft 启停和进程识别的后端，`none` 禁用服务操作 |
| `service_name` | launchd 为 `org.blockpilot.minecraft`，systemd 为 `blockpilot-minecraft.service` | launchd 标签或 systemd 完整单元名 |
| `service_scope` | macOS 为 `system`，其他平台为 `user` | launchd 的 system 或 GUI 域，或 systemd 的 system 或 `--user` 单元 |
| `service_sudo` | system 范围的 launchd 为 `true`，其他为 `false` | 通过 `sudo -n` 执行服务控制命令。用户范围的服务保持为 `false` |

Linux 系统单元模板位于 `deploy/blockpilot-panel.service` 和 `deploy/blockpilot-minecraft.service`。调整程序、配置路径和服务账号，将它们安装进系统单元目录。将 `service_scope` 设为 `system`。面板需通过 sudo 时，将 `service_sudo` 设为 `true`，并用 `visudo` 验证 `deploy/sudoers.linux.example`。示例只授权对应实例启动器的 start、restart，以及控制台无响应时使用的 stop。改用用户单元时，移除 `User=` 和 `Group=`，把安装目标改为 `default.target`，并使用 `systemctl --user` 安装和管理。

macOS 使用 `deploy/org.blockpilot.panel.plist` 和 `deploy/org.blockpilot.minecraft.plist`。调整绝对路径、Python 位置和 Minecraft 服务账号，将前者作为同一登录账号的 LaunchAgent，后者作为系统 LaunchDaemon。系统任务需由管理员安装，特权命令可参考经 `visudo` 验证的 `deploy/sudoers.macos.example`。也可通过 `python3 app.py install --config /绝对路径/blockpilot.json` 安装面板 LaunchAgent。

面板和游戏服务应由同一非 root 专用账号运行。游戏启动器根据 `active-path` 选择活动实例，并运行实例自己的 `panel-start.sh`。脚本须由该账号持有、拥有执行位且其他账号不可写。保留启动脚本末尾的 `exec`，保证 systemd/launchd 记录的是 Java 进程。现有实例的启动脚本如依赖旧目录布局，应先迁移并确认路径。面板检测 Java 时查询 macOS `java_home`、`JAVA_HOME`、`PATH`、Linux `/usr/lib/jvm` 和 `runtimes_dir`。缺少所需 Java 时，安装器在支持的平台上查找有 SHA-256 的 Azul Zulu JRE。采样 Java 调用栈另需同版本 JDK 的 `jcmd` 和足够的 JVM 附加权限。

## 网络和远程访问

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `public_address` | `null` | Minecraft 公开入口 `host:port`，用于监控探测。IPv6 写作 `[地址]:端口` |
| `frp_log_dir` | `null` | 可选的 FRP 日志目录。支持兼容的隧道服务和 frpc 行格式。启用后也检查本地 frpc 进程 |
| `mihomo_socket` | `null` | 可访问 mihomo/Clash `/connections` API 的 Unix socket，仅读取路由诊断 |
| `tailscale_enabled` | `false` | 启用 Tailscale Serve 访客身份检查 |
| `tailscale_binary` | `null` | 指定 tailscale CLI。空值从 PATH 或常见 macOS 路径查找 |
| `tailscale_http_port` | `18082` | 允许的 Tailnet 明文 HTTP 入口端口。HTTPS 使用 443，建议只配置 HTTPS Serve |
| `tailscale_hostname` | `null` | Tailnet DNS 名称。空值从本机 Tailscale 状态解析 |
| `tailscale_owner` | `null` | 唯一允许的 Tailscale 用户登录名。空值从本机节点拥有者解析 |
| `cloud_enabled` | `false` | 开启经认证 HTTPS 反向代理访问的独立后端 |
| `cloud_port` | `18081` | 云网关在本机使用的 IPv4 环回后端端口 |
| `smtp_recipient` | `null` | 新设备登录通知的收件邮箱 |
| `smtp_host` | `null` | 邮件服务器主机名 |
| `smtp_port` | `465` | SMTP 隐式 TLS 端口 |
| `smtp_username` | `null` | SMTP 认证用户名 |
| `smtp_sender` | `null` | SMTP 发件邮箱。空值使用 `smtp_username` |

Tailscale Serve 应转发本机 `listen_port`，并由 Serve 提供 `Tailscale-User-Login`。公网访问应使用独立的云网关后端，禁止将本机管理入口接到公网转发。云网关凭据与邮件密码保存方式见 [安全说明](SECURITY.md)。

## Pi

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `pi_path` | PATH 中的 `pi`，或程序目录下现有的 `.runtime/pi/pi`，否则为空 | 可选的 Pi 可执行文件，无 Pi 时其余面板功能照常启动 |

运行 `python3 app.py login <后端> --config ./blockpilot.json` 配置账号。面板使用自己的 Pi 配置及会话目录。启用 Pi 后，Unix 套接字需要较短的状态目录路径。应用保留模型列表以及默认选择字段，新会话不预选特定模型。

## 迁移现有实例

先在新配置中设定原实例基目录、默认实例目录、备份目录及服务标签。面板保留已有实例 ID 和显示名，并依据实例注册表同步 `active-path`。旧网关和邮件配置文件可放在新的状态目录中，确保权限为 600。远程集成需显式启用。迁移时同时核对 `instances.json` 中每个实例实际上位于默认路径或实例基目录的直接子目录，以及启动器使用的是同一份配置。
