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
