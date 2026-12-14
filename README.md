# 豆绿 · 减脂搭子

一个把「饮食热量 / 餐饮预算 / 宿舍做饭 / 虚拟陪伴」放在一起的中文减脂助手。

- 后端：FastAPI + SQLite
- 前端：原生 HTML/CSS/JS，单页 + PWA
- 模型：DeepSeek Function Calling，**用户自填自己的 API Key**
- 3D：Three.js；动态背景：p5.js
- 宿舍餐：按工具、预算、地区、季节筛选；支持手动导入和 AI 生成食谱
- 记录：饮食、运动、心情、手记、月计划、像素贴纸
- 不抓取短视频平台内容；食谱来自本地精选库和用户主动导入

## 桌面版（Windows）

除了浏览器/PWA，本项目还带一个 PyWebView 桌面版：

```text
desktop.py              # 启动本地 FastAPI + 打开桌面窗口
requirements-desktop.txt
Doulv.spec              # PyInstaller 打包配置
build_windows.bat       # 一键构建 dist\Doulv.exe
installer/              # 安装/卸载脚本，打包成 Doulv-Windows.zip
```

构建：

```bat
build_windows.bat
```

产物 `dist\Doulv.exe` 会启动本机 FastAPI，界面通过 `127.0.0.1` 加载；SQLite 和照片保存在：

```text
%APPDATA%\Doulv\data
```

所以它不是「桌面窗口打开一个云端网址」的空壳，断网也能进入本地数据和主流程。聊天需要用户自己的 DeepSeek Key。

安装包结构：解压 `Doulv-Windows.zip` 后运行 `install.bat`，会复制到 `%LOCALAPPDATA%\Programs\Doulv` 并创建桌面/开始菜单快捷方式。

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

## 降本增效：推荐路线

| 阶段 | 建议 | 成本 |
| --- | --- | --- |
| 0–50 人、内测 | 自己电脑 + Tailscale Funnel / Cloudflare Tunnel | 0 元，电脑要开着 |
| 50–500 人 | 香港/国内轻量云 2C2G + Docker + Caddy + SQLite | 约 ¥30–80/月 |
| 500+ 人或需要多实例 | Postgres + 对象存储 + 2 台实例 | 按量增长 |

**当前阶段最推荐**：一台轻量云服务器（2C2G 足够），Docker Compose 跑一个 FastAPI 容器，Caddy 自动 HTTPS，SQLite 和照片放在挂载盘。不要一上来就上 Kubernetes、负载均衡或托管数据库。

### 生产部署步骤

```bash
git clone https://github.com/12ti278/doulv-app.git
cd doulv-app
cp .env.prod.example .env
# 编辑 .env，把 DOMAIN 改成你的域名
docker compose -f docker-compose.prod.yml up -d --build
```

- `docker-compose.prod.yml` 会同时启动 FastAPI 和 Caddy。
- Caddy 监听 80/443，自动申请 HTTPS 证书并反代到 `doulv:8000`。
- 数据在 `./data`，重新部署不会丢。
- 云服务器安全组只放行 22、80、443。

### 每日备份

```bash
chmod +x scripts/backup.sh
./scripts/backup.sh
```

备份会生成：

```text
backups/agent_test-YYYYMMDD-HHMMSS.db
backups/uploads-YYYYMMDD-HHMMSS.tar.gz
```

加到 crontab：

```cron
0 3 * * * cd /opt/doulv-app && ./scripts/backup.sh >> /var/log/doulv-backup.log 2>&1
```

### 降本要点

- 聊天和 AI 生成食谱才调用 DeepSeek，预算/周报/省钱建议/宿舍筛选全部本地计算。
- 前端静态资源由 Caddy 压缩和缓存；PWA 减少重复下载。
- 单实例 + SQLite 足够支撑早期用户；不要提前买托管数据库。
- 域名在国内服务器需要 ICP 备案；不想备案就选香港/新加坡区域，或用 Tailscale/Cloudflare Tunnel。
- 没有国外信用卡：优先腾讯云/阿里云/华为云轻量服务器（支付宝），或先用自己的电脑 + Tailscale Funnel。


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

### 没有国外信用卡：优先这两种

#### 1. 自己的电脑 + Tailscale Funnel（推荐，免费、无需国外卡）

电脑上跑 Docker，再用 Tailscale Funnel 暴露一个 HTTPS 地址。数据在本机 `./data`，重启不丢。

```bash
# 电脑上
docker compose up -d --build

# 安装并登录 Tailscale 后
tailscale up
tailscale funnel 8000
```

Tailscale 会给出 `https://你的机器名.xxx.ts.net` 的地址，手机可以直接打开并「添加到主屏幕」。电脑需要保持开机。免费额度和域名以 Tailscale 当前政策为准。

#### 2. Cloudflare Tunnel / localhost.run（临时分享）

不想装 Tailscale，可以用临时 HTTPS 隧道：

```bash
# Cloudflare 临时隧道，不需要域名
cloudflared tunnel --url http://localhost:8000

# 或者 SSH 临时隧道
ssh -R 80:localhost:8000 nokey@localhost.run
```

地址是临时的，重启会变；适合给朋友演示，不适合长期上线。

#### 3. Render 免费实例（演示，不持久）

Render 免费 Web Service 一般不需要国外信用卡，但会休眠，重新部署会清空 SQLite 和照片。适合先看界面，不适合正式存数据。

#### 4. 国内云试用 / 学生机

阿里云、腾讯云等有试用或学生优惠，支付宝即可；不是永久免费，但比国外平台好付款。买一台最低配轻量服务器，按下面的 Docker 方式跑即可。

> Oracle Cloud Always Free 和 Railway 通常需要国际信用卡/验证，没有国外卡就不建议作为第一选择。

### 免费或低成本后端怎么选

没有永远免费的午餐，免费额度也会变；按「要不要长期保存数据」选：

#### 方案 A：Oracle Cloud Always Free + Docker（推荐，真正免费且持久）

Oracle Cloud 的 Always Free ARM 实例可以长期跑 Docker，带持久磁盘，适合 SQLite + uploads。

```bash
git clone https://github.com/12ti278/doulv-app.git
cd doulv-app
docker compose up -d --build
```

- 数据会落在 `./data`，重新部署不会丢。
- 默认端口 8000；需要在云安全组放行 8000，或用 Caddy/Nginx 反代到 443。
- 做成 PWA / App 需要 HTTPS；可以绑定域名 + Caddy，或用 Cloudflare Tunnel。
- 免费实例配置和可用区以 Oracle 当前政策为准，注册通常需要信用卡验证。

#### 方案 B：Render 免费实例（适合演示，不适合长期存数据）

- 免费实例会休眠，重新部署会清空 SQLite 和 `uploads/`。
- 只适合给朋友看界面、测聊天；正式使用请用 `render.yaml` 的 starter + disk，或改用方案 A。
- 想免费又持久，可以把数据库换成外部 Postgres（Supabase/Neon 免费层），照片放 Cloudinary/S3；但需要改代码。

#### 方案 C：Railway / Hugging Face Spaces / Koyeb

- Railway 有试用额度，Volume 和长期运行按当前套餐计费。
- Hugging Face Spaces 免费 Docker Space 适合演示，存储通常是临时的。
- Koyeb 免费层适合轻量演示，持久卷和休眠策略以官网为准。

#### 方案 D：自己的电脑 + Cloudflare Tunnel

适合个人使用：电脑上 `docker compose up -d`，再用 Cloudflare Tunnel 暴露 HTTPS 地址，手机就能安装 PWA。缺点是电脑要一直开着。

### GitHub Pages 的限制

GitHub Pages 只能托管静态文件，不能运行 FastAPI。前端在 `static/`，但聊天、数据库和 API 仍需要一个 Python 运行环境（Render / Railway / Fly.io / 自己的服务器）。

## 安装成 App

部署到 HTTPS 域名后：

- iPhone：Safari 打开 → 分享 → 添加到主屏幕
- Android：Chrome 打开 → 菜单 → 安装应用 / 添加到主屏幕
- 电脑：Chrome/Edge 地址栏右侧安装图标

PWA 需要 HTTPS；本地 `http://127.0.0.1` 也可以调试，但手机通过局域网 HTTP 访问时不能安装。

## 热量估算规则

- 优先用本地菜品表和 131 条常见食物库（每 100g 数据 + 常见份量标签）换算。
- 用户口述的「一碗 / 一份 / 半份 / 150g / 一个拳头 / 两个鸡蛋」会被保留并解析成克数；解析不了时交给 DeepSeek 结合原话估算。
- 本地库没有的菜，用用户自己的 DeepSeek Key 做结构化估算，返回热量、蛋白质、碳水、脂肪、置信度和热量区间；结果会标注「AI 估算」，不会冒充秤量值。
- AI 估算失败或没有 Key 时，不会写入固定的 500 kcal 假数据，而是提示补充份量或用手动记一餐填写每 100g 营养。
- 拍照路径：配置了可选视觉接口时先识图；没有视觉接口时，可以拍照留存 + 手动填菜名/克数，再用 DeepSeek 按文字估算。

## 语音输入

- 优先使用浏览器 `Web Speech API`；如果浏览器在线语音服务连不上（国内网络常见），点一次麦克风后会自动切换本地 Vosk 离线转写，提示“请再说一次”。
- 本地模型在 `models/vosk-model-small-cn-0.22`（约 66 MB），录音只发送到本机 `/api/transcribe`，不上传云端，也不消耗 DeepSeek 额度。
- 本地转写会把文字放进输入框，可以确认/修改后再发送；桌面安装包与 PWA 配套包已经内置模型。
- 模型来源：https://alphacephei.com/vosk/models ，许可证见模型目录内 README。

## 数据与安全

- 每个用户的餐食、预算、手记、运动、照片、宿舍条件独立存储。
- DeepSeek Key 只在浏览器保存，请求随 `/api/chat` 临时转发，不落库、不打印。
- 拍照识图是可选的 OpenAI 兼容视觉接口，由浏览器直接请求；不配置也不影响「拍照 + 手动记」。
- 不建议把 `agent_test.db`、`uploads/` 或 `.env` 提交到仓库。

## 提交文档

- 作品说明文档（Word）：`docs/豆绿_减脂搭子_作品说明文档.docx`
- 作品说明文档（PDF）：`docs/豆绿_减脂搭子_作品说明文档.pdf`
- AI 使用说明：`docs/豆绿_减脂搭子_AI使用说明.docx`
- 三轮迭代记录：`docs/迭代记录.md`
- Chen 式 ER 图：`docs/ER图_个人_Chen.png`、`docs/ER图_社群_Chen.png`
- 界面截图：`docs/screenshots/`

## 主要页面

- 搭子：聊天、3D 形象、场景、拍照记一餐、每日科普
- 记录：手记、运动、计划月历、宿舍餐
- 我的：身体档案、目标、体重、主题、成长等级

## 说明

食谱、价格和营养数据是估算值，不能替代医疗或营养师建议。地区价格按城市系数估算，实际以当地市场为准。
