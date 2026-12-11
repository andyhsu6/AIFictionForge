import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, describe, expect, it } from 'vitest';
import { useResumePreviewParam } from './useResumePreviewParam';

function Probe() {
  const [taskId, clear] = useResumePreviewParam();
  const location = useLocation();
  return (
    <div>
      <span data-testid="task">{taskId ?? 'none'}</span>
      <span data-testid="search">{location.search}</span>
      <button type="button" onClick={clear}>clear</button>
    </div>
  );
}

afterEach(cleanup);

describe('useResumePreviewParam', () => {
  it('reads the resume task and strips it from the URL', async () => {
    render(
      <MemoryRouter initialEntries={['/project/p1/characters?resumePreview=task-1']}>
        <Probe />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByTestId('task').textContent).toBe('task-1'));
    expect(screen.getByTestId('search').textContent).toBe('');
  });

  it('stays empty when the parameter is absent', async () => {
    render(
      <MemoryRouter initialEntries={['/project/p1/characters']}>
        <Probe />
      </MemoryRouter>,
    );

    expect(screen.getByTestId('task').textContent).toBe('none');
    expect(screen.getByTestId('search').textContent).toBe('');
  });
});
