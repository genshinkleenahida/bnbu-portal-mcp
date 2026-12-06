# bnbu-portal-mcp

**中文** · [English](#english)

让 AI 助手（Claude、Cursor、Codex 等）直接读取你在 **北师香港浸会大学（BNBU）iSpace** 上的课程、课件和作业，以及你的学校邮箱。提供 MCP 服务器和命令行两种用法，Windows、macOS、Linux 都能用。

> 非官方项目，与 BNBU 无关。只会访问你自己的 iSpace 账号和你自己的学校邮箱能看到的内容。

## 功能

- **课程**：列出你已选的所有课程
- **课件**：查看每门课的内容和文件，并下载到本地
- **作业**：列出作业，查看提交状态
- **截止日期**：按时间从近到远列出即将到期的作业
- **MIS**：查看课表、成绩和 GPA（只读）
- **请假（Leave Application）**：查看你的请假记录和审批进度，以及请假表单需要填哪些项（只读，不能代你提交）
- **公告和文字信息**：读取老师发的公告、课程页面文字（考试时间、考试范围等）、通知和消息，并可按关键词搜索（默认搜“考试/期中/期末/exam/quiz”等）
- **新通知提醒**：只显示你还没看过的新通知（`portal-mcp new-notices`）；`portal-mcp watch` 会定时检查并弹出桌面通知（Windows / macOS / Linux），可加 `--deadlines 24`（小时） 提醒临近的截止日期。学校邮箱登录后，新邮件也会一起提醒，可用 `--mail-from @bnbu.edu.cn` 只提醒这个域名（或发件人里的一段文字）。已读记录只保存在本机配置目录
- **学校邮箱**：读取北师港浸大腾讯企业邮（文件夹、列表、搜索、读信、附件、发信）。走 Exchange ActiveSync（HTTPS），不走常被封的 IMAP/SMTP。搜索在本机缓存里进行。发信可用，但必须先给出预览，确认后才会真正发出
- **教学评估（MIS）**：查看待评估的课程（只读；没有开放时就是空列表）
- **提交作业**：一次上传一个或多个文件，存成同一份草稿，然后提交评分。例如 `portal-mcp upload-and-save-submission 123 a.pdf b.docx`（MCP 参数：`assignid`、`file_paths`）
- **填写教学评估**：对待评估课程的每道评分题选最高档（评语默认留空）并提交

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

`mail send` 不加 `--confirm` 只会检查并打印将要发出的内容（收件人、主题、正文、附件、回复线程），不会发送。你看过预览之后，再加上 `--confirm` 才会发出。MCP 工具 `mail_send` 一样：只有 `confirm=true` 才发送。助手应先把预览给你看，等你同意再发。回复会带上 In-Reply-To、References、`Re:` 和引用的原文。

第一次同步大约最近 **90 天**。ActiveSync 没有刚好 90 天的选项，用的是协议里的「3 个月」。`portal-mcp mail sync --full`（工具里 `mail_sync` 的 `full=true`）会把整个邮箱下载到本机。这台服务器没有搜索命令，所以搜索只覆盖已经缓存的信。

如果开了「安全登录」，网页登录密码不能用来同步。请到网页版邮箱生成**客户端专用密码**（设置 → 账号 → 客户端专用密码），用完整邮箱地址和这个专用密码登录。没有系统钥匙串时，可以用环境变量 `EXMAIL_USER` 和 `EXMAIL_PASSWORD`（可选 `EXMAIL_HOST`）。

新邮件会进入 `new-notices` 和 `watch`。第一次只提醒最近 7 天，避免把旧邮件全部弹出来。`portal-mcp watch --mail-from @bnbu.edu.cn` 只提醒这个域名的信；也可以写成发件人姓名或地址里的一段文字。

邮件缓存（主题、地址、每封正文最多前 20000 字）只留在你这台电脑上：

- 删密码：`portal-mcp mail logout`（不会动 iSpace 的密码）。
- 删缓存和本机随机设备号：删掉配置目录里的 `mail` 文件夹。每个邮箱在里面有自己的子目录（名字是地址和服务器的哈希，不是邮箱地址本身），换账号不会看到上一个邮箱的信。Linux 默认 `~/.config/portal-mcp/mail`（或 `$XDG_CONFIG_HOME/portal-mcp/mail`），macOS `~/Library/Application Support/portal-mcp/mail`，Windows `%LOCALAPPDATA%\portal-mcp\mail`。删掉对应子目录或整个 `mail` 文件夹后，下次同步会生成一个新的设备号。设置 `ISPACE_CONFIG_DIR` 可以换配置目录。
- 哪些通知和邮件已经提醒过，记在同一配置目录的 `notice_state.json` 里。删掉这个文件会把它们重新当成没看过。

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
- **Assignments**: list assignments and check submission status
- **Deadlines**: upcoming due dates, soonest first
- **MIS**: class timetable, grades and GPA (read-only)
- **Leave Application**: your leave requests with approval status, and the fields of the leave form (read-only; it never submits one for you)
- **Announcements & course text**: read teachers' announcements, course page text (exam dates, scope, etc.), notifications and messages; search by keyword (defaults to exam / midterm / final / quiz and similar)
- **New-notice reminders**: show only notices you haven't seen (`portal-mcp new-notices`); `portal-mcp watch` polls and pops up a desktop notification (Windows / macOS / Linux), and `--deadlines 24` (hours) also reminds you of upcoming due dates. With school mail logged in, new Inbox messages are included; `--mail-from @bnbu.edu.cn` limits that to one domain (or any substring of the sender). The seen-list is kept only in your local config folder
- **School mail**: read BNBU Tencent Enterprise Mail (folders, list, search, read, attachments, send). Transport is Exchange ActiveSync over HTTPS, not IMAP/SMTP. Search runs on a local cache. Sending is available, but only after a preview and an explicit confirmation
- **Teaching evaluation (MIS)**: lists the courses waiting to be evaluated (read-only; an empty list just means none is listed right now)
- **Submitting**: upload one or more files into the same draft, then submit for grading. Example: `portal-mcp upload-and-save-submission 123 a.pdf b.docx` (MCP arguments: `assignid`, `file_paths`)
- **Filling in evaluations**: submits the highest option for every rating question (comment left empty)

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

`mail send` without `--confirm` only checks the message and prints exactly what would go out (recipients, subject, body, attachments, reply threading). It does not send. Add `--confirm` after you have read that preview. The MCP tool `mail_send` works the same way: nothing is sent unless `confirm=true`. An assistant should show you the preview and send only after you approve. Replies keep In-Reply-To, References, `Re:`, and a quote of the original.

The first sync covers about the last **90 days**. ActiveSync has no exact 90-day filter, so this uses the protocol's 3-month value. `portal-mcp mail sync --full` (tool: `mail_sync` with `full=true`) downloads the whole mailbox onto this computer. The server has no Search command, so search only covers mail already in the cache.

If secure login is enabled, the website password will not work. Create a **client-specific password** in the web mailbox (Settings → Account → client-specific password) and log in with your full address plus that password. Where there is no OS keychain, set `EXMAIL_USER` and `EXMAIL_PASSWORD` (optional `EXMAIL_HOST`).

New mail shows up in `new-notices` and `watch`. The first look only alerts on the last 7 days, so old mail does not all pop up at once. `portal-mcp watch --mail-from @bnbu.edu.cn` alerts only for that domain; the value can also be a substring of the sender's name or address.

The cache (subjects, addresses, and the first 20,000 characters of each body) stays on this computer:

- Remove the password with `portal-mcp mail logout` (this does not touch the iSpace password).
- Remove the cache and the random device id by deleting the `mail` folder in the config directory. Each mailbox has its own subdirectory there (a hash of the address and server, not the address itself), so switching accounts does not show the previous mailbox. Linux: `~/.config/portal-mcp/mail` (or `$XDG_CONFIG_HOME/portal-mcp/mail`). macOS: `~/Library/Application Support/portal-mcp/mail`. Windows: `%LOCALAPPDATA%\portal-mcp\mail`. Deleting that subdirectory, or the whole `mail` folder, makes the next sync create a new device id. `ISPACE_CONFIG_DIR` relocates the config directory.
- Ids of notices and messages already shown are in `notice_state.json` in that same config directory. Delete that file to treat them as unseen again.

### Notes

- It will not do your homework for you; follow your school's academic integrity rules.
- Passwords stay in your OS keychain (Windows Credential Manager / macOS Keychain / Linux Secret Service). iSpace uses `ISPACE_USERNAME` / `ISPACE_PASSWORD` or `portal-mcp login`; school mail uses `EXMAIL_USER` / `EXMAIL_PASSWORD` or `portal-mcp mail login`. The two entries are separate. Passwords are never printed or sent anywhere else.
- CLI: every iSpace tool is a command of the same name (underscores become hyphens) that prints JSON, e.g. `portal-mcp search-text`. School mail is under `portal-mcp mail`.

### License

MIT
