import React, { useEffect, useState } from "react";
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
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div className="flex max-h-[90vh] w-full max-w-3xl flex-col rounded-xl border border-zinc-700 bg-zinc-900 text-zinc-100 shadow-2xl">
        <div className="flex items-center justify-between border-b border-zinc-800 px-5 py-3">
          <h2 className="text-base font-semibold">LLM Providers &amp; Routing</h2>
          <button
            onClick={onClose}
            className="rounded px-2 py-1 text-xs text-zinc-400 hover:bg-zinc-800 hover:text-zinc-100"
          >
            Close
          </button>
        </div>

        <div className="flex gap-2 border-b border-zinc-800 px-5 pt-2">
          <button
            onClick={() => setTab("providers")}
            className={`border-b-2 px-3 py-1.5 text-xs font-medium ${
              tab === "providers"
                ? "border-indigo-500 text-indigo-400"
                : "border-transparent text-zinc-400 hover:text-zinc-200"
            }`}
          >
            Providers ({providers.length})
          </button>
          <button
            onClick={() => setTab("routing")}
            className={`border-b-2 px-3 py-1.5 text-xs font-medium ${
              tab === "routing"
                ? "border-indigo-500 text-indigo-400"
                : "border-transparent text-zinc-400 hover:text-zinc-200"
            }`}
          >
            Column Routing ({routes.length})
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          {error && (
            <div className="rounded border border-red-800 bg-red-950/60 px-3 py-2 text-xs text-red-300">
              {error}
            </div>
          )}

          {tab === "providers" ? (
            <>
              <div className="space-y-2">
                {providers.map((p) => (
                  <div
                    key={p.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-800 bg-zinc-950/60 p-3"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-medium">{p.name}</span>
                        {p.is_default && (
                          <span className="rounded bg-indigo-500/20 px-1.5 py-0.5 text-[10px] text-indigo-300">
                            Default
                          </span>
                        )}
                        {p.has_api_key && (
                          <span className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-400">
                            Key: {p.api_key_masked}
                          </span>
                        )}
                      </div>
                      <div className="truncate text-xs text-zinc-400">
                        {p.base_url} • Model: {p.default_model || "(none)"} • Ctx: {p.ctx_size}
                      </div>
                      {testResults[p.id] && (
                        <div
                          className={`mt-1 text-[11px] ${
                            testResults[p.id].ok ? "text-emerald-400" : "text-red-400"
                          }`}
                        >
                          {testResults[p.id].msg}
                        </div>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => handleTestProvider(p.id)}
                        className="rounded border border-zinc-700 px-2 py-1 text-xs hover:bg-zinc-800"
                      >
                        Test
                      </button>
                      <button
                        type="button"
                        onClick={() => handleEditProvider(p)}
                        className="rounded border border-zinc-700 px-2 py-1 text-xs hover:bg-zinc-800"
                      >
                        Edit
                      </button>
                      <button
                        type="button"
                        disabled={providers.length <= 1}
                        onClick={() => handleDeleteProvider(p.id)}
                        className="rounded border border-red-900/60 px-2 py-1 text-xs text-red-400 hover:bg-red-950/50 disabled:opacity-40"
                      >
                        Delete
                      </button>
                    </div>
                  </div>
                ))}
              </div>

              <form
                onSubmit={handleSaveProvider}
                className="space-y-3 rounded-lg border border-zinc-800 bg-zinc-950/40 p-4"
              >
                <div className="flex items-center justify-between">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-400">
                    {editingId !== null ? "Edit Provider" : "Add OpenAI-Compatible Provider"}
                  </h3>
                  {editingId !== null && (
                    <button
                      type="button"
                      onClick={resetForm}
                      className="text-xs text-zinc-400 hover:text-zinc-200"
                    >
                      Cancel Edit
                    </button>
                  )}
                </div>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <input
                    required
                    placeholder="Name (e.g. OpenRouter)"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    className="rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs"
                  />
                  <input
                    required
                    placeholder="Base URL (e.g. https://openrouter.ai/api/v1)"
                    value={baseUrl}
                    onChange={(e) => setBaseUrl(e.target.value)}
                    className="rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs"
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
                    className="rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs"
                  />
                  <input
                    placeholder="Default Model (e.g. anthropic/claude-3.5-sonnet)"
                    value={defaultModel}
                    onChange={(e) => setDefaultModel(e.target.value)}
                    className="rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs"
                  />
                  <input
                    type="number"
                    min={1024}
                    placeholder="Context Size (e.g. 16384)"
                    value={ctxSize}
                    onChange={(e) => setCtxSize(e.target.value)}
                    className="rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs"
                  />
                  <label className="flex items-center gap-2 text-xs text-zinc-300">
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
                  className="rounded bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                >
                  {savingProvider ? "Saving..." : editingId !== null ? "Update Provider" : "Add Provider"}
                </button>
              </form>
            </>
          ) : (
            <div className="space-y-2">
              {knownKeys.map((key) => {
                const draft = routeDrafts[key];
                const isOverridden = routes.some((r) => r.route_key === key);
                const models = draft ? modelsByProvider[draft.provider_id] || [] : [];
                return (
                  <div
                    key={key}
                    className="flex flex-wrap items-center gap-2 rounded-lg border border-zinc-800 bg-zinc-950/60 p-3"
                  >
                    <div className="w-40 text-xs font-medium">
                      {ROUTE_LABELS[key] || key}
                      {!isOverridden && (
                        <span className="ml-1.5 text-[10px] text-zinc-500">(inherited)</span>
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
                          className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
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
                          className="min-w-[180px] flex-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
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
                          className="w-24 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
                        />
                        <button
                          type="button"
                          onClick={() => handleSaveRoute(key)}
                          className="rounded bg-indigo-600 px-2.5 py-1 text-xs text-white hover:bg-indigo-500"
                        >
                          Save
                        </button>
                        {isOverridden && (
                          <button
                            type="button"
                            onClick={() => handleResetRoute(key)}
                            className="rounded border border-zinc-700 px-2 py-1 text-xs text-zinc-400 hover:bg-zinc-800"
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
      </div>
    </div>
  );
};
