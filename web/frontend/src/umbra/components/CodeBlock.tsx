import { IconButton } from "./IconButton";

export interface CodeBlockProps {
  code: string;
  /** Shown in the header strip; falls back to `language` */
  filename?: string;
  language?: string;
  copyable?: boolean;
  className?: string;
}

const RULES: Array<[RegExp, string]> = [
  [/(\/\/[^\n]*)/g, "tok-com"],
  [/("[^"\n]*")/g, "tok-str"],
  [/\b(const|let|await|import|from|export|return|async|function|new)\b/g, "tok-key"],
];

/** Mono code surface for snippets in docs, marketing panels and product screenshots. */
export function CodeBlock({ code = "", filename, language = "ts", copyable = true, className = "" }: CodeBlockProps) {
  const escaped = code.replace(/&/g, "&amp;").replace(/</g, "&lt;");
  const html = RULES.reduce(
    (acc, [re, cls]) => acc.replace(re, (m) => `<span class="${cls}">${m}</span>`),
    escaped
  );
  return (
    <div className={["u-code", className].filter(Boolean).join(" ")}>
      {(filename || copyable) && (
        <div className="u-code__head">
          <span>{filename || language}</span>
          {copyable ? (
            <IconButton
              icon="copy"
              size="sm"
              label="Copy code"
              onClick={() => navigator.clipboard?.writeText(code)}
            />
          ) : null}
        </div>
      )}
      <pre className="u-code__pre">
        <code dangerouslySetInnerHTML={{ __html: html }} />
      </pre>
    </div>
  );
}
