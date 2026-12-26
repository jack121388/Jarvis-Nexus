# Jarvis

[English](#deployment-guide) · [中文](#部署教程)

这是我在2026年5月份制作的一个基于我自己对钢铁侠jarvis的概念畅想。当时我家里的设备新增了一台mac，所以我的设备多起来了，并且平台也不一样了（win、mac、Linux、手机）管理起来难受的要命，于是打造一个基于AI的全生态智能。毕竟我人都不智能，AI得让我所有的设备都智能。
自己藏着用不太共产。所以我打算开源我自己的Jarvis！
我会在我闲暇时尽量的进行更新。
多端兼容：
Linux（中继端/AI执行端）
win（使用端/AI执行端）
mac（使用端/AI执行端）
微信、钉钉（使用端）
消息统一由中继端转发，所有使用端都无需开VPN


后续我的思路可能会是往现实交互方面走，通过摄像头做深度手势识别，来进一步完善Jarvis的概念。来获得一个真正自由的交互场景。再往后的畅想会是同步内容到全息投影上，来吧交互场景实体化。这具体看硬件的发展，首先在眼镜方面目前市面上的更多的是投射，而不是全息。难以支撑我所需的能力。目前能够支持的设备还是太大了。不太有便携性和隐藏性。期待硬件市场的后续发展


This is a concept I envisioned in May 2026, based on my own ideas about Jarvis. The idea is to create an AI-based smart ecosystem. After all, I'm not smart, so AI needs to make all my devices smart.
I've found that there are relatively few such tools on the market. Or perhaps they don't truly understand the users, or they require payment. So I plan to open-source my own Jarvis!
I will try my best to update during my leisure time.


I primarily use Codex as my main tool. Therefore, currently, I have only implemented the agent distribution for Codex. If there is demand, I will supplement with relevant updates

<a href="#部署教程"><kbd>　中文教程　↓　</kbd></a>

## Deployment Guide

### 1. Prepare your computer and server

- **Computer** — Install Google Chrome. Use the system OpenSSH client on Windows or macOS and check `ssh -V` in a terminal.
- **Server** — Use Ubuntu 22.04 or later with systemd, direct SSH access, an Ed25519 host key and access to Codex. Use a non-root account with SSH key access and passwordless `sudo -n` for dependencies and services. If your SSH key has a passphrase, unlock it in your SSH agent first.

### 2. Install Jarvis

- [Windows x64](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Setup-Windows-x64.exe) — On Windows 10 build 17763 or later, run the installer, choose a language, confirm the folder and click **Install**.
- [Apple Silicon Mac](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-macOS-arm64.dmg) — On macOS 15 or later, open the DMG, double-click **Install Jarvis** (安装 Jarvis), choose a language, click **Continue**, then **Install and open**.

The default language is Simplified Chinese. If you ran Windows Setup as administrator or in silent mode, open Jarvis from Start. The Windows installer is unsigned. The Mac installer is ad hoc signed and not notarized. See [Apple’s guide to opening apps safely](https://support.apple.com/en-us/102445).

### 3. Connect to your server

Follow the wizard to install Tailscale and sign in on this computer. Automatic registration requires **the same Tailscale account on both devices**, even on a shared network.

- **New server** — Choose **Automatic setup** if a server list appears. Enter the SSH address, such as `ubuntu@203.0.113.10`. Click **Choose private key** or leave the field empty to use the default key or SSH agent. Click **Next**.
- **Second computer** — Select the server you set up with the wizard on your first computer and click **Check connection**. If registered, confirm permissions, click **Continue** and go to step 4. Otherwise, click **Register this computer** and follow the SSH steps above with the **same server username** as on the first computer. Each server accepts one Windows PC and one Mac.

**Only register trusted computers.** Codex can run commands and modify or delete files as the server user. Check the permissions box and click **Deploy**.

For an unknown SSH host, click **Copy verification command** and run it in the server console. If the fingerprints match, tick the box and click **Confirm and continue**. If Chrome opens a Tailscale authorization page, approve the server with the same account. Jarvis installs the dependencies, registers this computer and starts a background service.

### 4. Sign in and verify

If prompted to sign in, enable device code login under **Open security settings** if needed. Click **Sign in with ChatGPT** to open Chrome automatically. To return, click **Reopen authorization**. Enter the code only on the [OpenAI device authorization page](https://auth.openai.com/codex/device). Click **Open Jarvis** and check that **Server** shows a green dot.

**Remote desktop (optional)** — Open Jarvis on both computers. Click the other device in Office or the chat header, select **Remote desktop**, then **View only** or **Remote control**. Accept on the other computer. On Mac, allow screen recording and, for control, Accessibility. Run Jarvis as a standard user on Windows.

To enable **Server → Remote desktop**, run this once on Ubuntu as the Jarvis service user. Only enable it for trusted computers. The separate desktop can access this account’s files. Save your work before disconnecting.

```sh
sudo apt-get update &&
sudo apt-get install -y --no-install-recommends xvfb xauth openbox pcmanfm xterm dbus-daemon python3-pil python3-xlib python3-tk fonts-noto-cjk &&
install -m 600 /dev/null "$HOME/.config/jarvis/linux-desktop.enabled"
```

Keep the home, `~/.config` and `~/.config/jarvis` directories owned by this user and writable only by them. Delete `linux-desktop.enabled` to revoke access. To let Codex manage computer files separately, configure SSH on each computer and verify `sftp jarvis-w` or `sftp jarvis-m` from the server.

> Both desktop installers include the [Linux server](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Server-Linux.tar.gz). Skip the [optional network guard](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Network-Linux.tar.gz) unless the server already has a separate Mihomo configuration.

### 5. Connect DingTalk (optional)

1. In Jarvis, open **Settings** and click **Add** next to **DingTalk**. You can also click the DingTalk phone beside the boss in **Office**.
2. Scan the code in Chrome with DingTalk. Select your organization and follow the prompts. In Jarvis, verify the organization and click **Create Jarvis**. If Chrome requests permissions, approve them and click **Authorized, continue** in Jarvis.
3. Open a private chat with **Jarvis** in that organization. Send the full `绑定 <code>` message shown in Jarvis. Keep this code private.

### 6. Connect WeChat ClawBot (optional)

1. In **Settings**, click **Add** next to **WeChat**, or click the WeChat phone in **Office**.
2. Scan the QR code with your own WeChat account and confirm on your phone. This may disconnect an existing ClawBot assistant. If you see a PIN, enter it only in Jarvis.
3. Send a test message in your private chat with ClawBot.

**Only link your own accounts.** A linked private chat can instruct Jarvis to run commands and change files.

## 部署教程

### 1. 准备电脑和服务器

- **电脑**　安装 Google Chrome，使用 Windows 或 macOS 系统的 OpenSSH 客户端，在终端运行 `ssh -V` 确认版本。
- **服务器**　使用带 systemd 的 Ubuntu 22.04 或更高版本，确保能直连 SSH、已启用 Ed25519 主机密钥且服务器能访问 Codex。准备能用 SSH 密钥登录、能通过 `sudo -n` 免密安装依赖和配置服务的普通用户。私钥有口令时，先在 SSH 代理中解锁。

### 2. 安装 Jarvis

- [Windows x64](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Setup-Windows-x64.exe)　需 Windows 10 内部版本 17763 或更高，运行安装程序，选择语言，确认安装目录后点「安装」。
- [Apple Silicon Mac](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-macOS-arm64.dmg)　需 macOS 15 或更高，打开 DMG，双击「安装 Jarvis」（Install Jarvis），选择语言，点「继续」，再点「安装并打开」。

默认语言为简体中文。如果在 Windows 上以管理员身份安装或使用静默安装，请从开始菜单打开 Jarvis。Windows 安装包未签名，Mac 安装助手使用临时签名，未经公证，参见 [Apple 的安全打开说明](https://support.apple.com/zh-cn/102445)。

### 3. 连接服务器

按向导提示在电脑上安装并登录 Tailscale。**电脑和服务器必须使用同一个 Tailscale 账号才能自动登记。** 同一私网内的不同账号无法自动登记。

- **新服务器**　如果看到服务器列表，点击「自动部署或登记」。输入 SSH 地址，例如 `ubuntu@203.0.113.10`。点「选择私钥」选中本机私钥文件，使用默认密钥或 SSH 代理时留空。点「下一步」。
- **第二台电脑**　选中第一台电脑通过向导部署的服务器，点「检查连接」。已登记则确认权限，点「继续」进入第 4 步。未登记则点「登记这台电脑」，用**首次部署的服务器用户名**按上面的 SSH 步骤操作。每台服务器可登记 Windows 和 Mac 各一台。

**只登记可信电脑。** Codex 能以服务器账户执行命令、修改或删除文件。核对权限并勾选同意，点「开始部署」。

遇到未知的 SSH 主机时，点「复制核对命令」，在服务器控制台运行，指纹完全一致后再勾选确认，点「确认并继续」。若 Chrome 打开 Tailscale 授权页，请用同一账号授权服务器。Jarvis 会自动安装依赖、登记本机并启动后台服务。

### 4. 登录并验证

如需登录且尚未启用设备码登录，先点「打开安全设置」开启。点「使用 ChatGPT 登录」，Chrome 会自动打开。需要时可点「重新打开授权页」。只在 [OpenAI 设备授权页](https://auth.openai.com/codex/device) 输入设备码。点「进入 Jarvis」，确认「服务器」旁显示绿点。

**远程桌面（可选）**　两台电脑都打开 Jarvis。在办公室或对话顶栏点击另一台设备，选「远程桌面」，再选「仅查看」或「远程控制」，在对方电脑确认。Mac 需允许录屏，控制时还需开启辅助功能。Windows 用普通用户权限启动 Jarvis。

如需启用「服务器 → 远程桌面」，用运行 Jarvis 的普通用户在 Ubuntu 执行一次下方命令。请只登记受信任的电脑。独立桌面能访问该账户的文件，断开前请先保存工作。

```sh
sudo apt-get update &&
sudo apt-get install -y --no-install-recommends xvfb xauth openbox pcmanfm xterm dbus-daemon python3-pil python3-xlib python3-tk fonts-noto-cjk &&
install -m 600 /dev/null "$HOME/.config/jarvis/linux-desktop.enabled"
```

主目录、`~/.config` 和 `~/.config/jarvis` 需归该用户所有，且仅限本人写入。删除 `linux-desktop.enabled` 可撤销访问。如需让 Codex 单独管理电脑文件，请在目标电脑授权 SSH，并从服务器验证 `sftp jarvis-w` 或 `sftp jarvis-m`。

> 桌面安装包已内置 [Linux 服务端](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Server-Linux.tar.gz)。[网络守护包](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Network-Linux.tar.gz)仅供已单独配置 Mihomo 的服务器选用，首次部署可跳过。

### 5. 接入钉钉（可选）

1. 打开 Jarvis「设置」，点「钉钉」旁的「添加」，也可以在「办公室」点老板旁的钉钉手机。
2. 用钉钉扫描 Chrome 中的二维码，选择组织并按提示登录。回到 Jarvis 核对组织，点「确认创建 Jarvis」。若 Chrome 提示授权，完成后回到 Jarvis 点「已授权，继续」。
3. 在该组织中搜索「Jarvis」，打开机器人单聊，发送 Jarvis 显示的完整消息 `绑定 <口令>`。请勿分享口令。

### 6. 接入微信 ClawBot（可选）

1. 在「设置」点「微信」旁的「添加」，也可以在「办公室」点微信手机。
2. 用本人微信扫码，在手机上确认。确认后，原来的 ClawBot 助手可能会断开。若手机显示验证码，只在 Jarvis 中输入。
3. 在微信里给 ClawBot 发一条私聊消息测试。

**只绑定本人账号。** 绑定后可以通过单聊让 Jarvis 执行命令、修改文件。
