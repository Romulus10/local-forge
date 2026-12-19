import React, { useEffect, useRef, useState } from "react";
import {
  createLLMProvider,
  deleteLLMProvider,
  deleteLLMRoute,
  listLLMProviders,
  listLLMRoutes,
  listProviderModels,
  testLLMProvider,
  updateLLMProvider,
  upsertLLMRoute,
} from "../api";
import type { LLMProvider, LLMRoute } from "../types";

interface Props {
  open: boolean;
  onClose: () => void;
}

const ROUTE_LABELS: Record<string, string> = {
  default: "Global Default",
  chat: "Chat & Mind Map",
  triage: "Triage Column",
  breakdown: "Breakdown Column",
  in_progress: "In Progress (Execution)",
  reviewing: "Reviewing Column",
  memory: "Memory & Skills",
};

export const LLMSettingsModal: React.FC<Props> = ({ open, onClose }) => {
  const [tab, setTab] = useState<"providers" | "routing">("providers");
  const dialogRef = useRef<HTMLElement>(null);
  const previouslyFocusedRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const [providers, setProviders] = useState<LLMProvider[]>([]);
  const [routes, setRoutes] = useState<LLMRoute[]>([]);
  const [knownKeys, setKnownKeys] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<number, { ok: boolean; msg: string }>>({});
  const [modelsByProvider, setModelsByProvider] = useState<Record<number, string[]>>({});

  // Provider form state
  const [editingId, setEditingId] = useState<number | null>(null);
  const [name, setName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [defaultModel, setDefaultModel] = useState("");
  const [ctxSize, setCtxSize] = useState("16384");
  const [isDefault, setIsDefault] = useState(false);
  const [savingProvider, setSavingProvider] = useState(false);

  // Route draft state
  const [routeDrafts, setRouteDrafts] = useState<
    Record<string, { provider_id: number; model_name: string; ctx_size: string }>
  >({});

  const loadAll = async () => {
    setError(null);
    try {
      const [provs, routeRes] = await Promise.all([listLLMProviders(), listLLMRoutes()]);
      setProviders(provs);
      setRoutes(routeRes.routes);
      setKnownKeys(routeRes.known_route_keys);

      const defaultProv = provs.find((p) => p.is_default) || provs[0];
      const drafts: Record<string, { provider_id: number; model_name: string; ctx_size: string }> = {};
      for (const key of routeRes.known_route_keys) {
        const existing = routeRes.routes.find((r) => r.route_key === key);
        if (existing) {
          drafts[key] = {
            provider_id: existing.provider_id,
            model_name: existing.model_name,
            ctx_size: existing.ctx_size ? String(existing.ctx_size) : "",
          };
        } else if (defaultProv) {
          drafts[key] = {
            provider_id: defaultProv.id,
            model_name: defaultProv.default_model,
            ctx_size: "",
          };
        }
      }
      setRouteDrafts(drafts);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load LLM settings");
    }
  };

  useEffect(() => {
    if (!open) return;

    previouslyFocusedRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = dialogRef.current;
    const getFocusableElements = () =>
      Array.from(dialog?.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      ) ?? []).filter((element) => element.getAttribute("aria-hidden") !== "true");

    dialog?.focus();
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;

      const focusable = getFocusableElements();
      if (focusable.length === 0) {
        event.preventDefault();
        dialog?.focus();
        return;
      }

      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      previouslyFocusedRef.current?.focus();
    };
  }, [open]);

  useEffect(() => {
    if (open) {
      loadAll();
    }
  }, [open]);

  if (!open) return null;

  const resetForm = () => {
    setEditingId(null);
    setName("");
    setBaseUrl("");
    setApiKey("");
    setDefaultModel("");
    setCtxSize("16384");
    setIsDefault(false);
  };

  const handleEditProvider = (p: LLMProvider) => {
    setEditingId(p.id);
    setName(p.name);
    setBaseUrl(p.base_url);
    setApiKey("");
    setDefaultModel(p.default_model);
    setCtxSize(String(p.ctx_size));
    setIsDefault(p.is_default);
  };

  const handleSaveProvider = async (e: React.FormEvent) => {
    e.preventDefault();
    setSavingProvider(true);
    setError(null);
    try {
      const parsedCtx = Math.max(1024, parseInt(ctxSize, 10) || 16384);
      if (editingId !== null) {
        await updateLLMProvider(editingId, {
          name,
          base_url: baseUrl,
          ...(apiKey !== "" ? { api_key: apiKey } : {}),
          default_model: defaultModel,
          ctx_size: parsedCtx,
          is_default: isDefault,
        });
      } else {
        await createLLMProvider({
          name,
          base_url: baseUrl,
          api_key: apiKey,
          default_model: defaultModel,
          ctx_size: parsedCtx,
          is_default: isDefault,
        });
      }
      resetForm();
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save provider");
    } finally {
      setSavingProvider(false);
    }
  };

  const handleTestProvider = async (id: number) => {
    setTestResults((prev) => ({ ...prev, [id]: { ok: true, msg: "Testing..." } }));
    try {
      const res = await testLLMProvider(id);
      if (res.ok) {
        setModelsByProvider((prev) => ({ ...prev, [id]: res.models }));
        setTestResults((prev) => ({
          ...prev,
          [id]: { ok: true, msg: `Connected (${res.models.length} models)` },
        }));
      } else {
        setTestResults((prev) => ({
          ...prev,
          [id]: { ok: false, msg: res.error || "Connection failed" },
        }));
      }
    } catch (err) {
      setTestResults((prev) => ({
        ...prev,
        [id]: { ok: false, msg: err instanceof Error ? err.message : "Test failed" },
      }));
    }
  };

  const handleDeleteProvider = async (id: number) => {
    setError(null);
    try {
      await deleteLLMProvider(id);
      if (editingId === id) resetForm();
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete provider");
    }
  };

  const handleFetchModels = async (providerId: number) => {
    if (modelsByProvider[providerId]) return;
    try {
      const res = await listProviderModels(providerId);
      if (res.models.length > 0) {
        setModelsByProvider((prev) => ({ ...prev, [providerId]: res.models }));
      }
    } catch {
      // Manual entry fallback
    }
  };

  const handleSaveRoute = async (routeKey: string) => {
    const draft = routeDrafts[routeKey];
    if (!draft) return;
    setError(null);
    try {
      await upsertLLMRoute(routeKey, {
        provider_id: draft.provider_id,
        model_name: draft.model_name,
        ctx_size: draft.ctx_size.trim() ? parseInt(draft.ctx_size, 10) : null,
      });
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save route");
    }
  };

  const handleResetRoute = async (routeKey: string) => {
    setError(null);
    try {
      await deleteLLMRoute(routeKey);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to reset route");
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-3 sm:p-6">
      <section ref={dialogRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="llm-settings-title" className="flex max-h-[92dvh] w-full max-w-5xl min-w-0 flex-col overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--panel)] text-[var(--text)] shadow-2xl">
        <div className="flex shrink-0 items-center justify-between gap-4 border-b border-[var(--border)] px-4 py-3 sm:px-6">
          <div className="min-w-0">
            <h2 id="llm-settings-title" className="text-base font-semibold">LLM Providers &amp; Routing</h2>
            <p className="mt-0.5 text-xs text-[var(--muted)]">Manage model connections and per-workflow defaults.</p>
          </div>
          <button
            onClick={onClose}
            className="shrink-0 rounded border border-[var(--border)] px-3 py-1.5 text-xs text-[var(--muted)] hover:bg-[var(--elevated)] hover:text-[var(--text)]"
          >
            Close
          </button>
        </div>

        <div className="flex shrink-0 gap-2 border-b border-[var(--border)] px-4 pt-2 sm:px-6">
          <button
            onClick={() => setTab("providers")}
            className={`border-b-2 px-3 py-1.5 text-xs font-medium ${
              tab === "providers"
                ? "border-[var(--amber)] text-[var(--amber)]"
                : "border-transparent text-[var(--muted)] hover:text-[var(--text)]"
            }`}
          >
            Providers ({providers.length})
          </button>
          <button
            onClick={() => setTab("routing")}
            className={`border-b-2 px-3 py-1.5 text-xs font-medium ${
              tab === "routing"
                ? "border-[var(--amber)] text-[var(--amber)]"
                : "border-transparent text-[var(--muted)] hover:text-[var(--text)]"
            }`}
          >
            Column Routing ({routes.length})
          </button>
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-x-hidden overflow-y-auto p-4 sm:p-6">
          {error && (
            <div role="alert" className="break-words rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-[var(--red)]">
              {error}
            </div>
          )}

          {tab === "providers" ? (
            <>
              <div className="space-y-2">
                {providers.length === 0 && <p className="rounded-lg border border-dashed border-[var(--border)] p-4 text-sm text-[var(--muted)]">No providers configured yet. Add one below to get started.</p>}
                {providers.map((p) => (
                  <div
                    key={p.id}
                    className="flex min-w-0 flex-col justify-between gap-3 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 sm:flex-row sm:items-center"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex min-w-0 flex-wrap items-center gap-2">
                        <span className="break-words text-sm font-medium">{p.name}</span>
                        {p.is_default && (
                          <span className="rounded bg-[var(--amber)]/15 px-1.5 py-0.5 text-[10px] text-[var(--amber)]">
                            Default
                          </span>
                        )}
                        {p.has_api_key && (
                          <span className="max-w-full truncate rounded bg-[var(--elevated)] px-1.5 py-0.5 text-[10px] text-[var(--muted)]">
                            Key: {p.api_key_masked}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 break-all text-xs leading-relaxed text-[var(--muted)]">
                        <span className="block">{p.base_url}</span>
                        <span className="block">Model: {p.default_model || "(none)"} · Context: {p.ctx_size}</span>
                      </div>
                      {testResults[p.id] && (
                        <div
                          className={`mt-1 text-[11px] ${
                            testResults[p.id].ok ? "text-[var(--green)]" : "text-[var(--red)]"
                          }`}
                        >
                          {testResults[p.id].msg}
                        </div>
                      )}
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => handleTestProvider(p.id)}
                        className="rounded border border-[var(--border)] px-2 py-1 text-xs hover:bg-[var(--elevated)]"
                      >
                        Test
                      </button>
                      <button
                        type="button"
                        onClick={() => handleEditProvider(p)}
                        className="rounded border border-[var(--border)] px-2 py-1 text-xs hover:bg-[var(--elevated)]"
                      >
                        Edit
                      </button>
                      <button
                        type="button"
                        disabled={providers.length <= 1}
                        onClick={() => handleDeleteProvider(p.id)}
                        className="rounded border border-red-500/40 px-2 py-1 text-xs text-[var(--red)] hover:bg-red-500/10 disabled:opacity-40"
                      >
                        Delete
                      </button>
                    </div>
                  </div>
                ))}
              </div>

              <form
                onSubmit={handleSaveProvider}
                className="min-w-0 space-y-4 rounded-lg border border-[var(--border)] bg-[var(--elevated)]/50 p-4"
              >
                <div className="flex items-center justify-between">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
                    {editingId !== null ? "Edit Provider" : "Add OpenAI-Compatible Provider"}
                  </h3>
                  {editingId !== null && (
                    <button
                      type="button"
                      onClick={resetForm}
                      className="text-xs text-[var(--muted)] hover:text-[var(--text)]"
                    >
                      Cancel Edit
                    </button>
                  )}
                </div>
                <div className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">
                  <input
                    required
                    placeholder="Name (e.g. OpenRouter)"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm"
                  />
                  <input
                    required
                    placeholder="Base URL (e.g. https://openrouter.ai/api/v1)"
                    value={baseUrl}
                    onChange={(e) => setBaseUrl(e.target.value)}
                    className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm"
                  />
                  <input
                    type="password"
                    placeholder={
                      editingId !== null
                        ? "API Key (leave blank to keep existing, or $ENV_VAR)"
                        : "API Key (optional, or $ENV_VAR)"
                    }
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                    className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm"
                  />
                  <input
                    placeholder="Default Model (e.g. anthropic/claude-3.5-sonnet)"
                    value={defaultModel}
                    onChange={(e) => setDefaultModel(e.target.value)}
                    className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm"
                  />
                  <input
                    type="number"
                    min={1024}
                    placeholder="Context Size (e.g. 16384)"
                    value={ctxSize}
                    onChange={(e) => setCtxSize(e.target.value)}
                    className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm"
                  />
                  <label className="flex min-w-0 items-center gap-2 text-sm text-[var(--text)]">
                    <input
                      type="checkbox"
                      checked={isDefault}
                      onChange={(e) => setIsDefault(e.target.checked)}
                    />
                    Set as default provider
                  </label>
                </div>
                <button
                  type="submit"
                  disabled={savingProvider}
                  className="primary rounded px-4 py-2 text-sm font-medium disabled:opacity-50"
                >
                  {savingProvider ? "Saving..." : editingId !== null ? "Update Provider" : "Add Provider"}
                </button>
              </form>
            </>
          ) : (
            <div className="space-y-3">
              {knownKeys.length === 0 && <p className="rounded-lg border border-dashed border-[var(--border)] p-4 text-sm text-[var(--muted)]">No routing options are available.</p>}
              {knownKeys.map((key) => {
                const draft = routeDrafts[key];
                const isOverridden = routes.some((r) => r.route_key === key);
                const models = draft ? modelsByProvider[draft.provider_id] || [] : [];
                return (
                  <div
                    key={key}
                    className="grid min-w-0 grid-cols-1 items-center gap-3 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 sm:grid-cols-2 lg:grid-cols-[minmax(10rem,1fr)_minmax(10rem,1fr)_minmax(8rem,1.4fr)_minmax(6rem,0.65fr)_auto]"
                  >
                    <div className="min-w-0 text-sm font-medium">
                      {ROUTE_LABELS[key] || key}
                      {!isOverridden && (
                        <span className="ml-1.5 text-xs text-[var(--muted)]">(inherited)</span>
                      )}
                    </div>
                    {draft && (
                      <>
                        <select
                          aria-label={`Provider for ${key}`}
                          value={draft.provider_id}
                          onChange={(e) => {
                            const pid = Number(e.target.value);
                            const prov = providers.find((p) => p.id === pid);
                            handleFetchModels(pid);
                            setRouteDrafts((prev) => ({
                              ...prev,
                              [key]: {
                                ...prev[key],
                                provider_id: pid,
                                model_name: prov?.default_model || prev[key].model_name,
                              },
                            }));
                          }}
                          className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--panel)] px-3 py-2 text-sm"
                        >
                          {providers.map((p) => (
                            <option key={p.id} value={p.id}>
                              {p.name}
                            </option>
                          ))}
                        </select>
                        <input
                          list={`models-${key}-${draft.provider_id}`}
                          aria-label={`Model for ${key}`}
                          placeholder="Model ID"
                          value={draft.model_name}
                          onFocus={() => handleFetchModels(draft.provider_id)}
                          onChange={(e) =>
                            setRouteDrafts((prev) => ({
                              ...prev,
                              [key]: { ...prev[key], model_name: e.target.value },
                            }))
                          }
                          className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--panel)] px-3 py-2 text-sm"
                        />
                        <datalist id={`models-${key}-${draft.provider_id}`}>
                          {models.map((m) => (
                            <option key={m} value={m} />
                          ))}
                        </datalist>
                        <input
                          type="number"
                          placeholder="Ctx (auto)"
                          value={draft.ctx_size}
                          onChange={(e) =>
                            setRouteDrafts((prev) => ({
                              ...prev,
                              [key]: { ...prev[key], ctx_size: e.target.value },
                            }))
                          }
                          className="w-full min-w-0 rounded-lg border border-[var(--border)] bg-[var(--panel)] px-3 py-2 text-sm"
                        />
                        <button
                          type="button"
                          onClick={() => handleSaveRoute(key)}
                          className="primary rounded px-3 py-2 text-sm"
                        >
                          Save
                        </button>
                        {isOverridden && (
                          <button
                            type="button"
                            onClick={() => handleResetRoute(key)}
                            className="rounded border border-[var(--border)] px-3 py-2 text-sm text-[var(--muted)] hover:bg-[var(--elevated)]"
                          >
                            Reset
                          </button>
                        )}
                      </>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </section>
    </div>
  );
};
