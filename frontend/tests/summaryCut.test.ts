import { describe, expect, it } from 'vitest';
import { alignFoldEnd } from '../src/summaryCut';

const msg = (role: 'user' | 'assistant') => ({ role });

describe('alignFoldEnd', () => {
  it('keeps cut when it already lands on a user turn', () => {
    const history = [msg('user'), msg('assistant'), msg('user'), msg('assistant')];
    expect(alignFoldEnd(history, 2, 0)).toBe(2);
  });

  it('moves cut back to the user turn so a turn is not split', () => {
    const history = [msg('user'), msg('assistant'), msg('user'), msg('assistant')];
    // foldEnd=3 表示保留从 index 3 开始的 1 条,那会让 user 被压走而 assistant 留下
    expect(alignFoldEnd(history, 3, 0)).toBe(2);
  });

  it('never goes below the already-summarized boundary', () => {
    const history = [msg('user'), msg('assistant'), msg('user'), msg('assistant')];
    expect(alignFoldEnd(history, 1, 1)).toBe(1);
  });

  it('keeps foldEnd at history length (nothing kept)', () => {
    const history = [msg('user'), msg('assistant')];
    expect(alignFoldEnd(history, 2, 0)).toBe(2);
  });
});
