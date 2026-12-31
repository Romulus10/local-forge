import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";

describe("api client", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("returns parsed JSON on 200 OK", async () => {
    const payload = { status: "ok", llm_connected: true, model: "qwen3.5" };
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
    );
    vi.stubGlobal("fetch", fetchMock);

    const res = await api.health();
    expect(res).toEqual(payload);
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/health",
      expect.objectContaining({
        headers: { "Content-Type": "application/json" },
      })
    );
  });

  it("extracts detail from 409 JSON error response", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: "Card is blocked by dependency #1" }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      })
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.updateCard(1, { status: "in_progress" })).rejects.toThrow(
      "Card is blocked by dependency #1"
    );
  });

  it("preserves raw text/HTML on 500 error response", async () => {
    const html = "<html><body>Internal Server Error</body></html>";
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(html, {
        status: 500,
        headers: { "Content-Type": "text/html" },
      })
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.listProjects()).rejects.toThrow(html);
  });

  it("falls back to status message when error body is empty", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response("", { status: 502 }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.listProjects()).rejects.toThrow("Request failed (502)");
  });

  it("builds query params for listAllCards, listCards, and listMessages", async () => {
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        new Response(JSON.stringify([]), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      )
    );
    vi.stubGlobal("fetch", fetchMock);

    await api.listAllCards(42, true);
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/cards?project_id=42&include_archived=true",
      expect.any(Object)
    );

    await api.listAllCards(null, false);
    expect(fetchMock).toHaveBeenLastCalledWith("/api/cards", expect.any(Object));

    await api.listCards(7, true);
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/projects/7/cards?include_archived=true",
      expect.any(Object)
    );

    await api.listMessages(7, 99);
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/projects/7/messages?card_id=99",
      expect.any(Object)
    );

    await api.listMessages(7, null);
    expect(fetchMock).toHaveBeenLastCalledWith("/api/projects/7/messages", expect.any(Object));
  });

  it("builds POST requests for archiveMergedCards with optional project_id", async () => {
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        new Response(JSON.stringify({ ok: true, archived_ids: [1, 2] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      )
    );
    vi.stubGlobal("fetch", fetchMock);

    await api.archiveMergedCards();
    expect(fetchMock).toHaveBeenLastCalledWith("/api/cards/archive-merged", expect.objectContaining({ method: "POST" }));

    await api.archiveMergedCards(42);
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/cards/archive-merged?project_id=42",
      expect.objectContaining({ method: "POST" })
    );
  });
});
