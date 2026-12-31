"""Database-backed translation jobs. Model requests never run in a web request."""
import logging
import threading
import time
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.db import OperationalError, close_old_connections, connections, transaction
from django.utils import timezone

from . import translation_provider
from .models import Post, PostTranslation
from .translations import TranslationDocument, ensure_fingerprint

logger = logging.getLogger(__name__)
PENDING = ("queued", "running")
LEASE = timedelta(minutes=25)


def _sqlite_lock(exc):
    return getattr(exc.__cause__, "sqlite_errorname", "").startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))


def _atomic_write(func):
    """Retry a short database transaction, never the translation request itself."""
    @wraps(func)
    def write(*args, **kwargs):
        started = time.monotonic()
        for delay in (0.025, 0.075, 0.2, 0.4, None):
            try:
                with transaction.atomic():
                    return func(*args, **kwargs)
            except OperationalError as exc:
                # A SQLite reader upgrading to a writer can fail immediately.
                # Retrying needs a fresh transaction, not another savepoint.
                if (
                    delay is None or not _sqlite_lock(exc)
                    or transaction.get_connection().in_atomic_block
                    or time.monotonic() - started > 1
                ):
                    raise
                time.sleep(delay)
    return write


@_atomic_write
def enqueue(post, *, automatic=False, allow_draft=False, source_hash=None, wake=True):
    """Create a single job for the saved revision; never replace human work."""
    current = Post.objects.select_for_update().get(pk=post.pk)
    if not current.published and not allow_draft:
        return False
    if automatic and not (current.auto_translate and current.published):
        return False
    doc = TranslationDocument(current)
    if source_hash is not None and source_hash != doc.source_hash:
        raise ValueError("原文已更新，请刷新后重试。")
    row = current.translations.select_for_update().filter(language=doc.target).first()
    if row:
        if row.is_manual:
            return False
        if row.source_hash == doc.source_hash:
            if row.status == "ready" and row.originals == doc.texts:
                return False
            # Queued jobs have no heartbeat yet, even when a large batch takes hours.
            if row.status == "queued" or (row.status == "running" and row.updated_at > timezone.now() - LEASE):
                return False
            if automatic and row.status == "failed":
                return False
    ensure_fingerprint(current, doc.source_hash)
    post.translation_hash = doc.source_hash
    configured = translation_provider.is_configured()
    PostTranslation.objects.update_or_create(
        post=current, language=doc.target,
        defaults={
            "source_hash": doc.source_hash, "automatic": automatic, "allow_draft": not current.published,
            "status": "queued" if configured else "failed",
            "error": "" if configured else "请先配置 DEEPSEEK_API_KEY，再重试。",
        },
    )
    if configured and wake:
        transaction.on_commit(wake_worker, robust=True)
    return configured


def enqueue_many(posts) -> tuple[int, bool]:
    """Keep per-post transactions short, but don't start a competing writer mid-batch."""
    queued = 0
    try:
        for post in posts:
            try:
                queued += enqueue(post, wake=False)
            except Post.DoesNotExist:
                # Deleted after the admin resolved the selection.
                continue
    except OperationalError as exc:
        if not _sqlite_lock(exc):
            raise
        logger.warning("Translation queue busy after scheduling %s posts", queued)
        return queued, True
    finally:
        if queued:
            transaction.on_commit(wake_worker, robust=True)
    return queued, False


def on_publication(post, *, translate_draft=False, request=None):
    """Keep queue/renderer failures isolated from the surrounding media transaction."""
    try:
        with transaction.atomic():
            if translate_draft:
                enqueue(post, allow_draft=True)
            elif post.published and post.auto_translate:
                enqueue(post, automatic=True)
            else:
                cancelled = {"automatic": True} if post.published else {"allow_draft": False}
                post.translations.filter(status__in=PENDING, **cancelled).update(
                    status="stale", updated_at=timezone.now(),
                )
    except Exception as exc:
        logger.error("Could not schedule translation for post %s (%s)", post.pk, type(exc).__name__)
        if request is not None:
            from django.contrib import messages
            messages.warning(request, "原文已保存，翻译任务提交失败。请在双语对照页重试。")
        return False
    return True


class _Cancelled(Exception):
    pass


def process_one():
    """Claim work with a conditional update, including on SQLite without FOR UPDATE."""
    job = PostTranslation.objects.filter(status="queued").order_by("updated_at", "pk").first()
    if job is None:
        return False
    lease = timezone.now()
    jobs = PostTranslation.objects.filter(pk=job.pk, is_manual=False, source_hash=job.source_hash)
    if not jobs.filter(status="queued", updated_at=job.updated_at).update(status="running", updated_at=lease):
        return True

    def active():
        return jobs.filter(status="running", updated_at=lease)

    def heartbeat():
        nonlocal lease
        now = timezone.now()
        query = active().filter(post__translation_hash=job.source_hash)
        if not job.allow_draft:
            query = query.filter(post__published=True)
        if job.automatic:
            query = query.filter(post__published=True, post__auto_translate=True)
        if not query.update(updated_at=now):
            raise _Cancelled
        lease = now

    @_atomic_write
    def save_result(values):
        current = Post.objects.select_for_update().get(pk=job.post_id)
        if current.translation_fingerprint() != job.source_hash:
            raise _Cancelled
        if not current.published and not job.allow_draft:
            raise _Cancelled
        active().update(updated_at=timezone.now(), **values)

    try:
        heartbeat()
        doc = TranslationDocument(Post.objects.get(pk=job.post_id))
        if doc.source_hash != job.source_hash or doc.target != job.language:
            raise _Cancelled
        translated = translation_provider.translate_texts(
            doc.texts, doc.source, doc.target, before_batch=heartbeat,
        )
        save_result(doc.values(translated, manual=False))
    except (_Cancelled, Post.DoesNotExist):
        active().update(status="stale", updated_at=timezone.now())
    except Exception as exc:
        if isinstance(exc, translation_provider.TranslationError):
            error = str(exc)
        elif isinstance(exc, ValueError):
            error = "译文格式检查未通过，已保留原文。请重试或手动翻译。"
        else:
            logger.error("Translation job %s failed (%s)", job.pk, type(exc).__name__)
            error = "翻译未完成，请重试或检查服务配置。"
        active().update(status="failed", error=error, updated_at=timezone.now())
    return True


def drain():
    # A killed worker must not leave an unbounded spinner or silently repeat paid calls.
    PostTranslation.objects.filter(status="running", updated_at__lt=timezone.now() - LEASE).update(
        status="failed", error="翻译任务已中断，请重试。", updated_at=timezone.now(),
    )
    while process_one():
        close_old_connections()


_lock = threading.Lock()
_thread = None
_pending = False


def _run():
    global _pending, _thread
    try:
        while True:
            with _lock:
                if not _pending:
                    _thread = None
                    return
                _pending = False
            try:
                drain()
            except Exception as exc:
                logger.error("Could not drain translation queue (%s)", type(exc).__name__)
    finally:
        connections.close_all()


def wake_worker():
    """At most one short-lived consumer per web process, or use a dedicated worker."""
    global _thread, _pending
    if not settings.TRANSLATION_BACKGROUND_THREAD:
        return
    with _lock:
        _pending = True
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_run, name="post-translations", daemon=True)
            _thread.start()
