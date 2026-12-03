import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

interface Props {
  content: string;
  maxCitations?: number;
  onSelectCitation?: (zeroBasedIdx: number) => void;
}

/**
 * Convert standalone `[1]`..`[12]` markers (not followed by `(` of a Markdown link)
 * into `#cite-N` anchors so ReactMarkdown renders them as interactive citation pills.
 */
function linkifyCitationMarkers(md: string, maxCitations: number): string {
  if (!md || maxCitations <= 0) return md;
  return md.replace(/\[(\d{1,2})\](?!\()/g, (full, numStr) => {
    const n = parseInt(numStr, 10);
    if (n >= 1 && n <= maxCitations) {
      return `[${n}](#cite-${n})`;
    }
    return full;
  });
}

export function RichCitationMarkdown({
  content,
  maxCitations = 0,
  onSelectCitation,
}: Props) {
  const processed =
    onSelectCitation && maxCitations > 0
      ? linkifyCitationMarkers(content, maxCitations)
      : content;

  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      components={{
        a: ({ href, children }) => {
          if (href?.startsWith("#cite-") && onSelectCitation) {
            const idx = parseInt(href.replace("#cite-", ""), 10) - 1;
            return (
              <button
                type="button"
                onClick={() => onSelectCitation(idx)}
                title="点击查看右侧官方原文段落"
                className="mx-0.5 inline-flex items-center rounded border border-blue-200 bg-blue-50 px-1.5 py-0 text-[11px] font-bold text-blue-800 hover:bg-blue-600 hover:text-white transition align-baseline"
              >
                [{children}]
              </button>
            );
          }
          return (
            <a
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              className="text-blue-700 underline hover:text-blue-900"
            >
              {children}
            </a>
          );
        },
      }}
    >
      {processed}
    </ReactMarkdown>
  );
}
