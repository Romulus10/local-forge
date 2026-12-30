import React from "react";
import type { PendingApproval } from "../types";

interface Props {
  approvals: PendingApproval[];
  onResolve: (approvalId: string, approved: boolean) => void;
}

export const ApprovalBanner: React.FC<Props> = ({ approvals, onResolve }) => {
  if (approvals.length === 0) return null;

  return (
    <div
      role="region"
      aria-label="Pending Tool Approvals"
      style={{
        margin: "8px 14px",
        padding: "10px 14px",
        borderRadius: 8,
        border: "1px solid var(--amber)",
        background: "rgba(255, 159, 67, 0.12)",
        color: "var(--text)",
        fontSize: 13,
      }}
    >
      <div style={{ marginBottom: 8, fontWeight: 700, color: "var(--amber)", fontSize: 12 }}>
        Tool Approval Required ({approvals.length})
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        {approvals.map((item) => (
          <div
            key={item.approval_id}
            style={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 10,
              padding: "8px 10px",
              borderRadius: 6,
              background: "var(--bg)",
              border: "1px solid var(--border)",
            }}
          >
            <div style={{ minWidth: 0, flex: 1 }}>
              <span style={{ fontFamily: "monospace", fontWeight: 600, color: "var(--amber)" }}>
                {item.tool_name}
              </span>
              <span
                style={{
                  marginLeft: 8,
                  padding: "2px 6px",
                  borderRadius: 4,
                  fontSize: 10,
                  fontWeight: 600,
                  background: "var(--elevated)",
                  border: "1px solid var(--border)",
                  color: "var(--muted)",
                }}
              >
                {item.tier}
              </span>
              <pre
                style={{
                  margin: "4px 0 0",
                  fontSize: 11,
                  color: "var(--muted)",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {JSON.stringify(item.arguments)}
              </pre>
            </div>
            <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
              <button
                type="button"
                onClick={() => onResolve(item.approval_id, true)}
                style={{
                  background: "var(--green)",
                  borderColor: "var(--green)",
                  color: "#0b0d13",
                  fontWeight: 600,
                  padding: "4px 12px",
                }}
              >
                Approve
              </button>
              <button
                type="button"
                onClick={() => onResolve(item.approval_id, false)}
                style={{
                  background: "rgba(255, 107, 107, 0.16)",
                  borderColor: "var(--red)",
                  color: "var(--red)",
                  fontWeight: 600,
                  padding: "4px 12px",
                }}
              >
                Deny
              </button>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
};
