import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import QueueBar from "./QueueBar";

describe("QueueBar", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("polls every 5s and ticks down retry_in_seconds every 1s", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-14T16:00:00.000Z"));

    const getQueueSpy = vi.spyOn(api, "getQueue").mockResolvedValue({
      current: null,
      pending: [
        {
          card_id: 12,
          project_id: 1,
          title: "Retryable task",
          stage: "ready",
          stage_label: "Ready",
          position: 1,
          priority: 1,
          retry_count: 2,
          retry_in_seconds: 10,
          last_error: "LLM timeout",
        },
      ],
      llm: {
        state: "ready",
        connected: true,
        in_flight: false,
        queued: 0,
      },
    });

    render(<QueueBar refreshKey={0} onJumpToCard={vi.fn()} />);

    // Flush initial load() promise
    await act(async () => {
      await Promise.resolve();
    });

    expect(getQueueSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("queue-retry-12").textContent).toContain("retry #2 · 10s");

    // Advance 3 seconds -> 1s countdown interval updates remainingSec to 7s
    await act(async () => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByTestId("queue-retry-12").textContent).toContain("retry #2 · 7s");

    // Advance 2 more seconds (total 5s) -> 5s polling interval fires getQueue again
    await act(async () => {
      vi.advanceTimersByTime(2000);
      await Promise.resolve();
    });
    expect(getQueueSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("queue-retry-12").textContent).toContain("retry #2 · 10s");
  });

  it("pauses and resumes Ready execution", async () => {
    vi.spyOn(api, "getQueue").mockResolvedValue({
      current: null,
      pending: [],
      execution_enabled: true,
      llm: { state: "ready", connected: true, in_flight: false, queued: 0 },
    });
    const toggleSpy = vi.spyOn(api, "setExecutionEnabled").mockImplementation(async (enabled) => ({ enabled }));

    render(<QueueBar refreshKey={0} onJumpToCard={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Pause Ready execution" })).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "Pause Ready execution" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Resume Ready execution" })).toBeTruthy());
    expect(toggleSpy).toHaveBeenLastCalledWith(false);

    fireEvent.click(screen.getByRole("button", { name: "Resume Ready execution" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Pause Ready execution" })).toBeTruthy());
    expect(toggleSpy).toHaveBeenLastCalledWith(true);
  });
});
