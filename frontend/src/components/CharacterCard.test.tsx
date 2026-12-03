import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CharacterCard } from './CharacterCard';
import { CHARACTER_CARD_HEIGHT } from './CardStyles';
import i18n from '../i18n';
import type { Character } from '../types';

const baseCharacter: Character = {
  id: 'char-1',
  project_id: 'proj-1',
  name: '测试角色甲',
  is_organization: false,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

describe('CharacterCard uniform height', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('applies fixed uniform height and full width for minimal and full character cards', () => {
    const minimalCharacter: Character = {
      ...baseCharacter,
      id: 'char-minimal',
      name: '极简角色',
    };

    const fullCharacter: Character = {
      ...baseCharacter,
      id: 'char-full',
      name: '满字段测试角色名称超长省略验证',
      role_type: 'protagonist',
      age: '24',
      gender: '男',
      personality: '冷静果断，心思缜密，重情重义，善于观察局势变化',
      appearance: '身姿挺拔，眉目疏朗，常着深青长衫，腰佩玉珏',
      relationships: '测试角色乙（师兄）、测试角色丙（同门）',
      background: '自幼入山门修习，经历数次历练后逐步成长为宗门中流砥柱，背负重要使命。',
      profile_facts: [
        {
          field: 'personality',
          claim: '冷静果断',
          quote: '他神色如常，未露半分慌乱。',
          chapter_number: 1,
          inferred: false,
        },
      ],
    };

    const { container: minimalContainer } = render(
      <CharacterCard character={minimalCharacter} onEdit={vi.fn()} onDelete={vi.fn()} onExport={vi.fn()} />
    );
    const minimalCard = minimalContainer.querySelector('.ant-card') as HTMLElement;
    const minimalBody = minimalContainer.querySelector('.ant-card-body') as HTMLElement;
    const minimalActions = minimalContainer.querySelector('.ant-card-actions') as HTMLElement;

    expect(minimalCard.style.height).toBe(`${CHARACTER_CARD_HEIGHT}px`);
    expect(minimalCard.style.width).toBe('100%');
    expect(minimalBody.style.flex).toContain('1');
    expect(minimalBody.style.minHeight).toBe('0');
    expect(minimalActions.style.flexShrink).toBe('0');
    expect(screen.queryByRole('button', { name: '查看档案依据' })).toBeNull();

    const { container: fullContainer } = render(
      <CharacterCard character={fullCharacter} onEdit={vi.fn()} onDelete={vi.fn()} onExport={vi.fn()} />
    );
    const fullCard = fullContainer.querySelector('.ant-card') as HTMLElement;
    const fullBody = fullContainer.querySelector('.ant-card-body') as HTMLElement;
    const fullActions = fullContainer.querySelector('.ant-card-actions') as HTMLElement;
    const sourceBtn = screen.getByRole('button', { name: '查看档案依据' });

    expect(fullCard.style.height).toBe(`${CHARACTER_CARD_HEIGHT}px`);
    expect(fullCard.style.width).toBe('100%');
    expect(fullBody.style.flex).toContain('1');
    expect(fullBody.style.minHeight).toBe('0');
    expect(fullActions.style.flexShrink).toBe('0');
    expect(sourceBtn.style.height).toBe('22px');
  });

  it('applies fixed uniform height for organization cards with string or array members', () => {
    const orgWithStringMembers: Character = {
      ...baseCharacter,
      id: 'org-1',
      name: '测试组织甲',
      is_organization: true,
      organization_type: '宗门',
      power_level: 85,
      location: '东海群岛主峰',
      color: '玄青',
      motto: '守正笃实，久久为功',
      organization_purpose: '维护区域秩序与传承典籍',
      organization_members: '成员甲、成员乙、成员丙、成员丁',
      background: '创立于数百年前的古老宗门，门规森严，弟子遍布各地。',
    };

    const orgWithArrayMembers: Character = {
      ...orgWithStringMembers,
      id: 'org-2',
      name: '测试组织乙',
      organization_members: ['成员A', '成员B'] as unknown as string,
    };

    const { container: c1 } = render(
      <CharacterCard character={orgWithStringMembers} onDelete={vi.fn()} />
    );
    const card1 = c1.querySelector('.ant-card') as HTMLElement;
    expect(card1.style.height).toBe(`${CHARACTER_CARD_HEIGHT}px`);
    expect(card1.style.width).toBe('100%');
    expect(screen.getByText('成员甲、成员乙、成员丙、成员丁')).toBeInTheDocument();

    const { container: c2 } = render(
      <CharacterCard character={orgWithArrayMembers} onDelete={vi.fn()} />
    );
    const card2 = c2.querySelector('.ant-card') as HTMLElement;
    expect(card2.style.height).toBe(`${CHARACTER_CARD_HEIGHT}px`);
    expect(screen.getByText('["成员A","成员B"]')).toBeInTheDocument();
  });

  it('renders preferences for personal characters and hides them for organizations', () => {
    const personalCharacter: Character = {
      ...baseCharacter,
      id: 'char-pref',
      name: '测试角色偏好',
      preferences: '喜饮清茶，习惯清晨散步，偏爱安静环境',
      profile_facts: [
        {
          field: 'preferences',
          claim: '习惯清晨散步',
          quote: '天刚亮他便沿着小径慢行。',
          chapter_number: 2,
          inferred: false,
        },
      ],
    };

    const orgWithPreferences: Character = {
      ...baseCharacter,
      id: 'org-pref',
      name: '测试组织偏好隐藏',
      is_organization: true,
      organization_type: '协会',
      preferences: '不应显示的组织偏好文案',
      profile_facts: [
        {
          field: 'background',
          claim: '成立于沿海港城',
          quote: '该协会最初设立于港口街区。',
          chapter_number: 1,
          inferred: false,
        },
        {
          field: 'preferences',
          claim: '不应显示的偏好依据',
          quote: '测试引文',
          chapter_number: 3,
          inferred: false,
        },
      ],
    };

    render(<CharacterCard character={personalCharacter} onDelete={vi.fn()} />);
    expect(screen.getByText('偏好：')).toBeInTheDocument();
    expect(screen.getByText('喜饮清茶，习惯清晨散步，偏爱安静环境')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '查看档案依据' }));
    expect(screen.getByText('习惯清晨散步')).toBeInTheDocument();

    cleanup();

    render(<CharacterCard character={orgWithPreferences} onDelete={vi.fn()} />);
    expect(screen.queryByText('偏好：')).toBeNull();
    expect(screen.queryByText('不应显示的组织偏好文案')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '查看档案依据' }));
    expect(screen.getByText('成立于沿海港城')).toBeInTheDocument();
    expect(screen.queryByText('不应显示的偏好依据')).toBeNull();
  });

  it('renders status badge with source chapter and override badge when present', async () => {
    const deceasedWithChapter: Character = {
      ...baseCharacter,
      id: 'char-dead-40',
      name: '测试角色状态甲',
      status: 'deceased',
      status_changed_chapter: 40,
      status_override_through_chapter: 45,
    };

    render(<CharacterCard character={deceasedWithChapter} onDelete={vi.fn()} />);
    expect(screen.getByText('💀 已死亡 · 第 40 章')).toBeInTheDocument();
    expect(screen.getByText('已纠偏')).toBeInTheDocument();

    await i18n.changeLanguage('en');
    cleanup();

    render(<CharacterCard character={deceasedWithChapter} onDelete={vi.fn()} />);
    expect(screen.getByText('💀 Deceased · Ch. 40')).toBeInTheDocument();
    expect(screen.getByText('Overridden')).toBeInTheDocument();

    await i18n.changeLanguage('zh');
    cleanup();

    const deceasedWithoutChapter: Character = {
      ...baseCharacter,
      id: 'char-dead-no-ch',
      name: '测试角色状态乙',
      status: 'deceased',
      status_changed_chapter: null,
      status_override_through_chapter: null,
    };

    render(<CharacterCard character={deceasedWithoutChapter} onDelete={vi.fn()} />);
    expect(screen.getByText('💀 已死亡')).toBeInTheDocument();
    expect(screen.queryByText('已纠偏')).toBeNull();
  });

  it('shows recompute and override actions for personal characters and triggers callbacks', async () => {
    const onRecomputeStatus = vi.fn();
    const onOverrideStatus = vi.fn();
    const personalChar: Character = {
      ...baseCharacter,
      id: 'char-calib-1',
      name: '测试校准角色',
      status: 'deceased',
      status_changed_chapter: 12,
    };

    render(
      <CharacterCard
        character={personalChar}
        onDelete={vi.fn()}
        onRecomputeStatus={onRecomputeStatus}
        onOverrideStatus={onOverrideStatus}
      />
    );

    const calibrationBtn = screen.getByRole('button', { name: '状态校准' });
    fireEvent.click(calibrationBtn);

    const recomputeItem = await screen.findByText('按分析记录重算状态');
    expect(recomputeItem).toBeInTheDocument();
    expect(screen.getByText('纠偏状态（AI 误判兜底）')).toBeInTheDocument();

    fireEvent.click(recomputeItem);
    await waitFor(() => {
      expect(onRecomputeStatus).toHaveBeenCalledTimes(1);
      expect(onRecomputeStatus).toHaveBeenCalledWith(personalChar);
    });

    fireEvent.click(calibrationBtn);
    const overrideItem = await screen.findByText('纠偏状态（AI 误判兜底）');
    fireEvent.click(overrideItem);
    await waitFor(() => {
      expect(onOverrideStatus).toHaveBeenCalledTimes(1);
      expect(onOverrideStatus).toHaveBeenCalledWith(personalChar);
    });
  });

  it('hides recompute action for organizations and only shows override action', async () => {
    const onRecomputeStatus = vi.fn();
    const onOverrideStatus = vi.fn();
    const orgChar: Character = {
      ...baseCharacter,
      id: 'org-calib-1',
      name: '测试校准组织',
      is_organization: true,
      status: 'destroyed',
      status_changed_chapter: 28,
    };

    render(
      <CharacterCard
        character={orgChar}
        onDelete={vi.fn()}
        onRecomputeStatus={onRecomputeStatus}
        onOverrideStatus={onOverrideStatus}
      />
    );

    expect(screen.getByText('💀 已覆灭 · 第 28 章')).toBeInTheDocument();

    const calibrationBtn = screen.getByRole('button', { name: '状态校准' });
    fireEvent.click(calibrationBtn);

    const overrideItem = await screen.findByText('纠偏状态（AI 误判兜底）');
    expect(overrideItem).toBeInTheDocument();
    expect(screen.queryByText('按分析记录重算状态')).toBeNull();

    fireEvent.click(overrideItem);
    await waitFor(() => {
      expect(onOverrideStatus).toHaveBeenCalledTimes(1);
      expect(onOverrideStatus).toHaveBeenCalledWith(orgChar);
      expect(onRecomputeStatus).not.toHaveBeenCalled();
    });
  });

  it('always displays active status badge for characters and organizations and handles legacy inactive', async () => {
    const aliveChar: Character = {
      ...baseCharacter,
      id: 'char-alive-1',
      name: '测试存活角色',
      status: 'active',
    };
    const activeOrg: Character = {
      ...baseCharacter,
      id: 'org-active-1',
      name: '测试活跃组织',
      is_organization: true,
      status: 'active',
    };
    const inactiveOrg: Character = {
      ...baseCharacter,
      id: 'org-inactive-1',
      name: '测试停用组织',
      is_organization: true,
      status: 'inactive',
    };

    render(<CharacterCard character={aliveChar} onDelete={vi.fn()} />);
    expect(screen.getByText('存活')).toBeInTheDocument();

    cleanup();
    render(<CharacterCard character={activeOrg} onDelete={vi.fn()} />);
    expect(screen.getByText('活跃')).toBeInTheDocument();

    cleanup();
    render(<CharacterCard character={inactiveOrg} onDelete={vi.fn()} />);
    expect(screen.getByText('已停用')).toBeInTheDocument();

    await i18n.changeLanguage('en');
    cleanup();
    render(<CharacterCard character={aliveChar} onDelete={vi.fn()} />);
    expect(screen.getByText('Alive')).toBeInTheDocument();

    cleanup();
    render(<CharacterCard character={activeOrg} onDelete={vi.fn()} />);
    expect(screen.getByText('Active')).toBeInTheDocument();

    await i18n.changeLanguage('zh');
  });
});
