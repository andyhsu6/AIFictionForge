import { App as AntdApp } from 'antd';
import { MemoryRouter } from 'react-router-dom';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import ProjectAgentPanel from './ProjectAgentPanel';
import { projectAgentApi } from '../../services/api';
import i18n from '../../i18n';
import zhPanel from '../../locales/zh/projectAgentPanel.json';
import type { AgentExecutionStep, AgentMessage, AgentToolCall } from '../../types';

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/api')>();
  return {
    ...actual,
    projectAgentApi: {
      listConversations: vi.fn(() => Promise.resolve([])),
      createConversation: vi.fn(),
      getConversation: vi.fn(),
      deleteConversation: vi.fn(),
      renameConversation: vi.fn(),
      confirmToolCall: vi.fn(),
      rejectToolCall: vi.fn(),
      cancelTurn: vi.fn(() => Promise.resolve({ conversation_id: 'conv-1', cancelled: false, settled: true, repaired_steps: 0, message: 'ok' })),
      chatStream: vi.fn(),
    },
  };
});

beforeAll(() => {
  Element.prototype.scrollIntoView = () => {};
});

beforeEach(async () => {
  vi.clearAllMocks();
  vi.mocked(projectAgentApi.listConversations).mockResolvedValue([]);
  await i18n.changeLanguage('zh');
});

afterEach(() => {
  cleanup();
});

function renderPanel() {
  return render(
    <MemoryRouter initialEntries={['/project/proj-1']}>
      <AntdApp>
        <ProjectAgentPanel
          projectId="proj-1"
          mobile={false}
          mobileOpen={false}
          onMobileClose={() => {}}
        />
      </AntdApp>
    </MemoryRouter>,
  );
}

describe('ProjectAgentPanel web advisor UX', () => {
  it('renders 4 shortcut chips in empty state, hides plan/auto-approve switches, and sends on click', async () => {
    vi.mocked(projectAgentApi.chatStream).mockResolvedValue(undefined);
    renderPanel();

    const foreshadowChip = await screen.findByTestId('advisor-shortcut-foreshadows');
    expect(screen.getByTestId('advisor-shortcut-conflicts')).toBeTruthy();
    expect(screen.getByTestId('advisor-shortcut-plotIdeas')).toBeTruthy();
    expect(screen.getByTestId('advisor-shortcut-characters')).toBeTruthy();

    // No plan mode or auto-approve switches
    expect(document.querySelectorAll('.ant-switch')).toHaveLength(0);

    fireEvent.click(foreshadowChip);

    await waitFor(() => expect(projectAgentApi.chatStream).toHaveBeenCalledTimes(1));
    const [, payload] = vi.mocked(projectAgentApi.chatStream).mock.calls[0];
    expect(payload.auto_approve).toBe(false);
    expect('plan_mode' in payload).toBe(false);
    expect(payload.message).toBe((zhPanel as Record<string, unknown> & { shortcuts?: Record<string, string> }).shortcuts?.foreshadows);
  });

  it('hides raw JSON details/pre debug dumps while preserving change preview and batch approve', async () => {
    const tc1: AgentToolCall = {
      id: 'tc-1',
      conversation_id: 'conv-1',
      tool_name: 'update_character',
      arguments: { character_id: 'c1', personality: '沉稳冷静' },
      risk_level: 1,
      requires_confirmation: true,
      status: 'waiting_confirmation',
      preview: {
        entity_type: 'character',
        entity_id: 'c1',
        label: '更新角色设定',
        changes: { personality: { before: '冲动', after: '沉稳冷静' } },
        resources: ['characters'],
      },
      created_at: '2026-12-10T00:00:00',
    };
    const tc2: AgentToolCall = {
      id: 'tc-2',
      conversation_id: 'conv-1',
      tool_name: 'update_outline',
      arguments: { outline_id: 'o1', title: '新标题' },
      risk_level: 1,
      requires_confirmation: true,
      status: 'waiting_confirmation',
      preview: {
        entity_type: 'outline',
        entity_id: 'o1',
        label: '更新大纲标题',
        changes: { title: { before: '旧标题', after: '新标题' } },
        resources: ['outlines'],
      },
      created_at: '2026-12-10T00:00:01',
    };
    const messages: AgentMessage[] = [
      { id: 'm-u1', conversation_id: 'conv-1', role: 'user', content: '帮我调整设定', created_at: '2026-12-10T00:00:00' },
      { id: 'm-a1', conversation_id: 'conv-1', role: 'assistant', content: '我准备了两项修改，请确认。', created_at: '2026-12-10T00:00:02' },
    ];
    const steps: AgentExecutionStep[] = [
      {
        id: 's1',
        conversation_id: 'conv-1',
        user_message_id: 'm-u1',
        assistant_message_id: 'm-a1',
        tool_call_id: 'tc-1',
        sequence: 1,
        step_type: 'tool',
        category: 'project',
        title: '更新角色设定',
        content: '已生成修改预览，等待确认。',
        status: 'waiting_confirmation',
        detail: { arguments: { character_id: 'c1' }, raw_payload: { secret_json: true }, tool_call: tc1 },
        created_at: '2026-12-10T00:00:00',
        updated_at: '2026-12-10T00:00:01',
      },
      {
        id: 's2',
        conversation_id: 'conv-1',
        user_message_id: 'm-u1',
        assistant_message_id: 'm-a1',
        tool_call_id: 'tc-2',
        sequence: 2,
        step_type: 'tool',
        category: 'project',
        title: '更新大纲标题',
        content: '已生成修改预览，等待确认。',
        status: 'waiting_confirmation',
        detail: { arguments: { outline_id: 'o1' }, tool_call: tc2 },
        created_at: '2026-12-10T00:00:01',
        updated_at: '2026-12-10T00:00:02',
      },
    ];

    vi.mocked(projectAgentApi.listConversations).mockResolvedValue([
      { id: 'conv-1', user_id: 'u', project_id: 'proj-1', title: 't', status: 'active', last_message_at: '2026-12-10T00:00:02', created_at: '2026-12-10T00:00:00', updated_at: '2026-12-10T00:00:02' },
    ]);
    vi.mocked(projectAgentApi.getConversation).mockResolvedValue({
      id: 'conv-1',
      user_id: 'u',
      project_id: 'proj-1',
      title: 't',
      status: 'active',
      last_message_at: '2026-12-10T00:00:02',
      created_at: '2026-12-10T00:00:00',
      updated_at: '2026-12-10T00:00:02',
      messages,
      tool_calls: [tc1, tc2],
      execution_steps: steps,
    });

    renderPanel();

    // Change preview and batch approve button remain visible
    await screen.findByText('沉稳冷静');
    expect(screen.getByText('新标题')).toBeTruthy();
    expect(screen.getByText(/一键批准全部修改/)).toBeTruthy();

    // No raw JSON debug <details> or <pre>
    expect(document.querySelectorAll('details')).toHaveLength(0);
    expect(document.querySelectorAll('pre')).toHaveLength(0);
    expect(document.body.textContent).not.toContain('secret_json');
  });
});
