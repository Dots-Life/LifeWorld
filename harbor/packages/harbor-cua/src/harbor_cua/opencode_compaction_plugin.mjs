// Keep long reasoning out of the history summary request.
// Only the copy of the history given to the summarizer is shortened; the
// stored session is unchanged. Oldest reasoning is shortened first.

const DEFAULT_BUDGET = 98304;
const KEEP = 400;
const CLIP = "\n[...]\n";

function clip(text, keep) {
  if (text.length <= keep + CLIP.length) return text;
  const head = Math.ceil(keep * 0.7);
  return text.slice(0, head) + CLIP + text.slice(text.length - (keep - head));
}

export function boundSummaryReasoning(messages, budget = DEFAULT_BUDGET, keep = KEEP) {
  const parts = [];
  for (const message of messages ?? []) {
    if (message?.info?.role !== "assistant") continue;
    for (const part of message.parts ?? []) {
      if (part?.type === "reasoning" && typeof part.text === "string") parts.push(part);
    }
  }
  let total = parts.reduce((sum, part) => sum + part.text.length, 0);
  for (const part of parts) {
    if (total <= budget) break;
    const shorter = clip(part.text, keep);
    total -= part.text.length - shorter.length;
    part.text = shorter;
  }
  return total;
}

export const SummaryReasoning = async (_input, options) => {
  const budget =
    Number.isInteger(options?.budget) && options.budget > 0 ? options.budget : DEFAULT_BUDGET;
  const pending = new Set();
  return {
    "experimental.session.compacting": async (input) => {
      if (typeof input?.sessionID === "string") pending.add(input.sessionID);
    },
    "experimental.chat.messages.transform": async (_input, output) => {
      const messages = output?.messages;
      const session = messages?.find((message) => message?.info?.sessionID)?.info.sessionID;
      if (!session || !pending.delete(session)) return;
      boundSummaryReasoning(messages, budget);
    },
  };
};

export default { id: "summary-reasoning", server: SummaryReasoning };
