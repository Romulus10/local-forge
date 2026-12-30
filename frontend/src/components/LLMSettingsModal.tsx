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
  const [maxConcurrency, setMaxConcurrency] = useState("");
  const [isDefault, setIsDefault] = useState(false);
  const [savingProvider, setSavingProvider] = useState(false);
  const [showForm, setShowForm] = useState(false);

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
    setMaxConcurrency("");
    setIsDefault(false);
    setShowForm(false);
  };

  const handleEditProvider = (p: LLMProvider) => {
    setEditingId(p.id);
    setName(p.name);
    setBaseUrl(p.base_url);
    setApiKey("");
    setDefaultModel(p.default_model);
    setCtxSize(String(p.ctx_size));
    setMaxConcurrency(String(p.max_concurrency ?? 1));
    setIsDefault(p.is_default);
    setShowForm(true);
  };

  const handleSaveProvider = async (e: React.FormEvent) => {
    e.preventDefault();
    setSavingProvider(true);
    setError(null);
    try {
      const parsedCtx = Math.max(1024, parseInt(ctxSize, 10) || 16384);
      const parsedConcurrency = maxConcurrency.trim() ? Math.max(1, parseInt(maxConcurrency, 10) || 1) : undefined;
      if (editingId !== null) {
        await updateLLMProvider(editingId, {
          name,
          base_url: baseUrl,
          ...(apiKey !== "" ? { api_key: apiKey } : {}),
          default_model: defaultModel,
          ctx_size: parsedCtx,
          ...(parsedConcurrency !== undefined ? { max_concurrency: parsedConcurrency } : {}),
          is_default: isDefault,
        });
      } else {
        await createLLMProvider({
          name,
          base_url: baseUrl,
          api_key: apiKey,
          default_model: defaultModel,
          ctx_size: parsedCtx,
          ...(parsedConcurrency !== undefined ? { max_concurrency: parsedConcurrency } : {}),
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
    <div className="llm-modal-backdrop">
      <section ref={dialogRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="llm-settings-title" className="llm-modal">
        <div className="llm-modal-header">
          <div>
            <h2 id="llm-settings-title" className="llm-modal-title">LLM Providers &amp; Routing</h2>
            <p className="llm-modal-subtitle">Manage model connections and per-workflow defaults.</p>
          </div>
          <button type="button" onClick={onClose}>
            Close
          </button>
        </div>

        <div className="llm-modal-tabs">
          <button
            type="button"
            onClick={() => setTab("providers")}
            className={`llm-modal-tab ${tab === "providers" ? "active" : ""}`}
          >
            Providers ({providers.length})
          </button>
          <button
            type="button"
            onClick={() => setTab("routing")}
            className={`llm-modal-tab ${tab === "routing" ? "active" : ""}`}
          >
            Column Routing ({routes.length})
          </button>
        </div>

        <div className="llm-modal-body">
          {error && (
            <div role="alert" className="llm-alert">
              {error}
            </div>
          )}

          {tab === "providers" ? (
            <>
              <div className="llm-provider-list">
                {providers.length === 0 && (
                  <p className="llm-empty">No providers configured yet. Add one below to get started.</p>
                )}
                {providers.map((p) => (
                  <div key={p.id} className="llm-provider-card">
                    <div className="llm-provider-info">
                      <div className="llm-provider-title-row">
                        <span className="llm-provider-name">{p.name}</span>
                        {p.is_default && (
                          <span className="llm-badge llm-badge-default">Default</span>
                        )}
                        {p.has_api_key && (
                          <span className="llm-badge llm-badge-key">Key: {p.api_key_masked}</span>
                        )}
                      </div>
                      <div className="llm-provider-meta">
                        <div>{p.base_url}</div>
                        <div>Model: {p.default_model || "(none)"} · Context: {p.ctx_size} · Concurrency: {p.max_concurrency ?? 1}</div>
                      </div>
                      {testResults[p.id] && (
                        <div className={`llm-test-msg ${testResults[p.id].ok ? "ok" : "err"}`}>
                          {testResults[p.id].msg}
                        </div>
                      )}
                    </div>
                    <div className="llm-provider-actions">
                      <button type="button" onClick={() => handleTestProvider(p.id)}>
                        Test
                      </button>
                      <button type="button" onClick={() => handleEditProvider(p)}>
                        Edit
                      </button>
                      <button
                        type="button"
                        disabled={providers.length <= 1}
                        onClick={() => handleDeleteProvider(p.id)}
                        className="llm-btn-danger"
                      >
                        Delete
                      </button>
                    </div>
                  </div>
                ))}
              </div>

              {!showForm && editingId === null ? (
                <div className="llm-form-toggle-row">
                  <button type="button" className="primary" onClick={() => setShowForm(true)}>
                    + Add Provider
                  </button>
                </div>
              ) : (
                <form onSubmit={handleSaveProvider} className="llm-form-card">
                  <div className="llm-form-header">
                    <h3 className="llm-form-title">
                      {editingId !== null ? "Edit Provider" : "Add OpenAI-Compatible Provider"}
                    </h3>
                    <button type="button" onClick={resetForm}>
                      Cancel
                    </button>
                  </div>
                  <div className="llm-form-grid">
                    <label className="llm-field">
                      <span className="llm-field-label">Provider Name</span>
                      <input
                        required
                        placeholder="Name (e.g. OpenRouter)"
                        value={name}
                        onChange={(e) => setName(e.target.value)}
                      />
                    </label>
                    <label className="llm-field">
                      <span className="llm-field-label">Base URL</span>
                      <input
                        required
                        placeholder="Base URL (e.g. https://openrouter.ai/api/v1)"
                        value={baseUrl}
                        onChange={(e) => setBaseUrl(e.target.value)}
                      />
                    </label>
                    <label className="llm-field">
                      <span className="llm-field-label">API Key</span>
                      <input
                        type="password"
                        placeholder={
                          editingId !== null
                            ? "API Key (leave blank to keep existing, or $ENV_VAR)"
                            : "API Key (optional, or $ENV_VAR)"
                        }
                        value={apiKey}
                        onChange={(e) => setApiKey(e.target.value)}
                      />
                    </label>
                    <label className="llm-field">
                      <span className="llm-field-label">Default Model</span>
                      <input
                        placeholder="Default Model (e.g. anthropic/claude-3.5-sonnet)"
                        value={defaultModel}
                        onChange={(e) => setDefaultModel(e.target.value)}
                      />
                    </label>
                    <label className="llm-field">
                      <span className="llm-field-label">Context Size</span>
                      <input
                        type="number"
                        min={1024}
                        placeholder="Context Size (e.g. 16384)"
                        value={ctxSize}
                        onChange={(e) => setCtxSize(e.target.value)}
                      />
                    </label>
                    <label className="llm-field">
                      <span className="llm-field-label">Max Concurrency</span>
                      <input
                        type="number"
                        min={1}
                        placeholder="Auto (1 local / 4 remote)"
                        value={maxConcurrency}
                        onChange={(e) => setMaxConcurrency(e.target.value)}
                      />
                    </label>
                    <label className="llm-checkbox-field">
                      <input
                        type="checkbox"
                        checked={isDefault}
                        onChange={(e) => setIsDefault(e.target.checked)}
                      />
                      Set as default provider
                    </label>
                  </div>
                  <div className="llm-form-actions">
                    <button type="submit" disabled={savingProvider} className="primary">
                      {savingProvider ? "Saving..." : editingId !== null ? "Update Provider" : "Add Provider"}
                    </button>
                  </div>
                </form>
              )}
            </>
          ) : (
            <div className="llm-route-list">
              {knownKeys.length === 0 && (
                <p className="llm-empty">No routing options are available.</p>
              )}
              {knownKeys.map((key) => {
                const draft = routeDrafts[key];
                const isOverridden = routes.some((r) => r.route_key === key);
                const models = draft ? modelsByProvider[draft.provider_id] || [] : [];
                return (
                  <div key={key} className="llm-route-row">
                    <div className="llm-route-label">
                      {ROUTE_LABELS[key] || key}
                      {!isOverridden && (
                        <span className="llm-route-inherited">(inherited)</span>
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
                        />
                        <div className="llm-route-actions">
                          <button type="button" onClick={() => handleSaveRoute(key)} className="primary">
                            Save
                          </button>
                          {isOverridden && (
                            <button type="button" onClick={() => handleResetRoute(key)}>
                              Reset
                            </button>
                          )}
                        </div>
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
