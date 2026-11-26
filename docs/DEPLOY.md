# 从零部署 BlockPilot

本文从一台全新的机器开始，部署 BlockPilot 并让它管理 Minecraft 服务器。所有配置项的含义见 [CONFIG.md](CONFIG.md)，安全建议见 [SECURITY.md](SECURITY.md)。

## 架构速览

```
玩家 ──► 公网入口（端口映射 / frp 等内网穿透）──► 127.0.0.1:25565 ──► 当前活动的 Minecraft 实例
                                                                         ▲
管理员 ──► 127.0.0.1:18080（本机 / SSH 隧道 / Tailscale / 公网网关）──► BlockPilot 面板 ──┘
                                                          │ 控制台 FIFO、本机 RCON、systemd 或 launchd
```

- **游戏服务**：一个固定的系统服务。Linux 上是 `blockpilot-minecraft.service`，macOS 上是 `org.blockpilot.minecraft`。服务运行 `scripts/run-server.sh`，由它读取 `instances/active-path`，再启动当前实例的 `panel-start.sh`。所以切换实例不需要改服务定义。
- **面板服务**：另一个服务。它只监听本机，通过控制台 FIFO 和仅限本机的 RCON 与游戏交互。
- **实例端口**：所有实例都使用同一个游戏端口（默认 `25565`）。同一时间只运行一个实例，所以公网地址始终不变。

## 1. 准备环境

| 项目 | 要求 |
| --- | --- |
| 系统 | Linux（systemd，x86_64 或 aarch64）或 macOS 12 及以上 |
| Python | 3.9 及以上，只用标准库 |
| Java | 可以不预装。面板安装服务端时，会按 Minecraft 版本自动下载 Azul Zulu JRE |
| 账号 | 一个专用的非 root 账号，面板和游戏都用它运行，例如 `blockpilot` |
| 可选组件 | `jcmd`（随 JDK 提供，卡顿快照需要）、Pi（AI Agent）、Tailscale、frpc |

内存方面，面板本身只占几十 MB。整合包服务器按需分配：中型 Paper 服务器建议 4 GB 以上，大型 NeoForge 整合包建议 8 到 12 GB。

## 2. Linux 部署（systemd）

```sh
# 1) 创建专用账号和目录
sudo useradd --system --create-home --home-dir /var/lib/blockpilot --shell /usr/sbin/nologin blockpilot
sudo mkdir -p /opt/blockpilot /etc/blockpilot
sudo git clone https://github.com/911zsz/blockpilot.git /opt/blockpilot
sudo chown -R blockpilot:blockpilot /opt/blockpilot

# 2) 生成配置和数据目录
sudo -u blockpilot /opt/blockpilot/scripts/install.sh /etc/blockpilot/blockpilot.json
sudo chown blockpilot:blockpilot /etc/blockpilot/blockpilot.json
```

编辑 `/etc/blockpilot/blockpilot.json`，至少设置以下几项：

```json
{
  "panel_name": "BlockPilot",
  "server_root": "/var/lib/blockpilot/data",
  "service_manager": "systemd",
  "service_name": "blockpilot-minecraft.service",
  "service_scope": "system",
  "service_sudo": true,
  "public_address": "play.example.com:25565"
}
```

```sh
# 3) 安装两个系统服务（按需修改模板中的路径和账号）
sudo cp /opt/blockpilot/deploy/blockpilot-minecraft.service /opt/blockpilot/deploy/blockpilot-panel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now blockpilot-panel.service
sudo systemctl enable blockpilot-minecraft.service    # 安装好服务端后再启动

# 4) 允许面板启动和停止游戏服务，只授权这一个服务
sudo cp /opt/blockpilot/deploy/sudoers.linux.example /etc/sudoers.d/blockpilot
sudo visudo -cf /etc/sudoers.d/blockpilot
```

不想给 sudo 权限，也可以改用 systemd 用户单元：设置 `"service_scope": "user"` 和 `"service_sudo": false`，执行 `loginctl enable-linger blockpilot`，再把游戏服务装到这个账号的 `~/.config/systemd/user/` 下。

面板只监听 `127.0.0.1:18080`。在自己的电脑上用 SSH 隧道访问：

```sh
ssh -L 18080:127.0.0.1:18080 user@你的服务器
# 然后在本机浏览器打开 http://127.0.0.1:18080
```

## 3. macOS 部署（launchd）

```sh
git clone https://github.com/911zsz/blockpilot.git ~/blockpilot
cd ~/blockpilot && ./scripts/install.sh
```

1. 编辑 `deploy/org.blockpilot.panel.plist` 和 `deploy/org.blockpilot.minecraft.plist`，把里面的路径、Python 位置和用户名改成自己的。
2. 安装两个服务：面板作为当前账号的 LaunchAgent，游戏作为 LaunchDaemon。

   ```sh
   cp deploy/org.blockpilot.panel.plist ~/Library/LaunchAgents/
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.blockpilot.panel.plist
   sudo cp deploy/org.blockpilot.minecraft.plist /Library/LaunchDaemons/
   sudo launchctl bootstrap system /Library/LaunchDaemons/org.blockpilot.minecraft.plist
   ```

3. 按 `deploy/sudoers.macos.example` 只授权 `launchctl kickstart` 和停止这个服务，然后用 `visudo -c` 检查。
4. 如果 Mac 需要开机后无人值守运行，打开“自动登录”，让面板的 LaunchAgent 能自动启动，并关闭系统睡眠。

macOS 上的备份使用 APFS 克隆，几 GB 的世界存档约 1 秒就能完成，未改动的数据也不会额外占用空间。

## 4. 安装第一个服务端

1. 打开面板的“服务器”页，点“新建服务器”，选择类型和版本，然后勾选同意 [Minecraft EULA](https://aka.ms/MinecraftEULA)。
2. 安装完成后点“切换到这里”或“启动”，在“实时监控”页确认 TPS 和 MSPT 正常。
3. 已有的服务端可以直接迁移：把目录放进 `instances/` 后，用“导入文件夹”导入。也可以把它设为 `default_instance_path`，那样它会受保护，面板不会删除它。面板会把端口改成 `game_port`，并开启仅本机可用的 RCON。

## 5. 让玩家连进来

游戏实例只监听 `127.0.0.1`，需要再加一层可信的 TCP 转发：

- **有公网 IP**：在路由器或防火墙上，把外部端口转发到这台机器的 `25565`。注意防火墙必须只放行游戏端口。
- **没有公网 IP**：使用 frp 等内网穿透，把本地 `127.0.0.1:25565` 映射出去。配置 `frp_log_dir` 后，面板会读取隧道日志并检查 frpc 进程。
- 把对外地址填到 `public_address`，面板会每 30 秒做一次游戏握手探测，诊断网络是否通畅。

## 6. 远程管理（可选）

- **SSH 隧道**：最简单也最安全，见第 2 节。
- **Tailscale**：设置 `tailscale_enabled: true`，再执行 `tailscale serve --bg http://127.0.0.1:18080`。面板会核对访客的 Tailscale 身份，只允许 `tailscale_owner` 访问。
- **公网网关**：设置 `cloud_enabled: true` 后，面板会额外启动一个仅本机可访问的后端，默认端口 `18081`。你需要在前面放一层 HTTPS 反向代理（例如 Caddy），由代理注入网关校验头并转发到这个端口。第一次登录前，先在本机打开 `/cloud-password` 设置一个至少 12 个字符的访问密码。具体的头部约定和凭据文件说明见 [SECURITY.md](SECURITY.md)。

**不要**把 `18080` 这个本机管理入口直接暴露到公网。

## 7. MC Agent（可选）

1. 安装 [Pi](https://github.com/badlogic/pi-mono)，并在配置中设置 `pi_path`。
2. 在服务器终端执行 `./tui login openai-codex`，或换成其他提供方登录模型账号。凭据只保存在面板状态目录。
3. 打开“MC Agent”页选择模型。Agent 只能调用面板提供的 MC 工具，删除文件必须由你在网页上确认。

## 8. 升级、备份与排错

- **升级**：`git pull`，然后重启面板服务。游戏服务不需要重启。
- **数据位置**：面板数据在 `state_dir`，包括数据库、凭据和会话；服务器数据在 `server_root`，包括实例、备份和 Java 运行时。
- **检查**：运行 `python3 -m unittest discover -s tests`。面板日志用 `journalctl -u blockpilot-panel` 查看，macOS 上看 launchd 的 StandardErrorPath。
- **常见问题**：
  - **“当前用户没有启动系统任务的权限”**：说明 sudoers 没有授权，或 `service_name` 不一致。
  - **监控没有 tick 数据**：检查实例的 `server.properties` 里 RCON 是否开启、`server-ip` 是否为 `127.0.0.1`，以及版本是否不低于 1.20.3（需要支持 `tick query`）。
  - **卡顿快照报找不到 jcmd**：给实例装 JDK 而不是 JRE，或者确认 Java 路径下有 `jcmd`。
