# 听记（LocalScribe）

**8G 显存、断网可用、数据不出内网的一站式音视频转录整理系统。**

把 **Qwen3-ASR-1.7B 语音识别**与 **Qwen3.5-4B 本地大模型**装进一台普通电脑：从一段录音到一份规范文稿，音频提取、词级时间戳对齐、内容整理、声文联动核查、多版本再整理、全文检索、AI 提问与成稿复用全部在本地闭环完成，音视频与文字不上传、不外泄。

> 适用场景：会议纪要、培训资料、访谈实录、课程讲义、录播整理等。

## 核心优势

| 优势 | 说明 |
|---|---|
| 01 · **单机（内网）可用** | 普通 8G 显存电脑断网也能跑通全链路；显存宽松时可选双模型共存，空闲自动卸载显存 |
| 02 · **操作简单便捷** | 选场景 → 选方案 → 拖入音视频 → 一键提交；参数与方案由管理员预置，无需懂模型参数；成稿渲染后复制进 Word/WPS 保留格式，还可直接向本地 AI 连续追问 |
| 03 · **使用场景广泛** | 覆盖会议、课程、访谈、录播；词级时间戳对齐、点文字回听原声、按时点截图、多版本在线编辑与再整理、全文检索高亮 |
| 04 · **数据安全可控** | 数据全程留在本机或内网，API 默认关闭；多用户账号隔离、任务数据独享，管理员可分类管理媒体与截图、一键热备份并查看操作审计 |

## 界面预览

**首页** —— 项目定位、四大核心优势与快速入口

![首页](docs/images/home.jpg)

**数据仪表** —— 用户情况、三阶段队列统计与服务器 CPU / GPU / 显存状态

![数据仪表](docs/images/dashboard.jpg)

**内容管理** —— 原始转录与整理资源、HTML / MD 渲染、AI 提问、声文联动与再次整理

![内容管理页](docs/images/content.jpg)

## 主要功能

- **转录与对齐**：FFmpeg 提取 16kHz 单声道音频，Qwen3-ASR-1.7B 识别并生成词级时间戳，支持 SRT 字幕；支持方言/椒盐普通话与个人/共享词表纠错。
- **内容管理**：时间轴与文字行双向定位、倍速播放、按时点自动命名截图、多版本整理与再整理、关键词搜索高亮、提示词全屏编辑。
- **成稿与问答**：HTML / Markdown 渲染预览，渲染后复制富文本到 Word/WPS 保留字体、加粗、标题、列表与表格；多轮连续「AI 提问」复用本地模型或 OpenAI 兼容 API。
- **多用户与运维**：scrypt 加盐口令、登录限流、同源 CSRF 校验、文件白名单防路径穿越、owner 隔离、审计与登录日志、WAL 在线一键备份、实时 CPU/GPU/显存/队列仪表、管理员文件管理、托盘单实例启动器。

## 环境要求

- Windows 10/11 x64，Python 3.11 x64（本项目开发与验证版本为 3.11.9）
- 显存 8G 及以上（互斥模式，本地 Qwen3.5-4B Q4_K_M + ASR）
- 访问方式：`http://127.0.0.1:18768`，局域网 `http://<服务器IP>:18768`（无需域名、不需外网）

## 快速开始

本仓库仅包含源码与文档，**不含模型权重、Python 安装包、离线 wheel 与第三方二进制**（完整运行包约 5.3G）。模型文件夹与离线 Python 依赖包均已提供夸克网盘下载，也可从官方渠道自行获取；请按下列步骤准备运行环境：

### 1. 安装 Python 3.11 与依赖

**方式 A（推荐：夸克网盘下载离线安装包，断网可用）**

| 项目 | 内容 |
|---|---|
| 下载链接 | [https://pan.quark.cn/s/4eef6a83211d](https://pan.quark.cn/s/4eef6a83211d) |
| 提取码 | `SnxH` |

1. 打开上方链接、输入提取码，下载 **`python3.11及依赖库安装` 文件夹**全部内容（若下载得到压缩包，请先解压）。文件夹内含：
   - `python-3.11.9-amd64.exe`：Python 3.11.9 x64 安装包
   - `wheels\`：41 个离线 wheel，`requirements.txt`：依赖清单
   - `install_offline.bat`：离线安装 + 环境自检脚本
2. 将该文件夹**整体复制到本项目根目录**（与 `app\`、`start.bat` 同级），保持文件夹名称与内部结构不变（脚本会据此定位 `..\app\check_env.py`）。
3. 先双击 `python-3.11.9-amd64.exe` 安装 Python 3.11 x64，**务必勾选 Add Python to PATH**。
4. 再双击 `python3.11及依赖库安装\install_offline.bat` 离线安装依赖并自检，应显示 `自检结果: PASS`。

> 提示：依赖已安装时重复运行 `install_offline.bat` 会跳过已装包，可安全重跑；若自检提示缺 ffmpeg / 模型文件，请继续完成第 2 步。

**方式 B（自备 Python 3.11 x64 环境）**

在线环境：
```bat
py -3.11 -m pip install -r requirements.txt
```

离线环境：从发行包 / Release 获取 `wheels` 文件夹后执行：
```bat
py -3.11 -m pip install --no-index --find-links=wheels -r requirements.txt
```

### 2. 准备模型与推理组件

**方式 A（推荐：从夸克网盘下载 `model` 文件夹）**

| 项目 | 内容 |
|---|---|
| 下载链接 | [https://pan.quark.cn/s/7fb0720450bf](https://pan.quark.cn/s/7fb0720450bf) |
| 提取码 | `Mkbv` |

1. 打开上方链接、输入提取码，下载其中的 **`model` 文件夹**全部内容（若下载得到压缩包，请先解压）。
2. 将 `model` 文件夹**整体复制到本项目根目录**（与 `app/`、`templates/`、`start.bat` 同级），保持文件夹名称 `model` 与内部层级不变，**不要**嵌套成 `model\model\`。
3. 放置完成后应类似：

```text
LocalScribe/
├─ app/
├─ model/                  # 从夸克网盘下载的文件夹整体放这里
│  ├─ Qwen3.5-4B-Q4_K_M.gguf
│  └─ ...（ASR / 对齐模型等其余文件）
├─ start.bat
└─ ...
```

> 夸克网盘仅作便捷分发镜像；模型权重版权归原作者所有，使用时请遵守各自官方许可（详见 [LICENSE](LICENSE)）。

**方式 B（从官方仓库自行获取）**

按以下路径放置（文件名须完全一致）：

| 路径 | 说明 |
|---|---|
| `model/Qwen3.5-4B-Q4_K_M.gguf` | 本地整理与 AI 提问模型（Qwen License） |
| `model/qwen3_asr_llm.q4_k.gguf`、`model/qwen3_asr_encoder_frontend.int4.onnx`、`model/qwen3_asr_encoder_backend.int4.onnx` | Qwen3-ASR-1.7B 识别模型 |
| `model/qwen3_aligner_llm.q4_k.gguf`、`model/qwen3_aligner_encoder_frontend.int4.onnx`、`model/qwen3_aligner_encoder_backend.int4.onnx` | 词级对齐模型 |
| `ffmpeg/bin/ffmpeg.exe`、`ffmpeg/bin/ffprobe.exe` | 音频提取（项目优先调用自身副本） |
| `llama_bin/llama-server.exe` 及依赖 DLL | GGUF 推理服务（llama.cpp，Vulkan 加速） |

模型权重请从 [Qwen 官方仓库](https://huggingface.co/Qwen) 或 ModelScope 获取，并遵守其许可条款；`qwen_asr_gguf/inference/bin/` 下的推理运行时 DLL 需从配套发行包获取。

### 3. 启动与自检

```bat
py -3.11 app\check_env.py      :: 环境自检，应显示 PASS
start.bat                      :: 启动服务（或 py -3.11 app\server.py）
```

首次访问 `http://127.0.0.1:18768`，默认管理员账号 `admin` / 密码 `admin123`，**登录后请立即修改密码**。局域网其它电脑访问 `http://服务器IP:18768`，如打不开请在 Windows 防火墙放行 TCP 18768 入站。

冒烟测试（需服务已启动并自备一段音视频）：
```bat
py -3.11 app\smoke_test.py <音视频文件路径>
```

## 目录结构

```text
LocalScribe/
├─ app/                    # Flask 后端、ASR/LLM 调度、认证、备份、文件管理、启动器
├─ templates/              # 首页、工作台与各功能页模板
├─ static/                 # 样式、脚本、帮助页、赞助鸣谢页、图标
├─ qwen_asr_gguf/          # ASR 推理代码适配（不含 bin 二进制）
├─ model/                  # 模型权重（按「快速开始」从夸克网盘下载后放入）
├─ docs/                   # 内网部署说明、操作手册、宣传词、images/ 界面预览图
├─ requirements.txt        # Python 依赖
├─ python3.11及依赖库安装/  # 可选：按需从夸克网盘下载，含 Python 安装包与 41 个离线 wheel
├─ start.bat / stop.bat    # 启动 / 停止
└─ data/  logs/  backups/  # 运行时生成，不纳入版本管理
```

## 安全与使用边界

- 本项目面向**单机或可信内网**部署，采用局域网 HTTP 直连，未内置 HTTPS/域名。
- 管理员默认口令 `admin123` 属公开信息，首次登录后务必修改。
- 外部 API 调用默认关闭（`api_access=off`）；一旦启用云端模型，音视频或文字将按所配置接口传输，不再满足「数据不出内网」。
- 不对识别准确率、长时音视频或高并发性能作量化承诺，建议按实际硬件先行试用。

## 文档

- [用户使用帮助](static/help/user_help.html)
- [项目操作手册](docs/LocalScribe操作手册.md)
- [内网部署说明](docs/LocalScribe内网部署说明.md)
- [赞助与开源技术鸣谢](https://zhang213377.github.io/LocalScribe/static/help/sponsor.html)

## 支持本项目

如果听记（LocalScribe）帮到了您，欢迎自愿扫码支持项目持续维护；研发历程与开源技术鸣谢见 [赞助与鸣谢页](https://zhang213377.github.io/LocalScribe/static/help/sponsor.html)。

| 💚 微信支付 | 💙 支付宝 | 💬 微信扫码联系开发人员 |
| :---: | :---: | :---: |
| <img src="static/img/wechat_pay.png" width="200" alt="微信收款码"> | <img src="static/img/alipay_pay.png" width="200" alt="支付宝收款码"> | <img src="static/img/wechat.png" width="200" alt="微信扫码联系开发人员"> |

> 微信 / 支付宝扫一扫，金额随心；使用反馈、部署交流或建议沟通可扫码联系开发人员（点击图片可查看原图）。

> 赞助完全自愿，不构成任何商业授权、定制开发承诺或服务义务；捐赠前请自行核对收款码与收款方信息，谨防诈骗。收款码如有变更会在本页更新。

## 许可

本项目源码采用 [MIT License](LICENSE)。模型权重、推理引擎与第三方依赖按各自官方许可单独获取与使用，详见 [LICENSE](LICENSE) 末尾的第三方组件说明。

如果这个项目帮到了您，欢迎在 [赞助与鸣谢页](static/help/sponsor.html) 了解支持方式。
