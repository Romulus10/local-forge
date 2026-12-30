import { useState } from "react";
import { Check, Copy } from "lucide-react";

interface Props {
  content: string;
}

type Segment =
  | { kind: "text"; text: string }
  | { kind: "code"; lang: string; code: string }
  | { kind: "table"; headers: string[]; rows: string[][] };

function parseMarkdownTable(block: string): { headers: string[]; rows: string[][] } | null {
  const lines = block.trim().split("\n").map((l) => l.trim());
  if (lines.length < 2) return null;
  if (!lines[0].includes("|") || !/^\|?[\s:-]+\|[\s|:-]+\|?$/.test(lines[1])) return null;
  const splitRow = (line: string) =>
    line.replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
  const headers = splitRow(lines[0]);
  const rows = lines.slice(2).filter((l) => l.includes("|")).map(splitRow);
  return { headers, rows };
}

function parseSegments(content: string): Segment[] {
  const segments: Segment[] = [];
  const fenceRe = /```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;

  const pushTextWithTables = (raw: string) => {
    const blocks = raw.split(/\n{2,}/);
    blocks.forEach((blk, idx) => {
      const tbl = parseMarkdownTable(blk);
      if (tbl) {
        segments.push({ kind: "table", headers: tbl.headers, rows: tbl.rows });
      } else if (blk.length > 0) {
        segments.push({ kind: "text", text: idx < blocks.length - 1 ? blk + "\n\n" : blk });
      }
    });
  };

  while ((match = fenceRe.exec(content)) !== null) {
    if (match.index > lastIndex) {
      pushTextWithTables(content.slice(lastIndex, match.index));
    }
    segments.push({
      kind: "code",
      lang: (match[1] || "").toLowerCase(),
      code: match[2].replace(/\n$/, ""),
    });
    lastIndex = fenceRe.lastIndex;
  }
  if (lastIndex < content.length) {
    pushTextWithTables(content.slice(lastIndex));
  }
  return segments;
}

function CodeArtifact({ lang, code }: { lang: string; code: string }) {
  const isHtml = lang === "html" || lang === "artifact-html";
  const isDiff = lang === "diff";
  const [viewMode, setViewMode] = useState<"preview" | "source">(isHtml ? "preview" : "source");
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    navigator.clipboard?.writeText(code).catch(() => {});
    setCopied(true);
    setTimeout(() => setCopied(false), 1200);
  };

  return (
    <div
      style={{
        margin: "6px 0",
        border: "1px solid var(--border)",
        borderRadius: 6,
        overflow: "hidden",
        background: "var(--bg)",
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "4px 8px",
          background: "var(--elevated)",
          borderBottom: "1px solid var(--border)",
          fontSize: 10,
          color: "var(--muted)",
        }}
      >
        <span style={{ fontFamily: "monospace", textTransform: "uppercase" }}>
          {lang || "code"}
        </span>
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
          {isHtml && (
            <>
              <button
                type="button"
                onClick={() => setViewMode("preview")}
                style={{
                  padding: "2px 8px",
                  fontSize: 10,
                  borderColor: viewMode === "preview" ? "var(--cyan)" : "var(--border)",
                  color: viewMode === "preview" ? "var(--cyan)" : "var(--muted)",
                }}
              >
                Preview
              </button>
              <button
                type="button"
                onClick={() => setViewMode("source")}
                style={{
                  padding: "2px 8px",
                  fontSize: 10,
                  borderColor: viewMode === "source" ? "var(--cyan)" : "var(--border)",
                  color: viewMode === "source" ? "var(--cyan)" : "var(--muted)",
                }}
              >
                Source
              </button>
            </>
          )}
          <button
            type="button"
            onClick={handleCopy}
            aria-label="Copy code"
            style={{ padding: "2px 6px", fontSize: 10, display: "inline-flex", alignItems: "center", gap: 3 }}
          >
            {copied ? <Check size={10} /> : <Copy size={10} />}
            {copied ? "Copied" : "Copy"}
          </button>
        </div>
      </div>

      {isHtml && viewMode === "preview" ? (
        <iframe
          sandbox=""
          srcDoc={code}
          title="HTML Artifact Preview"
          style={{
            width: "100%",
            minHeight: 160,
            border: "none",
            background: "#ffffff",
            display: "block",
          }}
        />
      ) : isDiff ? (
        <pre style={{ margin: 0, padding: 8, fontSize: 11, fontFamily: "monospace", overflowX: "auto" }}>
          {code.split("\n").map((line, i) => {
            let color = "var(--text)";
            let bg = "transparent";
            if (line.startsWith("+") && !line.startsWith("+++")) {
              color = "var(--green)";
              bg = "rgba(29, 209, 161, 0.08)";
            } else if (line.startsWith("-") && !line.startsWith("---")) {
              color = "var(--red)";
              bg = "rgba(255, 107, 107, 0.08)";
            } else if (line.startsWith("@@")) {
              color = "var(--cyan)";
            }
            return (
              <div key={i} style={{ color, background: bg, padding: "0 4px" }}>
                {line || " "}
              </div>
            );
          })}
        </pre>
      ) : (
        <pre style={{ margin: 0, padding: 8, fontSize: 11, fontFamily: "monospace", overflowX: "auto", color: "var(--text)" }}>
          {code}
        </pre>
      )}
    </div>
  );
}

export function ArtifactBlock({ content }: Props) {
  if (!content.includes("```") && !content.includes("|")) {
    return <>{content}</>;
  }
  const segments = parseSegments(content);
  if (segments.length === 1 && segments[0].kind === "text") {
    return <>{content}</>;
  }
  return (
    <div>
      {segments.map((seg, idx) => {
        if (seg.kind === "code") {
          return <CodeArtifact key={idx} lang={seg.lang} code={seg.code} />;
        }
        if (seg.kind === "table") {
          return (
            <div key={idx} style={{ overflowX: "auto", margin: "6px 0" }}>
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 11 }}>
                <thead>
                  <tr>
                    {seg.headers.map((h, hi) => (
                      <th
                        key={hi}
                        style={{
                          textAlign: "left",
                          padding: "5px 8px",
                          border: "1px solid var(--border)",
                          background: "var(--elevated)",
                          color: "var(--amber)",
                        }}
                      >
                        {h}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {seg.rows.map((row, ri) => (
                    <tr key={ri}>
                      {row.map((cell, ci) => (
                        <td
                          key={ci}
                          style={{
                            padding: "5px 8px",
                            border: "1px solid var(--border)",
                            color: "var(--text)",
                          }}
                        >
                          {cell}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        return (
          <span key={idx} style={{ whiteSpace: "pre-wrap" }}>
            {seg.text}
          </span>
        );
      })}
    </div>
  );
}
