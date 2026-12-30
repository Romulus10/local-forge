import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ArtifactBlock } from "./ArtifactBlock";

describe("ArtifactBlock", () => {
  afterEach(() => cleanup());

  it("renders colored diff lines", () => {
    const content = "Here is the diff:\n```diff\n@@ -1 +1 @@\n-old line\n+new line\n```";
    render(<ArtifactBlock content={content} />);
    expect(screen.getByText("+new line")).toBeTruthy();
    expect(screen.getByText("-old line")).toBeTruthy();
    expect(screen.getByText("@@ -1 +1 @@")).toBeTruthy();
  });

  it("renders sandboxed HTML iframe preview and toggles to source", () => {
    const content = "```html\n<h1>Safe Preview</h1>\n```";
    render(<ArtifactBlock content={content} />);
    const iframe = screen.getByTitle("HTML Artifact Preview") as HTMLIFrameElement;
    expect(iframe).toBeTruthy();
    expect(iframe.getAttribute("sandbox")).toBe("");

    fireEvent.click(screen.getByRole("button", { name: "Source" }));
    expect(screen.getByText("<h1>Safe Preview</h1>")).toBeTruthy();
  });

  it("renders markdown pipe tables", () => {
    const content = "| Name | Role |\n| --- | --- |\n| Alice | Admin |";
    render(<ArtifactBlock content={content} />);
    expect(screen.getByText("Name")).toBeTruthy();
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.getByText("Admin")).toBeTruthy();
  });
});
