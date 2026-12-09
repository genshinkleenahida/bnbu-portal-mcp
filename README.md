# bnbu-portal-mcp

**中文** · [English](#english)

让 AI 助手（Claude、Cursor、Codex 等）直接读取你在 **北师香港浸会大学（BNBU）iSpace** 上的课程、课件、作业和 MIS 信息，以及学校邮箱。支持 MCP 服务器和命令行两种用法，兼容 Windows、macOS、Linux。

> 非官方项目，与 BNBU 无关。仅访问你自己的 iSpace 账号与学校邮箱内可见的内容。

## 功能

- **课程与课件**：列出已选课程，浏览课程目录并下载课件文件
- **作业与 DDL**：列出作业、查看提交/评分状态与作业说明附件，按时间排序查看即将到期的作业，并支持上传文件提交作业
- **公告、搜索与提醒**：读取课程公告、页面文字（如考试安排）、站内通知和消息，支持关键词搜索；可用 `portal-mcp new-notices` 查看未读更新，或用 `portal-mcp watch` 定时推送桌面提醒（含临近 DDL 与新邮件）
- **MIS 与请假**：查看课表、成绩、GPA 和请假记录/审批进度（只读）；查看并填写教学评估
- **学校邮箱**：接入北师港浸大腾讯企业邮，支持同步、列表、搜索、读信、下载附件及发信（发信前必须先预览并确认）

## 安装

把下面这段话直接发给你的 AI 助手，让它帮你完成安装和配置：

> 请帮我安装 https://github.com/genshinkleenahida/bnbu-portal-mcp ，按我的系统选合适的方式安装，把它配置成我所用 AI 客户端的 MCP 服务器，然后让我运行 `portal-mcp login` 输入自己的 iSpace 账号和密码，最后用 `portal-mcp upcoming-deadlines` 验证能正常使用。

除 MCP 外，所有功能也可通过命令行直接调用（输出 JSON），运行 `portal-mcp --help` 查看全部命令。

## 学校邮箱

学校邮箱为腾讯企业邮。校园网或外部网络常封禁 IMAP/SMTP 端口，本工具走 **Exchange ActiveSync（HTTPS）**（`https://ex.exmail.qq.com`），与 iSpace 账号分开登录。

首次同步默认拉取最近 **90 天** 邮件，搜索基于本地缓存；如需全量同步，运行 `portal-mcp mail sync --full`。

```bash
portal-mcp mail login
portal-mcp mail sync
portal-mcp mail list --limit 10
portal-mcp mail search 期中
portal-mcp mail read "文件夹id:邮件id"
portal-mcp mail send --to yourname@mail.bnbu.edu.cn --subject "你好" --body "正文"
```

- **发信安全确认**：`mail send` 默认只展示预览，确认无误后加 `--confirm` 才会发送；在 MCP 中也会先返回预览，经你同意后再发出。
- **安全登录提示**：如果邮箱开启了「安全登录」，请到网页版邮箱生成**客户端专用密码**（设置 → 账号 → 客户端专用密码），并用完整邮箱地址登录。
- **新邮件提醒**：登录邮箱后，`portal-mcp new-notices` 和 `portal-mcp watch` 会自动纳入新邮件，可加 `--mail-from @bnbu.edu.cn` 按发件人筛选。

## 隐私与说明

- **本地凭据保存**：密码仅保存在本机系统钥匙串（Windows 凭据管理器 / macOS 钥匙串 / Linux Secret Service），iSpace 与学校邮箱分开存储，不会被打印或上传。无钥匙串环境可用环境变量 `ISPACE_USERNAME`/`ISPACE_PASSWORD` 和 `EXMAIL_USER`/`EXMAIL_PASSWORD`。退出清理请运行 `portal-mcp logout` 或 `portal-mcp mail logout`。
- **本地缓存与记录**：邮件缓存和通知已读记录仅存放在本机配置目录（`portal-mcp`），删除目录即可清空。
- **学术诚信**：本工具不替你写作业或答题，请遵守学校相关规定。

## 许可证

MIT

---

## English

Lets AI assistants (Claude, Cursor, Codex, etc.) read your **BNBU iSpace** courses, materials, assignments, and MIS info, plus your school mailbox. Works as an MCP server or CLI on Windows, macOS, and Linux.

> Unofficial project, not affiliated with BNBU. It only accesses what your own iSpace account and school mailbox can see.

### Features

- **Courses & Materials**: list enrolled courses, browse course contents, and download files
- **Assignments & Deadlines**: list assignments, inspect submission/grading status with instructions and attachments, view upcoming deadlines soonest-first, and upload files to submit
- **Announcements, Search & Alerts**: read announcements, course text (e.g. exam dates), notifications, and messages with keyword search; check unseen updates with `portal-mcp new-notices` or enable desktop alerts with `portal-mcp watch` (including upcoming deadlines and new mail)
- **MIS & Leave**: view timetable, grades, GPA, and leave application status (read-only); list and submit teaching evaluations
- **School Mail**: connect to BNBU Tencent Enterprise Mail to sync, list, search, read, download attachments, and send emails (sending always requires a preview and explicit confirmation)

### Install

Send this prompt to your AI assistant to set it up:

> Please install https://github.com/genshinkleenahida/bnbu-portal-mcp using the right method for my OS, register it as an MCP server in the AI client I use, have me run `portal-mcp login` to enter my own iSpace username and password, then verify it works with `portal-mcp upcoming-deadlines`.

Every tool is also available directly from the CLI (JSON output). Run `portal-mcp --help` for the full command list.

### School Mail

BNBU uses Tencent Enterprise Mail. Because IMAP/SMTP ports are often blocked, this tool uses **Exchange ActiveSync over HTTPS** (`https://ex.exmail.qq.com`), with credentials stored separately from iSpace.

The first sync fetches roughly the last **90 days** and search runs on the local cache. Run `portal-mcp mail sync --full` to download the full mailbox.

```bash
portal-mcp mail login
portal-mcp mail sync
portal-mcp mail list --limit 10
portal-mcp mail search midterm
portal-mcp mail read "folder-id:message-id"
portal-mcp mail send --to yourname@mail.bnbu.edu.cn --subject "Hello" --body "Message body"
```

- **Send confirmation**: `mail send` prints a preview by default and only sends when rerun with `--confirm`; via MCP it likewise previews first and waits for your approval.
- **Secure login**: if secure login is enabled, generate a **client-specific password** in webmail (Settings → Account → Client-specific password) and sign in with your full email address.
- **New mail alerts**: once logged in, `portal-mcp new-notices` and `portal-mcp watch` include new mail; filter senders with `--mail-from @bnbu.edu.cn`.

### Privacy & Notes

- **Local credentials**: passwords stay in your OS keychain (Windows Credential Manager / macOS Keychain / Linux Secret Service), with iSpace and school mail stored separately and never printed or uploaded. In headless environments, use `ISPACE_USERNAME`/`ISPACE_PASSWORD` and `EXMAIL_USER`/`EXMAIL_PASSWORD`. Run `portal-mcp logout` or `portal-mcp mail logout` to remove saved credentials.
- **Local data only**: cached emails and read-state records stay strictly in your local `portal-mcp` config directory and can be deleted anytime.
- **Academic integrity**: this tool will not do your homework or exams; please follow your school's academic integrity policies.

### License

MIT
