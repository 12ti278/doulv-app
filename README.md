# 豆绿 · 减脂搭子

一个把「饮食热量 / 餐饮预算 / 宿舍做饭 / 虚拟陪伴」放在一起的中文减脂助手。

- 后端：FastAPI + SQLite
- 前端：原生 HTML/CSS/JS，单页 + PWA
- 模型：DeepSeek Function Calling，**用户自填自己的 API Key**
- 3D：Three.js；动态背景：p5.js
- 宿舍餐：按工具、预算、地区、季节筛选；支持手动导入和 AI 生成食谱
- 记录：饮食、运动、心情、手记、月计划、像素贴纸
- 不抓取短视频平台内容；食谱来自本地精选库和用户主动导入

## 本地运行

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000>。

首次进入会要求填写身体档案、每日预算和宿舍条件。聊天需要在右上角钥匙按钮填写**你自己的 DeepSeek API Key**；Key 只保存在浏览器 localStorage，后端仅转发，不写入数据库。

## 部署

### Render（推荐，带持久磁盘）

仓库里的 `render.yaml` 已经配置好：

- `plan: starter`（Render 的持久磁盘需要付费实例；免费实例不能挂磁盘）
- 1GB 磁盘挂载到 `/var/data`
- 环境变量 `DOULV_DATA_DIR=/var/data`
- SQLite 文件会落在 `/var/data/agent_test.db`
- 照片会落在 `/var/data/uploads/`

在 Render 新建 Blueprint 或 Web Service，连接本仓库即可。`render.yaml` 会自动读取构建和启动命令。

如果只是临时演示、不在意数据持久化，可以把 `plan` 改回 `free` 并删掉 `disk` 配置；但重新部署后数据库和照片会丢失。

### Railway（挂 Volume）

1. 用本仓库创建 Railway 项目。
2. 添加一个 Volume，挂载到 `/data`。
3. 设置环境变量 `DOULV_DATA_DIR=/data`。
4. Railway 会读取 `railway.toml` 的启动命令和健康检查。

### 数据目录

不设置环境变量时，数据默认放在代码目录：

```text
agent_test.db
uploads/
```

生产环境建议：

```bash
DOULV_DATA_DIR=/var/data
# 或分别指定
DOULV_DB_PATH=/var/data/agent_test.db
DOULV_UPLOAD_DIR=/var/data/uploads
```

SQLite 适合单实例；不要同时开多个实例写同一个 SQLite。需要横向扩容时，应改用 Postgres + 对象存储。

### GitHub Pages 的限制

GitHub Pages 只能托管静态文件，不能运行 FastAPI。前端在 `static/`，但聊天、数据库和 API 仍需要一个 Python 运行环境（Render / Railway / Fly.io / 自己的服务器）。

## 数据与安全

- 每个用户的餐食、预算、手记、运动、照片、宿舍条件独立存储。
- DeepSeek Key 只在浏览器保存，请求随 `/api/chat` 临时转发，不落库、不打印。
- 拍照识图是可选的 OpenAI 兼容视觉接口，由浏览器直接请求；不配置也不影响「拍照 + 手动记」。
- 不建议把 `agent_test.db`、`uploads/` 或 `.env` 提交到仓库。

## 主要页面

- 搭子：聊天、3D 形象、场景、拍照记一餐、每日科普
- 记录：手记、运动、计划月历、宿舍餐
- 我的：身体档案、目标、体重、主题、成长等级

## 说明

食谱、价格和营养数据是估算值，不能替代医疗或营养师建议。地区价格按城市系数估算，实际以当地市场为准。
