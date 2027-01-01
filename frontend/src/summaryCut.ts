/** 摘要切点对齐:折叠掉的部分必须以完整轮次结尾,不能把一问一答切成两半。 */

export interface RoleMessage {
  role: string;
}

/**
 * 把折叠终点 foldEnd(history[0..foldEnd) 将被压进摘要)往回挪到「用户开头的一轮」上,
 * 也就是让保留的第一条消息是 user。找不到就退回 minIndex。
 */
export function alignFoldEnd(history: readonly RoleMessage[], foldEnd: number, minIndex: number): number {
  let end = Math.min(foldEnd, history.length);
  while (end > minIndex && end < history.length && history[end].role !== 'user') {
    end -= 1;
  }
  return end;
}

export interface CompactionProgress {
  /** 未归档进摘要的消息条数(含最近保留的原始对话) */
  used: number;
  /** 触发压缩的阈值(超过 SUMMARY_TRIGGER 条就压,所以是 +1) */
  total: number;
  percent: number;
  /** 还差几条触发下次摘要 */
  remaining: number;
}

/** 对话压缩进度:给右上角进度条用。 */
export function compactionProgress(unsummarized: number, trigger: number): CompactionProgress {
  const total = trigger + 1;
  const used = Math.max(0, Math.min(total, Math.trunc(unsummarized)));
  return {
    used,
    total,
    percent: Math.round((used / total) * 100),
    remaining: Math.max(0, total - used),
  };
}
