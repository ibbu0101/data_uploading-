// AI API Configuration: choose which AI the troubleshooter uses and register its key.
// Keys are sent to the station once and never come back: the station only says whether one
// is registered and where it came from.
import {
  CircleCheck, Eye, EyeOff, KeyRound, PlugZap, Power, Save, Trash2,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import { since } from "./format";
import type { AiProviderRow, AiProviders, AiProviderTest } from "./types";
import { Button, Pill, useAction } from "./ui";

export function AiProviderSettings({ onChanged }: { onChanged?: () => void }) {
  const [data, setData] = useState<AiProviders | null>(null);
  const [chosen, setChosen] = useState<string>("");
  const [key, setKey] = useState("");
  const [model, setModel] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [test, setTest] = useState<AiProviderTest | null>(null);
  const { run, busy } = useAction();

  const apply = useCallback((next: AiProviders, keepChoice?: string) => {
    setData(next);
    const id = keepChoice ?? next.active;
    setChosen(id);
    setModel(next.providers.find((row) => row.id === id)?.model ?? "");
  }, []);

  useEffect(() => {
    api<AiProviders>("GET", "/api/v1/ai/providers").then((next) => apply(next))
      .catch(() => setData(null));
  }, [apply]);

  if (!data) return <p className="muted">The AI settings are not available on this station.</p>;
  const row = data.providers.find((item) => item.id === chosen) as AiProviderRow;
  const choose = (id: string) => {
    setChosen(id);
    setKey("");
    setShowKey(false);
    setTest(null);
    setModel(data.providers.find((item) => item.id === id)?.model ?? "");
  };
  const typedKey = key.trim();
  const changed = (next: AiProviders) => {
    apply(next, chosen);
    setKey("");
    setShowKey(false);
    onChanged?.();
  };

  return (
    <div className="ai-config">
      <div className="form-grid">
        <label className="field">
          <span>AI provider</span>
          <select value={chosen} onChange={(event) => choose(event.target.value)}>
            {data.providers.map((item) => (
              <option key={item.id} value={item.id}>
                {item.label}{item.active ? " (in use)" : ""}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          <span>Model</span>
          <input value={model} onChange={(event) => setModel(event.target.value)}
                 placeholder={row.default_model} spellCheck={false} />
          <small className="muted">Default: {row.default_model}</small>
        </label>
      </div>

      <p className="with-icon">
        <KeyRound size={16} aria-hidden="true" />
        <strong>{row.key_label}:</strong>&nbsp;<KeyStatus row={row} />
        {row.active && <>&nbsp;<Pill tone="green">In use</Pill></>}
      </p>
      {row.shares_key_with.length > 0 && (
        <p className="muted small">Shared with {row.shares_key_with.map((id) =>
          data.providers.find((item) => item.id === id)?.label).join(", ")}: one OpenAI key
          serves both.</p>
      )}
      {!row.sdk_installed && (
        <p className="error-text">The {row.label} SDK is not installed on this station. Run
          {" "}<code>pip install {row.sdk_package}</code>, then restart the station.</p>
      )}

      <label className="field">
        <span>{row.key_source === "none" ? `Enter your ${row.key_label}`
          : `Replace the ${row.key_label} (leave empty to keep it)`}</span>
        <div className="actions-row key-row">
          <input type={showKey ? "text" : "password"} value={key} autoComplete="off"
                 spellCheck={false} onChange={(event) => setKey(event.target.value)}
                 placeholder={`Paste the ${row.key_label}`} aria-label={row.key_label} />
          <button type="button" className="icon-btn" onClick={() => setShowKey(!showKey)}
                  aria-label={showKey ? "Hide key" : "Show key"}>
            {showKey ? <EyeOff size={18} /> : <Eye size={18} />}
          </button>
        </div>
        <small className="muted">Get one at {row.key_help}. It is stored on this station only,
          readable by the station's user, and never shown again.</small>
      </label>

      <div className="actions-row">
        <Button icon={<PlugZap size={16} />} busy={busy === "test"}
                disabled={!typedKey && row.key_source === "none"}
                onClick={() => run("test", async () => {
                  setTest(null);
                  setTest(await api<AiProviderTest>("POST",
                    `/api/v1/ai/providers/${row.id}/test`,
                    { api_key: typedKey || null, model: model.trim() || null }));
                })}>Test connection</Button>
        <Button kind="primary" icon={<Save size={16} />} busy={busy === "save"}
                disabled={!typedKey && model.trim() === row.model}
                onClick={() => run("save", async () => {
                  changed(await api<AiProviders>("PUT", `/api/v1/ai/providers/${row.id}`,
                    { api_key: typedKey || null, model: model.trim() || null }));
                }, typedKey ? `${row.key_label} saved.` : "Model saved.")}>
          {typedKey && row.key_source === "saved" ? "Replace key" : "Save"}
        </Button>
        <Button kind="secondary" icon={<Power size={16} />} busy={busy === "use"}
                disabled={row.active || row.key_source === "none"}
                onClick={() => run("use", async () => {
                  changed(await api<AiProviders>("POST", "/api/v1/ai/providers/active",
                    { provider: row.id }));
                }, `The AI troubleshooter now uses ${row.label}.`)}>
          {row.active ? "In use" : "Use this AI"}
        </Button>
        {row.key_source === "saved" && (
          <Button kind="ghost" icon={<Trash2 size={16} />} busy={busy === "clear"}
                  onClick={() => run("clear", async () => {
                    changed(await api<AiProviders>("DELETE",
                      `/api/v1/ai/providers/${row.id}/key`));
                  }, `${row.key_label} cleared.`)}>Clear key</Button>
        )}
      </div>

      {test && (
        <div className={`check-report ${test.ok ? "ok" : "bad"}`}>
          <p className="with-icon">{test.ok && <CircleCheck size={16} aria-hidden="true" />}
            {test.message}</p>
          {test.ok && typedKey && <p className="small">Press Save to keep this key.</p>}
        </div>
      )}
      <p className="muted small">New AI conversations use the provider marked "in use". A
        conversation already running keeps the AI it started with.</p>
    </div>
  );
}

function KeyStatus({ row }: { row: AiProviderRow }) {
  if (row.key_source === "saved") {
    return <Pill tone="green">Registered{row.key_saved_at ? ` ${since(row.key_saved_at)}` : ""}</Pill>;
  }
  if (row.key_source === "environment") {
    return <Pill tone="blue">From {row.env_vars.join(" or ")}</Pill>;
  }
  return <Pill tone="gray">Not registered</Pill>;
}
