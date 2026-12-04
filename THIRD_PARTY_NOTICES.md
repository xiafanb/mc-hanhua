# Third-Party Notices

本仓库及由其构建的分发包包含或依赖以下第三方资源与软件组件，其版权和许可协议归各自权利人所有。

## 1. 随包字体

- **Noto Sans SC**（`assets/NotoSansSC-VF.ttf`）
  - 许可协议：SIL Open Font License, Version 1.1（OFL-1.1）
  - 完整许可正文见仓库内的 [assets/OFL-NotoSansSC.txt](assets/OFL-NotoSansSC.txt)。

## 2. 游戏语言与术语数据

- **Minecraft Java Edition 官方语言资源基线**（`assets/official-terms/`）
  - 来源：Mojang / Microsoft 发布的 Minecraft Java Edition 1.21.5 客户端 `en_us.json` 与对应 `zh_cn.json`（下载源与 SHA-1 校验记录见 [assets/official-terms/metadata.json](assets/official-terms/metadata.json) 与 [assets/official-terms/README.md](assets/official-terms/README.md)）。
  - 声明：本工具不是 Mojang 或 Microsoft 官方项目，未获其背书或关联。相关名称与资源版权归 Mojang Synergies AB / Microsoft Corporation 所有。
- **The Legend of Zelda 系列专名参考词条**（`assets/zelda-terms/zh_cn.json`）
  - 用途：可选手动启用的专名译名参考（默认不自动生效），整理自任天堂官方简体中文译名，详见 [assets/zelda-terms/README.md](assets/zelda-terms/README.md)。
  - 相关作品与角色名称版权归 Nintendo Co., Ltd. 所有。

## 3. 主要第三方 Python 依赖

下列依赖在 [pyproject.toml](pyproject.toml) 中声明（未将第三方源码直接拷贝进本仓库；如打包分发二进制，请同时遵守各上游组件及运行时的分发要求）：

- **PySide6**（Qt for Python）：用于桌面窗口与 Qt WebEngine 界面承载。
- **openai**（OpenAI Python SDK）：用于调用 OpenAI 兼容翻译接口（可选依赖）。
- **PyInstaller**：用于 Windows 可执行文件打包（打包依赖）。
- **pytest**：用于自动化测试（开发依赖）。
