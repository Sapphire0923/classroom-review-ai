# 批课 AI 助手 · 云端版

面向 Render 免费 Web Service 的公开批课工具：粘贴逐字稿、导入 TXT/MD/DOCX、上传 PPTX、按 11 条细则生成离线初评和 PPT 对照，并用 DeepSeek 输出优点、缺点、逐页衔接诊断、优化后的完整逐字稿与改动清单。

## Render 部署

- Runtime：Python
- Build Command：`pip install -r requirements.txt`
- Start Command：`uvicorn app:app --host 0.0.0.0 --port $PORT`
- 环境变量：`CLASS_ASR_CLOUD=1`、`CLASS_ASR_AI_MODEL=deepseek-flash`、`DEEPSEEK_API_KEY=你的密钥`（在 Render 控制台填写，绝不写进仓库）。

云端版不含麦克风实时转写和本机 SenseVoice 模型；这两项仅在 Windows 本机版提供。

公开部署后，访问者可以上传课堂逐字稿、PPT文字并调用 DeepSeek。请勿在公开页面输入真实学生姓名、家长信息、成绩或其他敏感数据；课堂原文会发送到 DeepSeek API，服务器临时记录也可能随 Render 重启而清空。

Render 免费实例约 15 分钟无访问会休眠，下次打开需要唤醒；每天/每月有免费额度限制，以 Render 当前官方规则为准。
