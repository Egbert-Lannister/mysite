# Egbert 技术博客

一个现代化的 Django 技术博客，支持 Markdown 写作、暗黑模式和精美 UI。

## 功能特性

- **Markdown + YAML 元数据**：使用 Markdown 编写文章，支持 YAML front matter
- **ZIP 包上传**：支持上传包含图片的 ZIP 压缩包
- **内容去重**：通过 SHA256 哈希自动检测重复内容
- **暗黑/亮色模式**：跟随系统偏好，支持手动切换
- **Giscus 评论**：基于 GitHub Discussions 的评论系统
- **代码高亮**：语法高亮 + 一键复制代码
- **自动目录**：长文章自动生成目录导航
- **社交分享**：复制链接、微信二维码、Twitter/X 分享
- **RSS 订阅**：完整的 RSS 支持
- **全文搜索**：PostgreSQL 全文搜索（支持 SQLite 降级）
- **现代后台**：Django Unfold 管理界面

## 技术栈

| 组件 | 技术 |
|------|------|
| 后端 | Django 5.2 |
| 前端 | Tailwind CSS (CDN) |
| 数据库 | PostgreSQL / SQLite |
| 后台 UI | django-unfold |
| 标签 | django-taggit |
| 静态文件 | WhiteNoise |
| 服务器 | Gunicorn + Nginx |
| SSL | Let's Encrypt |

## 快速开始

### 环境要求

- Python 3.11+
- PostgreSQL（可选，开发环境可用 SQLite）

### 安装步骤

```bash
# 克隆仓库
git clone https://github.com/Egbert-Lannister/mysite.git
cd mysite

# 创建虚拟环境
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# 安装依赖
pip install -r requirements.txt

# 运行数据库迁移
python manage.py migrate

# 创建管理员账号
python manage.py createsuperuser

# 启动开发服务器
python manage.py runserver
```

### 生产部署

```bash
# 收集静态文件
python manage.py collectstatic --noinput

# 使用 Gunicorn 启动
gunicorn mysite.wsgi --bind 127.0.0.1:8000 --workers 3 --timeout 60
```

### Gunicorn 常用管理命令（systemd）

如果使用系统服务 `gunicorn.service`，可以通过以下命令管理：

```bash
# 查看状态
sudo systemctl status gunicorn

# 代码更新后重启
sudo systemctl restart gunicorn

# 停止服务
sudo systemctl stop gunicorn

# 开启/关闭开机自启
sudo systemctl enable gunicorn
sudo systemctl disable gunicorn

# 查看日志（错误 / 访问）
sudo tail -f /var/log/gunicorn-error.log
sudo tail -f /var/log/gunicorn-access.log
```

## 项目结构

```
mysite/
├── mysite/              # Django 项目配置
│   ├── settings.py      # 主配置文件
│   ├── urls.py          # URL 路由
│   └── admin_config.py  # Unfold 后台回调
├── posts/               # 博客应用
│   ├── models.py        # Post 模型（含 content_hash）
│   ├── views.py         # 视图（含上传逻辑）
│   ├── admin.py         # 后台（支持 ZIP 上传）
│   ├── feeds.py         # RSS 订阅
│   └── utils.py         # Markdown 渲染、TOC 生成
├── templates/           # HTML 模板
│   ├── base.html        # 基础布局（暗黑模式）
│   ├── detail.html      # 文章页（TOC、Giscus）
│   └── admin/           # 自定义后台模板
├── content/             # 示例 Markdown 文章
├── media/               # 已发布内容的公开媒体
├── private_media/       # 未发布草稿媒体（不公开托管）
└── staticfiles/         # 收集的静态文件
```

## Markdown 格式

```markdown
---
title: "文章标题"
date: 2024-01-15
tags: ["python", "django", "教程"]
category: tech
description: "文章简介"
slug: custom-url-slug
---

这里是正文内容...

## 二级标题

### 三级标题

![图片说明](./assets/image.png)
```

## 环境变量

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `SECRET_KEY` | Django 密钥 | (开发密钥) |
| `DEBUG` | 调试模式 | `False` |
| `DATABASE_URL` | 数据库连接 URL | SQLite |
| `PROJECT_HTML_CACHE_BYTES` | 每个工作进程可在现有本地缓存中保留的公开 HTML 净化结果字节数，设为 0 可关闭复用 | `1048576` |
| `GISCUS_REPO` | GitHub 仓库（评论用） | - |
| `GISCUS_REPO_ID` | Giscus 仓库 ID | - |
| `GISCUS_CATEGORY_ID` | Giscus 分类 ID | - |

每次访问 HTML 项目都先查库确认发布状态。本地缓存最多保留 4 份净化片段，每份上限为 256 KiB。预算按 UTF-8 正文字节计算，不含缓存元数据。修改 HTML 净化规则时需同步递增 `posts/html_import.py` 中的 `_HTML_POLICY_VERSION`。后台预览和导入始终执行净化。

## API 端点

| 端点 | 说明 |
|------|------|
| `/techblog/` | 首页文章列表 |
| `/techblog/<slug>/` | 文章详情页 |
| `/techblog/tech/` | 技术文章分类 |
| `/techblog/paper/` | 论文笔记分类 |
| `/techblog/tags/<tag>/` | 按标签筛选 |
| `/techblog/search/?q=` | 搜索结果 |
| `/rss.xml` | RSS 订阅 |
| `/admin/` | 管理后台 |

## 许可证

MIT License

## 作者

Egbert Lannister


### 在线备份与重复导入

SQLite 备份使用标准库的在线备份接口，包含 WAL 中已经提交的数据。备份通过完整性检查后才执行保留策略；失败时不清理旧备份。Linux 可继续使用 `scripts/backup_db.sh`（支持 `DB`、`BACKUP_DIR`、`PYTHON` 环境变量），也可跨平台运行：

```bash
python scripts/backup_db.py --database db.sqlite3 --output backups --keep 14
```

`loadmd` 对没有显式 slug 的文件按导入目录和相对文件路径生成稳定标识，重复运行会更新同一篇文章。迁移导入目录或跨设备导入时，从首次导入起使用固定命名空间：

```bash
python manage.py loadmd content --namespace personal-archive
```

已有显式 slug 的导入方式保持不变；历史重复文章不会自动合并。系列阅读顺序优先使用后台设置的系列内排序，未设置序号的文章排在其后，按发布日期及主键稳定排序。

### 后台上传、预览与暂存清理

在后台选择「上传项目」或项目列表中的「添加项目」。可以从空白项目开始，也可以拖入单个 `.md` 文件、Markdown ZIP 或 HTML ZIP，点击「下一步：预览与编辑」。系统自动识别格式。

空白项目和 Markdown 项目使用与文章相同的编辑器，整篇正文可以在线编辑、粘贴图片、实时预览和自动保存。项目另有 GitHub、演示和论文链接等可选信息。只改链接时无需上传图片或选择媒体类型。旧版分段项目和草稿保留原有编辑方式。

首页「最新发布」按发布日期显示最近 6 篇已发布的文章和项目，单独展示的头条文章除外。项目无需设为精选。草稿不会出现在首页。

HTML 项目请将唯一的 UTF-8 `index.html` 和它引用的本地素材（如 `assets/demo.gif`）一起压缩，放在根目录或同一个顶层文件夹内。请勿混入 Markdown 正文、脚本或样式表。ZIP 最大 50 MB，正文和图片每个最大 10 MB，视频每个最大 50 MB，最多 50 个媒体文件。

HTML 预览、编辑和公开页共用[项目模板](static/examples/project-page-template.html)的排版样式。`project-html-grid` 在宽屏中分成两栏，空间较小时自动切换到单栏。图片、动画、图注、标题和列表按正文顺序显示。导入仅保留允许的 HTML 标签和属性，移除脚本和自定义样式。`data-title`、`data-description`、`data-group`、`data-section` 仅作为后台 `ProjectMedia` 元数据。详细格式见[打包说明](static/examples/project-html-README.md)。

尚未正式保存的上传草稿会自动持久化到数据库（`UploadDraft`），按当前登录账号隔离：上传 ZIP、打开空白编辑器或调整媒体/封面后会立即写入，编辑页中的字段修改约 1.6 秒防抖自动保存。退出登录、换浏览器或下次重新登录后，用同一账号进入“上传文章”/“上传项目”页，仍可在“我的草稿”列表中找回、继续编辑或删除。每个账号、每种类型最多保留 8 份草稿（`UPLOAD_MAX_SESSION_DRAFTS`）；超过时自动淘汰最久未更新的草稿并清理其暂存素材。

自动保存只提交自上次确认后更改的字段。多个标签页编辑不同字段时可以合并。同一字段出现冲突时，先复制本页更改，再重新打开草稿核对。点击“稍后继续”会等到保存成功后再跳转。直接关闭标签页时，浏览器只能尽力发送最后一次更改。

仅打开草稿不会改变版本或更新时间。保存草稿、发布和调整媒体会核对整个表单的版本。如果另一页已经保存了更新，服务器会拒绝过期提交，并显示本次提交的文字供复制。部署后，已打开的旧版编辑页缺少版本号，请先保留未保存的文字，再重新打开草稿。

上传中的图片、视频等素材仍暂存在系统临时目录的 `upload_*` / `project_*` 目录中（自动保存记录的是草稿内容、元数据、媒体清单与暂存路径）。成功保存/发布、显式删除草稿或超限淘汰会立即清理对应暂存目录。`cleanup_upload_staging` 保留为可选的手动运维命令，用于按 TTL（默认 72 小时）清理历史遗留或失控的临时目录；不会由 cron 或任何调度器自动执行，建议先 dry-run 确认：

```bash
python manage.py cleanup_upload_staging --dry-run
python manage.py cleanup_upload_staging --ttl-hours 72
```

该命令不会由 cron 或任何调度器自动执行。可通过环境/设置调整 `UPLOAD_STAGING_TTL_HOURS`、`UPLOAD_MAX_SESSION_DRAFTS`、`UPLOAD_MAX_PROJECT_MEDIA`。

### 文章和项目中英互译

上传页「双语内容」可选择「保存草稿并用 DeepSeek 翻译」或勾选「发布时自动翻译」。已有内容从编辑页进入「双语对照与编辑」，也可在管理列表勾选后从底部操作栏批量补译。前台页头的「中 / EN」同时切换界面和正文。访客阅读不会调用模型。详见[配置、格式保护和校对流程](docs/public-language.md)。

### 后台 Markdown 编辑器（Atomic Editor）

后台文章和 Markdown 项目共用 [Atomic Editor](https://github.com/kenforthewin/atomic-editor)（`0.6.2`，MIT）。旧版分段项目也支持此编辑器。它基于 CodeMirror 6，提供 Obsidian 风格的行内即时渲染，原始 Markdown 始终是唯一数据源。编辑器旁或下方的服务端 Markdown + bleach 预览用于核对发布效果。编辑器同步隐藏的 textarea 并派发 `input` 事件以触发上传草稿自动保存。

图片上传方式：

- 直接把 PNG/JPG/JPEG/GIF/WebP 拖入编辑器，或粘贴剪贴板图片，或点击编辑器工具栏的“插入图片”；
- 上传草稿（文章/项目上传预览）中的图片写入该草稿的临时暂存目录 `inline/<uuid>/...`，加入草稿 `assets`，编辑器插入相对路径 Markdown；保存/发布时沿用现有流程迁移到草稿私有媒体或公开媒体；
- 标准后台里编辑已存在的文章/项目时，图片立即写入媒体库：已发布内容走公开 `media/posts|projects/<slug>/inline/...`；未发布草稿走 `drafts/...` 私有存储，发布时由现有草稿媒体迁移逻辑改回公开 URL。

上传接口要求 staff 登录、对应内容类型的修改/新增权限和 CSRF；上传预览接口还会校验草稿归属。只接受图片扩展名且通过 Pillow 校验的文件，大小受 `UPLOAD_MAX_FILE_SIZE`（默认 10MB）限制，前端一次最多处理 20 张。**一次拖入/选择 2 张及以上图片时会自动生成独立的 Gallery 图库块（不再是表格）**：按顺序排成 2 列（2 张、4 张）、3 列（3 张及 5 张以上；6 张即 3×2），超过一行的图片按同样列数换行；单张图片仍是普通 Markdown 图片块。

Atomic 编辑器内的 Gallery 块支持：拖动左上角手柄排序；拖动右下角手柄调整图片跨列宽度（1 列到当前列数，持久化为 `{span=N}`）；图片下方说明文字可直接编辑（写入 Markdown alt）；右上角 `×` 移除；工具栏选择 2/3/4 列；把新图片直接拖到图库上可追加。公开渲染会转换为语义化 `div/span`（不生成 `table`），同样显示为无边框、等宽 16:10、`object-fit: contain` 的 Notion 式网格，并显示 caption；以前保存的纯图片表格仍按 `.image-grid-table` 兼容渲染，混有文字的普通表格不受影响。

图库存储为隐藏注释围栏加普通 Markdown 图片行，例如 `<!-- atomic-gallery:start cols=3 -->`、`<!-- ![说明](url) {span=2} -->`、`<!-- atomic-gallery:end -->`；这样仍复用现有的图片上传、复制/重写、草稿私有媒体与发布迁移流程。编辑器内的缩放是“跨列宽度”，没有任意像素级自由缩放、绝对定位或对齐按钮；如果要有自由画布式排版，需要另做布局模型。

前端源码在 `frontend/atomic-editor/`，构建产物已提交在 `static/admin/atomic-editor/`，运行时不需要 Node。修改前端后重新构建：

```bash
pnpm install --frozen-lockfile
pnpm run build:editor
```

构建需要 Node.js 20+ 和 pnpm；若 JavaScript 加载失败，原 textarea 会保留并继续可用。

### 草稿媒体保密

保存文章或项目草稿时，正文内联图片/视频、`ProjectMedia` 文件与项目封面都存入 `private_media/`（默认与 `MEDIA_ROOT` 同级，可用 `PRIVATE_MEDIA_ROOT` 覆盖），存储名带 `drafts/` 前缀。草稿内容中的媒体 URL 指向受保护的 `/admin/draft-media/...` 视图。访问者需要有效 staff 账号，并具备对应内容类型的 `view`/`change` 权限。匿名用户与普通账号无法读取，这些文件也不会写入公开的 `MEDIA_ROOT`。

发布时会把该草稿的媒体迁移回公开 `MEDIA_ROOT` 路径，并把 Markdown/HTML 中的 URL、项目封面和 `ProjectMedia` 数据库文件名改回 `/media/...`。覆盖以下入口：上传流程的发布按钮、标准后台将草稿改为已发布、`make_published` 批量动作。标准后台新建草稿时上传的媒体/封面，以及给已有草稿新增的媒体也保持私有。已发布内容通过后台编辑页或 `make_unpublished` 撤回为草稿时，其自有媒体会移回私有存储；若某个内联公开文件仍被其他已发布文章引用，则保留公开以避免破坏其他文章。

本次修改前已存在的未发布草稿，可执行一次迁移命令（在后台重新保存该草稿也会触发同样的私有化）：

```bash
python manage.py privatize_draft_media --dry-run
python manage.py privatize_draft_media
```

部署注意：只应把 `MEDIA_ROOT` 映射到 `/media/`；不要把 `private_media/` 配置为公开静态目录。`/admin/draft-media/...` 是预览草稿媒体的唯一受支持方式。
