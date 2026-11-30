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

### Render

仓库里带有 `render.yaml`，可以直接在 Render 新建 Blueprint 并连接本仓库。

- Build：`pip install -r requirements.txt`
- Start：`uvicorn app:app --host 0.0.0.0 --port $PORT`
- 免费实例会休眠，SQLite 和 `uploads/` 在重新部署后可能丢失；正式使用请挂载持久磁盘，或改用 Postgres/对象存储。

### Railway / 其他支持 Procfile 的平台

平台会自动读取 `Procfile`：

```text
web: uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000}
```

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
