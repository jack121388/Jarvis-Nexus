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
- **Server** — Use Ubuntu 22.04 or later with systemd, direct SSH access, an Ed25519 host key and access to Codex. Use a non-root account with SSH key access and passwordless sudo for setup. Check that `sudo -n true` succeeds on the server. If your SSH key has a passphrase, unlock it in your SSH agent first.

### 2. Install Jarvis

- [Windows x64](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Setup-Windows-x64.exe) — On Windows 10 build 17763 or later, run the installer, choose a language, confirm the folder and click **Install**.
- [Apple Silicon Mac](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-macOS-arm64.dmg) — On macOS 15 or later, open the DMG, double-click **Install Jarvis** (安装 Jarvis), choose a language, click **Continue**, then **Install and open**.

The default language is Simplified Chinese. If you ran Windows Setup as administrator or in silent mode, open Jarvis from Start. The Windows installer is unsigned. The Mac installer is ad hoc signed and not notarized. See [Apple’s guide to opening apps safely](https://support.apple.com/en-us/102445).

### 3. Connect to your server

Follow the wizard to install Tailscale and sign in on this computer. Automatic registration requires **the same Tailscale account on both devices**, even on a shared network.

- **New server** — Choose **Automatic setup** if a server list appears. Enter the SSH address, such as `ubuntu@203.0.113.10`. Click **Choose private key** or leave the field empty to use the default key or SSH agent. Click **Next**.
- **Second computer** — Select the server you set up with the wizard on your first computer and click **Check connection**. If registered, confirm permissions, click **Continue** and go to step 4. Otherwise, click **Register this computer** and follow the SSH steps above with the **same server username** as on the first computer. Each server accepts one Windows PC and one Mac.

**Only register trusted computers.** On each computer, review **Permissions** and grant the group full management access. Authorized computers can then control one another without further confirmation on either side. Codex can run commands and modify or delete files as the server user. For SSH setup, check the box and click **Deploy**.

For an unknown SSH host, click **Copy verification command** and run it in the server console. If the fingerprints match, tick the box and click **Confirm and continue**. If Chrome opens a Tailscale authorization page, approve the server with the same account. Jarvis installs the dependencies, registers this computer and starts a background service.

### 4. Sign in and verify

If prompted to sign in, enable device code login under **Open security settings** if needed. Click **Sign in with ChatGPT** to open Chrome automatically. To return, click **Reopen authorization**. Enter the code only on the [OpenAI device authorization page](https://auth.openai.com/codex/device). Click **Open Jarvis** and check that **Server** shows a green dot.

**Windows ↔ Mac (optional)** — Unlock both computers and connect them to the same Jarvis server. Allow UDP between the devices on your Tailscale network.

1. On the computer you want to control, check **Jarvis → Settings → Devices and permissions**. Allow remote control by paired devices.
2. On Mac, click **Open system permissions** if shown. Grant Screen Recording to Jarvis, then return to the same page for Accessibility. Reopen Jarvis if prompted. On Windows, run Jarvis without administrator privileges.
3. Return to the main window. On the other computer, select the host in **Office** or the chat header and click **Remote desktop**. The host can click **Stop sharing** at any time.

**Linux virtual desktop (optional)** — After deployment, SSH into Ubuntu with the account from step 3. Only this account should own and have write access to `~`, `~/.config` and `~/.config/jarvis`. Run once to grant registered computers access.

```sh
sudo apt-get update &&
sudo apt-get install -y --no-install-recommends xvfb xauth openbox pcmanfm xterm dbus libxtst6 libxext6 python3-xlib python3-tk fonts-noto-cjk &&
install -m 600 /dev/null "$HOME/.config/jarvis/linux-desktop.enabled"
```

Select **Server → Remote desktop**. This separate desktop can access the server account’s files. Save your work before disconnecting, as this closes the desktop and its apps. Delete `~/.config/jarvis/linux-desktop.enabled` to revoke access.

For Codex file access, enable SSH on the target computer and authorize the server user’s public key. In the server’s `~/.ssh/config`, map `jarvis-w` (Windows) or `jarvis-m` (Mac) to the computer’s Tailscale IP and login name. Verify with `sftp jarvis-w` or `sftp jarvis-m`.

> Both desktop installers include the [Linux server](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Server-Linux.tar.gz). Skip the [optional network guard](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Network-Linux.tar.gz) unless the server already has a separate Mihomo configuration.

### 5. Connect DingTalk (optional)

1. In **Settings → Mobile chats**, click **Add** next to **DingTalk**, or click the DingTalk phone in **Office**.
2. Scan the code in Chrome with DingTalk. Select your organization and follow the prompts. In Jarvis, verify the organization and click **Create Jarvis**. If Chrome requests permissions, approve them and click **Authorized, continue** in Jarvis.
3. Open a private chat with **Jarvis** in that organization. Send the full `绑定 <code>` message shown in Jarvis. Keep this code private.

### 6. Connect WeChat ClawBot (optional)

1. In **Settings → Mobile chats**, click **Add** next to **WeChat ClawBot**, or click the WeChat phone in **Office**.
2. Scan the QR code with your own WeChat account and confirm on your phone. This may disconnect an existing ClawBot assistant. If you see a PIN, enter it only in Jarvis.
3. Send a test message in your private chat with ClawBot.

**Only link your own accounts.** A linked private chat can instruct Jarvis to run commands and change files.

## 部署教程

### 1. 准备电脑和服务器

- **电脑**　安装 Google Chrome，使用 Windows 或 macOS 系统的 OpenSSH 客户端，在终端运行 `ssh -V` 确认版本。
- **服务器**　使用带 systemd 的 Ubuntu 22.04 或更高版本，确保能直连 SSH、已启用 Ed25519 主机密钥且服务器能访问 Codex。使用能通过 SSH 密钥登录、能免密安装依赖和配置服务的普通用户，在服务器上确认 `sudo -n true` 执行成功。私钥有口令时，先在 SSH 代理中解锁。

### 2. 安装 Jarvis

- [Windows x64](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Setup-Windows-x64.exe)　需 Windows 10 内部版本 17763 或更高，运行安装程序，选择语言，确认安装目录后点「安装」。
- [Apple Silicon Mac](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-macOS-arm64.dmg)　需 macOS 15 或更高，打开 DMG，双击「安装 Jarvis」（Install Jarvis），选择语言，点「继续」，再点「安装并打开」。

默认语言为简体中文。如果在 Windows 上以管理员身份安装或使用静默安装，请从开始菜单打开 Jarvis。Windows 安装包未签名，Mac 安装助手使用临时签名，未经公证，参见 [Apple 的安全打开说明](https://support.apple.com/zh-cn/102445)。

### 3. 连接服务器

按向导提示在电脑上安装并登录 Tailscale。**电脑和服务器必须使用同一个 Tailscale 账号才能自动登记。** 同一私网内的不同账号无法自动登记。

- **新服务器**　如果看到服务器列表，点击「自动部署或登记」。输入 SSH 地址，例如 `ubuntu@203.0.113.10`。点「选择私钥」选中本机私钥文件，使用默认密钥或 SSH 代理时留空。点「下一步」。
- **第二台电脑**　选中第一台电脑通过向导部署的服务器，点「检查连接」。已登记则确认权限，点「继续」进入第 4 步。未登记则点「登记这台电脑」，用**首次部署的服务器用户名**按上面的 SSH 步骤操作。每台服务器可登记 Windows 和 Mac 各一台。

**只登记可信电脑。** 在每台电脑的「权限」步骤核对并同意授予本组设备完整管理权限。授权后，组内电脑可以互相控制，连接双方都无需逐次确认。Codex 能以服务器账户执行命令、修改或删除文件。通过 SSH 部署时，勾选同意后点「开始部署」。

遇到未知的 SSH 主机时，点「复制核对命令」，在服务器控制台运行，指纹完全一致后再勾选确认，点「确认并继续」。若 Chrome 打开 Tailscale 授权页，请用同一账号授权服务器。Jarvis 会自动安装依赖、登记本机并启动后台服务。

### 4. 登录并验证

如需登录且尚未启用设备码登录，先点「打开安全设置」开启。点「使用 ChatGPT 登录」，Chrome 会自动打开。需要时可点「重新打开授权页」。只在 [OpenAI 设备授权页](https://auth.openai.com/codex/device) 输入设备码。点「进入 Jarvis」，确认「服务器」旁显示绿点。

**Windows 与 Mac 互连（可选）**　两台电脑保持解锁，连接同一台 Jarvis 服务器，并允许两台设备在 Tailscale 私网内通过 UDP 互通。

1. 在被控电脑的 Jarvis 中打开「设置 → 设备与权限」，确认已允许配对设备远程控制本机。
2. Mac 上若出现「打开系统权限设置」，点击后允许 Jarvis 录屏，再回到本页按提示开启「辅助功能」。如系统要求，请重新打开 Jarvis。Windows 请以普通权限运行 Jarvis。
3. 回到 Jarvis 主界面。在另一台电脑的「办公室」或对话顶栏选择被控电脑，点「远程桌面」。被控端可随时点「停止共享」。

**Linux 虚拟桌面（可选）**　部署完成后，用第 3 步的 SSH 账户登录 Ubuntu。`~`、`~/.config` 和 `~/.config/jarvis` 必须归该账户所有，且仅限本人写入。执行一次下方命令，允许已登记的电脑访问。

```sh
sudo apt-get update &&
sudo apt-get install -y --no-install-recommends xvfb xauth openbox pcmanfm xterm dbus libxtst6 libxext6 python3-xlib python3-tk fonts-noto-cjk &&
install -m 600 /dev/null "$HOME/.config/jarvis/linux-desktop.enabled"
```

在 Jarvis 中选「服务器」→「远程桌面」。独立桌面能访问该服务器账户的文件。断开会关闭桌面和其中的程序，请先保存工作。删除 `~/.config/jarvis/linux-desktop.enabled` 可撤销访问。

如需让 Codex 管理电脑文件，请在目标电脑启用 SSH 并授权服务器用户的公钥。在服务器的 `~/.ssh/config` 中，将 `jarvis-w`（Windows）或 `jarvis-m`（Mac）指向对应电脑的 Tailscale 地址和登录用户名，再运行 `sftp jarvis-w` 或 `sftp jarvis-m` 验证。

> 桌面安装包已内置 [Linux 服务端](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Server-Linux.tar.gz)。[网络守护包](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Network-Linux.tar.gz)仅供已单独配置 Mihomo 的服务器选用，首次部署可跳过。

### 5. 接入钉钉（可选）

1. 在「设置 → 手机对话」点「钉钉」旁的「添加」，也可以在「办公室」点钉钉手机。
2. 用钉钉扫描 Chrome 中的二维码，选择组织并按提示登录。回到 Jarvis 核对组织，点「确认创建 Jarvis」。若 Chrome 提示授权，完成后回到 Jarvis 点「已授权，继续」。
3. 在该组织中搜索「Jarvis」，打开机器人单聊，发送 Jarvis 显示的完整消息 `绑定 <口令>`。请勿分享口令。

### 6. 接入微信 ClawBot（可选）

1. 在「设置 → 手机对话」点「微信 ClawBot」旁的「添加」，也可以在「办公室」点微信手机。
2. 用本人微信扫码，在手机上确认。确认后，原来的 ClawBot 助手可能会断开。若手机显示验证码，只在 Jarvis 中输入。
3. 在微信里给 ClawBot 发一条私聊消息测试。

**只绑定本人账号。** 绑定后可以通过单聊让 Jarvis 执行命令、修改文件。
