# Windows 与 Linux 镜像服务修改计划

**目标**：在两套系统部署同一套镜像服务，用 Windows 完整版推送，用现有客户版查询和领取。

- [ ] 在 `remote_image_server.py` 增加可配置的 IPv4 监听地址。默认 `127.0.0.1:8765`。保留 `--port`、`--data-dir` 和 Windows 脚本原有默认数据库路径。Linux 独立服务默认使用 `$XDG_DATA_HOME/nx-writer/service`，未配置时用 `~/.local/share/nx-writer/service`。独立服务和 Windows 完整版使用相同的 HTTP 服务器及安全的端口绑定规则。
- [ ] 在共有页面中显示数据路径和镜像列表。Windows 保留打开文件夹操作，Linux 允许复制路径。验证本机主页、非本机拒绝访问及现有接口。
- [ ] 在 `remote_image_dialog.py` 增加服务器地址。切换目标时清除输入的发布密钥，只有默认本机地址自动读取本机密钥。查询、推送和拉取沿用原接口。用临时服务验证实际发布与现有客户代码领取。
- [ ] 交付 Windows 完整版及独立服务包。服务包带 Windows、Linux 启动脚本、Linux systemd 示例和迁移说明。用 Python 3.12 在两套平台验证启动、重启、SQLite 数据和扣次行为，确认客户版 EXE 散列未变。
