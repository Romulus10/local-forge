import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  createLLMProvider,
  listLLMProviders,
  listLLMRoutes,
  upsertLLMRoute,
} from "../api";
import type { LLMProvider } from "../types";
import { LLMSettingsModal } from "./LLMSettingsModal";

vi.mock("../api", () => ({
  createLLMProvider: vi.fn(),
  deleteLLMProvider: vi.fn(),
  deleteLLMRoute: vi.fn(),
  listLLMProviders: vi.fn(),
  listLLMRoutes: vi.fn(),
  listProviderModels: vi.fn(),
  testLLMProvider: vi.fn(),
  updateLLMProvider: vi.fn(),
  upsertLLMRoute: vi.fn(),
}));

const provider: LLMProvider = {
  id: 1,
  name: "Local model",
  base_url: "http://localhost:8080/v1",
  api_key_masked: "",
  has_api_key: false,
  default_model: "qwen-local",
  ctx_size: 16384,
  max_concurrency: 1,
  is_default: true,
  created_at: "",
  updated_at: "",
};

describe("LLMSettingsModal", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("traps keyboard focus, closes on Escape, and restores focus", async () => {
    vi.mocked(listLLMProviders).mockResolvedValue([provider]);
    vi.mocked(listLLMRoutes).mockResolvedValue({ routes: [], known_route_keys: ["chat"] });

    const onClose = vi.fn();
    const { rerender } = render(
      <>
        <button type="button">Open settings</button>
        <LLMSettingsModal open={false} onClose={onClose} />
      </>
    );

    const opener = screen.getByRole("button", { name: "Open settings" });
    opener.focus();
    rerender(
      <>
        <button type="button">Open settings</button>
        <LLMSettingsModal open onClose={onClose} />
      </>
    );
    const dialog = screen.getByRole("dialog", { name: "LLM Providers & Routing" });
    expect(document.activeElement).toBe(dialog);

    const lastFocusable = within(dialog).getByRole("button", { name: "+ Add Provider" });
    fireEvent.keyDown(document, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(lastFocusable);

    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalledOnce();
    rerender(
      <>
        <button type="button">Open settings</button>
        <LLMSettingsModal open={false} onClose={onClose} />
      </>
    );
    expect(document.activeElement).toBe(opener);
  });

  it("renders the provider management dialog and allows adding a provider", async () => {
    vi.mocked(listLLMProviders).mockResolvedValue([provider]);
    vi.mocked(listLLMRoutes).mockResolvedValue({ routes: [], known_route_keys: ["chat"] });
    vi.mocked(createLLMProvider).mockResolvedValue({ ...provider, id: 2, name: "Remote" });

    render(<LLMSettingsModal open onClose={vi.fn()} />);

    expect((await screen.findAllByRole("dialog", { name: "LLM Providers & Routing" })).length).toBeGreaterThan(0);
    expect(await screen.findByText("http://localhost:8080/v1")).toBeTruthy();
    expect(screen.getByText(/Concurrency: 1/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "+ Add Provider" }));
    fireEvent.change(screen.getByPlaceholderText("Name (e.g. OpenRouter)"), {
      target: { value: "Remote" },
    });
    fireEvent.change(screen.getByPlaceholderText("Base URL (e.g. https://openrouter.ai/api/v1)"), {
      target: { value: "https://api.example.com/v1" },
    });
    fireEvent.change(screen.getByPlaceholderText("Default Model (e.g. anthropic/claude-3.5-sonnet)"), {
      target: { value: "example-model" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => {
      expect(createLLMProvider).toHaveBeenCalledWith(expect.objectContaining({
        name: "Remote",
        base_url: "https://api.example.com/v1",
        default_model: "example-model",
      }));
    });
    const payload = vi.mocked(createLLMProvider).mock.calls[0][0];
    expect("max_concurrency" in payload).toBe(false);
  });

  it("sends max_concurrency when specified in the provider form", async () => {
    vi.mocked(listLLMProviders).mockResolvedValue([provider]);
    vi.mocked(listLLMRoutes).mockResolvedValue({ routes: [], known_route_keys: ["chat"] });
    vi.mocked(createLLMProvider).mockResolvedValue({ ...provider, id: 2, name: "Remote", max_concurrency: 4 });

    render(<LLMSettingsModal open onClose={vi.fn()} />);

    expect(await screen.findByText(/Concurrency: 1/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "+ Add Provider" }));
    fireEvent.change(screen.getByPlaceholderText("Name (e.g. OpenRouter)"), {
      target: { value: "Remote" },
    });
    fireEvent.change(screen.getByPlaceholderText("Base URL (e.g. https://openrouter.ai/api/v1)"), {
      target: { value: "https://api.example.com/v1" },
    });
    fireEvent.change(screen.getByPlaceholderText("Default Model (e.g. anthropic/claude-3.5-sonnet)"), {
      target: { value: "example-model" },
    });
    fireEvent.change(screen.getByPlaceholderText("Auto (1 local / 4 remote)"), {
      target: { value: "4" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => {
      expect(createLLMProvider).toHaveBeenCalledWith(expect.objectContaining({
        name: "Remote",
        base_url: "https://api.example.com/v1",
        default_model: "example-model",
        max_concurrency: 4,
      }));
    });
  });

  it("switches to routing and saves a route draft", async () => {
    vi.mocked(listLLMProviders).mockResolvedValue([provider]);
    vi.mocked(listLLMRoutes).mockResolvedValue({ routes: [], known_route_keys: ["chat"] });
    vi.mocked(upsertLLMRoute).mockResolvedValue({
      route_key: "chat",
      provider_id: 1,
      provider_name: provider.name,
      model_name: "qwen-local",
      ctx_size: null,
      updated_at: "",
    });

    render(<LLMSettingsModal open onClose={vi.fn()} />);
    fireEvent.click(screen.getAllByRole("button", { name: "Column Routing (0)" })[0]);
    expect(await screen.findByText("Chat & Mind Map")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(upsertLLMRoute).toHaveBeenCalledWith("chat", {
        provider_id: 1,
        model_name: "qwen-local",
        ctx_size: null,
      });
    });
  });
});