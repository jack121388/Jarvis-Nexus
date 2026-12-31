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
In the future, my approach may focus on real-world interaction, utilizing cameras for deep gesture recognition to further refine the concept of Jarvis, aiming for a truly free interactive scenario. My vision for the future is to synchronize content with holographic projection, materializing the interactive scenario. This will depend on the development of hardware. Currently, most glasses on the market rely on projection rather than holography, which is insufficient to support the capabilities I require. The existing devices are still too bulky, lacking portability and concealment. I am looking forward to the future development of the hardware market

I primarily use Codex as my main tool. Therefore, currently, I have only implemented the agent distribution for Codex. If there is demand, I will supplement with relevant updates

<a href="#部署教程"><kbd>　中文教程　↓　</kbd></a>

## Deployment Guide

### 1. Prepare Ubuntu

- Use Ubuntu 22.04+ (x64 or ARM64) with systemd, cgroup v2, a static public IPv4 and access to Codex. Keep port 3478 free.
- In the cloud security group and host firewall, allow SSH from the first computer and open **TCP 8787**, **TCP/UDP 3478** and **UDP 49160–49259**.
- Enable an Ed25519 SSH host key. Sign in by key as a non-root user and verify passwordless sudo with `sudo -n true`.

### 2. Install Jarvis 2.10.0

Install Chrome and check `ssh -V` on your first computer. The installer defaults to Simplified Chinese.

- [Windows x64](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Setup-Windows-x64.exe) (Windows 10 build 17763 or later) — Run the installer and click **Install**. If needed, open Jarvis from Start.
- [Apple Silicon Mac](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-macOS-arm64.dmg) (macOS 15 or later) — Open the DMG, double-click **Install Jarvis**, then choose **Continue → Install and open**. If macOS blocks the installer, see [Apple’s guide](https://support.apple.com/en-us/102445).

Both installers include the [Linux server](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Server-Linux.tar.gz). The [network guard](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Network-Linux.tar.gz) is optional for servers already running Mihomo.

### 3. Deploy from the first computer

1. Choose **Deploy a server** and enter `username@public_IPv4` or a direct SSH alias. Use **Choose private key** or leave it blank for the default key or agent. Unlock encrypted keys in the agent first.
2. Click **Next**, review the permissions, then accept and click **Deploy**. Trust only your own devices. Paired computers can control each other without further prompts. Codex can run commands and delete files as the server user.
3. If asked, click **Copy verification command** and run it in the cloud server console. Check the box and click **Confirm and continue** only if the SHA256 fingerprints match exactly.
4. If needed, enable device code login under **Open security settings**. Click **Sign in with ChatGPT** and enter the code only on the [OpenAI authorization page](https://auth.openai.com/codex/device). Click **Open Jarvis**.

### 4. Pair a second computer

Install Jarvis on the second computer. Each server supports one primary Windows PC and one primary Mac.

1. On the first computer, choose **Settings → Devices and permissions → Generate one-time pairing code → Copy pairing code**.
2. On the second, choose **Pair this computer**, paste the code within five minutes and click **Next**. Verify the address, accept the permissions, then select **Confirm pairing → Open Jarvis**. Keep the code private.

### Optional setup

- **Invited computers** — Under **Settings → Devices and permissions → Invited computers**, click **Invite computer** and generate a code. On an unpaired computer, select **Share screen by invitation** during setup, paste the code within five minutes, verify the server and choose **Register this computer → Receive viewing requests**. Each view-only session requires **Allow once**.

- **Device resources and remote desktop** — On each trusted computer, allow sharing under **Settings → Devices and permissions**. On Mac, use **Open system permissions** to grant Screen Recording and Accessibility. Run Jarvis without administrator privileges on Windows.
- **DingTalk** — Open **Settings → Mobile chats** and click **Add** beside **DingTalk**. Scan the QR code in Chrome with DingTalk, choose your organization and click **Create Jarvis**. Approve the prompts and send the full `绑定 <code>` line only in the bot’s private chat.
- **WeChat ClawBot** — Click **Add** beside **WeChat ClawBot**. Scan and confirm with your own WeChat account. Enter any PIN only in Jarvis. Your previous assistant may disconnect.
- **[Jarvis Remote for Ubuntu 22.04+ (x64)](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Remote-Linux-amd64.deb)** — In the download folder, run `sudo apt install ./Jarvis-Remote-Linux-amd64.deb` and open **Jarvis Remote**. On your Windows PC or Mac, select **Settings → Devices and permissions → Pair Linux**. Generate and copy the code, then paste it into Jarvis Remote and confirm pairing within five minutes. This pairs one Linux viewer with that computer and the server.

**Linux desktop** — Run these commands on Ubuntu as the deployment user, then choose **Server → Remote desktop**.

```sh
sudo apt-get update &&
sudo apt-get install -y --no-install-recommends xvfb xauth openbox pcmanfm xterm dbus libxtst6 libxext6 python3-xlib python3-tk fonts-noto-cjk &&
install -m 600 /dev/null "$HOME/.config/jarvis/linux-desktop.enabled"
```

## 部署教程

### 1. 准备 Ubuntu 服务器

- 使用 Ubuntu 22.04 或更高版本（x64 或 ARM64），需支持 systemd 和 cgroup v2，具有固定公网 IPv4，能访问 Codex。为 Jarvis 留出空闲的 3478 端口。
- 在云安全组和服务器防火墙放行 **TCP 8787**、**TCP 和 UDP 3478**、**UDP 49160–49259**，并允许第一台电脑访问 SSH 端口。
- 使用支持 SSH 密钥登录和免密 sudo 的普通账户，在 Ubuntu 上确认 `sudo -n true` 执行成功。SSH 服务端需启用 Ed25519 主机密钥。

### 2. 安装 Jarvis 2.10.0

安装 Google Chrome。在第一台电脑的终端运行 `ssh -V`，确认系统自带的 OpenSSH 可用。安装时可选语言，默认简体中文。

- [Windows x64](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Setup-Windows-x64.exe)　需 Windows 10 内部版本 17763 或更高。运行安装程序，点「安装」。如未自动打开，从开始菜单启动 Jarvis。
- [Apple Silicon Mac](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-macOS-arm64.dmg)　需 macOS 15 或更高。打开 DMG，双击「安装 Jarvis」，点「继续」→「安装并打开」。如 macOS 拦截安装，请参考 [Apple 的说明](https://support.apple.com/zh-cn/102445)。

两个安装包均已内置 [Linux 服务端](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Server-Linux.tar.gz)。已配置 Mihomo 的服务器可选用[网络守护包](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Network-Linux.tar.gz)。

### 3. 在第一台电脑上部署

1. 选「部署服务器」，填写 `用户名@服务器公网IPv4` 或可直连的 SSH 别名。点「选择私钥」，使用默认密钥或 SSH 代理时留空。私钥有口令时，先在 SSH 代理中解锁。
2. 点「下一步」，核对并同意权限，点「开始部署」。只配对可信电脑。配对后电脑可互相控制，无需逐次确认。Codex 可用服务器账户执行命令、删除文件。
3. 如提示核对 SSH 指纹，点「复制核对命令」，在云厂商的服务器控制台运行。确认 SHA256 指纹完全一致再勾选，点「确认并继续」。
4. 如需登录，点「使用 ChatGPT 登录」。尚未启用设备码登录时，先点「打开安全设置」开启。只在 [OpenAI 授权页](https://auth.openai.com/codex/device) 输入设备码。完成后点「进入 Jarvis」。

### 4. 配对第二台电脑

先在第二台电脑上安装 Jarvis。主设备支持一台 Windows 和一台 Mac。

1. 在已连接的电脑上打开「设置 → 设备与权限」，点「生成一次性配对码」，再点「复制配对码」。
2. 在第二台电脑上选「配对这台电脑」，5 分钟内粘贴配对码，点「下一步」。核对地址并同意权限，点「确认配对」→「进入 Jarvis」。请勿分享配对码。

### 可选配置

- **额外电脑**　在「设置 → 设备与权限 → 受邀电脑」邀请电脑并生成配对码。另一台未配对的电脑首次启动时选择「受邀共享屏幕」，在 5 分钟内粘贴配对码，核对地址，依次点击「登记这台电脑」「接收查看请求」。受邀电脑每次点击「仅允许这一次」后，对方只能查看屏幕。

- **设备资源与远程桌面**　在每台可信电脑的「设置 → 设备与权限」中允许共享。Mac 点「打开系统权限设置」，按提示授予录屏和辅助功能权限。Windows 用普通权限运行 Jarvis。
- **钉钉**　在「设置 → 手机对话」点「钉钉」旁的「添加」。用钉钉扫描 Chrome 中的二维码，选择组织，点「确认创建 Jarvis」。按提示完成授权，仅在 Jarvis 机器人单聊发送完整的 `绑定 <口令>`。
- **微信 ClawBot**　在同一页面点「微信 ClawBot」旁的「添加」。用本人微信扫码并确认，如有验证码只在 Jarvis 内输入。原助手可能会断开。
- **[Jarvis 远程桌面 · Ubuntu 22.04 及以上版本（x64）](https://raw.githubusercontent.com/jack121388/Jarvis-Nexus/main/Jarvis-Remote-Linux-amd64.deb)**　在下载目录运行 `sudo apt install ./Jarvis-Remote-Linux-amd64.deb`，打开「Jarvis 远程桌面」。在 Windows 或 Mac 上选择「设置 → 设备与权限 → 配对 Linux」，生成并复制配对码。5 分钟内在 Linux 上粘贴并确认配对。每台服务器可配对一台 Linux 控制端，只能连接授权电脑和服务器的桌面。

**Linux 桌面**　用部署账户登录 Ubuntu，执行下列命令，再选「服务器 → 远程桌面」。

```sh
sudo apt-get update &&
sudo apt-get install -y --no-install-recommends xvfb xauth openbox pcmanfm xterm dbus libxtst6 libxext6 python3-xlib python3-tk fonts-noto-cjk &&
install -m 600 /dev/null "$HOME/.config/jarvis/linux-desktop.enabled"
```
