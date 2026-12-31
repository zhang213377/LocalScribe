# 听记（LocalScribe）内网部署说明

> 本说明对应**完整离线发行包**（含模型、`ffmpeg`、`llama_bin` 与 `python3.11及依赖库安装`）。从 GitHub 源码部署时，请先按根目录 `README.md` 准备 Python 依赖与模型文件。

## 一、环境要求

- Windows 10/11 x64，Python 3.11 x64（安装时勾选 Add Python to PATH）
- 显存：8G 及以上即可完整运行；显存宽松可在「系统设置」中切换为双模型共存
- 访问方式：`http://服务器IP:18768`（无需域名，不需外网）

## 二、项目自带内容（无需目标机额外安装）

| 目录 | 说明 |
|---|---|
| `ffmpeg\bin\ffmpeg.exe`、`ffprobe.exe` | **项目自带 ffmpeg**，全部调用自身副本，不依赖系统 PATH 或目标机安装 |
| `model\` | Qwen3-ASR-1.7B 全套 + `Qwen3.5-4B-Q4_K_M.gguf` |
| `llama_bin\` | llama-server.exe 及依赖 DLL |
| `qwen_asr_gguf\` | ASR 推理引擎 |
| `python3.11及依赖库安装\` | Python 3.11.9 安装包、41 个离线 wheel（含 waitress）、`requirements.txt` 与 `install_offline.bat` |

## 三、部署步骤

1. 将整个 `LocalScribe` 目录复制到目标服务器（建议路径不含中文与空格）
2. 安装 Python 3.11 x64
3. 双击 `python3.11及依赖库安装\install_offline.bat` 离线安装依赖并自检（应显示 `自检结果: PASS`；已安装依赖会自动跳过，可重复运行补装）
4. 双击 `听记-LocalScribe.exe` 或 `start.bat` 启动服务
5. 首次访问 `http://127.0.0.1:18768`，管理员默认账号 `admin` / 密码 `admin123`，**登录后请立即修改密码**
6. 局域网其他电脑访问 `http://服务器IP:18768`；若打不开，在 Windows 防火墙放行 TCP 18768 入站

## 四、管理员初始化建议

1. 「用户管理」创建普通用户账号
2. 「参数配置」确认音频提取、转录、本地模型与提示词项
3. 「方案管理」创建并启用方案（默认不启用），按需设置用户限制（不设置=仅本用户可用）
4. 「词表设置」维护共享热词库（普通用户只读）
5. 「系统设置」修改名称、口号、页脚，选择互斥/共存模式

## 五、日常操作

- 启动：`听记-LocalScribe.exe`（后台静默用 `听记-LocalScribe.exe --no-browser`）或 `start.bat`
- 停止：`stop.bat`（按端口与项目路径精准停止，不误杀其它实例）
- 自检：`py -3.11 app\check_env.py`
- 冒烟：`py -3.11 app\smoke_test.py <任意音视频文件路径>`（需服务已启动，测试样本不随包提供）

## 六、数据与备份

- 数据库：`data\localscribe.db`（WAL 模式）
- 用户文件：`data\users\<user_id>\<task_id>\`（source / output / versions / shots）
- 日志：`logs\YYYY-MM-DD.log`，默认保留 30 天，可在「系统设置」调整
- 备份：停止服务后打包 `data\` 与 `logs\` 即可

## 七、常见问题

| 现象 | 处理 |
|---|---|
| 自检报缺少模块（如 `waitress`） | 重新运行 `python3.11及依赖库安装\install_offline.bat`，确认 Python 为 3.11 x64；若自检仍失败，核对项目目录中的 `ffmpeg`、`llama_bin` 与 `model` 是否完整 |
| 局域网打不开 | 检查防火墙入站规则与 `server_port` 端口 |
| 转录报声道相关错误 | 方案中提取参数选「只取第 0 声道（channelmap=0-0）」 |
| 8G 显卡整理时显存不足 | 系统设置保持「互斥运行」，并在方案高级参数填 `-ctk q8_0 -ctv q8_0` |
