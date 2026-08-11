# BUILD — AI 施工过程视频自动生成系统

WebUI + ComfyUI(Seedance/SVD 类文生视频)驱动的"施工过程"视频自动生成流水线。输入首帧图 + 演示脚本,系统逐段生成视频(挖土 → 浇筑 → 砌墙 → 安装 → 涂装 → 收尾),自动把上一段尾帧作为下一段首帧,最后合并为完整成片。

```
first.png + PROMPT 1 → 视频1 → 提取尾帧 → 视频1尾帧 + PROMPT 2 → 视频2 → ...
                                                              ... → 6 段后拼接 final_output.mp4
```

## 功能特性

- 项目管理: 新建 / 重命名 / 删除,项目数据位于 `ComfyUI/output/BUILD/<项目名>`
- 智能规划: 多模型 Provider 轮询(支持双 API Key 自动切换),生成带 6 段脚本 + 分镜提问的规划
- 控制台: 一键提交 ComfyUI API 逐段生成,SSE 实时日志,支持暂停 / 继续 / 停止 / 重新生成
- 质量闭环: 每段自动提取尾帧 + VLM 审查(permanence / progress / framing),不合格自动改写 prompt 重试
- 成品库: 分段素材 + 最终成片,内置播放器(播放 / 暂停 / 停止)
- 手动模式: 成片后可直接修改任意段 PROMPT,替换该段及其后所有输出
- 可视化 workflow: 上传任意 ComfyUI workflow JSON,自动识别首帧 / 提示词 / 输出节点并注入

## 环境要求

- Windows / Linux / macOS,Pyhon 3.10+
- 本地或远程 ComfyUI 服务(默认 `http://127.0.0.1:8188`),已安装所需视频生成模型
- `ffmpeg` 在 PATH 中(用于尾帧提取与最终拼接)
- 一个 OpenAI 兼容的 LLM API(用于规划与审查),例如 ModelScope / DeepSeek / OpenAI

## 快速开始

```bash
# 1. 安装依赖
pip install -r requirements.txt        # 若无此文件,安装: fastapi uvicorn pydantic openai requests

# 2. 配置 API(复制 .env.example 为 .env 并填写)
OPENAI_API_KEY=sk-xxxx                 # 主 Key
OPENAI_API_KEY2=sk-yyyy                # 备用 Key(可选,自动轮询)
OPENAI_BASE_URL=https://api-inference.modelscope.cn/v1
REVIEW_MODELS=Qwen/Qwen3.5-122B-A10B,Qwen/Qwen3.5-35B-A3B

# 3. 启动 ComfyUI(8188 端口)与 WebUI
python webui.py --port 8189

# 4. 浏览器打开 http://127.0.0.1:8189
#    - 首次打开会自动弹出「配置引导」: 注册 ModelScope 获取 API Key、确认 ComfyUI 输出目录、上传 MinimaxH3 Workflow
#    - 之后可在「全局设置 → 重新打开首次配置引导」中再次配置
#    - 新建项目 → 输入主题与分镜 → 生成规划 → 自动逐段生成
```

## 目录结构

```
BUILD/
├── webui.py           # FastAPI 前端 + 控制台(默认端口 8189)
├── planner.py         # 规划生成(叙事架构 + 设计系统 + 内容填充)
├── build_system.py    # 逐段生成主流程(状态机 + 尾帧链 + 手动模式)
├── chain_build.py     # ComfyUI prompt 提交与产物归属(MOTION 归并)
├── reviewer.py        # VLM 质量审查(permanence / progress / framing)
├── merger.py          # ffmpeg 尾帧提取与最终拼接
├── watch_build.py     # (旧版)轮询式脚本模式
├── workflow_default.json  # 默认 workflow 模板
├── web/               # 前端(纯 HTML/CSS/JS,SSE 实时通信)
└── .env.example       # 环境变量模板(复制为 .env 使用)
```

## Workflow 约定

- 输出节点(SaveImage / SaveVideo)的 `filename_prefix` 固定为 `BUILD/<项目>/MOTION`,ComfyUI 自动追加序号
- 首帧图通过 LoadImage 节点的 `image` 字段注入
- 提示词文本通过节点对应字段注入(CLIP 文本编码器)
- 上传任意 workflow 时系统调用 AI 分析节点绑定关系,置信度过低会拒绝

## 安全说明

- `.env` 与任何含密钥的文档(`API.MD` 等)已被 `.gitignore` 排除,请勿提交
- 项目运行产物(视频 / 图片 / 状态)位于 ComfyUI 输出目录,不在仓库内

## License

MIT