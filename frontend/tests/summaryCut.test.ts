import { describe, expect, it } from 'vitest';
import { alignFoldEnd, compactionProgress } from '../src/summaryCut';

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

describe('compactionProgress', () => {
  it('computes used/total/remaining for the bar', () => {
    const p = compactionProgress(12, 34);
    expect(p).toEqual({ used: 12, total: 35, percent: 34, remaining: 23 });
  });

  it('caps at 100% once compression should trigger', () => {
    expect(compactionProgress(40, 34)).toEqual({
      used: 35,
      total: 35,
      percent: 100,
      remaining: 0,
    });
  });

  it('never returns negative or fractional counts', () => {
    const p = compactionProgress(-3, 34);
    expect(p.used).toBe(0);
    expect(p.remaining).toBe(35);
  });
});
