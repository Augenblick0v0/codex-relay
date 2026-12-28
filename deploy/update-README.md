# Relay 官方客户端更新

生产入口为系统定时器 `codex-relay-update.timer` 和 `python3 -E -s -B -m relay.updater`。生产调度只接受来源标记为 official-sigstore 且已通过兼容验证的记录。

## 版本检查

「Codex 版本」页分别控制自动检查、自动应用和周期，默认关闭。手动检查和回滚均写入带唯一编号的队列。保存设置和刷新页面不会下载或执行程序。定时器每分钟本地读取一次，未开启自动检查且没有待处理操作时直接结束。

1. 更新器从 OpenAI 官方 GitHub Release 选择 x86_64 Linux musl 稳定包，与 npm 的 @openai/codex 正式版本交叉核对。
2. 仅当允许应用时，下载同一发布的包及其 .sigstore 签名材料。核验大小、SHA-256、GitHub Actions 发行者和与版本标签一致的 OpenAI rust-release 工作流身份。核验工具为固定的 Cosign，来源记录在 [组件清单](update-components.json)。
3. 解压时检查成员、路径和总大小。只在断网、非 root、只读容器中运行版本和 app-server 接口检查，无项目、密钥、模型出口或主机配置。通过后再原子切换清单。下载或验证失败保留原版本。首个候选若未通过兼容检查，真实派工仍不可用。
4. 运行编号固定官方包、通用镜像和桥接脚本，交接与验证不会切到另一个版本。视觉桥只给已获视觉授权的任务。回滚要求已有上一版，回滚后暂停有问题的版本。保留当前、前一版、暂停版和已固定版本的文件。

## 文件

| 路径 | 内容 |
| --- | --- |
| /etc/codex-relay/updates.json | 定时策略和一次性操作 |
| /etc/codex-relay/runtime-image | 固定的通用镜像 ID |
| /var/lib/codex-relay/update-status.json | 最近检查、签名、兼容性和操作状态 |
| /var/lib/codex-relay/releases | 包、签名、版本清单、历史、运行编号与桥接文件 |
| /opt/codex-relay/tools/cosign | 宿主验签工具 |

初装不包含客户端。要安装第一个版本，在「Codex 版本」启用自动应用并保存，再执行一次检查。通过兼容验证后，可随时关闭自动应用。兼容检查不验证真实模型、账号授权或平台判卷效果。

## 子会话启动约定

调度器从运行编号取得 codex_dir 和 bridge_path，分别以只读方式绑定到 `/opt/codex` 和 `/opt/relay/bridge.py`。RELAY_MODEL 指定该任务的文本模型，RELAY_CODEX_VERSION 指定运行编号固定的版本。启动桥会验证版本，为子进程创建临时 HOME、CODEX_HOME 和最小环境。记录中包含视觉授权时才写入 RELAY_VISION_MCP=1 并挂入独立的视觉工具。任务副本可写，模型出口仅通过 /gate 下的专属 Unix 套接字。独立验证器只取得待验证副本，无法使用模型出口或视觉工具。
