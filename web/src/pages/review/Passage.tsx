import type { ReactNode } from "react";
import { quoteSpans } from "../../lib/quotes";

/** A unit's text with the words the claim quotes from it marked (CRL-93). A quote the browser
 * cannot find marks nothing; with none found the whole unit reads as before quotes existed. */
export function Passage({ text, quotes }: { text: string; quotes: string[] }) {
  const parts: ReactNode[] = [];
  let at = 0;
  for (const [start, end] of quoteSpans(text, quotes)) {
    parts.push(text.slice(at, start), <mark key={start}>{text.slice(start, end)}</mark>);
    at = end;
  }
  parts.push(text.slice(at));
  return <blockquote dir="auto">{parts}</blockquote>;
}
