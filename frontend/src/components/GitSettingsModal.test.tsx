import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { GitSettingsModal } from "./GitSettingsModal";

describe("GitSettingsModal", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("loads settings, saves updated author and token, and closes", async () => {
    vi.spyOn(api, "getGitSettings").mockResolvedValue({
      author_name: "Alice",
      author_email: "alice@example.com",
      has_token: true,
      token_preview: "ghp_...1234",
    });
    const saveSpy = vi.spyOn(api, "saveGitSettings").mockResolvedValue({
      author_name: "Bob",
      author_email: "bob@example.com",
      has_token: true,
      token_preview: "ghp_...9999",
    });
    const onClose = vi.fn();

    render(<GitSettingsModal onClose={onClose} />);

    const nameInput = (await screen.findByPlaceholderText("Local Forge")) as HTMLInputElement;
    const emailInput = screen.getByPlaceholderText("dev@example.com") as HTMLInputElement;
    expect(nameInput.value).toBe("Alice");
    expect(emailInput.value).toBe("alice@example.com");
    expect(screen.getByText("Saved (ghp_...1234)")).toBeTruthy();

    fireEvent.change(nameInput, { target: { value: "Bob" } });
    fireEvent.change(emailInput, { target: { value: "bob@example.com" } });
    fireEvent.change(screen.getByPlaceholderText("Enter new token to replace..."), {
      target: { value: "ghp_newtoken9999" },
    });

    fireEvent.click(screen.getByRole("button", { name: /save git settings/i }));

    await waitFor(() => {
      expect(saveSpy).toHaveBeenCalledWith({
        author_name: "Bob",
        author_email: "bob@example.com",
        https_token: "ghp_newtoken9999",
      });
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });

  it("clears saved token when Clear is clicked", async () => {
    vi.spyOn(api, "getGitSettings").mockResolvedValue({
      author_name: "Alice",
      author_email: "alice@example.com",
      has_token: true,
      token_preview: "ghp_...1234",
    });
    const saveSpy = vi.spyOn(api, "saveGitSettings").mockResolvedValue({
      author_name: "Alice",
      author_email: "alice@example.com",
      has_token: false,
      token_preview: "",
    });

    render(<GitSettingsModal onClose={vi.fn()} />);

    const clearBtn = await screen.findByRole("button", { name: /clear/i });
    fireEvent.click(clearBtn);

    await waitFor(() => {
      expect(saveSpy).toHaveBeenCalledWith({ https_token: "" });
    });
  });
});
