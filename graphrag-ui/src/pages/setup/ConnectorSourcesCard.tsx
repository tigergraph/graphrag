import React, { useCallback, useEffect, useRef, useState } from "react";
import { SchemaPreviewGraph } from "@/components/graphs/SchemaPreviewGraph";
import { pauseIdleTimer, pingIdleTimer, resumeIdleTimer } from "@/hooks/useIdleTimeout";
import { CircleDot, Database, FileText, Loader2, Plus, Save, ShieldCheck, Ticket, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { safeJson } from "@/utils/safeJson";
import type {
  ConnectorFilter,
  ConnectorSource,
  ConnectorType,
  SchemaPreview,
  SchemaStatus,
  SharedType,
} from "@/types/dataSources";
import RestoreApiTokenCard from "@/pages/setup/RestoreApiTokenCard";
import { CustomConnectorCard, DefinitionEditor } from "@/pages/setup/CustomConnectorCard";
import { RecordCheck } from "@/pages/setup/RecordCheck";

/**
 * One card for every connector with a definition. Its fields, filters and
 * text come from the definition (GET /ui/{graph}/connector-types); nothing
 * here is specific to a connector.
 */

const ICONS: Record<string, React.ComponentType<{ className?: string }>> = {
  ticket: Ticket,
  page: FileText,
  issue: CircleDot,
};

interface ActionFeedback {
  type: "success" | "error" | "pending";
  text: string;
}

const ActionStatus: React.FC<{ feedback: ActionFeedback | null }> = ({ feedback }) => {
  if (!feedback) return null;
  return (
    <div
      role={feedback.type === "error" ? "alert" : "status"}
      className={`rounded-md border p-3 text-sm ${
        feedback.type === "success"
          ? "border-green-200 bg-green-50 text-green-700 dark:border-green-800 dark:bg-green-900/20 dark:text-green-300"
          : feedback.type === "error"
            ? "border-red-200 bg-red-50 text-red-700 dark:border-red-800 dark:bg-red-900/20 dark:text-red-300"
            : "border-blue-200 bg-blue-50 text-blue-700 dark:border-blue-800 dark:bg-blue-900/20 dark:text-blue-300"
      }`}
    >
      {feedback.text}
    </div>
  );
};

const labelClass = "block text-sm font-medium mb-2 text-black dark:text-white";
const inputClass = "dark:border-[#3D3D3D] dark:bg-background";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

const isNetworkError = (error: unknown) => {
  const message = error instanceof Error ? error.message : String(error);
  return (
    message === "Failed to fetch" ||
    message === "Load failed" ||
    message === "NetworkError when attempting to fetch resource."
  );
};

const catalogBusy = (message: string, status?: number) =>
  (status != null && status >= 500) ||
  /lock catalog|another command is running|try lock timeout/i.test(message);

const errorDetail = (data: any, fallback: string) => {
  if (typeof data?.detail === "string") return data.detail;
  if (typeof data?.detail?.message === "string") {
    const conflicts = Array.isArray(data.detail.conflicts)
      ? ` ${data.detail.conflicts.join("; ")}`
      : "";
    return `${data.detail.message}${conflicts}`;
  }
  return fallback;
};

const fill = (template: string | undefined, values: Record<string, string>) =>
  (template || "").replace(/\{([A-Za-z0-9_]+)\}/g, (_, name) => values[name] || "");

const plural = (count: number, one: string, many: string) => (count === 1 ? one : many);

const tokenMissing = (message: string) => message.toLowerCase().includes("is not available");

const ConnectorSourcesCard: React.FC<{
  graph: string;
  connector: ConnectorType;
  onEditDefinition?: () => void;
  // Open its dialog at once (a connector that was just created).
  startOpen?: boolean;
}> = ({ graph, connector, onEditDefinition, startOpen }) => {
  const type = connector.type;
  const label = connector.label;
  const ui = connector.ui || {};
  const noun = ui.record_noun || "record";
  const nouns = ui.record_noun_plural || `${noun}s`;
  const secretField = connector.connection.find((field) => field.kind === "secret");
  const Icon = ICONS[ui.icon || ""] || Database;
  const base = `/ui/${graph}/data-sources/${type}`;
  const editingSourceKey = `graphrag:${type}-editing-source:${graph}`;
  const syncFeedbackKey = `graphrag:${type}-sync-feedback:${graph}`;

  const emptySource = (): ConnectorSource => ({
    id: "",
    type,
    enabled: true,
    display_name: "",
    connection: Object.fromEntries(connector.connection.map((field) => [field.name, ""])),
    scope: {},
    sync: { overlap_seconds: 120, last_record_count: 0 },
  });

  const [sources, setSources] = useState<ConnectorSource[]>([]);
  const [editing, setEditing] = useState<ConnectorSource | null>(null);
  const [connectionVerified, setConnectionVerified] = useState(false);
  const [schema, setSchema] = useState<SchemaStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState("");
  const [connectionFeedback, setConnectionFeedback] = useState<ActionFeedback | null>(null);
  const [saveFeedback, setSaveFeedback] = useState<ActionFeedback | null>(null);
  const [countFeedback, setCountFeedback] = useState<ActionFeedback | null>(null);
  const [schemaFeedback, setSchemaFeedback] = useState<ActionFeedback | null>(null);
  const [syncFeedback, setSyncFeedbackRaw] = useState<ActionFeedback | null>(null);
  const [open, setOpen] = useState(!!startOpen);
  const installWatchRef = useRef(0);
  const installActiveRef = useRef(false);
  const [tokenPromptFor, setTokenPromptFor] = useState<string | null>(null);
  const [choices, setChoices] = useState<Record<string, { value: string; label: string }[]>>({});
  const [choicesFeedback, setChoicesFeedback] = useState<Record<string, ActionFeedback>>({});

  const authHeaders = () => ({
    Authorization: sessionStorage.getItem("auth") || "",
    "Content-Type": "application/json",
  });
  const readHeaders = () => ({ Authorization: sessionStorage.getItem("auth") || "" });

  const setSyncFeedback = (feedback: ActionFeedback | null) => {
    if (feedback) sessionStorage.setItem(syncFeedbackKey, JSON.stringify(feedback));
    else sessionStorage.removeItem(syncFeedbackKey);
    setSyncFeedbackRaw(feedback);
  };

  const progressText = (source: ConnectorSource) => {
    const through = source.sync.last_key ? ` · saved through ${noun} ${source.sync.last_key}` : "";
    return `Ingesting ${source.display_name} · ${source.sync.progress_checked || 0} checked · ${
      source.sync.progress_written || 0
    } written${through}`;
  };

  const watchSchemaInstall = useCallback(async () => {
    const watchId = ++installWatchRef.current;
    installActiveRef.current = true;
    setBusy("schema");
    pauseIdleTimer();
    setSchemaFeedback({ type: "pending", text: `Installing ${label} schema. This keeps running if the laptop locks.` });
    let misses = 0;
    try {
      while (installWatchRef.current === watchId) {
        try {
          const response = await fetch(`${base}/schema`, { headers: readHeaders() });
          const data = await safeJson(response);
          if (installWatchRef.current !== watchId) return;
          if (!response.ok) {
            const text = errorDetail(data, `Failed to inspect schema (${response.status})`);
            if (!catalogBusy(text, response.status)) throw new Error(text);
            misses = 0;
            setSchemaFeedback({ type: "pending", text: `Installing ${label} schema. The catalog is busy while the change runs.` });
          } else {
            pingIdleTimer();
            setSchema(data);
            const installStatus = data.install?.status;
            if (installStatus === "failed") throw new Error(data.install?.error || `${label} schema installation failed.`);
            if (installStatus === "completed" || (!installStatus && data.status === "installed")) {
              setSchemaFeedback({ type: "success", text: `${label} schema installed.` });
              return;
            }
            if (installStatus === "queued" || installStatus === "running") {
              misses = 0;
            } else if ((misses += 1) >= 5) {
              throw new Error(`The connection dropped before installation started. Install the ${label} schema again.`);
            }
          }
        } catch (error: any) {
          if (installWatchRef.current !== watchId) return;
          if (!isNetworkError(error) && !catalogBusy(error.message || "")) throw error;
          setSchemaFeedback({
            type: "pending",
            text: "The laptop lock closed the browser connection. Schema installation is still running and will show here when the network returns.",
          });
        }
        await sleep(3000);
      }
    } catch (error: any) {
      if (installWatchRef.current !== watchId) return;
      setSchemaFeedback({ type: "error", text: `Schema installation failed: ${error.message}` });
    } finally {
      if (installWatchRef.current === watchId) {
        installActiveRef.current = false;
        resumeIdleTimer();
        setBusy("");
      }
    }
  }, [base, label]);

  const loadSchema = useCallback(async () => {
    if (!graph) {
      setSchema(null);
      return;
    }
    const response = await fetch(`${base}/schema`, { headers: readHeaders() });
    const data = await safeJson(response);
    if (!response.ok) throw new Error(errorDetail(data, `HTTP ${response.status}`));
    setSchema(data);
    const installStatus = data.install?.status;
    if ((installStatus === "queued" || installStatus === "running") && !installActiveRef.current) {
      void watchSchemaInstall();
    } else if (installStatus === "failed" && !installActiveRef.current) {
      setSchemaFeedback({
        type: "error",
        text: `Schema installation failed: ${data.install?.error || `${label} schema installation failed.`}`,
      });
    }
  }, [graph, base, label, watchSchemaInstall]);

  const loadSources = useCallback(
    async (quiet = false) => {
      if (!graph) {
        setSources([]);
        return;
      }
      if (!quiet) {
        setLoading(true);
        setMessage("");
      }
      try {
        const response = await fetch(base, { headers: readHeaders() });
        const data = await safeJson(response);
        if (!response.ok) throw new Error(errorDetail(data, `HTTP ${response.status}`));
        const loaded: ConnectorSource[] = Array.isArray(data.sources) ? data.sources : [];
        setSources(loaded);
        const running = loaded.find((source) => source.sync_running);
        if (running) {
          setSyncFeedback({ type: "pending", text: progressText(running) });
        } else {
          let stored: ActionFeedback | null = null;
          try {
            stored = JSON.parse(sessionStorage.getItem(syncFeedbackKey) || "null");
          } catch {
            stored = null;
          }
          if (stored?.type === "pending") {
            // A run this page did not start (or watched before a reload) has
            // ended: its progress line is stale, and the source row shows the result.
            setSyncFeedback(null);
          } else if (!quiet) {
            setSyncFeedbackRaw(stored);
          }
        }
        if (!quiet) await loadSchema();
      } catch (error: any) {
        if (!quiet) setMessage(`Failed to load ${label} sources: ${error.message}`);
      } finally {
        if (!quiet) setLoading(false);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [graph, base, label, loadSchema]
  );

  // Another connector's install changes this preview, so read the schema
  // again whenever the dialog opens.
  useEffect(() => {
    if (open && !installActiveRef.current) {
      loadSchema().catch((error: any) => setMessage(`Failed to load ${label} schema: ${error.message}`));
    }
  }, [open, loadSchema, label]);

  useEffect(() => {
    setEditing(null);
    setConnectionVerified(false);
    setConnectionFeedback(null);
    setSaveFeedback(null);
    setCountFeedback(null);
    setSchemaFeedback(null);
    loadSources();
  }, [loadSources]);

  const syncRunning = sources.some((source) => source.sync_running);
  useEffect(() => {
    if (!open || !syncRunning) return;
    const timer = window.setInterval(() => void loadSources(true), 3000);
    return () => window.clearInterval(timer);
  }, [open, syncRunning, loadSources]);

  const patch = (updates: Partial<ConnectorSource>) =>
    setEditing((current) => (current ? { ...current, ...updates } : current));
  const setConnection = (name: string, value: string) =>
    setEditing((current) => (current ? { ...current, connection: { ...current.connection, [name]: value } } : current));
  const setScope = (name: string, value: any) =>
    setEditing((current) => {
      if (!current) return current;
      const scope = { ...current.scope };
      if (value === undefined || value === null || value === "" || (Array.isArray(value) && !value.length)) delete scope[name];
      else scope[name] = value;
      return { ...current, scope };
    });

  const post = async (url: string, body?: unknown, method = "POST") => {
    const response = await fetch(url, {
      method,
      headers: authHeaders(),
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await safeJson(response);
    if (!response.ok) throw new Error(errorDetail(data, `HTTP ${response.status}`));
    return data;
  };

  const testConnection = async () => {
    if (!editing) return;
    setBusy("test");
    setConnectionFeedback(null);
    try {
      const data = await post(`${base}/${encodeURIComponent(editing.id)}/test`, editing);
      setEditing(data.source as ConnectorSource);
      setConnectionVerified(true);
      const account = data.account?.name || data.account?.display_name || data.account?.email || `the ${label} account`;
      const links = ui.link_label
        ? data.link_error
          ? ` ${ui.link_label}: ${data.link_error}`
          : ` ${ui.link_label} is readable.`
        : "";
      setConnectionFeedback({ type: "success", text: `Connected as ${account}.${links}` });
      await loadSources();
    } catch (error: any) {
      setConnectionVerified(false);
      setConnectionFeedback({ type: "error", text: error.message });
    } finally {
      setBusy("");
    }
  };

  const save = async () => {
    if (!editing) return;
    setBusy("save");
    setSaveFeedback(null);
    try {
      await post(`${base}/${encodeURIComponent(editing.id)}`, editing, "PUT");
      setSaveFeedback({ type: "success", text: `${label} scope saved.` });
      setEditing(null);
      setConnectionVerified(false);
      sessionStorage.setItem(editingSourceKey, "__closed__");
      await loadSources();
    } catch (error: any) {
      setSaveFeedback({ type: "error", text: error.message });
    } finally {
      setBusy("");
    }
  };

  const previewCount = async () => {
    if (!editing) return;
    setBusy("count");
    setCountFeedback(null);
    try {
      const data = await post(`${base}/${encodeURIComponent(editing.id)}/count`, editing.scope);
      setCountFeedback(
        data.count == null
          ? { type: "success", text: `${label} cannot count ${nouns} before ingesting.` }
          : { type: "success", text: `About ${data.count} ${plural(data.count, noun, nouns)} match this scope.` }
      );
    } catch (error: any) {
      setCountFeedback({ type: "error", text: error.message });
    } finally {
      setBusy("");
    }
  };

  const installSchema = async () => {
    setBusy("schema");
    pauseIdleTimer();
    setSchemaFeedback({ type: "pending", text: `Installing ${label} schema. This keeps running if the laptop locks.` });
    try {
      await post(`${base}/schema/install`);
    } catch (error: any) {
      if (!isNetworkError(error)) {
        setSchemaFeedback({ type: "error", text: `Schema installation failed: ${error.message}` });
        resumeIdleTimer();
        setBusy("");
        return;
      }
      setSchemaFeedback({
        type: "pending",
        text: "The laptop lock closed the browser connection. Checking whether schema installation is still running.",
      });
    }
    await watchSchemaInstall();
  };

  const pollSync = async (sourceId: string, runId: string) => {
    for (;;) {
      await sleep(2000);
      await loadSources(true);
      const response = await fetch(`${base}/${encodeURIComponent(sourceId)}/sync/${runId}`, { headers: readHeaders() });
      const data = await safeJson(response);
      if (!response.ok) throw new Error(errorDetail(data, `HTTP ${response.status}`));
      if (data.status === "completed") {
        const count = data.result?.records_written;
        const failed = data.result?.failed_ids?.length || 0;
        const linked = (data.result?.references_written || 0) + (data.result?.links_written || 0);
        const waiting = data.result?.references_waiting || 0;
        const urls = data.result?.urls_kept || 0;
        setSyncFeedback({
          type: failed ? "error" : "success",
          text:
            (typeof count === "number"
              ? `Ingested ${count} ${label} ${plural(count, noun, nouns)}.`
              : `${label} ingest completed.`) +
            (linked ? ` ${linked} ${plural(linked, "link", "links")} to other records written.` : "") +
            (waiting
              ? ` ${waiting} ${plural(waiting, "reference waits", "references wait")} for a record not on this graph yet.`
              : "") +
            (urls
              ? ` ${urls} other ${plural(urls, "URL is", "URLs are")} kept in case a connector added later recognizes ${urls === 1 ? "it" : "them"}.`
              : "") +
            (failed ? ` ${failed} failed and will be retried by Resume.` : ""),
        });
        await loadSources();
        return;
      }
      if (data.status === "failed") throw new Error(data.error || `${label} ingest failed.`);
    }
  };

  const ingestStoppedEarly = (sync: ConnectorSource["sync"]) => {
    if (!sync.last_started_at || !sync.checkpoint) return false;
    if (!sync.last_completed_at) return true;
    const started = Date.parse(sync.last_started_at);
    const completed = Date.parse(sync.last_completed_at);
    return Number.isFinite(started) && Number.isFinite(completed) && started > completed;
  };

  const sync = async (source: ConnectorSource, resume = false) => {
    if (source.token_available === false) {
      setTokenPromptFor(source.id);
      setSyncFeedback(null);
      return;
    }
    setBusy(`sync:${source.id}`);
    setSyncFeedback({ type: "pending", text: `${resume ? "Resuming" : "Ingesting"} ${source.display_name}...` });
    try {
      let data: any;
      try {
        data = await post(`${base}/${encodeURIComponent(source.id)}/sync`);
      } catch (error: any) {
        if ((error.message || "").includes(`${type}_sync:${source.id}`)) {
          setSources((current) => current.map((item) => (item.id === source.id ? { ...item, sync_running: true } : item)));
          setSyncFeedback({ type: "pending", text: `${source.display_name} is already ingesting.` });
          return;
        }
        throw error;
      }
      await pollSync(source.id, data.run_id);
    } catch (error: any) {
      if (tokenMissing(error.message || "")) {
        setTokenPromptFor(source.id);
        setSyncFeedback(null);
        return;
      }
      setSyncFeedback({ type: "error", text: error.message });
    } finally {
      setBusy("");
    }
  };

  const restoreSecret = async (source: ConnectorSource, secret: string) => {
    if (!secretField) return;
    await post(`${base}/${encodeURIComponent(source.id)}/test`, {
      ...source,
      connection: { ...source.connection, [secretField.name]: secret },
    });
    await loadSources();
  };

  const remove = async (source: ConnectorSource) => {
    setBusy(`delete:${source.id}`);
    try {
      await post(`${base}/${encodeURIComponent(source.id)}`, undefined, "DELETE");
      if (editing?.id === source.id) setEditing(null);
      await loadSources();
    } catch (error: any) {
      setMessage(error.message);
    } finally {
      setBusy("");
    }
  };

  const loadChoices = async (filter: ConnectorFilter) => {
    if (!editing) return;
    const title = (filter.label || filter.name).toLowerCase();
    setBusy(`choices:${filter.name}`);
    setChoicesFeedback((current) => ({ ...current, [filter.name]: { type: "pending", text: `Loading ${title}…` } }));
    try {
      const response = await fetch(
        `${base}/${encodeURIComponent(editing.id)}/choices/${encodeURIComponent(filter.name)}`,
        { headers: readHeaders() }
      );
      const data = await safeJson(response);
      if (!response.ok) throw new Error(errorDetail(data, `HTTP ${response.status}`));
      const loaded = Array.isArray(data?.choices) ? data.choices : [];
      setChoices((current) => ({ ...current, [filter.name]: loaded }));
      setChoicesFeedback((current) => ({
        ...current,
        [filter.name]: loaded.length
          ? { type: "success", text: `${loaded.length} ${title} visible to this account.` }
          : { type: "error", text: `This account sees no ${title}.` },
      }));
    } catch (error: any) {
      setChoicesFeedback((current) => ({
        ...current,
        [filter.name]: { type: "error", text: `Failed to load ${title}: ${error.message}` },
      }));
    } finally {
      setBusy("");
    }
  };

  // Choices belong to one connection: drop them when another source is edited.
  useEffect(() => {
    setChoices({});
    setChoicesFeedback({});
  }, [editing?.id]);

  // Load the choices a filter can offer (projects, spaces) once the
  // connection works, so the user picks from a list instead of typing keys.
  useEffect(() => {
    if (!connectionVerified || !editing || busy) return;
    if (!sources.some((source) => source.id === editing.id)) return;
    const next = connector.filters.find(
      (filter) => filter.load_choices && !choices[filter.name] && !choicesFeedback[filter.name]
    );
    if (next) void loadChoices(next);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connectionVerified, editing?.id, busy, sources, choices, choicesFeedback]);

  const listValue = (value: any): string[] => (Array.isArray(value) ? value : value?.values || []);
  const splitList = (text: string) => (text ? text.split(",") : []);

  const filterInput = (filter: ConnectorFilter) => {
    if (!editing) return null;
    const value = editing.scope[filter.name];
    const title = filter.label || filter.name;
    if (filter.op === "in" && filter.choices.length) {
      const selected: string[] = Array.isArray(value) ? value : [];
      return (
        <div key={filter.name} className="md:col-span-2">
          <div className={labelClass}>{title}</div>
          <div className="flex flex-wrap gap-x-5 gap-y-2">
            {filter.choices.map((choice) => (
              <label key={choice} className="flex items-center gap-2 text-sm text-black dark:text-white">
                <input
                  type="checkbox"
                  checked={selected.includes(choice)}
                  onChange={(event) =>
                    setScope(
                      filter.name,
                      event.target.checked ? [...selected, choice] : selected.filter((item) => item !== choice)
                    )
                  }
                />
                {choice}
              </label>
            ))}
          </div>
        </div>
      );
    }
    if (filter.op === "in") {
      const selected = listValue(value);
      const loaded = choices[filter.name] || [];
      const feedback = choicesFeedback[filter.name];
      const loadingThis = busy === `choices:${filter.name}`;
      return (
        <div key={filter.name} className="md:col-span-2">
          <div className="flex items-center justify-between">
            <label className={labelClass}>{title}</label>
            {filter.load_choices && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => void loadChoices(filter)}
                disabled={!!busy || !sources.some((source) => source.id === editing.id)}
                title="Save and test the connection first"
              >
                {loadingThis ? <Loader2 className="h-4 w-4 animate-spin" /> : loaded.length ? "Reload" : "Load"}
              </Button>
            )}
          </div>
          {loaded.length > 0 ? (
            <ChoicePicker
              title={title}
              options={loaded}
              selected={selected}
              onChange={(next) => setScope(filter.name, next)}
            />
          ) : (
            <Input
              value={selected.join(",")}
              onChange={(event) => setScope(filter.name, splitList(event.target.value))}
              className={inputClass}
              placeholder={`Optional. ${filter.placeholder || "Comma-separated values"}`}
            />
          )}
          {feedback && (
            <div className={`mt-1 text-xs ${feedback.type === "error" ? "text-red-600" : "text-gray-600 dark:text-gray-400"}`}>
              {feedback.text}
            </div>
          )}
        </div>
      );
    }
    if (filter.op === "include_exclude") {
      const mode = value?.mode || "exclude";
      const values = listValue(value);
      const update = (nextValues: string[], nextMode: string) =>
        setScope(filter.name, nextValues.length ? { values: nextValues, mode: nextMode } : null);
      return (
        <div key={filter.name} className="md:col-span-2">
          <label className={labelClass}>{title}</label>
          <div className="flex gap-2">
            <select
              aria-label={`${title} filter`}
              value={mode}
              onChange={(event) => update(values, event.target.value)}
              className={`${inputClass} w-40 rounded-md border px-2 text-sm`}
            >
              <option value="exclude">Exclude</option>
              <option value="include">Only include</option>
            </select>
            <Input
              value={values.join(",")}
              onChange={(event) => update(splitList(event.target.value), mode)}
              className={inputClass}
              placeholder={`Optional. ${filter.placeholder || "Comma-separated values"}`}
            />
          </div>
        </div>
      );
    }
    if (filter.op === "range") {
      const bounds = value || {};
      const update = (key: "after" | "before", day: string) => {
        const next = { ...bounds, [key]: day || undefined };
        if (!next.after) delete next.after;
        if (!next.before) delete next.before;
        setScope(filter.name, Object.keys(next).length ? next : null);
      };
      return (
        <div key={filter.name} className="md:col-span-2 grid grid-cols-1 md:grid-cols-2 gap-4">
          <div>
            <label className={labelClass}>{title}</label>
            <Input
              type="date"
              value={(bounds.after || "").slice(0, 10)}
              onChange={(event) => update("after", event.target.value)}
              className={inputClass}
            />
          </div>
          <div>
            <label className={labelClass}>Before</label>
            <Input
              type="date"
              value={(bounds.before || "").slice(0, 10)}
              onChange={(event) => update("before", event.target.value)}
              className={inputClass}
            />
          </div>
        </div>
      );
    }
    return (
      <div key={filter.name} className="md:col-span-2">
        <label className={labelClass}>{title}</label>
        <Input
          value={value || ""}
          onChange={(event) => setScope(filter.name, event.target.value)}
          className={inputClass}
          placeholder={filter.placeholder || ""}
        />
      </div>
    );
  };

  const testedAndSaved = sources.some((source) => source.sync.last_tested_at);
  const count = sources.length;
  const summary = !count
    ? "No connections yet"
    : `${count} ${plural(count, "connection", "connections")} · ${
        // No status until the schema check answers: say so rather than "not installed".
        !schema ? "Checking schema" : `Schema ${schema.status === "installed" ? "installed" : "not installed"}`
      }`;

  return (
    <>
      <div className="border border-gray-300 dark:border-[#3D3D3D] rounded-lg p-6 bg-white dark:bg-shadeA flex flex-col h-full">
        <div className="mb-4">
          <div className="w-12 h-12 rounded-full bg-tigerOrange/10 flex items-center justify-center mb-4">
            <Icon className="h-6 w-6 text-tigerOrange" />
          </div>
          <h2 className="text-lg font-semibold mb-2 text-black dark:text-white">{label}</h2>
          <p className="text-sm text-gray-600 dark:text-[#D9D9D9] mb-4">
            {ui.summary || `Install the ${label} schema and ingest ${nouns}.`}
          </p>
          <p className="text-sm text-black dark:text-white">{summary}</p>
        </div>
        <div className="mt-auto pt-4 border-t border-gray-300 dark:border-[#3D3D3D]">
          <Button onClick={() => setOpen(true)} className="gradient w-full text-white">
            <Icon className="h-4 w-4 mr-2" />
            Set up {label}
          </Button>
          {connector.custom && onEditDefinition && (
            <Button variant="outline" onClick={onEditDefinition} className="w-full mt-2">
              Edit connector
            </Button>
          )}
        </div>
      </div>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent
          className="sm:max-w-4xl max-h-[90vh] overflow-y-auto bg-white dark:bg-background border-gray-300 dark:border-[#3D3D3D]"
          onInteractOutside={(event) => event.preventDefault()}
        >
          <DialogHeader>
            <DialogTitle className="text-black dark:text-white">{label}</DialogTitle>
            <DialogDescription className="text-gray-600 dark:text-[#D9D9D9]">
              {ui.dialog || `Connect ${label}, install its schema, then ingest ${nouns} into this graph.`}
            </DialogDescription>
          </DialogHeader>
          <div className="flex justify-end">
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                setEditing(emptySource());
                setConnectionVerified(false);
                setConnectionFeedback(null);
                setSaveFeedback(null);
                setCountFeedback(null);
              }}
              disabled={!!busy || !!editing}
            >
              <Plus className="h-4 w-4 mr-2" /> Add connection
            </Button>
          </div>
          {ui.warning && (
            <div className="bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 rounded-lg p-4 text-sm text-amber-800 dark:text-amber-200">
              {ui.warning}
            </div>
          )}
          {message && (
            <div className="p-3 rounded-md text-sm border bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-300 border-red-200 dark:border-red-800">
              {message}
            </div>
          )}

          <div className="border-t border-gray-200 dark:border-[#3D3D3D] pt-5">
            <h3 className="font-medium text-black dark:text-white">1. Connection and scope</h3>
            <p className="text-sm text-gray-600 dark:text-gray-400 mt-1 mb-4">
              {loading
                ? `Loading ${label} sources...`
                : count
                  ? `${count} configured ${plural(count, "source", "sources")}`
                  : `No ${label} sources configured for this graph.`}
            </p>
            <div className="space-y-3">
              {sources.map((source) => (
                <div
                  key={source.id}
                  className="border border-gray-200 dark:border-[#3D3D3D] rounded-md p-4 flex flex-wrap items-center justify-between gap-4"
                >
                  <div>
                    <div className="font-medium text-black dark:text-white">{source.display_name}</div>
                    <div className="text-xs text-gray-500 mt-1">
                      {ui.source_detail ? `${fill(ui.source_detail, source.connection)} · ` : ""}
                      {source.sync.last_tested_at ? "Connection tested" : "Connection not tested"}
                    </div>
                    {source.sync.last_error && !tokenMissing(source.sync.last_error) && (
                      <div className="text-xs text-red-600 mt-1">{source.sync.last_error}</div>
                    )}
                  </div>
                  <div className="flex gap-2">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        setEditing(source);
                        setConnectionVerified(false);
                        setConnectionFeedback(null);
                        setSaveFeedback(null);
                        setCountFeedback(null);
                        sessionStorage.setItem(editingSourceKey, source.id);
                      }}
                      disabled={!!busy}
                    >
                      Edit
                    </Button>
                    <Button variant="ghost" size="sm" onClick={() => remove(source)} disabled={!!busy}>
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </div>
                  {source.sync.last_tested_at && (
                    <RecordCheck
                      url={`${base}/${encodeURIComponent(source.id)}/check`}
                      nouns={nouns}
                      disabled={!!busy || !!editing}
                    />
                  )}
                </div>
              ))}
            </div>
          </div>

          {editing && (
            <div className="border-t border-gray-200 dark:border-[#3D3D3D] pt-5 space-y-5">
              <h3 className="font-medium text-black dark:text-white">Connection details</h3>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div>
                  <label className={labelClass}>Source id</label>
                  <Input
                    value={editing.id}
                    disabled={sources.some((source) => source.id === editing.id)}
                    onChange={(event) => patch({ id: event.target.value })}
                    className={inputClass}
                    placeholder={ui.id_placeholder || `${type}-acme`}
                  />
                </div>
                <div>
                  <label className={labelClass}>Display name</label>
                  <Input
                    value={editing.display_name}
                    onChange={(event) => patch({ display_name: event.target.value })}
                    className={inputClass}
                    placeholder={ui.name_placeholder || `Acme ${label}`}
                  />
                </div>
                {connector.connection.map((field) => (
                  <div key={field.name} className={field.kind === "secret" ? "md:col-span-2" : ""}>
                    <label className={labelClass}>
                      {field.label || field.name}
                      {!field.required && <span className="text-gray-500 font-normal"> (optional)</span>}
                    </label>
                    <Input
                      type={field.kind === "secret" ? "password" : field.kind === "email" ? "email" : "text"}
                      value={editing.connection[field.name] || ""}
                      onChange={(event) => setConnection(field.name, event.target.value)}
                      className={inputClass}
                      placeholder={field.placeholder || ""}
                    />
                  </div>
                ))}
              </div>
              <div className="flex justify-end">
                <Button onClick={testConnection} disabled={!!busy || !editing.id || !editing.display_name}>
                  {busy === "test" && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                  Test connection
                </Button>
              </div>
              {connectionFeedback && <ActionStatus feedback={connectionFeedback} />}

              {connectionVerified && connector.filters.length > 0 && (
                <div className="border-t border-gray-200 dark:border-[#3D3D3D] pt-5">
                  <h4 className="font-medium text-black dark:text-white">Filters</h4>
                  <p className="text-sm text-gray-600 dark:text-gray-400 mt-1 mb-4">
                    Leave the filters empty to ingest every {noun} this account can read.
                  </p>
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                    {connector.filters.map(filterInput)}
                    <div className="md:col-span-2 flex justify-end">
                      <Button variant="outline" onClick={previewCount} disabled={!!busy}>
                        {busy === "count" && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                        Preview {noun} count
                      </Button>
                    </div>
                    {countFeedback && (
                      <div className="md:col-span-2">
                        <ActionStatus feedback={countFeedback} />
                      </div>
                    )}
                  </div>
                </div>
              )}

              {saveFeedback && <ActionStatus feedback={saveFeedback} />}
              <div className="flex justify-end gap-2">
                <Button
                  variant="ghost"
                  onClick={() => {
                    setEditing(null);
                    setConnectionVerified(false);
                    sessionStorage.setItem(editingSourceKey, "__closed__");
                  }}
                  disabled={!!busy}
                >
                  Cancel
                </Button>
                {connectionVerified && (
                  <Button onClick={save} disabled={!!busy}>
                    {busy === "save" ? <Loader2 className="h-4 w-4 mr-2 animate-spin" /> : <Save className="h-4 w-4 mr-2" />}
                    Save scope
                  </Button>
                )}
              </div>
            </div>
          )}

          {count > 0 && (
            <div className="border-t border-gray-200 dark:border-[#3D3D3D] pt-5">
              <div className="flex flex-wrap items-center justify-between gap-4">
                <div>
                  <div className="flex items-center gap-2 font-medium text-black dark:text-white">
                    <ShieldCheck className="h-4 w-4" />
                    2. {label} graph schema
                  </div>
                  <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">
                    {schema?.install?.status === "queued" || schema?.install?.status === "running"
                      ? `Installing the ${label} schema. This keeps running if the laptop locks.`
                      : schema?.status === "installed"
                        ? "Installed"
                        : schema?.status === "not_initialized"
                          ? `Initialize this graph before installing the ${label} schema.`
                          : schema?.status === "conflict"
                            ? `Existing graph schema conflicts with the ${label} connector.`
                            : schema?.status === "incomplete"
                              ? `The ${label} schema is incomplete.`
                              : testedAndSaved
                                ? "Ready to install."
                                : "Test a saved connection before installing the schema."}
                  </p>
                </div>
                {schema && schema.status !== "installed" && schema.status !== "conflict" && schema.status !== "not_initialized" && (
                  <Button onClick={installSchema} disabled={!!busy || !testedAndSaved}>
                    {busy === "schema" && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                    Install {label} schema
                  </Button>
                )}
              </div>
              {schema?.preview && schema.status !== "not_initialized" && (
                <SchemaPreviewPanel preview={schema.preview} installed={schema.status === "installed"} />
              )}
              {(schema?.conflicts?.length || 0) > 0 && (
                <ul className="mt-3 text-sm text-red-600 list-disc pl-5">
                  {schema?.conflicts.map((conflict) => <li key={conflict}>{conflict}</li>)}
                </ul>
              )}
              {schemaFeedback && (
                <div className="mt-4">
                  <ActionStatus feedback={schemaFeedback} />
                </div>
              )}
            </div>
          )}

          {count > 0 && schema?.status === "installed" && (
            <div className="border-t border-gray-200 dark:border-[#3D3D3D] pt-5">
              <h3 className="font-medium text-black dark:text-white">3. Ingest and build</h3>
              <p className="text-sm text-gray-600 dark:text-gray-400 mt-1 mb-4">
                {ui.ingest_note || `Import ${label} ${nouns} into this graph. Resume continues a failed ingest from the saved checkpoint.`}
              </p>
              {syncFeedback && (
                <div className="mb-4">
                  <ActionStatus feedback={syncFeedback} />
                </div>
              )}
              <div className="space-y-3">
                {sources.map((source) => {
                  const stoppedEarly = ingestStoppedEarly(source.sync);
                  const needsResume = Boolean(
                    (source.sync.last_error && !tokenMissing(source.sync.last_error)) ||
                      source.sync.last_link_error ||
                      (source.sync.failed_ids?.length ?? 0) > 0 ||
                      (source.sync.pending_ids?.length ?? 0) > 0 ||
                      stoppedEarly
                  );
                  const through = source.sync.last_key ? ` · saved through ${noun} ${source.sync.last_key}` : "";
                  return (
                    <div key={source.id} className="border border-gray-200 dark:border-[#3D3D3D] rounded-md p-4">
                      <div className="flex flex-wrap items-center justify-between gap-4">
                        <div>
                          <div className="font-medium text-black dark:text-white">{source.display_name}</div>
                          <div className="text-xs text-gray-500 mt-1">
                            {source.sync_running
                              ? `Ingesting · ${source.sync.progress_checked || 0} checked · ${source.sync.progress_written || 0} written${through}`
                              : stoppedEarly
                                ? `Ingest stopped before it finished${through}`
                                : `Last ingestion: ${source.sync.last_completed_at || "Never"} · ${nouns[0].toUpperCase()}${nouns.slice(1)} written: ${source.sync.last_record_count || 0}`}
                          </div>
                          {source.sync.last_error && !tokenMissing(source.sync.last_error) && (
                            <div className="text-xs text-red-600 mt-1">{source.sync.last_error}</div>
                          )}
                          {source.sync.last_link_error && (
                            <div className="text-xs text-red-600 mt-1">{source.sync.last_link_error}</div>
                          )}
                        </div>
                        <Button
                          size="sm"
                          onClick={() => sync(source, needsResume)}
                          disabled={!!busy || source.sync_running || !source.enabled || !source.sync.last_tested_at}
                        >
                          {(busy === `sync:${source.id}` || source.sync_running) && (
                            <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                          )}
                          {source.sync_running ? "Ingesting" : needsResume ? "Resume" : "Ingest now"}
                        </Button>
                      </div>
                      {tokenPromptFor === source.id && secretField && (
                        <div className="mt-3">
                          <RestoreApiTokenCard
                            name={source.display_name}
                            detail={fill(ui.source_detail, source.connection)}
                            busy={busy === `token:${source.id}`}
                            onSave={async (secret) => {
                              setBusy(`token:${source.id}`);
                              try {
                                await restoreSecret(source, secret);
                                setTokenPromptFor(null);
                              } finally {
                                setBusy("");
                              }
                            }}
                          />
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
};

export default ConnectorSourcesCard;

/** A card for each connector type the server has a definition for. */
export const ConnectorCards: React.FC<{ graph: string }> = ({ graph }) => {
  const [types, setTypes] = useState<ConnectorType[]>([]);
  const [shared, setShared] = useState<SharedType[]>([]);
  const [reload, setReload] = useState(0);
  const [editing, setEditing] = useState("");
  const [created, setCreated] = useState("");
  useEffect(() => {
    if (!graph) {
      setTypes([]);
      return;
    }
    let active = true;
    fetch(`/ui/${graph}/connector-types`, {
      headers: { Authorization: sessionStorage.getItem("auth") || "" },
    })
      .then((response) => (response.ok ? safeJson(response) : { types: [] }))
      .then((data) => {
        if (!active) return;
        setTypes(Array.isArray(data?.types) ? data.types : []);
        setShared(Array.isArray(data?.shared_types) ? data.shared_types : []);
      })
      .catch(() => active && setTypes([]));
    return () => {
      active = false;
    };
  }, [graph, reload]);
  const refresh = (type?: string) => {
    setCreated(type || "");
    setReload((value) => value + 1);
  };
  return (
    <>
      {types.map((connector) => (
        <ConnectorSourcesCard
          key={connector.type}
          graph={graph}
          connector={connector}
          startOpen={connector.type === created}
          onEditDefinition={connector.custom ? () => setEditing(connector.type) : undefined}
        />
      ))}
      <CustomConnectorCard graph={graph} shared={shared} onSaved={refresh} />
      <DefinitionEditor
        graph={graph}
        shared={shared}
        open={!!editing}
        editing={editing || undefined}
        onClose={() => setEditing("")}
        onSaved={refresh}
      />
    </>
  );
};

/** Searchable multi-select over choices loaded from the source. */
function ChoicePicker({
  title,
  options,
  selected,
  onChange,
}: {
  title: string;
  options: { value: string; label: string }[];
  selected: string[];
  onChange: (next: string[]) => void;
}) {
  const [search, setSearch] = useState("");
  const labelOf = new Map(options.map((option) => [option.value, option.label]));
  const term = search.trim().toLowerCase();
  const shown = term
    ? options.filter(
        (option) => option.label.toLowerCase().includes(term) || option.value.toLowerCase().includes(term)
      )
    : options;
  const toggle = (value: string, on: boolean) =>
    onChange(on ? [...selected, value] : selected.filter((item) => item !== value));
  return (
    <div className="rounded-md border border-gray-200 dark:border-[#3D3D3D]">
      {selected.length > 0 && (
        <div className="flex flex-wrap gap-2 border-b border-gray-200 dark:border-[#3D3D3D] p-2">
          {selected.map((value) => (
            <span
              key={value}
              className="inline-flex items-center gap-1 rounded-full bg-orange-100 px-2 py-0.5 text-xs text-orange-900 dark:bg-orange-900/40 dark:text-orange-100"
            >
              {labelOf.get(value) || value}
              <button
                type="button"
                aria-label={`Remove ${labelOf.get(value) || value}`}
                onClick={() => toggle(value, false)}
                className="ml-1 hover:text-red-600"
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      <div className="flex items-center gap-2 p-2">
        <Input
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          placeholder={`Search ${options.length} ${title.toLowerCase()}`}
          className="h-8 bg-white dark:bg-shadeA border-gray-300 dark:border-[#3D3D3D] text-black dark:text-white"
        />
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={!shown.length}
          onClick={() => onChange(Array.from(new Set([...selected, ...shown.map((option) => option.value)])))}
        >
          Select shown
        </Button>
        <Button type="button" variant="ghost" size="sm" disabled={!selected.length} onClick={() => onChange([])}>
          Clear
        </Button>
      </div>
      <div className="max-h-56 overflow-y-auto px-3 pb-2 grid grid-cols-1 md:grid-cols-2 gap-x-5 gap-y-1">
        {shown.map((option) => (
          <label key={option.value} className="flex items-center gap-2 text-sm text-black dark:text-white">
            <input
              type="checkbox"
              checked={selected.includes(option.value)}
              onChange={(event) => toggle(option.value, event.target.checked)}
            />
            {option.label}
          </label>
        ))}
        {!shown.length && <div className="text-sm text-gray-600 dark:text-gray-400">No match for "{search}".</div>}
      </div>
      <div className="border-t border-gray-200 dark:border-[#3D3D3D] px-3 py-1 text-xs text-gray-600 dark:text-gray-400">
        {selected.length ? `${selected.length} selected` : `None selected: every ${title.toLowerCase().replace(/s$/, "")} is ingested`}
      </div>
    </div>
  );
}

/** What installing the connector's schema adds on top of the graph's schema. */
function SchemaPreviewPanel({ preview, installed }: { preview: SchemaPreview; installed: boolean }) {
  const changes = [...preview.vertices, ...preview.edges].filter((item) => item.state !== "exists").length;
  const [open, setOpen] = useState(!installed && changes > 0);
  return (
    <details
      className="mt-4 rounded-md border border-gray-200 dark:border-[#3D3D3D]"
      open={open}
      onToggle={(event) => setOpen((event.target as HTMLDetailsElement).open)}
    >
      <summary className="cursor-pointer select-none px-3 py-2 text-sm font-medium text-black dark:text-white">
        Schema preview{" "}
        <span className="font-normal text-gray-600 dark:text-gray-400">
          {changes === 0
            ? "· nothing to add, every type is already on this graph"
            : `· ${changes} ${plural(changes, "change", "changes")} on top of the existing schema`}
        </span>
      </summary>
      {/* The canvas mounts only while open: WebGL needs a visible size. */}
      {open && (
        <div className="px-3 pb-3">
          <SchemaPreviewGraph preview={preview} />
        </div>
      )}
    </details>
  );
}
