# 前台中英文切换

页头的「中文 / EN」按钮通过 Django `set_language` POST 接口切换界面和正文语言，保留当前路径和查询参数，并清除单篇详情的语言选择。语言 Cookie 仅用于 `/techblog/`，有效期一年。没有选择时默认英文。后台仍使用中文。

## 阅读和分享

前台只有页头的「中 / EN」一个切换按钮。通过带 `?lang=en` 或 `?lang=zh-hans` 的分享链接打开页面时，导航和正文同时使用指定语言，不更改读者的全站偏好。没有可用译文时显示原文和提示。首页、分类、标签、系列和搜索列表采用全站语言。搜索还会匹配已公开的译文标题与摘要。原文和译文共用一条内容记录、标签、媒体、评论路径和发布日期。

## 后台操作

1. 上传文章、Markdown 项目或 HTML ZIP 时，在「双语内容」中选择原文语言。默认根据标题和正文自动判断中英文。混合语言、短文或大量专有名词可能影响识别，可以手动指定。
2. 想先校对时，点击「保存草稿并用 DeepSeek 翻译」。普通「保存草稿」不会发送翻译请求。想先发布原文时，勾选「发布时自动翻译」后发布。该选项默认关闭，只对当前内容生效，译文通过检查后会随原文公开。
3. 已保存的文章和项目进入「双语内容 → 双语对照与编辑」。可查看进度、停止任务、重试失败的翻译、直接填写译文、预览排版和保存人工译文。停止任务会阻止后续批次和结果写入，已发出的请求可能仍产生费用。已发布项目的人工译文保存即公开。
4. 批量补译时，先在「文章管理」或「项目管理」中勾选记录，再从页面底部的操作栏选择「用 DeepSeek 补译选中且已发布的内容」。后台会显示本次提交的任务数。若提示数据库繁忙，已提交的任务仍会继续，稍后可重新勾选原批次。原文未变时，排队中、正在翻译和已有最新译文的内容会跳过。草稿和人工校对版始终跳过。重试失败的任务可能再次产生 API 费用。

原文标题、摘要、正文、旧版分段项目的素材文字等变化会使旧译文失效。只修改 GitHub 等项目链接或发布日期不会触发重译。人工校对版保留供对照，自动任务不能覆盖它。修改原文后请再次校对并保存。翻译失败或进行中均可正常访问已发布的原文。

## 格式和数据

服务端先按原有流程渲染 Markdown 或清理 HTML，只把正文的可翻译文字、可读属性、标题、摘要和旧版素材说明分批发给模型。代码、公式、标签、媒体文件及链接地址由原文提供。返回结果按片段编号校验后写入 `PostTranslation`。显示时重新使用原文的 HTML 结构，转义译文并按位置回填，目录沿用原锚点。图片中的文字不会改动。翻译会改变文字长度，浏览器可能重新换行。

## 配置与运行

- 部署时执行 `python manage.py migrate` 和 `python manage.py collectstatic --noinput`，然后重启站点。迁移 0015 不会批量翻译已有内容。
- 复用摘要和标签功能的 `DEEPSEEK_API_KEY`、`DEEPSEEK_API_BASE` 和 `DEEPSEEK_MODEL`。没有密钥仍可手动编辑译文。请仅将允许发送给该服务的内容用于 AI 翻译。`TRANSLATION_TIMEOUT` 默认每批 60 秒。单批临时错误会重试一次。
- 任务保存在数据库。批量补译按条提交，默认在本批提交结束后唤醒一次后台线程。读者访问页面不会触发付费请求。若站点进程被回收，可以执行 `python manage.py process_translations` 处理排队任务。排队期间可以停止翻译。只有开始执行后超过 25 分钟没有心跳的任务才会标记为中断，可在后台重试。
- 需要独立进程时，将 Web 服务环境的 `TRANSLATION_BACKGROUND_THREAD=False`，用进程管理器长期运行 `python manage.py process_translations --watch`。两者要使用相同数据库和模型配置。

## 界面翻译和验证

模板使用 Django `translate` / `blocktranslate`，日期与数量单位使用 `public_i18n` 模板库。中文文案维护在 `locale/zh_Hans/LC_MESSAGES/django.po`，对应的 `django.mo` 一并纳入版本控制，部署无需现场编译。

更新 `.po` 后，在已安装 GNU gettext 的环境运行 `python manage.py compilemessages -l zh_Hans` 并重启服务。分类说明、空状态参数、数量单位和 JavaScript 标签含动态消息，更新文案时也要同步维护字典，不能仅依赖模板自动提取。

执行 `python manage.py test posts.test_public_language posts.test_public_translation posts.test_translation_segments posts.test_translation_provider posts.test_translation_workflows` 验证中英文切换、排版、校对权限、失败恢复和草稿保护。测试使用模拟模型响应。

中文使用本地 Noto Sans SC 可变字体，许可证和原始字体校验值见 `static/fonts/noto-sans-sc/`。界面子集包含翻译和公开页面中的固定文字，包括日期、阅读时间和 404 提示。其余常用汉字和标点单独按需加载，未覆盖的字符使用系统后备字体。

更新中文界面文案后，使用与 `SOURCE.txt` 中 SHA-256 一致的原版可变字体运行 `python scripts/build_chinese_font.py path/to/NotoSansSC-variable.ttf`。将两份 WOFF2 与 `static/css/chinese-font.css` 一起提交，部署时沿用现有的 `collectstatic`。本次字库使用 fonttools 4.69.1 和 brotli 1.2.1 构建，运行站点无需安装它们。

文章和项目详情根据净化后的正文决定是否加载 KaTeX。修改 `static/js/article.js` 的公式分隔符时，同步检查 `posts/utils.py` 中的 `needs_katex`。后台允许在编辑过程中随时新增公式，始终保留预览所需的 KaTeX 资源。
