import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useSessionViewState } from '../useSessionViewState';
import { readSessionJson, writeSessionJson } from '../../utils/viewPositionStorage';

function StringProbe({ storageKey }: { storageKey: string | null }) {
  const [keyword, setKeyword] = useSessionViewState(storageKey, '', {
    isEmpty: (value) => value.trim() === '',
  });
  return (
    <div>
      <div data-testid="keyword">{keyword}</div>
      <button onClick={() => setKeyword('alpha')}>set-alpha</button>
      <button onClick={() => setKeyword('')}>clear</button>
    </div>
  );
}

describe('useSessionViewState', () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
  });

  it('persists updates synchronously and removes key when empty', () => {
    render(<StringProbe storageKey="aff:view:v1:p1:search" />);

    act(() => {
      screen.getByText('set-alpha').click();
    });
    expect(screen.getByTestId('keyword').textContent).toBe('alpha');
    expect(readSessionJson('aff:view:v1:p1:search')).toBe('alpha');

    act(() => {
      screen.getByText('clear').click();
    });
    expect(window.sessionStorage.getItem('aff:view:v1:p1:search')).toBeNull();
  });

  it('never leaks previous project value into new storageKey on switch', () => {
    writeSessionJson('aff:view:v1:p1:search', 'project-1-keyword');

    const { rerender } = render(<StringProbe storageKey="aff:view:v1:p1:search" />);
    expect(screen.getByTestId('keyword').textContent).toBe('project-1-keyword');

    rerender(<StringProbe storageKey="aff:view:v1:p2:search" />);
    expect(screen.getByTestId('keyword').textContent).toBe('');
    expect(window.sessionStorage.getItem('aff:view:v1:p2:search')).toBeNull();
    expect(readSessionJson('aff:view:v1:p1:search')).toBe('project-1-keyword');
  });

  it('supports null storageKey without reading or writing sessionStorage', () => {
    render(<StringProbe storageKey={null} />);

    act(() => {
      screen.getByText('set-alpha').click();
    });
    expect(screen.getByTestId('keyword').textContent).toBe('alpha');
    expect(window.sessionStorage.length).toBe(0);
  });
});
