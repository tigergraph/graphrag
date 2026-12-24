import React, { useCallback, useEffect, useState } from "react";
import { ArrowLeft, ArrowRight, Loader2, Plus, Puzzle, Save, Trash2 } from "lucide-react";
import { SchemaPreviewGraph } from "@/components/graphs/SchemaPreviewGraph";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  emptyDraft,
  emptyField,
  emptyLink,
  readSample,
  type ConnectorDraft,
  type DraftField,
  type DraftLink,
} from "@/pages/setup/connectorDraft";
import type { SchemaPreview, SharedType } from "@/types/dataSources";
import { safeJson } from "@/utils/safeJson";

/**
 * Making a connector: name it and say which API it reads, choose the schema
 * with a live preview, save. It then has its own card with the same steps as
 * every other connector (credentials, schema install, ingest). The server
 * turns the form into a definition; the JSON view is optional.
 */

const headers = () => ({
  Authorization: sessionStorage.getItem("auth") || "",
  "Content-Type": "application/json",
});

const call = async (url: string, method = "GET", body?: unknown) => {
  const response = await fetch(url, {
    method,
    headers: headers(),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await safeJson(response);
  if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : `HTTP ${response.status}`);
  return data;
};

const inputClass = "h-9 dark:border-[#3D3D3D] dark:bg-shadeA";
const selectClass =
  "h-9 w-full rounded-md border border-gray-300 dark:border-[#3D3D3D] bg-white dark:bg-shadeA px-2 text-sm text-black dark:text-white";
const hintClass = "text-xs text-gray-500 dark:text-[#A0A0A0] mt-1";
const areaClass =
  "w-full rounded-md border border-gray-300 dark:border-[#3D3D3D] bg-white dark:bg-shadeA p-3 font-mono text-xs text-black dark:text-white";

const Labeled: React.FC<{ label: string; hint?: string; className?: string; children: React.ReactNode }> = ({
  label,
  hint,
  className,
  children,
}) => (
  <label className={`block ${className || ""}`}>
    <span className="block text-sm font-medium mb-1 text-black dark:text-white">{label}</span>
    {children}
    {hint && <span className={`block ${hintClass}`}>{hint}</span>}
  </label>
);

const TextInput: React.FC<{
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  paths?: boolean;
  label?: string;
}> = ({ value, onChange, placeholder, paths, label }) => (
  <Input
    className={inputClass}
    value={value}
    placeholder={placeholder}
    aria-label={label}
    list={paths ? "connector-sample-paths" : undefined}
    autoComplete="off"
    onChange={(event) => onChange(event.target.value)}
  />
);

const Section: React.FC<{ title: string; text?: string; children: React.ReactNode }> = ({ title, text, children }) => (
  <div className="rounded-md border border-gray-200 dark:border-[#3D3D3D] p-4 space-y-3">
    <div>
      <h3 className="font-medium text-black dark:text-white">{title}</h3>
      {text && <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">{text}</p>}
    </div>
    {children}
  </div>
);

const RemoveButton: React.FC<{ label: string; onClick: () => void }> = ({ label, onClick }) => (
  <Button type="button" variant="ghost" size="sm" aria-label={label} title={label} onClick={onClick}>
    <Trash2 className="h-4 w-4" />
  </Button>
);

const replaceAt = <T,>(items: T[], index: number, change: Partial<T>) =>
  items.map((item, position) => (position === index ? { ...item, ...change } : item));

const FieldsEditor: React.FC<{ fields: DraftField[]; onChange: (fields: DraftField[]) => void; paths?: boolean }> = ({
  fields,
  onChange,
  paths,
}) => (
  <div className="overflow-x-auto">
    <table className="w-full min-w-[680px] text-sm text-black dark:text-white">
      <thead>
        <tr className="text-left text-xs text-gray-600 dark:text-gray-400">
          <th className="font-medium pb-1 pr-2">Name on the graph</th>
          <th className="font-medium pb-1 pr-2">Field in the API reply</th>
          <th className="font-medium pb-1 pr-2">Kind</th>
          <th className="font-medium pb-1 pr-2">Search its text</th>
          <th className="font-medium pb-1 pr-2">What it means (told to the assistant)</th>
          <th />
        </tr>
      </thead>
      <tbody>
        {fields.map((field, index) => (
          <tr key={index}>
            <td className="pr-2 pb-2">
              <TextInput label="Name on the graph" value={field.name} placeholder="title" onChange={(name) => onChange(replaceAt(fields, index, { name }))} />
            </td>
            <td className="pr-2 pb-2">
              <TextInput label="Field in the API reply" paths={paths} value={field.path} placeholder="title" onChange={(path) => onChange(replaceAt(fields, index, { path }))} />
            </td>
            <td className="pr-2 pb-2 w-36">
              <select
                aria-label="Kind"
                className={selectClass}
                value={field.kind}
                onChange={(event) => onChange(replaceAt(fields, index, { kind: event.target.value as DraftField["kind"] }))}
              >
                <option value="text">Text</option>
                <option value="html">HTML text</option>
                <option value="number">Number</option>
                <option value="boolean">Yes / no</option>
                <option value="time">Date / time</option>
              </select>
            </td>
            <td className="pr-2 pb-2 text-center">
              <input
                type="checkbox"
                aria-label="Search its text"
                checked={field.searchable}
                onChange={(event) => onChange(replaceAt(fields, index, { searchable: event.target.checked }))}
              />
            </td>
            <td className="pr-2 pb-2">
              <TextInput label="What it means" value={field.description} placeholder="optional" onChange={(description) => onChange(replaceAt(fields, index, { description }))} />
            </td>
            <td className="pb-2">
              <RemoveButton label="Remove field" onClick={() => onChange(fields.filter((_, position) => position !== index))} />
            </td>
          </tr>
        ))}
      </tbody>
    </table>
    <Button type="button" variant="outline" size="sm" onClick={() => onChange([...fields, emptyField()])}>
      <Plus className="h-4 w-4 mr-1" /> Add field
    </Button>
  </div>
);

const NEW_TYPE_FIELDS = [
  { name: "id", label: "Id in the source" },
  { name: "name", label: "Name" },
];

const LinksEditor: React.FC<{
  links: DraftLink[];
  onChange: (links: DraftLink[]) => void;
  shared: SharedType[];
  paths?: boolean;
}> = ({ links, onChange, shared, paths }) => (
  <div className="space-y-3">
    {links.map((link, index) => {
      const set = (change: Partial<DraftLink>) => onChange(replaceAt(links, index, change));
      const known = shared.find((type) => type.name === link.type_name);
      return (
        <div key={index} className="flex items-start gap-2 rounded-md border border-gray-200 dark:border-[#3D3D3D] p-3">
          <div className="flex-1 space-y-2">
            <div className="grid grid-cols-1 md:grid-cols-4 gap-2">
              <Labeled label="Link to">
                <select
                  className={selectClass}
                  value={known ? known.name : ""}
                  onChange={(event) => set({ type_name: event.target.value, paths: {} })}
                >
                  {shared.map((type) => (
                    <option key={type.name} value={type.name}>
                      {type.name} (shared)
                    </option>
                  ))}
                  <option value="">A new type</option>
                </select>
              </Labeled>
              {!known && (
                <Labeled label="Type name">
                  <TextInput value={link.type_name} placeholder="Channel" onChange={(type_name) => set({ type_name })} />
                </Labeled>
              )}
              <Labeled label="Link name">
                <TextInput value={link.edge} placeholder="written_by" onChange={(edge) => set({ edge })} />
              </Labeled>
              <Labeled label="List it is in">
                <TextInput paths={paths} value={link.each} placeholder="only if several" onChange={(each) => set({ each })} />
              </Labeled>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-4 gap-2">
              {(known ? known.fields : NEW_TYPE_FIELDS).map((field) => (
                <Labeled key={field.name} label={field.label}>
                  <TextInput
                    paths={paths}
                    value={link.paths[field.name] || ""}
                    placeholder="field in the reply"
                    onChange={(value) => set({ paths: { ...link.paths, [field.name]: value } })}
                  />
                </Labeled>
              ))}
            </div>
            {known && <p className="text-xs text-gray-500 dark:text-gray-400">{known.description} Fill in the ones the source has.</p>}
          </div>
          <RemoveButton label="Remove link" onClick={() => onChange(links.filter((_, position) => position !== index))} />
        </div>
      );
    })}
    <Button type="button" variant="outline" size="sm" onClick={() => onChange([...links, emptyLink()])}>
      <Plus className="h-4 w-4 mr-1" /> Add link
    </Button>
  </div>
);

const ApiStep: React.FC<{ draft: ConnectorDraft; setDraft: (draft: ConnectorDraft) => void; editing: boolean }> = ({
  draft,
  setDraft,
  editing,
}) => {
  const api = draft.api;
  const setApi = (change: Partial<ConnectorDraft["api"]>) => setDraft({ ...draft, api: { ...api, ...change } });
  const paging = api.paging;
  const setPaging = (change: Partial<typeof paging>) => setApi({ paging: { ...paging, ...change } });
  return (
    <div className="space-y-4">
      <Section title="Name">
        <div className="grid md:grid-cols-2 gap-3">
          <Labeled label="Connector name" hint={editing ? "The name cannot change after saving." : "Shown on its card."}>
            <Input
              className={inputClass}
              value={draft.name}
              disabled={editing}
              placeholder="Team chat"
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
            />
          </Labeled>
          <Labeled label="What it holds" hint="Told to the assistant, so it knows when to use this source.">
            <TextInput value={draft.description} placeholder="Messages posted in our chat channels" onChange={(description) => setDraft({ ...draft, description })} />
          </Labeled>
        </div>
      </Section>
      <Section title="API" text="From the source's API documentation. You enter the credentials later, on the connector's own card.">
        <div className="grid md:grid-cols-2 gap-3">
          <Labeled label="API address">
            <TextInput value={api.base_url} placeholder="https://api.example.com" onChange={(base_url) => setApi({ base_url })} />
          </Labeled>
          <Labeled label="Path that lists the records">
            <TextInput value={api.list_path} placeholder="/v1/messages" onChange={(list_path) => setApi({ list_path })} />
          </Labeled>
          <Labeled label="Sign-in">
            <select className={selectClass} value={api.auth} onChange={(event) => setApi({ auth: event.target.value as typeof api.auth })}>
              <option value="bearer">Token (Bearer)</option>
              <option value="basic">Username or email, with a key or password</option>
              <option value="api_key">API key in a header</option>
              <option value="none">None</option>
            </select>
          </Labeled>
          {api.auth === "api_key" && (
            <Labeled label="Header name">
              <TextInput value={api.header} placeholder="X-API-Key" onChange={(header) => setApi({ header })} />
            </Labeled>
          )}
          <Labeled label="Path to test the credentials" hint="Optional. Without it the first page of records is read.">
            <TextInput value={api.test_path} placeholder="/v1/me" onChange={(test_path) => setApi({ test_path })} />
          </Labeled>
        </div>
        <div>
          <div className="text-sm font-medium mb-1 text-black dark:text-white">Fixed parameters</div>
          {api.params.map((param, index) => (
            <div key={index} className="flex gap-2 mb-2">
              <TextInput label="Parameter name" value={param.name} placeholder="limit" onChange={(name) => setApi({ params: replaceAt(api.params, index, { name }) })} />
              <TextInput label="Parameter value" value={param.value} placeholder="100" onChange={(value) => setApi({ params: replaceAt(api.params, index, { value }) })} />
              <RemoveButton label="Remove parameter" onClick={() => setApi({ params: api.params.filter((_, position) => position !== index) })} />
            </div>
          ))}
          <Button type="button" variant="outline" size="sm" onClick={() => setApi({ params: [...api.params, { name: "", value: "" }] })}>
            <Plus className="h-4 w-4 mr-1" /> Add parameter
          </Button>
        </div>
      </Section>
      <Section title="More than one page">
        <div className="grid md:grid-cols-2 gap-3">
          <Labeled label="How the next page is asked for">
            <select className={selectClass} value={paging.kind} onChange={(event) => setPaging({ kind: event.target.value as typeof paging.kind })}>
              <option value="none">Everything comes in one reply</option>
              <option value="page">By page number (1, 2, 3…)</option>
              <option value="offset">By how many records to skip</option>
              <option value="cursor">With a cursor from the reply</option>
              <option value="next_url">With a link from the reply</option>
              <option value="last_id">With the id of the last record</option>
            </select>
          </Labeled>
          {(paging.kind === "cursor" || paging.kind === "next_url") && (
            <Labeled label={paging.kind === "cursor" ? "Cursor field in the reply" : "Link field in the reply"}>
              <TextInput value={paging.field} placeholder={paging.kind === "cursor" ? "meta.next_cursor" : "links.next"} onChange={(field) => setPaging({ field })} />
            </Labeled>
          )}
          {paging.kind !== "none" && paging.kind !== "next_url" && (
            <Labeled label="Parameter to send it in">
              <TextInput value={paging.param} placeholder={{ page: "page", offset: "offset", cursor: "cursor", last_id: "after" }[paging.kind]} onChange={(param) => setPaging({ param })} />
            </Labeled>
          )}
          {paging.kind !== "none" && (
            <Labeled label="Field that is true on the last page" hint="Optional.">
              <TextInput value={paging.stop} placeholder="is_last" onChange={(stop) => setPaging({ stop })} />
            </Labeled>
          )}
        </div>
      </Section>
      <Section title="Only what changed" text="Optional. If the API can return only records changed since a time, later ingests are much faster.">
        <div className="grid md:grid-cols-3 gap-3">
          <Labeled label="Parameter">
            <TextInput value={api.since.param} placeholder="updated_after" onChange={(param) => setApi({ since: { ...api.since, param } })} />
          </Labeled>
          <Labeled label="Time format">
            <select className={selectClass} value={api.since.format} onChange={(event) => setApi({ since: { ...api.since, format: event.target.value as typeof api.since.format } })}>
              <option value="iso">2026-01-31T10:00:00Z</option>
              <option value="date">2026-01-31</option>
              <option value="epoch">Seconds since 1970</option>
            </select>
          </Labeled>
          <Labeled label="Value on the first run" hint="If the API always needs one.">
            <TextInput value={api.since.first} placeholder="2000-01-01" onChange={(first) => setApi({ since: { ...api.since, first } })} />
          </Labeled>
        </div>
      </Section>
    </div>
  );
};

const SchemaStep: React.FC<{ draft: ConnectorDraft; setDraft: (draft: ConnectorDraft) => void; shared: SharedType[] }> = ({
  draft,
  setDraft,
  shared,
}) => {
  const [sample, setSample] = useState("");
  const [note, setNote] = useState("");
  const [paths, setPaths] = useState<string[]>([]);
  const record = draft.record;
  const setRecord = (change: Partial<typeof record>) => setDraft({ ...draft, record: { ...record, ...change } });
  const setChild = (index: number, change: Partial<ConnectorDraft["children"][number]>) =>
    setDraft({ ...draft, children: replaceAt(draft.children, index, change) });

  const fillFromSample = () => {
    try {
      const found = readSample(sample);
      setPaths(found.paths);
      setDraft({
        ...draft,
        api: { ...draft.api, items: found.items },
        updated_path: found.updated || draft.updated_path,
        record: { ...record, id_path: found.id || record.id_path, fields: found.fields },
      });
      setNote(`Found ${found.fields.length} fields. Remove the ones you do not need.`);
    } catch (error: any) {
      setNote(error.message);
    }
  };

  return (
    <div className="space-y-4">
      <datalist id="connector-sample-paths">
        {paths.map((path) => (
          <option key={path} value={path} />
        ))}
      </datalist>
      <Section title="Start from a sample reply" text="Optional. Paste one JSON reply of the list path (the API's documentation usually shows one) and the fields below are filled in. The sample is read in your browser and not saved.">
        <textarea
          aria-label="Sample reply"
          className={`${areaClass} h-28`}
          spellCheck={false}
          value={sample}
          placeholder='{"messages": [{"id": 1, "subject": "…", "sender": {"email": "…"}}]}'
          onChange={(event) => setSample(event.target.value)}
        />
        <div className="flex items-center gap-3">
          <Button type="button" variant="outline" size="sm" disabled={!sample.trim()} onClick={fillFromSample}>
            {record.fields.some((field) => field.path) ? "Replace the fields from the sample" : "Fill in the fields"}
          </Button>
          <span className="text-sm text-gray-600 dark:text-gray-400">{note}</span>
        </div>
      </Section>

      <Section title="Record" text="One vertex per record the API lists.">
        <div className="grid md:grid-cols-3 gap-3">
          <Labeled label="Type name" hint="Its vertex type on the graph.">
            <TextInput value={record.type_name} placeholder="ChatMessage" onChange={(type_name) => setRecord({ type_name })} />
          </Labeled>
          <Labeled label="Where the list is in the reply" hint="Empty when the reply is the list itself.">
            <TextInput value={draft.api.items} placeholder="messages" onChange={(items) => setDraft({ ...draft, api: { ...draft.api, items } })} />
          </Labeled>
          <Labeled label="Id field">
            <TextInput paths value={record.id_path} placeholder="id" onChange={(id_path) => setRecord({ id_path })} />
          </Labeled>
          <Labeled label="Last-changed field" hint="Lets a later ingest continue where this one ended.">
            <TextInput paths value={draft.updated_path} placeholder="updated_at" onChange={(updated_path) => setDraft({ ...draft, updated_path })} />
          </Labeled>
          <Labeled label="Web address of a record" hint="Optional. Other connectors link to a record when their text has this address." className="md:col-span-2">
            <TextInput value={draft.link_template} placeholder="https://app.example.com/messages/{id}" onChange={(link_template) => setDraft({ ...draft, link_template })} />
          </Labeled>
        </div>
        <FieldsEditor paths fields={record.fields} onChange={(fields) => setRecord({ fields })} />
      </Section>

      <Section title="Links" text="People and things a record names, such as its author or its channel. A shared type is the same one the other connectors use, so records from different sources meet there.">
        <LinksEditor paths shared={shared} links={record.links} onChange={(links) => setRecord({ links })} />
      </Section>

      <Section title="Sub-records" text="Optional. Records that belong to one of the records above, such as comments or replies.">
        {draft.children.map((child, index) => (
          <div key={index} className="rounded-md border border-gray-200 dark:border-[#3D3D3D] p-3 space-y-3">
            <div className="grid md:grid-cols-3 gap-3">
              <Labeled label="Type name">
                <TextInput value={child.type_name} placeholder="ChatReply" onChange={(type_name) => setChild(index, { type_name })} />
              </Labeled>
              <Labeled label="Where they come from">
                <select className={selectClass} value={child.source} onChange={(event) => setChild(index, { source: event.target.value as typeof child.source })}>
                  <option value="call">Another API path</option>
                  <option value="inside">A list inside the record</option>
                </select>
              </Labeled>
              {child.source === "inside" ? (
                <Labeled label="List field in the record">
                  <TextInput value={child.inside_path} placeholder="comments" onChange={(inside_path) => setChild(index, { inside_path })} />
                </Labeled>
              ) : (
                <>
                  <Labeled label="API path" hint="{id} is the record's id.">
                    <TextInput value={child.call_path} placeholder="/v1/messages/{id}/replies" onChange={(call_path) => setChild(index, { call_path })} />
                  </Labeled>
                  <Labeled label="Where the list is in that reply">
                    <TextInput value={child.items} placeholder="replies" onChange={(items) => setChild(index, { items })} />
                  </Labeled>
                </>
              )}
              <Labeled label="Id field">
                <TextInput value={child.id_path} placeholder="id" onChange={(id_path) => setChild(index, { id_path })} />
              </Labeled>
            </div>
            <FieldsEditor fields={child.fields} onChange={(fields) => setChild(index, { fields })} />
            <LinksEditor shared={shared} links={child.links} onChange={(links) => setChild(index, { links })} />
            <Button type="button" variant="ghost" size="sm" onClick={() => setDraft({ ...draft, children: draft.children.filter((_, position) => position !== index) })}>
              <Trash2 className="h-4 w-4 mr-1" /> Remove sub-record
            </Button>
          </div>
        ))}
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() =>
            setDraft({
              ...draft,
              children: [
                ...draft.children,
                { type_name: "", description: "", id_path: "id", fields: [emptyField()], links: [], source: "call", inside_path: "", call_path: "", items: "" },
              ],
            })
          }
        >
          <Plus className="h-4 w-4 mr-1" /> Add sub-record
        </Button>
      </Section>
    </div>
  );
};

interface PreviewReply {
  ok: boolean;
  error?: string;
  definition?: any;
  schema?: { status: string; conflicts?: string[]; preview?: SchemaPreview };
}

export const DefinitionEditor: React.FC<{
  graph: string;
  shared: SharedType[];
  open: boolean;
  // The custom connector being edited; none to add one.
  editing?: string;
  onClose: () => void;
  onSaved: (type?: string) => void;
}> = ({ graph, shared, open, editing, onClose, onSaved }) => {
  const [draft, setDraft] = useState<ConnectorDraft>(emptyDraft);
  const [step, setStep] = useState<"api" | "schema">("api");
  // The definition as JSON, while the advanced view is open.
  const [json, setJson] = useState<string | null>(null);
  const [reply, setReply] = useState<PreviewReply | null>(null);
  const [shown, setShown] = useState<SchemaPreview | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [removing, setRemoving] = useState(false);
  const base = `/ui/${graph}/connector-definitions`;

  useEffect(() => {
    if (!open) return;
    setDraft(emptyDraft());
    setStep("api");
    setJson(null);
    setReply(null);
    setShown(null);
    setError("");
    setRemoving(false);
    if (!editing) return;
    let active = true;
    setBusy("load");
    call(`${base}/${encodeURIComponent(editing)}`)
      .then((data) => {
        if (!active) return;
        if (data.draft) setDraft(data.draft);
        else setJson(JSON.stringify(data, null, 2));
      })
      .catch((exc) => active && setError(exc.message))
      .finally(() => active && setBusy(""));
    return () => {
      active = false;
    };
  }, [open, editing, base]);

  const check = useCallback(async (): Promise<PreviewReply> => {
    let source: Record<string, unknown> = { draft };
    if (json !== null) {
      try {
        // Edited by hand, the form no longer describes it.
        const { draft: _form, ...definition } = JSON.parse(json);
        source = { definition };
      } catch (exc: any) {
        return { ok: false, error: `Not valid JSON: ${exc.message}` };
      }
    }
    return call(`${base}/preview`, "POST", { ...source, replacing: editing || null });
  }, [draft, json, base, editing]);

  // The preview follows the form, a moment after the last change.
  const previewing = open && busy !== "load" && (json !== null ? !!json.trim() : step === "schema");
  useEffect(() => {
    if (!previewing) return;
    let active = true;
    const timer = window.setTimeout(() => {
      check()
        .then((data) => {
          if (!active) return;
          setReply(data);
          const next = data.schema?.preview;
          // Redraw only when the schema changed.
          if (next) setShown((current) => (JSON.stringify(current) === JSON.stringify(next) ? current : next));
        })
        .catch((exc) => active && setReply({ ok: false, error: exc.message }));
    }, 800);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [previewing, check]);

  const run = async (name: string, action: () => Promise<void>) => {
    setBusy(name);
    setError("");
    try {
      await action();
    } catch (exc: any) {
      setError(exc.message);
    } finally {
      setBusy("");
    }
  };

  const save = () =>
    run("save", async () => {
      const checked = await check();
      setReply(checked);
      if (!checked.ok) throw new Error(checked.error || "The connector is not complete.");
      const type = checked.definition.type;
      await call(`${base}/${encodeURIComponent(type)}`, "PUT", checked.definition);
      onSaved(editing ? undefined : type);
      onClose();
    });

  const remove = () =>
    run("delete", async () => {
      await call(`${base}/${encodeURIComponent(editing || "")}`, "DELETE");
      onSaved();
      onClose();
    });

  const showJson = () =>
    run("json", async () => {
      const checked = await check();
      if (!checked.ok) throw new Error(`Finish the form first: ${checked.error}`);
      const { draft: _form, ...definition } = checked.definition;
      setJson(JSON.stringify(definition, null, 2));
    });

  const conflicts = reply?.schema?.conflicts || [];
  const lastStep = json !== null || step === "schema";
  const steps: ["api" | "schema", string][] = [
    ["api", "1. Name and API"],
    ["schema", "2. Schema"],
  ];
  return (
    <Dialog open={open} onOpenChange={(value) => !value && !busy && onClose()}>
      <DialogContent
        className="sm:max-w-5xl max-h-[90vh] overflow-y-auto bg-white dark:bg-background border-gray-300 dark:border-[#3D3D3D]"
        onInteractOutside={(event) => event.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle className="text-black dark:text-white">
            {editing ? `Edit ${draft.name || editing}` : "Create a connector"}
          </DialogTitle>
          <DialogDescription className="text-gray-600 dark:text-[#D9D9D9]">
            Name it, choose its schema and save. It then gets its own card on {graph}, where you enter the
            credentials, install the schema and ingest.
          </DialogDescription>
        </DialogHeader>

        {busy === "load" ? (
          <div className="flex items-center gap-2 text-sm text-black dark:text-white">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading
          </div>
        ) : json !== null ? (
          <Labeled label="Definition (JSON)" hint="Saved from here, the connector is edited as JSON from then on.">
            <textarea className={`${areaClass} h-[40vh]`} spellCheck={false} value={json} onChange={(event) => setJson(event.target.value)} />
          </Labeled>
        ) : (
          <>
            <div className="flex gap-2">
              {steps.map(([name, label]) => (
                <button
                  key={name}
                  type="button"
                  aria-current={step === name ? "step" : undefined}
                  onClick={() => setStep(name)}
                  className={`px-3 py-1.5 text-sm border-b-2 ${
                    step === name
                      ? "border-tigerOrange text-black dark:text-white font-medium"
                      : "border-transparent text-gray-600 dark:text-gray-400"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            {step === "api" ? (
              <ApiStep draft={draft} setDraft={setDraft} editing={!!editing} />
            ) : (
              <SchemaStep draft={draft} setDraft={setDraft} shared={shared} />
            )}
          </>
        )}

        {previewing && (
          <Section title="Schema preview" text={`What this connector adds to ${graph}. Nothing is installed until you do it from its card.`}>
            {reply && !reply.ok && <p className="text-sm text-amber-700 dark:text-amber-300">To finish: {reply.error}</p>}
            {conflicts.length > 0 && <p className="text-sm text-red-700 dark:text-red-300">{conflicts.join("; ")}</p>}
            {shown ? <SchemaPreviewGraph preview={shown} /> : !reply && <Loader2 className="h-4 w-4 animate-spin" />}
          </Section>
        )}

        {error && (
          <div role="alert" className="rounded-md border border-red-200 dark:border-red-800 bg-red-50 dark:bg-red-900/20 p-3 text-sm text-red-700 dark:text-red-300 whitespace-pre-wrap">
            {error}
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            {json === null && step === "schema" && (
              <Button variant="ghost" size="sm" onClick={showJson} disabled={!!busy}>
                Advanced: edit as JSON
              </Button>
            )}
            {json !== null && (draft.name || !editing) && (
              <Button variant="ghost" size="sm" onClick={() => setJson(null)} disabled={!!busy}>
                Back to the form
              </Button>
            )}
            {editing &&
              (removing ? (
                <>
                  <span className="text-sm text-black dark:text-white">Remove it? Its schema and data stay on the graph.</span>
                  <Button variant="outline" size="sm" onClick={remove} disabled={!!busy}>
                    Remove
                  </Button>
                  <Button variant="ghost" size="sm" onClick={() => setRemoving(false)} disabled={!!busy}>
                    Keep
                  </Button>
                </>
              ) : (
                <Button variant="ghost" size="sm" onClick={() => setRemoving(true)} disabled={!!busy}>
                  <Trash2 className="h-4 w-4 mr-1" /> Remove connector
                </Button>
              ))}
          </div>
          <div className="flex gap-2">
            {json === null && step === "schema" && (
              <Button variant="outline" onClick={() => setStep("api")} disabled={!!busy}>
                <ArrowLeft className="h-4 w-4 mr-2" /> Back
              </Button>
            )}
            {lastStep ? (
              <Button className="gradient text-white" onClick={save} disabled={!!busy || conflicts.length > 0}>
                {busy === "save" ? <Loader2 className="h-4 w-4 mr-2 animate-spin" /> : <Save className="h-4 w-4 mr-2" />}
                Save connector
              </Button>
            ) : (
              <Button className="gradient text-white" onClick={() => setStep("schema")} disabled={!!busy}>
                Next: schema <ArrowRight className="h-4 w-4 ml-2" />
              </Button>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
};

/** The card that creates a connector on the graph. */
export const CustomConnectorCard: React.FC<{ graph: string; shared: SharedType[]; onSaved: (type?: string) => void }> = ({
  graph,
  shared,
  onSaved,
}) => {
  const [open, setOpen] = useState(false);
  return (
    <>
      <div className="border border-dashed border-gray-300 dark:border-[#3D3D3D] rounded-lg p-6 bg-white dark:bg-shadeA flex flex-col h-full">
        <div className="mb-4">
          <div className="w-12 h-12 rounded-full bg-tigerOrange/10 flex items-center justify-center mb-4">
            <Puzzle className="h-6 w-6 text-tigerOrange" />
          </div>
          <h2 className="text-lg font-semibold mb-2 text-black dark:text-white">Custom connector</h2>
          <p className="text-sm text-gray-600 dark:text-[#D9D9D9] mb-4">
            Connect any source that has a REST API. Name it, choose its schema and save; it then gets its own card here.
          </p>
        </div>
        <div className="mt-auto pt-4 border-t border-gray-300 dark:border-[#3D3D3D]">
          <Button onClick={() => setOpen(true)} className="gradient w-full text-white" disabled={!graph}>
            <Plus className="h-4 w-4 mr-2" />
            Create a connector
          </Button>
        </div>
      </div>
      <DefinitionEditor graph={graph} shared={shared} open={open} onClose={() => setOpen(false)} onSaved={onSaved} />
    </>
  );
};
