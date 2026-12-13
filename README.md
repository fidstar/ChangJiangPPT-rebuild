# 长江雨课堂 PPT 批量下载器（重制）

基于 PyQt5 重制的长江雨课堂课件批量下载工具：Apple 风格界面、一键扫码登录、课件详情预览、批量下载并合成 PDF。支持 Windows 与 macOS（Apple Silicon）。

## 下载

前往 [Releases](../../releases/latest) 选择对应平台：

| 平台 | 文件 | 说明 |
| --- | --- | --- |
| Windows 10 / 11 x64 | [ChangJiangPPT-rebuild-v1.0.0.exe](../../releases/download/v1.0.0/ChangJiangPPT-rebuild-v1.0.0.exe) | 单文件，双击运行 |
| macOS 12+（Apple Silicon） | [ChangJiangPPT-macOS-arm64.zip](../../releases/download/v1.0.0/ChangJiangPPT-macOS-arm64.zip) | 解压后拖入「应用程序」 |

> **Windows**：程序未做代码签名，首次运行如遇 SmartScreen 提示，请选择「更多信息 → 仍要运行」。
>
> **macOS**：仅支持 Apple Silicon（M 系列），Intel Mac 暂不支持。首次打开请右键 App →「打开」；若提示「已损坏，无法打开」，可在终端执行：
>
> ```bash
> xattr -dr com.apple.quarantine "/Applications/长江雨课堂PPT批量下载器.app"
> ```

## 功能

- **一键登录**：自动打开 Chrome 或 Edge，扫码后自动读取 Cookie，无需手动复制
- 课程列表、刷新、全选 / 取消全选
- 点击课程进入详情页，查看课时与课件，并标记已下载
- 批量下载、内容指纹去重、断点续传、PDF 合成
- 浅色 / 深色外观切换
- Windows 原生最小化 / 关闭按钮
- Windows 单文件 exe；macOS 原生 `.app`，打开即用

## 使用说明

1. 打开程序，点击「一键登录」，在浏览器中扫码登录雨课堂。
2. 登录成功后勾选需要下载的课程，点击「开始下载」。
3. 课件会保存到输出目录下的课程子文件夹。Windows 默认使用程序同目录的 `output`，macOS 默认使用 `~/Downloads`，可在界面中修改。

一键登录会启动一个独立的临时浏览器配置，登录完成后自动删除；Cookie 仅保存在本机配置目录（Windows 为程序目录，macOS 为 `~/Library/Application Support/ChangJiangPPT`），不会上传到任何服务器。

## 从源码构建

```bash
pip install PyQt5 requests Pillow websocket-client pyinstaller
python build.py
```

- Windows：生成单文件 exe，位于 `dist/`。
- macOS：生成 `.app`（onedir），位于 `dist/`。

## 致谢

本项目基于 [@PanSomeone](https://github.com/PanSomeone) 的开源项目二次创作：

https://github.com/PanSomeone/ChangJiangPPT-Achiever

macOS 支持由 [@whatIsUsrname](https://github.com/whatIsUsrname) 贡献（[PR #1](https://github.com/fidstar/ChangJiangPPT-rebuild/pull/1)）。

仅供学习使用，请遵守原项目及长江雨课堂的相关条款。
