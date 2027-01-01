# Codex Relay

将一份编程计划分给多个隔离的 Codex 线程，由主控检查阶段结果，在独立环境重放补丁和验收命令。提供本机 MCP、命令行和中文 HTTPS 控制台。

这是面向 **Pirten** 的第三方项目。文本派工需要可用的 Pirten 账户、该账户的 API Key 和平台允许使用的模型。请先确认你有权向提供商发送所选代码，并遵守平台使用规则。仓库没有附带账户、密钥、浏览器配置或 Codex 二进制文件。

## 如何工作

1. 主控明确选择 Relay，指定任务、可读文件、可写范围、依赖、优先级和验收命令。
2. Relay 检查提交的公开代码和测试数据。默认需在控制台批准一次。可信部署可选择由主控直接启动检查通过的计划。
3. 调度器读取账号授权并发和占用。每个任务独立使用 Docker 工作目录、临时 HOME 和官方 Codex CLI。容器无外网，模型请求经宿主网关进行检查和脱敏。
4. 主控查看阶段证据，必要时在同一线程追加验证。Relay 保存报告、用量、错误分类及候选补丁。合并结果另在断网容器中验收，主控自行决定是否应用。

| 功能 | 行为 |
| --- | --- |
| 并发 | 初装手动上限为 1。可选择跟随平台有效授权，最高 32。没有新鲜的账号数据时等待，降档不打断在途任务。 |
| 分工 | 可选无工具馒头题。成绩不同的同批线程优先匹配重要或简单任务，只有相同授权、依赖和基线的任务可交换。全对、全错或单任务均继续。单题结果只作参考。 |
| 推理强度 | 正常档和未答对档分别设置，支持 `max`。会话详情区分发出值与上游回报。 |
| 长任务 | 默认在 75 次调用、75 轮助手历史或约 180K 输入时准备交接，80 次或约 200K 停止继续请求。自动模式从检查点接力，也可选手动取回。 |
| 独立识图 | 可选。子 Codex 主动请求后才调用单独配置的视觉模型。图片外发需授权。 |
| 统计 | 会话维度的用量、费用估算、复核、错误和判卷。估算不授予并发或平台额度。 |

## 先在本地运行测试

建议使用 Debian 12 或相近的 Linux 环境，Python 3.11 及以上。下面的测试使用临时目录、合成输入和本地模拟服务，不需要平台登录或 API Key。

```sh
sudo apt-get install git python3 python3-pil python3-cryptography nodejs
python3 -B -m unittest discover -s tests
for f in web/*.js; do node --check "$f" || exit 1; done
```

## 安装到单机 Linux

适用 **x86_64、systemd、Docker Engine**。请在受信任的专用主机或虚拟机上安装。调度器可操作 Docker，Web 控制台通过本机代理管理设置。执行前审阅脚本和服务单元。安装器只用于首次安装，不会替换已有核心部署。

### 1. 准备依赖

从可信的官方来源安装 Docker Engine 和 Google Chrome 稳定版，确认 `docker` 和 `google-chrome` 命令可用。保留 Chrome 的沙箱。Debian 12 上的其余依赖可用以下命令安装。

```sh
sudo apt-get update
sudo apt-get install git curl ca-certificates openssl python3 python3-cryptography \
  python3-pil python3-tk dbus-daemon procps util-linux xauth xdotool xvfb \
  x11-utils x11vnc fonts-noto-cjk
sudo systemctl enable --now docker
```

在仓库根目录运行以下命令。构建脚本会把已拉取的官方 Python 镜像解析为不可变摘要，只将 Dockerfile 交给构建器。

```sh
sudo docker pull --platform linux/amd64 python:3.11-slim
sudo bash deploy/build-image.sh
```

### 2. 安装服务

下载 [组件清单](deploy/update-components.json) 中的 Cosign。安装器将校验 SHA-256，默认关闭派工、自动启动、首题检测、定时更新和独立视觉功能。

```sh
tools_dir="$(mktemp -d)"
curl -fLsS --proto '=https' --proto-redir '=https' \
  https://github.com/sigstore/cosign/releases/download/v3.1.7/cosign-linux-amd64 \
  -o "$tools_dir/cosign"
sudo bash deploy/install.sh --check "$tools_dir/cosign"
sudo bash deploy/install.sh "$tools_dir/cosign"
sudo bash deploy/web/install.sh
sudo codex-relay info
```

默认控制台在 **https://127.0.0.1:18477/**。初装生成独立管理密码和自签名证书。在本机私密终端查看初始密码与证书指纹，核对后再登录。不要将输出粘贴到聊天或公开问题中。

```sh
sudo cat /etc/codex-relay-web/password
sudo openssl x509 -in /etc/codex-relay-web/cert.pem -noout -fingerprint -sha256
```

远程管理时，优先通过 SSH 隧道转发回环端口。在自己的电脑上将 `user@server` 替换为登录目标，保持隧道打开。控制台会核对 Host 和 Origin，请使用上面的 IP 和端口。第二个端口仅在下一步手动登录期间使用。

```sh
ssh -N -L 127.0.0.1:18477:127.0.0.1:18477 -L 127.0.0.1:5909:127.0.0.1:5909 user@server
```

**可选的局域网访问。** 如需直接监听内网地址，在首次运行 Web 安装脚本前，用 `sudo install -d -m700 /etc/codex-relay-web` 创建目录，再用 `sudoedit /etc/codex-relay-web/listen.env` 填入以下三项。将示例中的绑定地址和来源网段替换为自己的实际值。地址需为回环或私网 IPv4，端口范围为 1024–65535，来源只填一个 CIDR。建议限制到管理电脑的单个地址，配合主机防火墙使用。

```ini
RELAY_WEB_BIND=10.0.0.2
RELAY_WEB_PORT=18477
RELAY_WEB_ALLOW=10.0.0.0/24
```

安装时自动生成包含选定 IP 的证书。也可以自行提供匹配的 `cert.pem` 和 `key.pem`。已有证书不会被覆盖。日后更改绑定 IP 时，请同时更新证书，在确认无误后重启 `codex-relay-web.service`。请勿把管理台开放到公网。

### 3. 初始化账户和官方客户端

- 在服务器的交互终端执行 `sudo /usr/local/sbin/pirten-browser-status --login`。用 VNC 客户端连接本机 TCP 端口 5909，例如 TigerVNC 的 `127.0.0.1::5909`，输入终端显示的一次性密码。在专用 Chrome 内自行登录 Pirten，确认个人页面可见，断开查看器。窗口最长保留 10 分钟。请勿将 VNC 暴露给外网。
- 在控制台「概览 → 平台账号」点「立即获取」，确认授权并发与占用。后台按需启动专用浏览器，读取后退出。登录过期时重新执行登录命令。接口或页面布局变化可能导致采集暂停。
- 在「Codex 版本」开启「自动应用」并保存，执行一次检查。定时器按分钟处理请求。等待签名、兼容性检查完成并出现当前版本。日后可独立选择定时检查和自动应用。参见[版本验证](deploy/update-README.md)。
- 在「派工与材料」填写你自己的模型 ID 和 API Key。文本任务支持 `https://api.pirten.com/v1` 和 `https://free.pirten.com/v1`，使用 HTTPS Responses 流式接口。密钥绑定目标地址，换地址时需重新配置。网页能保存其他格式合法的地址，调度器仍只允许上述文本服务。
- 确认派工范围后打开派工开关。用 `sudo codex-relay info` 查看 `enabled`、`ready` 和 `account_sync`。刚安装时没有激活的官方客户端，`ready` 为假是正常的。

### 4. 连接主控 Codex

无需其他任务执行器。安装程序不编辑你的 Codex 配置。MCP 要访问权限受限的本机状态目录，须由可信管理员运行。以下配置适用于已具备该权限的本机主控。将它加入该主控的 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`），已有同名配置时请合并。

```toml
[mcp_servers.codex_relay]
command = "/usr/local/bin/codex-relay"
args = ["mcp"]
startup_timeout_sec = 15
tool_timeout_sec = 65
```

普通账户可通过运维方授权的受限启动器调用固定的 `/usr/local/bin/codex-relay mcp`。不要放宽状态目录或密钥文件的权限，也不要给不可信用户任意 sudo 权限。

可选安装 [Skill](skill/codex-relay/SKILL.md)，将整个 `skill/codex-relay` 目录复制到该主控的 `~/.codex/skills/`。需要长期规则时，审阅并合并 [AGENTS.md 片段](deploy/routing.md)，保留现有项目约定。新开会话即可查看工具。

## 从一份公开计划开始

可对主控说「使用 Codex Relay 为这份可公开的 Python 代码增加 CSV 导出和边界测试。先列出可写目录和验收命令。」只希望查看状态或规划时，请明确要求先不派工。

1. `info` 核对服务和账户。用 `stage` 暂存公开代码和合成测试数据，返回 `repo` 和 `paths`。该步骤不会调用模型。Markdown、项目文档、主对话、私人数据和凭据禁止外发。
2. 主控检查计划、依赖、写入边界、公开范围与目的地。默认用 `prepare` 创建待审清单，在「异常与待办」批准后用 `submit` 提交一次。明确选择 Relay 且已开启主控自动启动时，可直接使用 `dispatch_plan`。
3. 记录 `run`，使用 `status`、`wait` 和 `reviews` 跟踪。主控通过 `review_claim` 和 `review_answer` 核对差异、测试与具体后续工作。真实用户决策单独记录。短会话应补足有意义的测试和验证，不能为计数伪造回复或拆分空命令。
4. `collect` 获取本机候选补丁和独立验收结果。先核对原项目基线和差异，再决定是否应用。出错时沿用原运行编号排查，避免重复派工。

### 只在本机验证材料暂存

以下命令使用两份合成文件。它会写入本机材料目录，重复运行相同输入会复用内容。无需打开派工，也不会读取浏览器或调用模型。

```sh
sudo codex-relay stage <<'JSON'
{"public":true,"files":[{"path":"src/report.py","text":"def export(rows):\n    raise NotImplementedError\n"},{"path":"tests/__init__.py","text":""}]}
JSON
```

下面的 JSON 展示主控生成的计划。将 `repo` 换成上一步的返回值。人工审批模式下交给 `prepare` 预览，提交后会产生真实费用，示例没有执行提交操作。

```json
{
  "source": "plan",
  "plan_id": "csv-export",
  "plan_version": "1",
  "repo": "<stage 返回的 repo>",
  "public": true,
  "paths": ["src", "tests"],
  "tasks": [
    {
      "name": "export",
      "priority": "important",
      "goal": "实现 CSV 导出，验证 Unicode、引号、列名不一致、流式输入和异常恢复，并与标准库对照。",
      "write": ["src", "tests"],
      "verify": "python3 -B -m unittest discover -s tests",
      "deps": []
    }
  ]
}
```

### 自动交接与中断恢复（v1.0.1）

- 正常交接默认没有总会话数上限。每条新线程仍受单会话调用数、上下文、时间和费用预算约束。相邻交接没有代码进展时停止并报告。手动交接仍等待接手。
- 在「派工与材料 → 调度限制 → 中断重试次数」设定每项任务允许的连续重试次数。默认 3 次，范围 0–20，0 表示首次中断即暂停。首次执行不占重试次数。升级后会忽略旧的 `max_sessions`，保存设置时移除旧项。运行中会话沿用启动时的设置。
- 网络中断、5xx 或重启后先核对是否发送及交付。只有证明确实未发且无副作用的普通故障才允许按预算重试。自动续接失败一次后锁定检查点。
- 自动重试依次至少等 10、20、40 秒，此后翻倍至 300 秒，尊重临时服务错误的 `Retry-After` 秒数。仍需满足并发、材料授权及版本检查。正常交接后重置连续重试计数。取消、认证或权限拒绝、额度限制、敏感数据、检查点异常和验收不通过按各自的保护规则处理，不盲目重试。
- 次数耗尽后只暂停该任务，保留下游依赖。主控用 `wait` 或 `status` 获取 `interruptions`，其中包含运行编号、任务名、原因、重试次数及下次执行时间。`info.paused_tasks` 显示最近的暂停任务。MCP 断开时通知保存在本机，重连查询即可读取。
- 在「异常与待办 → 中断重试与暂停任务」核对原因，排除故障后点「继续任务」。恢复使用原授权和检查点，重置本轮重试次数。若要放弃整次运行，使用 `cancel`。旧版本中已经终止或阻断的任务不会因升级而自动启动。

## 数据与运行边界

- 代码经脱敏网关发送给选定的服务。自动过滤不能识别所有个人信息。只提交允许公开的最小文件集。视觉请求会把选中的图像交给其他模型，请单独审查图片、目标地址与权限。HTTP 视觉接口会明文传输数据，仅限可信网络。
- 默认在有待查会话时每 5 分钟查询判卷，最多跟踪 7 天。平台页面没有给出线程 ID 时按录制分钟和轮数等证据匹配，歧义记录留待复核。平台用户侧计数、主控复核和真人回复分开统计。
- 若平台先结算、后录制，独立完成的单线程也可按结算轮数核对。要求录制分钟两端唯一、结算分钟和双方轮数吻合，且后续回复均已送达、属于新一轮并明确记录为零推理用量。证据不全时保留待核对。
- 配置与密钥位于 `/etc/codex-relay/`，管理台凭据位于 `/etc/codex-relay-web/`，账本、补丁、任务和版本位于 `/var/lib/codex-relay/`，专用浏览器使用 systemd 的 `pirten-view` 状态目录。不要公开这些目录或备份。运行历史的 24 小时恢复期限不代表所有账本和产物都在 24 小时后删除。
- 查看状态可用 `systemctl status codex-relay codex-relay-web-broker codex-relay-web codex-relay-update.timer`。如需维护，先等待在途任务结束，再关闭派工并备份配置及业务数据。升级官方客户端与升级 Relay 本身是两项独立操作。


## v1.0.2 主控等待与运行诊断

主控可用 `codex-relay monitor RUN 600` 一次等待最长十分钟，监控时长范围 1 到 1800 秒。MCP 的 `monitor` 和 `wait_event` 单次最多 40 秒。保留原来的 `wait` 和 `status`。新接口只返回状态摘要和续接信息，普通进度变化不会逐次触发复核。中断后用原运行号继续，明确需要处理的复核才列出详情。详见 [主控跟进流程](deploy/routing.md)。

单个任务完成后，组合验证仍可能在进行。控制台将本地派工条件、最近一次上游请求、复核响应时间与平台判卷分别展示。同一运行内遇到相关 HTTP 503 时共享冷却，探测成功再恢复同伴。各任务保留原有的重试次数上限和人工继续入口。补丁检查区分差异标记与真实内容，仍对完整文件和敏感内容进行检查。

### 可选的本机用量导入

使用 `codex-relay controller-usage RUN < usage.jsonl` 导入一次运行的脱敏完整快照。每行是一个模型响应的计数对象，只允许 `response_id`（本地唯一代号）、`kind`（monitor、mixed、review 或 other）、`input_tokens`、`cached_input_tokens`、`cache_write_input_tokens`、`output_tokens` 和可选的 `duration_ms`。每份最多一万行。重复代号按首次有效记录计数。缓存读写均含在输入中。仅保存监控类汇总，每次替换同一运行的快照。控制台显示最近导入的监控用量，其他类别仅在命令行返回。没有导入时显示未知，不读取任何主控会话文件。混合开发请求不计入纯监控开销。统计结果不作为计费依据。

## 许可证

本项目采用 [MIT 许可证](LICENSE)，允许使用、修改、再发布和商用。分发本软件的副本或实质性部分时，须保留原版权声明和许可声明。

### 外发前检查

只选工作必需的公开文件或合成测试数据。逐一检查源文件、注释、字符串、正则、测试样例和预期工具输出。包含保密声明、受限内容、凭据或个人资料时排除整个文件，本地完成涉及这些材料的验证。公开仓库同样适用。各任务的可读范围不同就拆分运行。平台提示材料问题时停止对应运行的后续外发，不重放原请求。

### 多个主控协同复核

MCP 客户端可在领取时传入随机的本地 `owner`（16 至 96 个 ASCII 字母或数字），回复时带上同一值。归属标识仅用于区分领取者，不替代身份验证。服务只保存摘要并返回 `lease_until`。在 300 秒内用 `review`、当前 `version` 和原 `owner` 续租。到期后须显式按版本续租或接管，再使用新版本回复。普通领取不会自动接管已领取的复核。未使用租约的旧客户端保留原版本检查。租约不延长子任务复核期限。

## v1.0.4 思考引用保护和官网同步

### 思考引用与判卷（v1.0.4）

- 查看 `status` 中的 `reasoning_integrity` 和 `judgment_sync`。前者记录本机核对结果，后者来自官网。收到 `reasoning_incomplete` 时，核对平台判卷、思考设置和留存历史。不要根据本机计数推断判卷结果。
- 收到 `reasoning_integrity` 时，向主控报告运行、任务和送达状态，停止该线程的后续发送。仅在来源、模型、线程、顺序和完整性均可核实且符合原有续接条件时恢复。缺失原件时保留可验证的工作成果，不补写引用、不重放请求、不用追加轮次修复判卷。

在 Responses 协议的推理项中，Relay 保留已核实上游签发的引用。普通文本、工具结果、元数据和嵌套 JSON 继续脱敏。主机只为恢复校验保存有序引用摘要，密文随原有加密历史到期清理。升级后，服务只在本机检查保留期内的旧历史，记录损坏数量。旧档案没有可信摘要时，系统不会自动把其中的引用视为可信。

会话列表和详情展示当前执行段的核对结果。旧记录标为“本机留存历史”时包含续接前的历史。官网读取器支持按会话数统计的页面和消费预览，预览不参与额度计算。若账户概览发生变化，经过两次一致读取且唯一匹配的判卷明细仍可同步。账户授权无法核实时继续暂停新派工。

## v1.0.3 脱敏、额度与恢复

### 主控通知与恢复（v1.0.3）

- 调用 `info` 检查账户、未读通知和暂停项。用 `notices` 补读全局通知，收到 `monitor` 的事件后核对对应运行、任务、请求送达状态、证据、重试次数及处置。首错、恢复、隔离、暂停和待补验事项如实反馈。阅读不会确认，处理后只对已读的 ID 调用 `notices_ack`。旧 MCP 可用 `codex-relay notices [RUN]` 和 `codex-relay notices_ack ID...`。不把通知回执视为解除暂停或批准。
- 只允许首次发送前隔离已配对的非必要工具结果，缺失证据需本机补验。已发送、送达未知、平台拒绝、工具未配对及材料权限存疑时保留检查点，暂停相关外发并核对，不重放、不改历史。自动续接首次失败即停止。独立任务按各自授权继续。
- 调用或历史助手轮达到 75、输入估算达到 180000 或收到 warn 时优先收尾。保留 78 次加强提醒、80 次或 200000 输入硬停。rotate_required 后禁止继续旧线程。平台判卷、主控代码复核、本人审批分别核对。

账户页按中英文卡片分别读取，授权、质量规则和本地预估分列。首检前继承额减保守累计费用的结果是本地估算，另计在途与待结算。未知余额不扩大授权。按期累计，不以午夜刷新复核额度。公开规则发生变化时通知人工核对，网页文案不写入本地策略。

文本传输与公开规则检查默认直连。如需本机代理，可为调度服务设置 CODEX_RELAY_PROXY_PORT，端口范围为 1 到 65535，目标固定为 IPv4 回环地址，保留原主机 TLS 校验。

账户采样中断后，先等授权和余额重新核实。仅首段最后一次编程请求因采样失败或过期被本地拒绝、确认未发且零用量、之前的请求已交付、工具均配对、保留历史完整时，主控才可复核补丁并用本机 `codex-relay followup` 提交新的具体反馈。输入为含 `session_id`、`version`、`recovery_digest`（复核补丁的 SHA-256）和 `feedback` 的对象数组。保留原线程及调用预算。额度不足、平台拒绝和送达未知不适用。
