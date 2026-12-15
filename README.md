# MToolTranslator（MTool 汉化工具）

[English](README_EN.md) | 简体中文

[![CI](https://github.com/Richard-WYZ/MToolTranslator/actions/workflows/ci.yml/badge.svg)](https://github.com/Richard-WYZ/MToolTranslator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

MToolTranslator 用于把 [MTool](https://mtool.app/) 导出的日文游戏文本译成简体中文。`ManualTransFile.json` 中的键是原文，值可能为空、与原文相同或已有译文。你可以翻译新文件，也可以直接检查、修改和修复已有译文。

> [!WARNING]
> 当前版本仅支持 **日文 → 简体中文**。本项目仍处于实验阶段，不保证翻译质量、运行速度、模型可用性或对所有 MTool 文件的兼容性。请先备份游戏和原始翻译文件。

## 与 MTool 的关系及发布说明

本项目不是 MTool 官方项目，与 MTool 作者或团队没有隶属、授权或合作关系。

MTool 自身提供多种翻译引擎，其中部分高级引擎或功能需要达到相应的支持等级。支持 MTool 作者可以提升等级并解锁更多翻译选项，可能获得比本项目更好的翻译质量或更快的速度；如果有能力，建议优先支持原作者。

如果 MTool 原作者不希望本项目公开发布，我会隐藏本仓库。

请只翻译你拥有或已获授权处理的内容，并遵守游戏、模型、API 服务和所在地的法律及许可要求。

## AI Vibe Coding 声明

本项目的代码、UI、测试和文档完全通过 AI 编程代理以 vibe coding 方式生成。仓库维护者负责提出目标、授权测试、选择方案和验收结果，但项目没有经过专业团队的完整代码审查、安全审计或商业级验证。请谨慎阅读代码，不要因为测试通过就默认它绝对安全或正确。

参与开发前请阅读[贡献指南](CONTRIBUTING.md)。日常开发在 `dev` 分支进行，`master` 仅用于稳定版本和发布。

## 使用方法

在本仓库中，安装依赖后双击 [启动翻译.cmd](启动翻译.cmd) 打开桌面版。脚本会检查项目虚拟环境、常用 Conda 目录和系统路径中的 Python，使用第一个满足要求的环境。也可以[从命令行运行](#从源码运行)。

### 使用便携版

1. 从 [GitHub Releases](https://github.com/Richard-WYZ/MToolTranslator/releases) 下载 Windows x64 便携包，解压到可写目录，运行 `MToolTranslator.exe`。
2. 把从 MTool 导出的 `ManualTransFile.json` 拖到“翻译任务”。已有译文时，点 **检查已有译文** 即可离线检查和编辑，无需配置模型。选择 **重新翻译全文** 会从日文原文重新开始。
3. 首次翻译先到 **设置 → 快速接入**，选择服务或手动添加。已有模型时直接点 **开始翻译**。
4. 在“原文与译文”中处理失败项，导出 JSON 后交给 MTool 加载。默认另存副本。桌面版还可从导出选项中选择备份并覆盖原文件。

升级时先退出程序，只替换原目录的 EXE，保留配置和项目历史。

### 连接模型

在 **设置 → 快速接入** 选择本机服务、浏览器授权或手动添加。模型 ID 留空时会尝试获取目录，填写完整 ID 可以跳过目录读取。详见[模型接入与升级指南](docs/model-connections.md)。

### 复核与导出

- **找问题**　点顶部的红色数字或“项目历史”中的失败数，直接查看失败项。按原文、译文或原因搜索，支持全半角匹配和行号定位。可检索“变量”“日文残留”“译文为空”等原因。
- **改译文**　修改自动保存为草稿。按 `Ctrl+Enter` 确认并进入下一条，`Alt+←` / `Alt+→` 浏览相邻结果，`Ctrl+F` 回到搜索框。草稿、人工确认和保留原文的条目会跳过自动重译。
- **重试**　可处理此条、勾选项或当前筛选结果中的失败项。“仅本机修复”只处理有把握的格式和固定词。选择模型时会先跑本机规则，再将剩余条目交给所选模型。只有通过校验的新译文才会写入。停止后可以继续，撤销时跳过之后的人工修改。
- **进一步检查**　可选的 AI 检查支持主模型和验证模型，可能产生多轮用量。只想快速补译时优先使用普通重试。
- **继续项目**　在“项目历史”中打开工作副本。任务断点保存在程序目录的 `.checkpoints/` 中。更换模型、提示或校验规则后，续译可能重新处理部分自动译文。导出后仍能继续复核并再次导出。

### 中断与误删

- 在 **项目历史 → 需要恢复** 查找未完成任务。查看已有结果和继续调用模型是两个独立操作。切换提供商后请先核对连接。新任务记录了连接身份，用于避免同名模型串用其他服务。
- 复核重试被打断时，打开中断任务并点“继续任务”。程序会复用已保存的批次。突然断电时，尚未写盘或仍在途的请求可能需要重发。
- 复核页可定位本机恢复草稿。与磁盘译文冲突时，可以对照两份内容，再选择恢复或保留当前译文。
- 缺少译文文件但断点完整时，点 **从断点恢复译文**。工作副本缺失且有导入指纹时，点 **找回原文件** 并选择最初的 JSON。损坏项目若仍有有效译文，可用 **取回译文** 保存一份。
- **移至最近删除** 保留文件，支持撤销和重启后恢复。**彻底删除** 仅清理程序管理的项目文件，另存的译文和游戏原文件会保留。若删除过程中断，可恢复剩余文件。已永久删除的数据需从备份找回。

### 从源码运行

要求 Windows 和 Python 3.10+（当前 CI 使用 Python 3.12）。

```powershell
python -m pip install -r requirements.txt
python main.py
```

浏览器访问 `http://127.0.0.1:8000`。也可以用以下命令打开桌面模式。

```powershell
python main.py --desktop
```

需要运行测试或打包时使用以下命令。

```powershell
python -m pip install -r requirements-dev.txt
tools\run_tests.ps1 -q
tools\build.ps1
```

普通构建会写入独立的 `build/dist/MToolTranslator-dev-<时间戳>-windows-x64/`
目录。正式发布须在与 `origin/master` 一致的干净 `master` 上执行：

```powershell
tools\build.ps1 -Version (Get-Content -Raw VERSION).Trim()
```

正式输出位于 `build/dist/MToolTranslator-v<VERSION>-windows-x64/`，初始仅包含
`MToolTranslator.exe`；已有输出目录及其中的运行时文件不会被覆盖或自动清理。

## 工作原理

```text
MTool 导出 ManualTransFile.json
              |
              v
      分类并保留代码/资源标识
              |
              v
  保护控制符、变量、标签和术语
              |
              v
      按文本类型和预算分批翻译
              |
              v
  结构校验、污染检测、失败重试
              |
              v
   断点/复核报告 + MTool 兼容 JSON
```

最终 JSON 保留原始键、顺序和结构，译文写入对应的值。整段和独立行能明确对应时会尝试复用，格式或质量校验失败的分行会单独补译。详见[性能与质量验证](docs/translation-performance-spec.md)。

## 项目架构

```text
ui/           浏览器界面、任务进度、设置与人工复核
app/          FastAPI 路由、桌面生命周期和应用服务
translation/  分类、术语、保护、批处理、模型路由、质量与断点
common/       路径和通用基础设施
tests/        必需的单元测试与通用 CSV fixture
tools/        测试、打包、审计和性能工具
```

依赖方向为 `ui -> app -> translation`，`common` 只提供共享基础设施。模型客户端只负责传输；分类、术语和质量策略不应绑定特定提供方。更详细的说明见[软件架构](docs/software-architecture.md)。

## 配置与模型

日常翻译可以先选“联网 · 单模型”和适合预算的轻量模型。单模型初始并发最多为 4，每批以 20 条、1,600 字符为目标，根据响应情况调节并发。预检显示首轮候选量，分行复用、断点和重试都会影响最终请求数与用量。高级设置保留了多模型策略、批量和并发选项。

可以在“设置”中为每个模型服务分别保存连接地址、密钥和默认模型，之后按需切换。使用已有配置时，便携版将 `.env` 放在 EXE 旁，源码版放在项目根目录。也可以从 `.env.example` 复制一份后填写。配置好的 `.env` 含有密钥，请仅在本机保存。

## 参考与致谢

- 游戏文本的导出、导入和运行时加载沿用 [MTool](https://mtool.app/) 的工作流。
- 批量翻译、上下文和术语处理参考了 [GalTransl](https://github.com/GalTransl/GalTransl)。
- 导航与选项分组参考 [Miller’s Law](https://lawsofux.com/millers-law/)，翻译状态与复核操作参考 [Weblate](https://docs.weblate.org/en/latest/user/translating.html)。

请分别遵守上述项目的许可证及使用条款。
