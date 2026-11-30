"""章节生成的断点保存、断点续写与篇幅补足。

实测依据（issue #295 后续，2026-11-15）：

- 原实现只在流结束后一次性落库，进程/请求一断就零产出——一次真实故障里同一章
  生成了四次，界面端一条都没拿到（另一半原因见任务轮询的 401 死循环）。
- 低/中思考档下模型会提前收尾：3,000 字目标实测出现过 2,252 字且
  ``finish_reason == "stop"``，所以"字数下限"只是提示词指令，不是保证。

本模块只提供纯函数与一个写入器，不调用模型、不依赖 request 上下文：

1. ``ChapterCheckpointer``：流式过程中按字数/时间阈值把草稿写进章节，``status``
   置为 ``writing``，中断后已写内容不丢；
2. ``should_resume`` / ``build_continuation_block``：下次生成时若发现 ``writing``
   状态且有足量草稿，从断点继续而不是从头重写；
3. ``needs_top_up``：正文正常收尾但低于下限时，调用方补写一轮。

``status`` 用既有的 ``draft | writing | completed`` 三态，不新增列、不改 schema。
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Optional

from sqlalchemy import inspect as sa_inspect, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstanceState
from sqlalchemy.orm.attributes import set_committed_value

from app.models.chapter import Chapter

logger = logging.getLogger(__name__)

# 字数引导区间：目标字数 ± 15%（提示词与近因尾注共用这一个口径）
LENGTH_GUIDANCE_RATIO = 0.15
# 补写硬底线的相对比例：必须低于引导下限（0.85），留出缓冲带，
# 否则模型按 ±15% 正常收尾（如 target=2000 写到 1700）也会被 needs_top_up 强行补写。
LENGTH_FLOOR_RATIO = 0.80
# 软提倡兜底阈值：只把明显短于 2500 字的正常收尾视作异常残章
SOFT_TOP_UP_FLOOR_CAP = 2500
# 低于这个长度不当作"可续写的草稿"：可能是失败的空壳，重写比接续更安全
MIN_RESUMABLE_CHARS = 300
# 断点写入节奏：写完这么多字，或距上次写入超过这么久且新增了不少于 200 字
CHECKPOINT_MIN_CHARS = 1200
CHECKPOINT_MIN_SECONDS = 5.0
CHECKPOINT_MIN_CHARS_ON_TIME = 200
# 写入失败（如瞬时 database is locked）后的冷却退避，避免每个流式 chunk 都撞满锁超时
CHECKPOINT_FAILURE_COOLDOWN_SECONDS = 30.0
CHECKPOINT_FAILURE_MAX_COOLDOWN_SECONDS = 120.0
# 接续/补写时带上文末尾多少字，避免模型接错语气
CONTINUATION_TAIL_CHARS = 1200


def length_floor_for(target_chars: Optional[int]) -> int:
    """目标字数对应的下限；无法解析或非正数时返回 0（表示不设下限）。"""
    try:
        target = int(target_chars or 0)
    except (TypeError, ValueError):
        return 0
    if target <= 0:
        return 0
    return max(500, int(target * LENGTH_FLOOR_RATIO))


def length_guidance_range(target_chars: Optional[int]) -> Optional[tuple[int, int]]:
    """目标字数对应的引导区间 ``[low, high]`` = ``target ± 15%``。

    提示词模板、近因尾注与断流续写上限共用这一个来源，避免各处再写字面量。
    按百位向上取整便于阅读（3000 → 2600–3500、2000 → 1700–2300）；
    小于 1000 的目标按精确值保护，不向上取整到百位。
    下限还会被 ``length_floor_for`` 抬起：引导区间不许低于补写硬底线，
    否则模型按要求写到下限反而会被 ``needs_top_up`` 强行补写（target≈500 时真实存在）。
    """
    try:
        target = int(target_chars or 0)
    except (TypeError, ValueError):
        return None
    if target <= 0:
        return None
    low = target * (1 - LENGTH_GUIDANCE_RATIO)
    high = target * (1 + LENGTH_GUIDANCE_RATIO)
    if target < 1000:
        low = max(100, int(low), length_floor_for(target))
        return (low, max(low + 1, int(high)))
    low = int(math.ceil(low / 100.0) * 100)
    high = int(math.ceil(high / 100.0) * 100)
    low = max(low, length_floor_for(target))
    return (max(100, low), max(low + 100, high))


def should_resume(status: Optional[str], content: Optional[str]) -> bool:
    """该章节是否是"上一次生成被打断"留下的草稿。"""
    return status == "writing" and len(content or "") >= MIN_RESUMABLE_CHARS


def needs_top_up(
    content_chars: int,
    target_chars: Optional[int],
    finish_reason: Optional[str],
) -> bool:
    """正文是否需要在收尾后补写一轮。

    只处理"模型自己写完了但异常偏短"这一种情况（``finish_reason == "stop"``）；
    预算耗尽（``length``）与近乎空产出交给截断判定，不走补写。
    若正文已达到 ``SOFT_TOP_UP_FLOOR_CAP``（2500 字），视为自然成章，不再强追更高目标字数凑字。
    """
    floor = length_floor_for(target_chars)
    if finish_reason != "stop" or floor <= 0:
        return False
    if content_chars < MIN_RESUMABLE_CHARS:
        return False
    effective_floor = min(SOFT_TOP_UP_FLOOR_CAP, floor)
    return content_chars < effective_floor


def build_resume_plan(
    status: Optional[str],
    content: Optional[str],
    target_chars: Optional[int],
    language: Optional[str] = "zh",
) -> tuple[str, str]:
    """返回 ``(提示词块, 生成初值)``；不续写时两者都是空串。

    两个返回值必须同源：判定一次、用一次，避免"注入了续写块但初值仍为空"
    （模型会把已有正文再写一遍）或反之。
    """
    if not should_resume(status, content):
        return "", ""
    text = content or ""
    return (
        build_continuation_block(text, target_chars, language, reason="resume"),
        text,
    )


def restore_before_top_up(content: str, snapshot_len: int) -> str:
    """补写失败时把正文截回补写前的长度。

    补写是逐块 append 的：中途失败时 ``content`` 里已经混进了半截续写，直接落库
    会在章尾留下断句垃圾。调用方必须先记下快照长度。
    """
    text = content or ""
    return text if snapshot_len <= 0 else text[:snapshot_len]


def _tail(text: Optional[str], limit: int = CONTINUATION_TAIL_CHARS) -> str:
    text = text or ""
    return text[-limit:] if len(text) > limit else text


def _is_en(language: Optional[str]) -> bool:
    return (language or "").strip().lower().startswith("en")


def build_continuation_block(
    existing: Optional[str],
    target_chars: Optional[int],
    language: Optional[str] = "zh",
    *,
    reason: str = "top_up",
) -> str:
    """拼出"接续已有正文"的提示词尾块。

    ``reason="resume"`` 用于中断后继续，``reason="top_up"`` 用于异常短章补足（上限受软提倡约束）。
    """
    existing = existing or ""
    floor = length_floor_for(target_chars)
    effective_floor = floor if reason == "resume" else min(SOFT_TOP_UP_FLOOR_CAP, floor)
    remaining = max(0, effective_floor - len(existing))
    guidance = length_guidance_range(target_chars)
    tail = _tail(existing)
    resumed = reason == "resume"
    if _is_en(language):
        header = (
            "【Resume the interrupted draft】This chapter was interrupted last time. "
            if resumed
            else "【Continue the chapter】The text below is the current ending of this chapter. "
        )
        ceiling_note = (
            f"Keep the whole chapter within {guidance[1]} characters; stop once the ending lands."
            if resumed and guidance
            else ""
        )
        closing = (
            f"Write at least {remaining} more characters to finish the chapter."
            if remaining > 0
            else "The draft already reaches the target length; close the chapter now."
        )
        return (
            f"\n\n{header}"
            "Continue from the last character; do not restate, rewrite or summarise what is above.\n"
            f"--- existing text ---\n{tail}\n--- end ---\n"
            f"{closing}"
            + (f"\n{ceiling_note}" if ceiling_note else "")
        )
    header = (
        "【续写中断的草稿】本章上次生成被中断，下面是已经写好的结尾原文。"
        if resumed
        else "【接续本章】下面这段话是本章目前的结尾原文。"
    )
    ceiling_note = (
        f"全章总篇幅控制在 {guidance[1]} 字以内，收束到位就停笔。"
        if resumed and guidance
        else ""
    )
    closing = (
        f"至少再写 {remaining} 字把本章写完。"
        if remaining > 0
        else "草稿已达到目标篇幅，请直接收束本章，不要新增支线。"
    )
    return (
        f"\n\n{header}\n"
        "请从最后一个字之后接着写，禁止复述、改写或总结前文，也不要重开场景。\n"
        f"--- 已有正文 ---\n{tail}\n--- 已有正文结束 ---\n"
        f"{closing}"
        + (f"\n{ceiling_note}" if ceiling_note else "")
    )


def top_up_max_tokens(content_chars: int, target_chars: Optional[int], ceiling: int) -> int:
    """补写轮次的输出预算：按还差多少字给，且不超过本轮计算的窗口上限。"""
    floor = min(SOFT_TOP_UP_FLOOR_CAP, length_floor_for(target_chars))
    remaining = max(0, floor - int(content_chars or 0))
    wanted = remaining * 2 + 800
    return max(800, min(wanted, int(ceiling or wanted)))


class ChapterCheckpointer:
    """把生成中的正文按节奏写进章节行，供中断后继续。

    **用独立短会话按主键写入**，不复用调用方 session：断点写入随时可能失败
    （``database is locked`` 是真实故障），而 SQLAlchemy 的 ``rollback()`` 会过期
    session 里全部 ORM 对象，之后调用方任何属性访问都会抛 ``MissingGreenlet``，
    一次瞬时锁冲突就会把整次生成打死 —— 那正好违背断点保存的目的。

    只写 ``content`` / ``status``，**不动 ``word_count``**：落库阶段用它作为
    "生成前字数"修正项目总字数，断点改写它会让增量算成 0。
    """

    def __init__(
        self,
        db: Any,
        chapter: Any,
        *,
        min_chars: int = CHECKPOINT_MIN_CHARS,
        min_seconds: float = CHECKPOINT_MIN_SECONDS,
        failure_cooldown: float = CHECKPOINT_FAILURE_COOLDOWN_SECONDS,
        clock=time.monotonic,
    ) -> None:
        self.db = db
        self.chapter = chapter
        # 先把主键取出来：之后不再触碰调用方 session 的 ORM 对象
        self.chapter_id = getattr(chapter, "id", None)
        self.min_chars = min_chars
        self.min_seconds = min_seconds
        self.failure_cooldown = max(0.0, float(failure_cooldown))
        self._clock = clock
        self._last_chars = 0
        self._last_at = clock()
        self._consecutive_failures = 0
        self._cooldown_until = 0.0
        self.writes = 0
        # 已有成稿（completed）的章节不能被断点覆盖：重生成失败时用户要能拿回原文
        self.enabled = bool(self.chapter_id) and getattr(chapter, "status", None) != "completed"
        self._session_factory = self._make_factory(db)

    @staticmethod
    def _make_factory(db: Any):
        try:
            bind = getattr(db, "bind", None) or db.get_bind()
        except Exception:  # pragma: no cover - 拿不到 bind 时退化为不保存
            return None
        if bind is None:
            return None
        return async_sessionmaker(bind, class_=AsyncSession, expire_on_commit=False)

    def _due(self, content_chars: int) -> bool:
        grown = content_chars - self._last_chars
        if grown >= self.min_chars:
            return True
        return (
            grown >= CHECKPOINT_MIN_CHARS_ON_TIME
            and (self._clock() - self._last_at) >= self.min_seconds
        )

    def _sync_chapter_snapshot(self, text: str) -> None:
        """同步内存中 chapter 的展示字段，同时绝不把外部 session 的 ORM 对象标脏。

        若直接 ``self.chapter.content = text``，调用方 session 在后续执行任意
        ``SELECT`` 时都会因 ``autoflush=True`` 刷出一条未提交的 ``UPDATE chapters``，
        并在流式生成期间长期占住 SQLite 写锁，与独立断点会话互相锁死。
        """
        if self.chapter is None:
            return
        try:
            state = sa_inspect(self.chapter, raiseerr=False)
            if isinstance(state, InstanceState):
                set_committed_value(self.chapter, "content", text)
                set_committed_value(self.chapter, "status", "writing")
                return
            self.chapter.content = text
            self.chapter.status = "writing"
        except Exception:  # pragma: no cover - 对象已分离或只读替身时忽略
            pass

    async def _write(self, text: str) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(Chapter)
                .where(Chapter.id == self.chapter_id)
                .values(content=text, status="writing")
            )
            await session.commit()

    async def maybe_checkpoint(self, content: str, *, force: bool = False) -> bool:
        """到点就落一次草稿；任何失败只记日志并退避，绝不打断生成。"""
        text = content or ""
        if not text or not self.enabled or self._session_factory is None:
            return False
        now = self._clock()
        if not force and (now < self._cooldown_until or not self._due(len(text))):
            return False
        try:
            await self._write(text)
        except Exception as exc:  # noqa: BLE001 - 断点保存失败必须降级为"不保存"
            self._consecutive_failures += 1
            if self.failure_cooldown <= 0:
                delay = 0.0
            else:
                exponent = min(self._consecutive_failures - 1, 16)
                delay = min(
                    self.failure_cooldown * (2 ** exponent),
                    CHECKPOINT_FAILURE_MAX_COOLDOWN_SECONDS,
                )
            self._cooldown_until = self._clock() + delay
            logger.warning(
                "断点保存失败（已继续生成，不影响正文，%.0fs 后重试）: chapter=%s, chars=%s, %s: %s",
                delay,
                self.chapter_id,
                len(text),
                type(exc).__name__,
                exc,
            )
            return False
        self._consecutive_failures = 0
        self._cooldown_until = 0.0
        self._sync_chapter_snapshot(text)
        self._last_chars = len(text)
        self._last_at = self._clock()
        self.writes += 1
        logger.info(
            "💾 断点已保存: chapter=%s, chars=%s, 第 %s 次",
            self.chapter_id,
            len(text),
            self.writes,
        )
        return True
