import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApprovalBanner } from "./ApprovalBanner";

describe("ApprovalBanner", () => {
  it("renders nothing when there are no pending approvals", () => {
    const { container } = render(<ApprovalBanner approvals={[]} onResolve={vi.fn()} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders pending approvals and calls onResolve for Approve and Deny", () => {
    const onResolve = vi.fn();
    render(
      <ApprovalBanner
        approvals={[
          {
            approval_id: "apr-1",
            tool_name: "run_command",
            arguments: { command: "rm -rf /tmp/test" },
            tier: "system_exec",
          },
        ]}
        onResolve={onResolve}
      />
    );

    expect(screen.getByText(/Tool Approval Required \(1\)/)).toBeTruthy();
    expect(screen.getByText("run_command")).toBeTruthy();
    expect(screen.getByText("system_exec")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(onResolve).toHaveBeenCalledWith("apr-1", true);

    fireEvent.click(screen.getByRole("button", { name: "Deny" }));
    expect(onResolve).toHaveBeenCalledWith("apr-1", false);
  });
});
