# 模型接入指南 / Model connections

## 快速接入

| 已有服务 | 如何连接 |
| --- | --- |
| [Magpie](https://usemagpie.ai/docs/integrate) | 启动 Magpie 后点 **Magpie**，默认连接 `127.0.0.1:3425`。本机免填密钥，优先沿用已选模型，新配置优先选 `group/light`。订阅、账号和路由由 Magpie 管理。 |
| [Ollama](https://docs.ollama.com/api/authentication) | 点 **Ollama** 读取已安装模型。云模型可先在 Ollama 客户端登录，再填完整模型 ID。云端推理会传输文本。 |
| [LM Studio](https://lmstudio.ai/docs/developer/openai-compat) | 在 Developer 页面启动本地服务后点 **LM Studio**。自定义端口或启用认证时，手动填写地址和[访问令牌](https://lmstudio.ai/docs/developer/core/authentication)。 |
| [OpenRouter](https://openrouter.ai/docs/guides/overview/auth/oauth) | 点 **OpenRouter 登录**，在浏览器授权。应用通过本机临时回调完成密钥交换，五分钟内有效。也可以直接填写 API 密钥。 |
| 其他服务 | 点 **API / 手动添加**，选择预设或 OpenAI、Responses、Anthropic 兼容协议。粘贴服务地址和密钥。模型 ID 留空会读取目录，填写后直接保存，适合没有模型列表的网关。 |

常用预设包括 OpenAI、Anthropic、Gemini、DeepSeek、阿里云百炼、硅基流动、Kimi、智谱和 Ollama Cloud。调用前在翻译页核对模型和提供商。目录读取成功只代表可列出模型，模型管理中可以单独测试推理。测试、翻译和多轮复核可能按服务商规则计费。

### 升级时保留配置

关闭旧版后，在原目录中替换 `MToolTranslator.exe`。保留 `.env`、`.checkpoints`、`tmp_uploads` 和其他运行时文件。升级后可在“设置”中查看当前连接，刷新目录并测试指定模型。

## Quick setup

- [Magpie](https://usemagpie.ai/docs/integrate) uses its local gateway and
  existing accounts. New connections prefer `group/light` when available.
- Start [LM Studio](https://lmstudio.ai/docs/developer/openai-compat) in server
  mode or connect to [Ollama](https://docs.ollama.com/api/authentication).
  Ollama cloud models send content to a remote service.
- [OpenRouter sign-in](https://openrouter.ai/docs/guides/overview/auth/oauth)
  uses browser authorization and a short-lived loopback callback.
- Choose **API / 手动添加** for provider presets or custom Chat Completions,
  Responses and Anthropic Messages endpoints. Enter a model ID to bypass
  discovery. Leave it blank to fetch the model list first. A listed model
  can still require authorization or incur charges during inference.

### Updating a portable installation

Close the old app and replace only `MToolTranslator.exe`. Keep `.env`,
`.checkpoints`, `tmp_uploads` and the remaining runtime files in place.
Verify the active connection and model under Settings.
