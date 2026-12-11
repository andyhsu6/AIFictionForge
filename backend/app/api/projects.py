"""项目管理API"""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete, or_
import asyncio
import httpx
from typing import List, Literal, Optional
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from app.database import get_db
from app.core.errors import ApiError, DYNAMIC_DETAIL_CODE
from app.core.db_write_lock import db_write_lock
from app.models.project import Project
from app.models.character import Character
from app.models.outline import Outline
from app.models.chapter import Chapter
from app.models.generation_history import GenerationHistory
from app.models.relationship import CharacterRelationship, Organization, OrganizationMember
from app.models.memory import StoryMemory, PlotAnalysis
from app.models.foreshadow import Foreshadow
from app.models.career import Career, CharacterCareer
from app.models.analysis_task import AnalysisTask
from app.models.batch_generation_task import BatchGenerationTask
from app.models.background_task import BackgroundTask
from app.services.cascade_cleanup import (
    delete_organization_children,
    delete_project_children,
    delete_project_relationship_types,
    delete_relationship_links,
)
from app.schemas.project import (
    ProjectCreate,
    ProjectUpdate,
    ProjectResponse,
    ProjectListResponse
)
from app.schemas.character import (
    CharacterProfileRefreshRequest,
    CharacterProfileRefreshPreviewRequest,
    CharacterProfileRefreshApplyRequest,
    CharacterProfileMergeFieldRequest,
    CharacterProfileMergeFieldResponse,
)
from app.schemas.import_export import (
    ExportOptions,
    ImportValidationResult,
    ImportResult
)
from app.services.import_export_service import ImportExportService
from app.services.memory_service import memory_service
from app.services.style_anchors import (
    ANCHOR_MIN_CHARS,
    MAX_ANCHOR_CHARS,
    MIN_ANCHOR_COUNT,
    MAX_ANCHOR_COUNT,
)
from app.services.profile_facts import ORG_EXCLUDED_FIELDS
from app.services.character_profile_sync_service import (
    character_profile_sync_service,
    ProfileDiffCollector,
)
from app.services.background_task_service import background_task_service
from app.api.common import verify_project_access
from app.logger import get_logger
from app.utils.data_consistency import (
    run_full_data_consistency_check,
    fix_missing_organization_records,
    fix_organization_member_counts
)

logger = get_logger(__name__)
router = APIRouter(prefix="/projects", tags=["项目管理"])


@router.post("", response_model=ProjectResponse, summary="创建项目")
async def create_project(
    project: ProjectCreate,
    db: AsyncSession = Depends(get_db),
    request: Request = None
):
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试创建项目")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"创建新项目: {project.title}, user_id={user_id}")
        
        # 创建项目时自动设置user_id
        project_data = project.model_dump()
        project_data['user_id'] = user_id
        db_project = Project(**project_data)
        
        db.add(db_project)
        await db.commit()
        await db.refresh(db_project)
        logger.info(f"项目创建成功: project_id={db_project.id}, user_id={user_id}")
        
        return db_project
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"创建项目失败: {str(e)}", exc_info=True)
        raise


@router.get("", response_model=ProjectListResponse, summary="获取项目列表")
async def get_projects(
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    request: Request = None
):
    """获取当前用户的项目列表"""
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试获取项目列表")
            raise ApiError(code="auth.unauthorized")
        
        logger.debug(f"获取项目列表: user_id={user_id}, skip={skip}, limit={limit}")
        
        # 只查询当前用户的项目
        count_result = await db.execute(
            select(func.count(Project.id)).where(Project.user_id == user_id)
        )
        total = count_result.scalar_one()
        
        result = await db.execute(
            select(Project)
            .where(Project.user_id == user_id)
            .order_by(Project.updated_at.desc())
            .offset(skip)
            .limit(limit)
        )
        projects = result.scalars().all()
        logger.info(f"获取项目列表成功: user_id={user_id}, 共{total}个项目")
        
        return ProjectListResponse(total=total, items=projects)
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"获取项目列表失败: {str(e)}", exc_info=True)
        raise


@router.get("/{project_id}", response_model=ProjectResponse, summary="获取项目详情")
async def get_project(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    request: Request = None
):
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试获取项目详情")
            raise ApiError(code="auth.unauthorized")
        
        logger.debug(f"获取项目详情: project_id={project_id}, user_id={user_id}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        logger.info(f"获取项目详情成功: {project.title}")
        return project
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"获取项目详情失败: {str(e)}", exc_info=True)
        raise


def _clamp_style_anchor_settings(update_data: dict) -> None:
    """把项目级锚点预算/条数夹到契约允许区间（issue #254 P1）。"""
    chars = update_data.get("style_anchor_chars")
    if chars is not None:
        update_data["style_anchor_chars"] = max(
            ANCHOR_MIN_CHARS, min(int(chars), MAX_ANCHOR_CHARS)
        )
    count = update_data.get("style_anchor_count")
    if count is not None:
        update_data["style_anchor_count"] = max(
            MIN_ANCHOR_COUNT, min(int(count), MAX_ANCHOR_COUNT)
        )


@router.put("/{project_id}", response_model=ProjectResponse, summary="更新项目")
async def update_project(
    project_id: str,
    project_update: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
    request: Request = None
):
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试更新项目")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"更新项目: project_id={project_id}, user_id={user_id}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        update_data = project_update.model_dump(exclude_unset=True)
        logger.debug(f"更新字段: {list(update_data.keys())}")
        _clamp_style_anchor_settings(update_data)
        for field, value in update_data.items():
            setattr(project, field, value)
        
        await db.commit()
        await db.refresh(project)
        logger.info(f"项目更新成功: {project.title}")
        return project
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"更新项目失败: {str(e)}", exc_info=True)
        raise


@router.delete("/{project_id}", summary="删除项目")
async def delete_project(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试删除项目")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"删除项目: project_id={project_id}, user_id={user_id}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        project_title = project.title
        
        # 删除向量数据库中的记忆（user_id已在上面获取）
        if user_id:
            try:
                await memory_service.delete_project_memories(user_id, project_id)
                logger.info(f"✅ 向量数据库清理成功")
            except Exception as e:
                logger.warning(f"⚠️ 向量数据库清理失败（继续删除其他数据）: {str(e)}")
        else:
            logger.warning(f"⚠️ 未找到用户ID，跳过向量数据库清理")
        
        # === 删除所有关联数据（SQLite默认不启用外键约束，需要显式删除）===
        
        # 本项目角色 id：关系/组织清理需要按角色 id 兜底，覆盖接口层未校验
        # 同项目归属而产生的跨项目行
        characters_query = await db.execute(
            select(Character.id).where(Character.project_id == project_id)
        )
        character_ids = [row[0] for row in characters_query.fetchall()]
        
        # 0. 项目维度子行：默认风格、分析/记忆/再生成任务、关系类型关联
        #    （外键 CASCADE 在 SQLite 上不生效，必须在删除父行前显式清理）
        project_cleanup = await delete_project_children(db, project_id)
        logger.debug(f"项目维度子行清理: {project_cleanup}")
        
        # 1. 删除角色关系：项目维度，外加以本项目角色为端点的跨项目关系
        #    （镜像 delete_character；跨项目关系的 project_id 属于其它项目，
        #      但两端角色即将被删除，不清理会留下悬空行）
        if character_ids:
            cross_relationship_ids = (
                await db.execute(
                    select(CharacterRelationship.id).where(
                        or_(
                            CharacterRelationship.character_from_id.in_(character_ids),
                            CharacterRelationship.character_to_id.in_(character_ids),
                        )
                    )
                )
            ).scalars().all()
            await delete_relationship_links(db, cross_relationship_ids)
            if cross_relationship_ids:
                await db.execute(
                    delete(CharacterRelationship).where(
                        CharacterRelationship.id.in_(cross_relationship_ids)
                    )
                )
        relationships_result = await db.execute(
            delete(CharacterRelationship).where(CharacterRelationship.project_id == project_id)
        )
        logger.debug(f"删除角色关系数: {relationships_result.rowcount}")

        # 1.5 删除项目级关系类型定义（系统预置 project_id IS NULL 保留；
        #     必须在角色关系及其类型关联行删除之后执行，顺序是唯一保护）
        relationship_types_result = await delete_project_relationship_types(db, project_id)
        logger.debug(f"删除项目级关系类型数: {relationship_types_result}")

        # 2. 删除组织成员和组织
        #    （本项目所有组织一并删除；共享助手先按 organization_id 删除成员，
        #      并把幸存跨项目子组织的 parent_org_id 置空 —— SET NULL 语义；
        #      再按本项目角色 id 删除其在其它项目组织中的成员关系，镜像
        #      delete_character。CASCADE / SET NULL 在 SQLite 上都不生效）
        orgs_result = await db.execute(
            select(Organization.id).where(Organization.project_id == project_id)
        )
        org_ids = [row[0] for row in orgs_result.fetchall()]
        org_cleanup = await delete_organization_children(db, org_ids)
        logger.debug(f"项目组织子行清理: {org_cleanup}")
        if character_ids:
            memberships_result = await db.execute(
                delete(OrganizationMember).where(
                    OrganizationMember.character_id.in_(character_ids)
                )
            )
            logger.debug(f"删除跨项目组织成员数: {memberships_result.rowcount}")
        
        organizations_result = await db.execute(
            delete(Organization).where(Organization.project_id == project_id)
        )
        logger.debug(f"删除组织数: {organizations_result.rowcount}")
        
        # 3. 删除生成历史
        history_result = await db.execute(
            delete(GenerationHistory).where(GenerationHistory.project_id == project_id)
        )
        logger.debug(f"删除生成历史数: {history_result.rowcount}")
        
        # 4. 删除分析任务
        analysis_tasks_result = await db.execute(
            delete(AnalysisTask).where(AnalysisTask.project_id == project_id)
        )
        logger.debug(f"删除分析任务数: {analysis_tasks_result.rowcount}")
        
        # 5. 删除批量生成任务
        batch_tasks_result = await db.execute(
            delete(BatchGenerationTask).where(BatchGenerationTask.project_id == project_id)
        )
        logger.debug(f"删除批量生成任务数: {batch_tasks_result.rowcount}")
        
        # 6. 删除角色职业关联（character_ids 已在清理开始时获取）
        if character_ids:
            character_careers_result = await db.execute(
                delete(CharacterCareer).where(CharacterCareer.character_id.in_(character_ids))
            )
            logger.debug(f"删除角色职业关联数: {character_careers_result.rowcount}")
        
        # 7. 删除职业体系
        careers_result = await db.execute(
            delete(Career).where(Career.project_id == project_id)
        )
        logger.debug(f"删除职业体系数: {careers_result.rowcount}")
        
        # 8. 删除故事记忆
        story_memories_result = await db.execute(
            delete(StoryMemory).where(StoryMemory.project_id == project_id)
        )
        logger.debug(f"删除故事记忆数: {story_memories_result.rowcount}")
        
        # 9. 删除章节（子行已由 delete_project_children 显式清理，CASCADE 不会生效）
        chapters_result = await db.execute(
            delete(Chapter).where(Chapter.project_id == project_id)
        )
        logger.debug(f"删除章节数: {chapters_result.rowcount}")
        
        # 10. 删除大纲
        outlines_result = await db.execute(
            delete(Outline).where(Outline.project_id == project_id)
        )
        logger.debug(f"删除大纲数: {outlines_result.rowcount}")
        
        # 11. 删除角色
        characters_result = await db.execute(
            delete(Character).where(Character.project_id == project_id)
        )
        logger.debug(f"删除角色数: {characters_result.rowcount}")
        
        # 12. 删除伏笔
        foreshadows_result = await db.execute(
            delete(Foreshadow).where(Foreshadow.project_id == project_id)
        )
        logger.debug(f"删除伏笔数: {foreshadows_result.rowcount}")
        
        # 最后删除项目本身
        await db.delete(project)
        await db.commit()
        
        logger.info(f"项目删除成功: {project_title}")
        return {"message": "项目及所有关联数据（包括向量数据库）删除成功"}
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"删除项目失败: {str(e)}", exc_info=True)
        raise


@router.get("/{project_id}/export", summary="导出项目章节为TXT")
async def export_project_chapters(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    request: Request = None
):
    """
    导出项目的所有章节内容为TXT文本文件
    按章节顺序组织，使用便于再次拆书导入的纯章节格式
    """
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试导出项目")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"开始导出项目: project_id={project_id}, user_id={user_id}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        chapters_result = await db.execute(
            select(Chapter)
            .where(Chapter.project_id == project_id)
            .order_by(Chapter.chapter_number)
        )
        chapters = chapters_result.scalars().all()
        
        if not chapters:
            logger.warning(f"项目没有章节: {project_id}")
            raise ApiError(code="not_found.project_chapters", detail="项目没有任何章节")
        
        txt_content = []
        
        for idx, chapter in enumerate(chapters):
            chapter_title = (chapter.title or "").strip() or f"未命名章节{chapter.chapter_number}"
            raw_content = (chapter.content or "").strip()
            if raw_content:
                formatted_lines = []
                for line in raw_content.splitlines():
                    stripped_line = line.strip()
                    if stripped_line:
                        formatted_lines.append(f"　　{stripped_line}")
                    else:
                        formatted_lines.append("")
                chapter_content = "\n".join(formatted_lines)
            else:
                chapter_content = "　　（本章暂无内容）"
            
            # 使用拆书强匹配可稳定识别的章节标题格式：第X章 标题
            txt_content.append(f"第{chapter.chapter_number}章 {chapter_title}")
            txt_content.append(chapter_content)
            
            # 章节之间只保留一个空行，避免装饰性分割线干扰拆书识别
            if idx < len(chapters) - 1:
                txt_content.append("")
        
        final_content = "\n".join(txt_content)
        
        safe_title = "".join(c for c in (project.title or "未命名项目") if c.isalnum() or c in (' ', '-', '_', '，', '。', '、'))
        filename = f"{safe_title}.txt"
        
        from urllib.parse import quote
        encoded_filename = quote(filename)
        
        logger.info(f"导出成功: {filename}, 共{len(chapters)}章, {len(final_content)}字符")
        
        return Response(
            content=final_content.encode('utf-8'),
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
                "Content-Type": "text/plain; charset=utf-8"
            }
        )
        
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"导出项目失败: {str(e)}", exc_info=True)
        detail = f"导出失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)


@router.post("/{project_id}/check-consistency", summary="检查数据一致性")
async def check_project_consistency(
    project_id: str,
    request: Request,
    auto_fix: bool = True,
    db: AsyncSession = Depends(get_db)
):
    """
    检查并修复项目的数据一致性问题
    
    Args:
        project_id: 项目ID
        auto_fix: 是否自动修复问题（默认True）
    
    返回检查报告，包含：
    - organization_records: 检查并修复缺失的Organization记录
    - member_counts: 检查并修复组织成员计数
    - relationships: 验证关系数据完整性
    - organization_members: 验证组织成员数据完整性
    """
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试检查数据一致性")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"开始数据一致性检查: project_id={project_id}, user_id={user_id}, auto_fix={auto_fix}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        report = await run_full_data_consistency_check(project_id, db, auto_fix)
        
        logger.info(f"数据一致性检查完成: {project_id}")
        return report
        
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"数据一致性检查失败: {str(e)}", exc_info=True)
        detail = f"检查失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)


@router.post("/{project_id}/fix-organizations", summary="修复组织记录")
async def fix_project_organizations(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    修复项目中缺失的Organization记录
    
    为所有is_organization=True但没有Organization记录的Character创建记录
    """
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试修复组织记录")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"开始修复组织记录: project_id={project_id}, user_id={user_id}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        fixed_count, total_count = await fix_missing_organization_records(project_id, db)
        
        logger.info(f"组织记录修复完成: {project_id}, 修复{fixed_count}/{total_count}")
        return {
            "message": "组织记录修复完成",
            "fixed": fixed_count,
            "total": total_count
        }
        
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"修复组织记录失败: {str(e)}", exc_info=True)
        detail = f"修复失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)


@router.post("/{project_id}/fix-member-counts", summary="修复成员计数")
async def fix_project_member_counts(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    修复项目中所有组织的成员计数
    
    从实际成员记录重新计算每个组织的member_count
    """
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试修复成员计数")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"开始修复成员计数: project_id={project_id}, user_id={user_id}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        fixed_count, total_count = await fix_organization_member_counts(project_id, db)
        
        logger.info(f"成员计数修复完成: {project_id}, 修复{fixed_count}/{total_count}")
        return {
            "message": "成员计数修复完成",
            "fixed": fixed_count,
            "total": total_count
        }
        
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"修复成员计数失败: {str(e)}", exc_info=True)
        detail = f"修复失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)


@router.post("/{project_id}/characters/refresh-profiles", summary="刷新角色/组织档案（把新增章节回流到档案）")
async def refresh_character_profiles(
    project_id: str,
    request: Request,
    payload: Optional[CharacterProfileRefreshRequest] = None,
    db: AsyncSession = Depends(get_db)
):
    """手动触发档案同步（issue #174 / #175）。

    `through_chapter` 不传时同步到项目内已写完的最大章节号；同一范围重复调用是 no-op。
    返回体含角色档案统计与 `world` 段（世界设定统计）。
    """
    user_id = getattr(request.state, 'user_id', None)
    await verify_project_access(project_id, user_id, db)

    try:
        return await character_profile_sync_service.sync_all(
            db=db,
            user_id=user_id,
            project_id=project_id,
            through_chapter=payload.through_chapter if payload else None,
            include_world=payload.include_world if payload else True,
            force=payload.force if payload else False,
        )
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"刷新角色档案失败: {str(e)}", exc_info=True)
        detail = f"刷新档案失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)


# 预览计划的可用窗口：超时或章节信号变化都必须重新预览（整单拒绝，不做部分应用）
_PROFILE_PLAN_TTL_SECONDS = 60 * 60
# 进行中的预览多久没有进度更新就视为孤儿：只接管真正在跑的任务
_PROFILE_PREVIEW_STALL_SECONDS = 15 * 60
_PROFILE_REFRESH_MODES = ("incremental", "full")


def _profile_refresh_mode(mode: Optional[str]) -> str:
    """非法 mode 回退增量：预览端点已由 pydantic 校验，这里只兜底任务参数。"""
    return mode if mode in _PROFILE_REFRESH_MODES else "incremental"


def _profile_plan_now() -> datetime:
    """naive UTC：与 `created_at` 列（server_default 为 UTC）同基准，避免时区偏差。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _profile_plan_created_at(raw: Optional[str]) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _profile_plan_summary(entities: List[dict], *, no_mention: int, skipped_batches: int) -> dict:
    """计划摘要：按字段 action 计数，供前端在列表态直接展示。"""
    summary = {
        "add": 0,
        "change": 0,
        "preserved": 0,
        "preserved_no_snapshot": 0,
        "rejected": 0,
        "same": 0,
        "entities": len(entities),
        "no_mention": no_mention,
        "skipped_batches": skipped_batches,
    }
    for entry in entities:
        for row in entry.get("fields") or []:
            if not isinstance(row, dict):
                continue
            action = row.get("action")
            if action in ("add", "change", "preserved", "rejected", "same"):
                summary[action] += 1
            if action == "preserved" and row.get("preserved_reason") == "no_snapshot":
                summary["preserved_no_snapshot"] += 1
    return summary


async def _run_profile_preview_task(task_id: str, user_id: str) -> None:
    """档案重算预览（后台）：独立会话跑 dry-run，差异计划写进 task_result。

    `sync(dry_run=True)` 不写库、不推进水位，只把差异收集到 collector。
    """
    from app.database import get_engine
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.services.background_task_service import TaskProgressTracker

    tracker = TaskProgressTracker(task_id, user_id, "档案预览")
    try:
        engine = await get_engine(user_id)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as bg_db:
            task = (
                await bg_db.execute(
                    select(BackgroundTask).where(BackgroundTask.id == task_id)
                )
            ).scalar_one_or_none()
            if task is None:
                logger.warning(f"档案预览任务不存在: {task_id[:8]}")
                return

            task_input = task.task_input if isinstance(task.task_input, dict) else {}
            project_id = task.project_id
            mode = _profile_refresh_mode(task_input.get("mode"))
            from_chapter = int(task_input.get("from_chapter") or 1)

            await tracker.start()

            estimate = await character_profile_sync_service.estimate_refresh(
                db=bg_db, project_id=project_id, mode=mode, from_chapter=from_chapter
            )
            batches_total = int(estimate.get("calls_min") or 0)
            await tracker.previewing(
                "preparing", "正在重算档案差异...", 20,
                batches_done=0, batches_total=batches_total,
                code="progress.profile_previewing",
            )

            collector = ProfileDiffCollector()

            async def _on_progress(done: int, total: int) -> None:
                """每批结束后把批次进度映射到 20→90 的进度区间。"""
                await tracker.previewing(
                    "generating", "正在重算档案差异...",
                    20 + int(70 * done / max(total, 1)),
                    batches_done=done, batches_total=total,
                    code="progress.profile_previewing",
                )

            stats = await character_profile_sync_service.sync(
                db=bg_db,
                user_id=user_id,
                project_id=project_id,
                bypass_watermark=mode == "full",
                from_chapter=from_chapter,
                dry_run=True,
                collector=collector,
                on_progress=_on_progress,
                # tracker 自带独立会话读 cancel_requested，不依赖下面会被 rollback 的 bg_db
                should_cancel=lambda: tracker.check_cancelled(),
            )

            if stats.get("cancelled"):
                # 用户取消：不写计划，任务直接落 cancelled
                async with session_factory() as cancel_db:
                    await background_task_service.cancel_task(task_id, user_id, cancel_db)
                return

            skipped = [item for item in (stats.get("skipped") or []) if isinstance(item, dict)]
            if any(item.get("reason") == "sync_in_progress" for item in skipped):
                await tracker.error(
                    "已有档案重算任务在进行中，请等待完成或先取消",
                    error_code="conflict.profile_refresh_running",
                )
                return

            await tracker.previewing(
                "saving", "正在整理差异计划...", 90,
                batches_done=batches_total, batches_total=batches_total,
            )

            entities = list(collector.entities.values())
            plan = {
                "plan_version": 1,
                "mode": mode,
                "from_chapter": from_chapter,
                "through_chapter": int(stats.get("through_chapter") or 0),
                "created_at": _profile_plan_now().isoformat(),
                "project_signal": await character_profile_sync_service.project_signal(
                    bg_db, project_id
                ),
                "summary": _profile_plan_summary(
                    entities,
                    no_mention=int(estimate.get("no_mention") or 0),
                    skipped_batches=len(skipped),
                ),
                # 未完成的批次（超时/内容审核/截断）：前端在差异弹窗里显式提示，
                # 避免用户把「部分差异」误当成全书完整差异。纯增量字段，旧计划没有它。
                "skipped": skipped,
                "entities": entities,
            }
            await tracker.set_result(
                {"summary": plan["summary"], "plan_available": True, "plan": plan}
            )
            await tracker.complete(
                "差异预览已生成，请确认后应用", code="progress.profile_preview_ready"
            )
    except Exception as e:  # noqa: BLE001 - 后台任务一律落 failed，不能静默
        logger.error(f"档案重算预览失败: {str(e)}", exc_info=True)
        await tracker.error_from_exception(e)


@router.get("/{project_id}/characters/refresh-estimate", summary="预估档案重算成本（不调模型）")
async def estimate_character_profile_refresh(
    project_id: str,
    request: Request,
    mode: Literal["incremental", "full"] = "incremental",
    from_chapter: int = 1,
    db: AsyncSession = Depends(get_db),
):
    """真算重算成本：候选实体、批次与预计模型调用次数，全程不调模型。"""
    user_id = getattr(request.state, 'user_id', None)
    await verify_project_access(project_id, user_id, db)

    return await character_profile_sync_service.estimate_refresh(
        db=db,
        project_id=project_id,
        mode=mode,
        from_chapter=from_chapter,
    )


@router.post("/{project_id}/characters/refresh-preview", summary="档案重算差异预览（后台任务）")
async def preview_character_profile_refresh(
    project_id: str,
    request: Request,
    payload: Optional[CharacterProfileRefreshPreviewRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """创建后台预览任务，返回任务ID；结果见 `GET /api/tasks/{task_id}` 的 `task_result.plan`。"""
    user_id = getattr(request.state, 'user_id', None)
    await verify_project_access(project_id, user_id, db)

    if character_profile_sync_service.is_project_busy(project_id):
        raise ApiError(code="conflict.profile_refresh_running")

    mode = payload.mode if payload else "incremental"
    from_chapter = payload.from_chapter if payload else 1

    task = await background_task_service.create_task(
        user_id=user_id,
        project_id=project_id,
        task_type="profile_preview",
        task_input={"mode": mode, "from_chapter": from_chapter},
        db=db,
    )

    await background_task_service.spawn_background_task(
        task.id, user_id, _run_profile_preview_task
    )

    return {
        "task_id": task.id,
        "task_type": "profile_preview",
        "status": "pending",
        "message": "预览任务已创建，请通过 GET /api/tasks/{task_id} 查询进度",
    }


@router.get(
    "/{project_id}/characters/refresh-plan/latest",
    summary="查询最近一次档案差异预览的可恢复状态",
)
async def latest_character_profile_refresh_plan(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """最近一次预览的轻量状态：能否恢复、是否已应用、是否过期。

    plan 可能达到数百 KB（前端关闭页面后重开只需判断能否恢复），
    这里只读它的标量字段做判定，**不回传 entities**；用户确认恢复后
    再走 `GET /api/tasks/{task_id}` 取全量计划。
    """
    user_id = getattr(request.state, "user_id", None)
    await verify_project_access(project_id, user_id, db)

    # 复用服务层查询：自带 user_id 过滤与「pending/running 优先、created_at 倒序」排序
    tasks = await background_task_service.get_project_tasks(
        project_id, user_id, db, task_type="profile_preview", limit=5
    )
    if not tasks:
        return None

    def _task_input(task: BackgroundTask) -> dict:
        raw = task.task_input
        return raw if isinstance(raw, dict) else {}

    active = next((item for item in tasks if item.status in ("pending", "running")), None)
    active_payload = None
    if active is not None:
        task_input = _task_input(active)
        # 进程内 _in_progress 之外的孤儿任务（worker 崩溃、CancelledError 未被
        # except Exception 捕获等）永远不会自己终结；启动清扫能兜住重启场景，
        # 但运行期仍需用「多久没更新」兜底，否则弹窗会被接管并永久卡在进度态。
        updated_at = active.updated_at
        stalled = (
            updated_at is not None
            and (_profile_plan_now() - updated_at).total_seconds() > _PROFILE_PREVIEW_STALL_SECONDS
        )
        active_payload = {
            "task_id": active.id,
            "status": active.status,
            "mode": _profile_refresh_mode(task_input.get("mode")),
            "from_chapter": int(task_input.get("from_chapter") or 1),
            "through_chapter": None,
            "plan_created_at": None,
            "expires_at": None,
            "applied_at": None,
            "stale_reason": "stalled" if stalled else None,
            "resumable": not stalled,
            "summary": None,
        }
        if not stalled:
            return active_payload
        # 停摆任务不能让更早那份仍在窗口内的计划变得不可见：继续往下找 completed

    completed = next((item for item in tasks if item.status == "completed"), None)
    if completed is None:
        # 只有停摆任务、没有可恢复计划时才回报 stalled，让前端提示而不是接管
        return active_payload

    result = completed.task_result if isinstance(completed.task_result, dict) else {}
    plan = result.get("plan") if isinstance(result.get("plan"), dict) else {}
    created_at = _profile_plan_created_at(plan.get("created_at"))
    expires_at = (
        created_at + timedelta(seconds=_PROFILE_PLAN_TTL_SECONDS) if created_at else None
    )
    applied_at = result.get("applied_at") if isinstance(result.get("applied_at"), str) else None

    stale_reason = None
    if created_at is None:
        # 计划正文缺失/损坏：与「超过 1 小时」不是一回事，文案要区分
        stale_reason = "plan_missing"
    elif (_profile_plan_now() - created_at).total_seconds() > _PROFILE_PLAN_TTL_SECONDS:
        stale_reason = "expired"
    elif plan.get("project_signal") != await character_profile_sync_service.project_signal(
        db, project_id
    ):
        # 章节正文变动会让旧计划覆盖新内容，apply 端同样整单拒绝
        stale_reason = "project_changed"

    summary = plan.get("summary") if isinstance(plan.get("summary"), dict) else None
    plan_mode = plan.get("mode")
    return {
        "task_id": completed.id,
        "status": completed.status,
        "mode": _profile_refresh_mode(plan_mode if isinstance(plan_mode, str) else None),
        "from_chapter": int(plan.get("from_chapter") or 1),
        "through_chapter": plan.get("through_chapter"),
        "plan_created_at": plan.get("created_at"),
        "expires_at": expires_at.isoformat() if expires_at else None,
        "applied_at": applied_at,
        "stale_reason": stale_reason,
        "resumable": applied_at is None and stale_reason is None,
        "summary": summary,
    }


@router.post("/{project_id}/characters/refresh-apply", summary="应用档案重算预览计划（同步）")
async def apply_character_profile_refresh(
    project_id: str,
    request: Request,
    payload: CharacterProfileRefreshApplyRequest,
    db: AsyncSession = Depends(get_db),
):
    """回放预览计划：不调模型、不推进水位；计划过期或章节变化时整单拒绝。

    可选 `selection`（`[{entity_id, fields}]`）：只应用选中的实体字段，逐字段校验旧值；
    不传时保持整单回放与实体级 fingerprint 校验。
    """
    user_id = getattr(request.state, 'user_id', None)
    await verify_project_access(project_id, user_id, db)

    task = (
        await db.execute(
            select(BackgroundTask).where(
                BackgroundTask.id == payload.preview_task_id,
                BackgroundTask.user_id == user_id,
                BackgroundTask.project_id == project_id,
                BackgroundTask.task_type == "profile_preview",
            )
        )
    ).scalar_one_or_none()
    if task is None:
        raise ApiError(code="not_found.profile_plan")
    if task.status in ("pending", "running"):
        # 预览还在跑：让用户重新预览只会白跑一次，直接报冲突
        raise ApiError(code="conflict.profile_refresh_running")
    if task.status != "completed":
        # 失败/已取消：没有可回放的计划，重来一次才是正解
        raise ApiError(code="not_found.profile_plan")

    task_result = task.task_result if isinstance(task.task_result, dict) else {}
    plan = task_result.get("plan")
    if not isinstance(plan, dict) or not plan:
        raise ApiError(code="not_found.profile_plan")

    created_at = _profile_plan_created_at(plan.get("created_at"))
    if created_at is None:
        raise ApiError(code="conflict.profile_plan_stale")
    if (_profile_plan_now() - created_at).total_seconds() > _PROFILE_PLAN_TTL_SECONDS:
        raise ApiError(code="conflict.profile_plan_stale")

    current_signal = await character_profile_sync_service.project_signal(db, project_id)
    if current_signal != plan.get("project_signal"):
        raise ApiError(code="conflict.profile_plan_stale")

    if character_profile_sync_service.is_project_busy(project_id):
        raise ApiError(code="conflict.profile_refresh_running")

    result = await character_profile_sync_service.apply_plan(
        db=db,
        project_id=project_id,
        plan=plan,
        selection=(
            [item.model_dump() for item in payload.selection]
            if payload.selection is not None
            else None
        ),
        user_id=user_id,
    )

    if result.get("busy"):
        # apply_plan 内部抢锁失败：项目已在进行重算，整单拒绝且不写 applied_at
        raise ApiError(code="conflict.profile_refresh_running")

    # 计划保留到过期；同一计划重复 apply 时，已写过的实体会因指纹变化自动跳过（计入 stale），
    # 这里只补应用痕迹。注意：apply_plan 已在内部持有过写锁并释放，此处是新的一段临界区，
    # 不可在 apply_plan 外层套锁（锁不可重入）。
    async with db_write_lock(user_id):
        await db.refresh(task)
        latest_result = task.task_result if isinstance(task.task_result, dict) else {}
        task.task_result = {
            **latest_result,
            "applied_at": _profile_plan_now().isoformat(),
            "apply_summary": result,
        }
        await db.commit()

    return result


_MERGE_FIELD_LABELS = {
    "personality": "性格特点（简练稳定的性格特质短语，可用顿号分隔）",
    "background": "背景故事（出身、经历、身份与人际脉络）",
    "appearance": "外貌特征（稳定的长相、体型与常驻装束）",
    "preferences": "习惯与偏好（香氛、饮食忌口、随身器物与固定习惯）",
    "current_state": "当前状态（近期处境、心理状态与阶段性变化）",
}
_PROFILE_MERGE_FIELD_TIMEOUT_SECONDS = 45.0


@router.post(
    "/{project_id}/characters/refresh-merge-field",
    response_model=CharacterProfileMergeFieldResponse,
    summary="单字段 AI 融合（旧值 + 新建议 → 融合草案，不写库）",
)
async def merge_character_profile_field(
    project_id: str,
    request: Request,
    payload: CharacterProfileMergeFieldRequest,
    db: AsyncSession = Depends(get_db),
):
    """轻量单字段融合端点：把当前档案旧值与 AI 建议融合为一条去重文本，纯推理不写库。"""
    user_id = getattr(request.state, "user_id", None)
    await verify_project_access(project_id, user_id, db)

    character = (
        await db.execute(
            select(Character).where(
                Character.id == payload.entity_id,
                Character.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if character is None:
        raise ApiError(code="not_found.character")

    if character.is_organization and payload.field in ORG_EXCLUDED_FIELDS:
        raise ApiError(code="validation.error", status=400, detail="组织不支持该字段")

    ai_service = await character_profile_sync_service._resolve_ai_service(user_id, db)
    entity_kind = "组织" if character.is_organization else "角色"
    field_label = _MERGE_FIELD_LABELS.get(payload.field, payload.field)
    system_prompt = (
        "你是小说设定档案编辑助手。你的任务是将同一档案字段的「当前旧值」与「AI 新建议」"
        "自然融合为一条简洁准确的最终文本。\n"
        "硬性规则：\n"
        "1. 保留旧值中的核心设定、细节与感官特征，融入新建议中新增的最新剧情事实；\n"
        "2. 去除近义重复与冗词，冲突处以最新进展为准但不无故丢弃未冲突的历史设定；\n"
        "3. 保持该字段原有的表达风格（如顿号短语或简练陈述句），严禁编造两份文本均未提及的新事实；\n"
        "4. 严格输出 JSON 对象 {\"merged_text\": \"...\"}，不要输出任何额外解释。"
    )
    user_prompt = (
        f"【实体】{character.name}（{entity_kind}）\n"
        f"【字段】{payload.field} — {field_label}\n"
        f"【当前旧值】\n{payload.old_value.strip() or '（空）'}\n\n"
        f"【AI 新建议】\n{payload.new_value.strip() or '（空）'}\n\n"
        "请输出融合后的 JSON：{\"merged_text\": \"...\"}"
    )

    try:
        result = await asyncio.wait_for(
            ai_service.call_with_json_retry(
                prompt=user_prompt,
                system_prompt=system_prompt,
                max_retries=2,
                expected_type="object",
                auto_mcp=False,
            ),
            timeout=_PROFILE_MERGE_FIELD_TIMEOUT_SECONDS,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        logger.warning(
            "单字段 AI 融合超时: project=%s entity=%s field=%s error=%s",
            project_id,
            payload.entity_id,
            payload.field,
            type(exc).__name__,
        )
        raise ApiError(code="ai.merge_timeout")
    except ApiError:
        raise
    except ValueError as exc:
        logger.warning(
            "单字段 AI 融合输出解析失败: project=%s entity=%s field=%s error=%s",
            project_id,
            payload.entity_id,
            payload.field,
            exc,
        )
        raise ApiError(code="ai.merge_empty")

    merged_text = result.get("merged_text") if isinstance(result, dict) else None
    if not isinstance(merged_text, str) or not merged_text.strip():
        raise ApiError(code="ai.merge_empty")

    return CharacterProfileMergeFieldResponse(merged_text=merged_text.strip())


@router.post("/{project_id}/export-data", summary="导出项目数据为JSON")
async def export_project_data(
    project_id: str,
    request: Request,
    options: ExportOptions,
    db: AsyncSession = Depends(get_db)
):
    """
    导出项目完整数据为JSON格式
    
    Args:
        project_id: 项目ID
        options: 导出选项
            - include_generation_history: 是否包含生成历史
            - include_writing_styles: 是否包含写作风格
            - include_careers: 是否包含职业系统
            - include_memories: 是否包含故事记忆
            - include_plot_analysis: 是否包含剧情分析
    
    Returns:
        JSON文件下载
    """
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试导出项目数据")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"开始导出项目数据: project_id={project_id}, user_id={user_id}, options={options.model_dump()}")
        
        # 只查询当前用户的项目
        result = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.user_id == user_id
            )
        )
        project = result.scalar_one_or_none()
        
        if not project:
            logger.warning(f"项目不存在或无权访问: project_id={project_id}, user_id={user_id}")
            raise ApiError(code="not_found.project")
        
        # 导出数据（使用所有选项）
        export_data = await ImportExportService.export_project(
            project_id=project_id,
            db=db,
            include_generation_history=options.include_generation_history,
            include_writing_styles=options.include_writing_styles,
            include_careers=options.include_careers,
            include_memories=options.include_memories,
            include_plot_analysis=options.include_plot_analysis,
            include_style_profile=options.include_style_profile,
        )
        
        # 转换为JSON
        json_content = export_data.model_dump_json(indent=2, exclude_none=True, by_alias=True)
        
        # 生成文件名
        safe_title = "".join(c for c in project.title if c.isalnum() or c in (' ', '-', '_'))
        from datetime import datetime
        date_str = datetime.now().strftime("%Y%m%d")
        filename = f"project_{safe_title}_{date_str}.json"
        encoded_filename = quote(filename)
        
        logger.info(f"项目数据导出成功: {filename}")
        
        return Response(
            content=json_content.encode('utf-8'),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
                "Content-Type": "application/json; charset=utf-8"
            }
        )
        
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"导出项目数据失败: {str(e)}", exc_info=True)
        detail = f"导出失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)


@router.post("/validate-import", response_model=ImportValidationResult, summary="验证导入文件")
async def validate_import_file(
    file: UploadFile = File(...)
):
    """
    验证导入文件的格式和内容
    
    Args:
        file: 上传的JSON文件
    
    Returns:
        验证结果
    """
    try:
        logger.info(f"验证导入文件: {file.filename}")
        
        # 检查文件类型
        if not file.filename.endswith('.json'):
            raise ApiError(code="validation.json_only", detail="只支持JSON格式文件")
        
        # 读取文件内容
        content = await file.read()
        
        # 检查文件大小（50MB限制）
        max_size = 50 * 1024 * 1024  # 50MB
        if len(content) > max_size:
            raise ApiError(code="validation.file_too_large", detail="文件大小超过50MB限制", params={"max_mb": 50})
        
        # 解析JSON
        try:
            data = json.loads(content.decode('utf-8'))
        except json.JSONDecodeError as e:
            raise ApiError(
                code="validation.import_json_invalid",
                detail=f"无效的JSON格式: {str(e)}",
                params={"error": str(e)},
            )
        
        # 验证数据
        validation_result = ImportExportService.validate_import_data(data)
        
        logger.info(f"文件验证完成: valid={validation_result.valid}")
        return validation_result
        
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"验证导入文件失败: {str(e)}", exc_info=True)
        detail = f"验证失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)


@router.post("/import", response_model=ImportResult, summary="导入项目")
async def import_project(
    file: UploadFile = File(...),
    request: Request = None,
    db: AsyncSession = Depends(get_db)
):
    """
    导入项目数据（创建新项目）
    
    Args:
        file: 上传的JSON文件
    
    Returns:
        导入结果
    """
    try:
        # 从认证中间件获取用户ID
        user_id = getattr(request.state, 'user_id', None)
        if not user_id:
            logger.warning("未登录用户尝试导入项目")
            raise ApiError(code="auth.unauthorized")
        
        logger.info(f"开始导入项目: {file.filename}, user_id={user_id}")
        
        # 检查文件类型
        if not file.filename.endswith('.json'):
            raise ApiError(code="validation.json_only", detail="只支持JSON格式文件")
        
        # 读取文件内容
        content = await file.read()
        
        # 检查文件大小
        max_size = 50 * 1024 * 1024  # 50MB
        if len(content) > max_size:
            raise ApiError(code="validation.file_too_large", detail="文件大小超过50MB限制", params={"max_mb": 50})
        
        # 解析JSON
        try:
            data = json.loads(content.decode('utf-8'))
        except json.JSONDecodeError as e:
            raise ApiError(
                code="validation.import_json_invalid",
                detail=f"无效的JSON格式: {str(e)}",
                params={"error": str(e)},
            )
        
        # 导入数据（传入user_id）
        import_result = await ImportExportService.import_project(data, db, user_id)
        
        if import_result.success:
            logger.info(f"项目导入成功: {import_result.project_id}")
        else:
            logger.warning(f"项目导入失败: {import_result.message}")
        
        return import_result
        
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        logger.error(f"导入项目失败: {str(e)}", exc_info=True)
        detail = f"导入失败: {str(e)}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)