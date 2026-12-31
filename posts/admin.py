from __future__ import annotations

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, User
from django.contrib.sites.models import Site
from django.db.models import Count, Max, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from taggit.admin import TagAdmin as BaseTagAdmin
from taggit.models import Tag
from unfold.admin import ModelAdmin, StackedInline
from unfold.decorators import display
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from .forms import ProjectMediaModelForm, ProjectModelForm
from .html_import import sanitize_project_html
from .models import Post, Project, ProjectMedia, Series
from .storage import privatize_post_media, publish_post_media
from .translation_jobs import enqueue_many, on_publication
from .translation_provider import is_configured as translation_is_configured
from .translations import translation_status

# ---------------------------------------------------------------------------
# Unregister and re-register with Unfold styling
# ---------------------------------------------------------------------------
try:
    admin.site.unregister(Site)
except admin.sites.NotRegistered:
    pass

admin.site.unregister(User)


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm


admin.site.unregister(Group)


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass


admin.site.unregister(Tag)


@admin.register(Tag)
class TagAdmin(BaseTagAdmin, ModelAdmin):
    list_display = ["name", "slug", "post_count"]
    search_fields = ["name", "slug"]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _post_count=Count("taggit_taggeditem_items", distinct=True),
        )

    @display(description="文章数量")
    def post_count(self, obj):
        return obj._post_count


# ---------------------------------------------------------------------------
# Post Admin actions
# ---------------------------------------------------------------------------
@admin.action(description="发布选中的文章", permissions=["change"])
def make_published(modeladmin, request, queryset):
    count = 0
    for post in queryset:
        post.published = True
        post.save(update_fields=["published", "updated_at"])
        publish_post_media(post)
        on_publication(post, request=request)
        count += 1
    modeladmin.message_user(request, f"成功发布 {count} 篇文章")


@admin.action(description="设为草稿", permissions=["change"])
def make_unpublished(modeladmin, request, queryset):
    count = 0
    for post in queryset:
        post.published = False
        post.save(update_fields=["published", "updated_at"])
        privatize_post_media(post)
        on_publication(post, request=request)
        count += 1
    modeladmin.message_user(request, f"已将 {count} 篇文章设为草稿")


@admin.action(description="用 DeepSeek 补译选中且已发布的内容", permissions=["change"])
def translate_selected(modeladmin, request, queryset):
    if not translation_is_configured():
        modeladmin.message_user(request, "未提交翻译，请先配置 DEEPSEEK_API_KEY。", level=messages.ERROR)
        return
    count, interrupted = enqueue_many(queryset.filter(published=True))
    if interrupted:
        modeladmin.message_user(
            request, f"数据库繁忙，已提交 {count} 项翻译。请稍后重新勾选这批内容补译，排队和翻译中的任务会跳过。",
            level=messages.WARNING,
        )
        return
    modeladmin.message_user(request, f"已提交 {count} 项翻译。已跳过草稿、已有任务和已有最新译文或人工校对的内容。")


# ---------------------------------------------------------------------------
# Series Admin
# ---------------------------------------------------------------------------
class SeriesAdminForm(forms.ModelForm):
    class Meta:
        model = Series
        fields = "__all__"

    class Media:
        js = ()  # paste-upload JS is inlined in the change_form template


@admin.register(Series)
class SeriesAdmin(ModelAdmin):
    form = SeriesAdminForm
    list_display = (
        "display_title",
        "display_post_count",
        "display_order",
        "display_featured",
        "display_updated",
    )
    list_filter = ("is_featured",)
    search_fields = ("title", "slug", "description")
    prepopulated_fields = {"slug": ("title",)}
    ordering = ["order", "-created_at"]
    change_form_template = "admin/posts/series/change_form.html"
    
    fieldsets = (
        ("基本信息", {
            "fields": ("title", "slug", "description"),
            "description": "设置系列的标题、链接别名和简介",
        }),
        ("展示设置", {
            "fields": ("cover_image", "order", "is_featured"),
            "description": "封面图片支持文件选择或剪贴板粘贴上传",
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _post_count=Count(
                "posts",
                filter=Q(posts__published=True),
                distinct=True,
            ),
            _latest_post_date=Max(
                "posts__date",
                filter=Q(posts__published=True),
            ),
        )

    @display(description="系列标题")
    def display_title(self, obj):
        return obj.title
    
    @display(description="文章数量")
    def display_post_count(self, obj):
        return format_html(
            '<span class="text-primary-600 font-semibold">{}</span> 篇',
            obj._post_count,
        )
    
    @display(description="排序")
    def display_order(self, obj):
        return obj.order
    
    @display(description="首页推荐", label={"是": "success", "否": "warning"})
    def display_featured(self, obj):
        return "是" if obj.is_featured else "否"
    
    @display(description="最近更新")
    def display_updated(self, obj):
        latest = obj._latest_post_date
        return latest.strftime("%Y-%m-%d") if latest else "-"


# ---------------------------------------------------------------------------
# Post Admin Form
# ---------------------------------------------------------------------------
class PostAdminForm(forms.ModelForm):
    class Meta:
        model = Post
        fields = "__all__"
        widgets = {
            "content": forms.Textarea(attrs={"rows": 25, "style": "font-family: monospace;"}),
            "description": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].choices = [
            choice for choice in Post.CATEGORY_CHOICES if choice[0] != "projects"
        ]
        self.fields["date"].initial = timezone.now()


# ---------------------------------------------------------------------------
# Post Admin
# ---------------------------------------------------------------------------
class ProjectMediaInline(StackedInline):
    model = ProjectMedia
    form = ProjectMediaModelForm
    extra = 0
    fields = ("file", "width", "height", "file_size", "kind", "section", "title", "group_name", "description", "order")
    readonly_fields = ("width", "height", "file_size")
    verbose_name = "图片 / 视频"
    verbose_name_plural = "05 · 实验图片与视频（尺寸自动识别，按实验组和顺序排版）"

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        if db_field.name == "kind":
            # Unfold omits the blank option. Match the browser's first choice
            # so an untouched extra row (including an older tab) stays empty.
            kwargs.setdefault("initial", ProjectMedia.KIND_IMAGE)
        return super().formfield_for_choice_field(db_field, request, **kwargs)


@admin.register(Post)
class PostAdmin(ModelAdmin):
    form = PostAdminForm
    list_display = (
        "display_title",
        "display_category",
        "display_date",
        "display_status",
        "display_actions",
    )
    list_filter = ("category", "published", "tags", "date")
    list_filter_submit = True
    search_fields = ("title", "description")
    prepopulated_fields = {"slug": ("title",)}
    actions = [make_published, make_unpublished, translate_selected]
    date_hierarchy = "date"
    list_per_page = 20
    readonly_fields = ("content_hash", "created_at", "updated_at", "translation_link")
    translation_fieldset = ("双语内容", {"fields": ("source_language", "auto_translate", "translation_link")})
    
    change_form_template = "admin/posts/post/change_form.html"

    fieldsets = (
        ("基本信息", {
            "fields": ("title", "slug"),
            "description": "直接编辑现有文章；新建或文件导入请使用独立的上传文章流程。",
        }),
        ("文章内容", {
            "fields": ("description", "content"),
            "description": "摘要会显示在文章列表，正文支持 Markdown 与 LaTeX；右侧为与前台一致的实时预览。",
            "classes": ("wide",),
        }),
        ("发布设置", {
            "fields": ("date", "category", "tags", "published"),
            "description": "标签：多个请用英文逗号分隔；单个标签可含空格。",
        }),
        translation_fieldset,
        ("系列设置", {
            "fields": ("series", "series_order"),
            "description": "将文章关联到某个系列，并设置系列内排序。",
            "classes": ("collapse",),
        }),
        ("系统信息", {
            "fields": ("content_hash", "created_at", "updated_at"),
            "classes": ("collapse",),
            "description": "系统自动生成的信息",
        }),
    )

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related("series").defer("content")
        if self.model is Post:
            queryset = queryset.exclude(category="projects")
        return queryset
    
    @display(description="标题")
    def display_title(self, obj):
        return obj.title

    @display(description="翻译与校对")
    def translation_link(self, obj):
        if not obj or not obj.pk:
            return "保存后可翻译"
        return format_html(
            '<a class="text-primary-600 underline" href="{}">{} · 双语对照与编辑 →</a>（使用已保存的原文）',
            reverse("admin_post_translation", args=[obj.pk]), translation_status(obj),
        )
    
    @display(
        description="分类",
        label={
            "Engineering": "info",
            "Research": "warning",
            "Notes": "success",
            "Projects": "info",
        },
    )
    def display_category(self, obj):
        return obj.get_category_display()
    
    @display(description="发布日期")
    def display_date(self, obj):
        return obj.date.strftime("%Y-%m-%d")
    
    @display(description="状态", label={"已发布": "success", "草稿": "warning"})
    def display_status(self, obj):
        return "已发布" if obj.published else "草稿"
    
    @display(description="操作")
    def display_actions(self, obj):
        if not obj.published:
            return "草稿"
        route = "posts:project_detail" if obj.category == "projects" else "posts:post_detail"
        url = reverse(route, args=[obj.slug])
        return format_html(
            '<a href="{}" target="_blank" rel="noopener" class="text-primary-600 dark:text-primary-400 font-medium hover:underline">查看 →</a>', url
        )

    def add_view(self, request, form_url="", extra_context=None):
        from django.shortcuts import redirect
        return redirect("admin_upload")

    def save_model(self, request, obj, form, change):
        if obj.category == "projects" and obj.project_content_mode == "html":
            obj.content = sanitize_project_html(obj.content)
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if obj.published:
            publish_post_media(obj)
        else:
            privatize_post_media(obj)
        on_publication(obj, request=request)


@admin.register(Project)
class ProjectAdmin(PostAdmin):
    form = ProjectModelForm
    inlines = (ProjectMediaInline,)
    readonly_fields = PostAdmin.readonly_fields + ("project_content_mode",)
    list_display = (
        "display_title", "display_project_status", "display_date",
        "display_featured", "display_status", "display_actions",
    )
    list_filter = ("project_status", "project_featured", "published", "tags", "date")
    fieldsets = (
        ("01 · 基本信息", {
            "fields": ("title", "slug", "description", "project_status"),
            "description": "标题、摘要与状态会用于项目卡片和研究式项目页。",
        }),
        ("02 · 技术栈与标签", {"fields": ("project_tech_stack", "tags")}),
        ("03 · GitHub / Paper / Demo", {
            "fields": ("github_url", "paper_url", "demo_url"),
            "description": "仅填写真实 HTTP/HTTPS 资源；没有链接时留空，前台不会显示按钮。",
        }),
        ("04 · 封面", {
            "fields": ("project_cover",),
            "description": "封面可留空。方法图、框架图和实验媒体请在下方独立分组中上传。",
        }),
        ("06 · Overview", {
            "fields": ("content",),
            "description": "问题、目标与项目范围；支持 Markdown 与数学公式。",
            "classes": ("wide",),
        }),
        ("07 · Method", {
            "fields": ("project_method",),
            "description": "方法、模型与实现路径。方法图和框架图会显示在这一节。",
            "classes": ("wide",),
        }),
        ("08 · Experiments & Conclusion", {
            "fields": ("project_experiments", "project_conclusion"),
            "description": "实验说明与结论分开维护；具体媒体按实验组紧邻展示。",
            "classes": ("wide",),
        }),
        ("发布设置", {"fields": ("date", "published", "project_featured")}),
        PostAdmin.translation_fieldset,
        ("系统信息", {
            "fields": ("project_content_mode", "content_hash", "created_at", "updated_at"),
            "classes": ("collapse",),
        }),
    )

    def get_fieldsets(self, request, obj=None):
        if not obj or obj.project_content_mode == "structured":
            return super().get_fieldsets(request, obj)
        html = obj.project_content_mode == "html"
        return [
            ("基本信息", {"fields": ("title", "slug", "description", "project_status")}),
            ("项目链接", {"fields": ("github_url", "demo_url", "paper_url")}),
            ("技术栈与标签", {"fields": ("project_tech_stack", "tags")}),
            ("HTML 项目正文" if html else "Markdown 正文", {
                "fields": ("content",), "classes": ("wide",),
                "description": "HTML 正文会在保存和展示前清理。" if html else "支持 Markdown、图片、代码与数学公式。",
            }),
            ("项目封面（可选）", {"fields": ("project_cover",)}),
            *([] if html else [("系列设置", {"fields": ("series", "series_order"), "classes": ("collapse",)})]),
            ("发布设置", {"fields": ("date", "published", "project_featured")}),
            PostAdmin.translation_fieldset,
            ("系统信息", {
                "fields": ("project_content_mode", "content_hash", "created_at", "updated_at"),
                "classes": ("collapse",),
            }),
        ]

    def get_inlines(self, request, obj):
        # Package media are referenced in the body, outside the legacy gallery.
        if obj is not None and obj.project_content_mode != "structured":
            return ()
        return super().get_inlines(request, obj)

    @display(description="项目状态")
    def display_project_status(self, obj):
        return obj.get_project_status_display()

    @display(description="精选")
    def display_featured(self, obj):
        return "精选" if obj.project_featured else "—"

    def add_view(self, request, form_url="", extra_context=None):
        from django.shortcuts import redirect
        return redirect("admin_project_upload")
