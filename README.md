# bnbu-portal-mcp

**中文** · [English](#english)

让 AI 助手（Claude、Cursor、Codex 等）直接读取你在 **北师香港浸会大学（BNBU）iSpace** 上的课程、课件和作业，以及你的学校邮箱。提供 MCP 服务器和命令行两种用法，Windows、macOS、Linux 都能用。

> 非官方项目，与 BNBU 无关。只会访问你自己的 iSpace 账号和你自己的学校邮箱能看到的内容。

## 功能

- **课程**：列出你已选的所有课程
- **课件**：查看每门课的内容和文件，并下载到本地
- **作业**：列出作业，查看提交和评分状态。网页模式下，`submission_status` 还会返回说明（`intro`）、截止日期（`due`）和附件（`attachments`）
- **截止日期**：按时间从近到远列出即将到期的作业
- **MIS**：查看课表、成绩和 GPA（只读）
- **请假（Leave Application）**：查看你的请假记录和审批进度，以及请假表单需要填哪些项（只读，不能代你提交）
- **公告和文字信息**：读取老师发的公告、课程页面文字（考试时间、考试范围等）、通知和消息，并可按关键词搜索（默认搜“考试/期中/期末/exam/quiz”等）
- **新通知提醒**：只显示你还没看过的新通知（`portal-mcp new-notices`）；`portal-mcp watch` 会定时检查并弹出桌面通知（Windows / macOS / Linux），可加 `--deadlines 24`（小时） 提醒临近的截止日期。学校邮箱登录后，新邮件也会一起提醒，可用 `--mail-from @bnbu.edu.cn` 只提醒这个域名（或发件人里的一段文字）。已读记录只保存在本机配置目录
- **学校邮箱**：读取北师港浸大腾讯企业邮（文件夹、列表、搜索、读信、附件、发信）。走 Exchange ActiveSync（HTTPS），不走常被封的 IMAP/SMTP。搜索在本机缓存里进行。发信可用，但必须先给出预览，确认后才会真正发出
- **教学评估（MIS）**：查看待评估的课程（只读；没有开放时就是空列表）
- **提交作业**：用 `portal-mcp upload-and-save-submission 123 a.pdf b.docx` 一次上传同一份作业的多个文件（MCP 参数为 `assignid` 和 `file_paths`）。允许草稿时可稍后提交评分。若作业关闭了草稿，Moodle 可能立即提交评分，结果会显示 `status="submitted"` 并给出提示
- **填写教学评估**：`mis_evaluate` 为评分题选择最高档（包括兴趣和出勤），评语默认留空。遇到尚未填写的非评分题，会列出有效选项并暂缓提交。通过 `answers` 指定选项，例如 `{"medium of instruction": "English"}`

## 认证方式

iSpace 的 Moodle **手机端 web service（moodle_mobile_app）关闭后**，本工具默认用网页表单登录（`/login/index.php`）拿到 `MoodleSession` 和 `sesskey`，再走 Moodle 网页 AJAX（`/lib/ajax/service.php`）和页面接口。

若设置了可用的 `ISPACE_TOKEN`，iSpace 会使用 webservice REST。

作业的 `assignid` 在网页模式下是课程模块 id（`mod/assign/view.php?id=` 里的那个），与旧 mobile API 的 assignment 表 id 可能不同。

## 安装

把下面这段话发给你的 AI agent，让它帮你装好：

> 请帮我安装 https://github.com/genshinkleenahida/bnbu-portal-mcp ，按我的系统选合适的方式安装，把它配置成我所用 AI 客户端的 MCP 服务器，然后让我运行 `portal-mcp login` 输入自己的 iSpace 账号和密码，最后用 `portal-mcp upcoming-deadlines` 验证能正常使用。

## 学校邮箱

北师港浸大学生邮箱是腾讯企业邮。很多网络会封掉 IMAP/SMTP 端口，所以这一版只用 **Exchange ActiveSync**（HTTPS）：`https://ex.exmail.qq.com`。`ex.qq.com` 会应答探测，但拒绝这些请求，不要用它。

邮箱密码和 iSpace 密码分开保存。

```
portal-mcp mail login
portal-mcp mail sync
portal-mcp mail list --limit 10
portal-mcp mail search 期中
portal-mcp mail read "文件夹id:邮件id"
portal-mcp mail send --to yourname@bnbu.edu.cn --subject "你好" --body "正文"
```

`mail send` 默认打印预览，包括收件人、主题、正文、附件和回复线程。看过预览后，用相同参数加 `--confirm` 重跑即可发送。使用 MCP 时，先调用 `mail_send` 获取预览和 `preview_id`。助手应展示预览，等你同意后，用同一个 `preview_id` 和 `confirm=true` 再调用一次，以发送已预览的邮件。回复会带上 In-Reply-To、References、`Re:` 和引用的原文。

第一次同步大约最近 **90 天**，使用 ActiveSync 的三个月过滤器。`portal-mcp mail sync --full`（MCP 的 `mail_sync(full=true)`）会把整个邮箱下载到本机。若有非收件箱文件夹同步失败，结果会标记为部分完成，并在 `folders` 中列出错误。搜索覆盖本机已缓存的邮件。

如果开了「安全登录」，网页登录密码不能用来同步。请到网页版邮箱生成**客户端专用密码**（设置 → 账号 → 客户端专用密码），用完整邮箱地址和这个专用密码登录。没有系统钥匙串时，可以用环境变量 `EXMAIL_USER` 和 `EXMAIL_PASSWORD`（可选 `EXMAIL_HOST`）。

新邮件会进入 `new-notices` 和 `watch`。每个邮箱第一次成功检查时，只提醒最近 7 天的邮件。`--mail-from @bnbu.edu.cn` 按域名筛选，也可以填写发件人姓名或地址中的一段文字。正式检查会把本轮读到的所有邮件记为已处理。`new-notices --no-mark-seen` 可以预览结果。

`new-notices` 的 JSON 结果在 `sources` 中列出各来源的状态。部分来源失败时，其余来源仍可返回结果。普通通知和私信会分页补读，遇到不完整的页面会保留上次进度。`mark-notices-seen` 在已配置来源未查完时返回 `ok: false`。CLI 将诊断写入标准错误。

`watch` 的桌面通知失败后，会在同一账号下次检查时补发，包括重新启动后的 `watch --once`。同一配置目录建议仅运行一个桌面轮询进程。并行投递，或系统接收通知后进程在保存确认前退出，都可能让同一弹窗出现两次。

邮件缓存（主题、地址、每封正文最多前 20000 字）只留在你这台电脑上：

- 删密码：`portal-mcp mail logout`（不会动 iSpace 的密码）。
- 删缓存和本机随机设备号：删掉配置目录里的 `mail` 文件夹。每个邮箱在里面有自己的子目录（名字是地址和服务器的哈希，不是邮箱地址本身），换账号不会看到上一个邮箱的信。Linux 默认 `~/.config/portal-mcp/mail`（或 `$XDG_CONFIG_HOME/portal-mcp/mail`），macOS `~/Library/Application Support/portal-mcp/mail`，Windows `%LOCALAPPDATA%\portal-mcp\mail`。删掉对应子目录或整个 `mail` 文件夹后，下次同步会生成一个新的设备号。设置 `ISPACE_CONFIG_DIR` 可以换配置目录。
- 提醒记录保存在配置目录的 `notice_state.sqlite3` 中。邮件按邮箱地址和服务器区分，iSpace 通知及作业截止提醒按站点和用户 ID 区分。待补发的桌面通知会暂存标题。
- 升级时先停止旧版 `watch`，切换账号后重启常驻进程。旧 `notice_state.json` 会保留，其中的记录没有账号信息。各账号首次运行新版时，最近 7 天的内容和临近的作业截止提醒可能再出现一次。

## 注意

- 本工具不会替你写作业或答题，请遵守学校的学术诚信规定。
- 密码只保存在你本机的系统钥匙串里（Windows 凭据管理器 / macOS 钥匙串 / Linux Secret Service）。iSpace 用 `ISPACE_USERNAME` / `ISPACE_PASSWORD` 或 `portal-mcp login`；学校邮箱用 `EXMAIL_USER` / `EXMAIL_PASSWORD` 或 `portal-mcp mail login`，两条是分开的。密码不会被打印或上传到别处。
- 命令行：每个 iSpace 工具都是同名命令（下划线换成连字符），输出 JSON，例如 `portal-mcp search-text`。学校邮箱在 `portal-mcp mail` 下面。

## 许可证

MIT

---

## English

Lets AI assistants (Claude, Cursor, Codex, etc.) read your courses, materials and assignments on **BNBU iSpace**, and your school mailbox. Works as an MCP server or a CLI on Windows, macOS and Linux.

> Unofficial; not affiliated with BNBU. It only sees what your own iSpace account and your own school mailbox can see.

### Features

- **Courses**: list your enrolled courses
- **Materials**: browse each course's contents and download files
- **Assignments**: list assignments and check submission and grading status. In web mode, `submission_status` also returns `intro`, `due` and `attachments`
- **Deadlines**: upcoming due dates, soonest first
- **MIS**: class timetable, grades and GPA (read-only)
- **Leave Application**: your leave requests with approval status, and the fields of the leave form (read-only; it never submits one for you)
- **Announcements & course text**: read teachers' announcements, course page text (exam dates, scope, etc.), notifications and messages; search by keyword (defaults to exam / midterm / final / quiz and similar)
- **New-notice reminders**: show only notices you haven't seen (`portal-mcp new-notices`); `portal-mcp watch` polls and pops up a desktop notification (Windows / macOS / Linux), and `--deadlines 24` (hours) also reminds you of upcoming due dates. With school mail logged in, new Inbox messages are included; `--mail-from @bnbu.edu.cn` limits that to one domain (or any substring of the sender). The seen-list is kept only in your local config folder
- **School mail**: read BNBU Tencent Enterprise Mail (folders, list, search, read, attachments, send). Transport is Exchange ActiveSync over HTTPS, not IMAP/SMTP. Search runs on a local cache. Sending is available, but only after a preview and an explicit confirmation
- **Teaching evaluation (MIS)**: lists the courses waiting to be evaluated (read-only; an empty list just means none is listed right now)
- **Submitting**: use `portal-mcp upload-and-save-submission 123 a.pdf b.docx` to upload files for one assignment (MCP arguments are `assignid` and `file_paths`). When drafts are enabled, you can submit for grading later. When drafts are disabled, Moodle may submit immediately and the result reports `status="submitted"` with a warning
- **Filling in evaluations**: `mis_evaluate` selects the highest option for each rating question, including interest and attendance. The comment defaults to empty. For unanswered non-rating questions, it lists valid options and waits for `answers` such as `{"medium of instruction": "English"}` before submitting

### Auth

After Moodle's **moodle_mobile_app** service is disabled, this tool signs in through the normal web login form (`/login/index.php`), keeps the `MoodleSession` cookie and `sesskey`, and uses Moodle's web AJAX (`/lib/ajax/service.php`) plus HTML pages.

If `ISPACE_TOKEN` is set, iSpace uses webservice REST.

In web mode, assignment `assignid` is the course-module id (`view.php?id=`), which may differ from the old mobile API's assignment-table id.

### Install

Give this to your AI agent:

> Please install https://github.com/genshinkleenahida/bnbu-portal-mcp using the right method for my OS, register it as an MCP server in the AI client I use, have me run `portal-mcp login` to enter my own iSpace username and password, then verify it works with `portal-mcp upcoming-deadlines`.

### School mail

BNBU student mail is Tencent Enterprise Mail. Networks often block IMAP/SMTP, so this version speaks **Exchange ActiveSync** over HTTPS at `https://ex.exmail.qq.com`. `ex.qq.com` answers a probe but rejects these requests; do not use it.

The mailbox password is stored separately from the iSpace password.

```
portal-mcp mail login
portal-mcp mail sync
portal-mcp mail list --limit 10
portal-mcp mail search midterm
portal-mcp mail read "folder-id:message-id"
portal-mcp mail send --to yourname@bnbu.edu.cn --subject "Hello" --body "Text"
```

`mail send` prints a preview by default, including recipients, subject, body, attachments and reply threading. After reviewing it, rerun the same command with `--confirm` to send. With MCP, first call `mail_send` for a preview and its `preview_id`. The assistant shows you the preview and waits for approval, then calls `mail_send` with that `preview_id` and `confirm=true` to send the previewed message. Replies keep In-Reply-To, References, `Re:`, and a quote of the original.

The first sync covers about the last **90 days**, using the ActiveSync three-month filter. `portal-mcp mail sync --full` (MCP `mail_sync` with `full=true`) downloads the whole mailbox to this computer. If any non-Inbox folders fail, the result reports partial coverage and lists their errors under `folders`. Search uses the local cache.

If secure login is enabled, the website password will not work. Create a **client-specific password** in the web mailbox (Settings → Account → client-specific password) and log in with your full address plus that password. Where there is no OS keychain, set `EXMAIL_USER` and `EXMAIL_PASSWORD` (optional `EXMAIL_HOST`).

New mail shows up in `new-notices` and `watch`. Each mailbox starts with a seven-day window. Use `--mail-from @bnbu.edu.cn` for one sender domain, or pass a substring of the sender's name or address. A marking check records all observed messages, including those excluded by the sender filter. Use `new-notices --no-mark-seen` to preview.

The `sources` field in `new-notices` reports the outcome for each source. Available sources continue returning results during an outage. Notifications and direct messages are paged, with the previous scan boundary retained on incomplete reads. `mark-notices-seen` returns `ok: false` when a configured source could not complete. CLI diagnostics go to stderr.

A failed desktop notification is retried on the next check for that account, including after a restart with `watch --once`. Run one desktop watcher per config directory. Concurrent desktop deliveries or a process exiting after the OS accepts a notification but before acknowledgment can produce a duplicate popup.

The cache (subjects, addresses, and the first 20,000 characters of each body) stays on this computer:

- Remove the password with `portal-mcp mail logout` (this does not touch the iSpace password).
- Remove the cache and the random device id by deleting the `mail` folder in the config directory. Each mailbox has its own subdirectory there (a hash of the address and server, not the address itself), so switching accounts does not show the previous mailbox. Linux: `~/.config/portal-mcp/mail` (or `$XDG_CONFIG_HOME/portal-mcp/mail`). macOS: `~/Library/Application Support/portal-mcp/mail`. Windows: `%LOCALAPPDATA%\portal-mcp\mail`. Deleting that subdirectory, or the whole `mail` folder, makes the next sync create a new device id. `ISPACE_CONFIG_DIR` relocates the config directory.
- Reminder state lives in `notice_state.sqlite3` in the config directory. Mail is scoped to the address and server. iSpace notices and deadline reminders are scoped to the site and user ID. Pending desktop notifications retain their titles until acknowledged.
- Stop old watchers before upgrading and restart long-running processes after switching accounts. The legacy `notice_state.json` is preserved. Its records have no account identity, so recent notices from the last seven days and upcoming deadlines may be shown once again for each account.

### Notes

- It will not do your homework for you; follow your school's academic integrity rules.
- Passwords stay in your OS keychain (Windows Credential Manager / macOS Keychain / Linux Secret Service). iSpace uses `ISPACE_USERNAME` / `ISPACE_PASSWORD` or `portal-mcp login`; school mail uses `EXMAIL_USER` / `EXMAIL_PASSWORD` or `portal-mcp mail login`. The two entries are separate. Passwords are never printed or sent anywhere else.
- CLI: every iSpace tool is a command of the same name (underscores become hyphens) that prints JSON, e.g. `portal-mcp search-text`. School mail is under `portal-mcp mail`.

### License

MIT
