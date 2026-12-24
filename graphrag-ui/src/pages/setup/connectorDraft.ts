/** The form a custom connector is made from (framework/builder.py reads it). */

export interface DraftField {
  name: string;
  path: string;
  kind: "text" | "html" | "number" | "boolean" | "time";
  searchable: boolean;
  description: string;
}

export interface DraftLink {
  type_name: string;
  edge: string;
  /** The list it is in, when a record can have several. */
  each: string;
  /** Where its values are: a shared type's fields, or id and name. */
  paths: Record<string, string>;
}

export interface DraftRecord {
  type_name: string;
  description: string;
  id_path: string;
  fields: DraftField[];
  links: DraftLink[];
}

export interface DraftChild extends DraftRecord {
  source: "inside" | "call";
  inside_path: string;
  call_path: string;
  items: string;
}

export interface ConnectorDraft {
  name: string;
  description: string;
  api: {
    base_url: string;
    auth: "none" | "bearer" | "basic" | "api_key";
    header: string;
    test_path: string;
    list_path: string;
    params: { name: string; value: string }[];
    items: string;
    paging: {
      kind: "none" | "next_url" | "cursor" | "page" | "offset" | "last_id";
      field: string;
      param: string;
      stop: string;
    };
    since: { param: string; format: "iso" | "date" | "epoch"; first: string };
  };
  record: DraftRecord;
  updated_path: string;
  link_template: string;
  children: DraftChild[];
}

export const emptyField = (): DraftField => ({ name: "", path: "", kind: "text", searchable: false, description: "" });

export const emptyLink = (): DraftLink => ({ type_name: "Person", edge: "", each: "", paths: {} });

export const emptyDraft = (): ConnectorDraft => ({
  name: "",
  description: "",
  api: {
    base_url: "",
    auth: "bearer",
    header: "",
    test_path: "",
    list_path: "",
    params: [],
    items: "",
    paging: { kind: "none", field: "", param: "", stop: "" },
    since: { param: "", format: "iso", first: "" },
  },
  record: { type_name: "", description: "", id_path: "id", fields: [emptyField()], links: [] },
  updated_path: "",
  link_template: "",
  children: [],
});

// Common field names the database reserves; the server checks the full list.
const RESERVED = new Set(
  "type order group key from to index limit offset filter set list map count datetime header target values update log file query graph vertex edge range row sample job".split(" "),
);
const TIME_NAME = /(^|[._])(created|updated|modified|changed|date|time|timestamp|sent|posted)|(_at|At|_on|Date|Time)$/;
const TEXT_NAME = /(^|[._])(title|subject|summary|description|body|content|text|message|notes?)$/i;

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** The list of records in a reply: the nearest list of objects, its path and rows. */
const findList = (reply: unknown): { items: string; rows: Record<string, unknown>[] } | null => {
  let level: [string, unknown][] = [["", reply]];
  for (let depth = 0; depth < 5 && level.length; depth += 1) {
    const lists = level
      .filter((entry): entry is [string, unknown[]] => Array.isArray(entry[1]) && entry[1].some(isObject))
      .sort((a, b) => b[1].length - a[1].length);
    if (lists.length) return { items: lists[0][0], rows: lists[0][1].filter(isObject) };
    level = level.flatMap(([path, value]) =>
      isObject(value) ? Object.entries(value).map(([key, item]): [string, unknown] => [path ? `${path}.${key}` : key, item]) : [],
    );
  }
  return null;
};

const kindOf = (path: string, value: unknown): DraftField["kind"] => {
  if (typeof value === "boolean") return "boolean";
  const isoTime = typeof value === "string" && /^\d{4}-\d{2}-\d{2}([T ]|$)/.test(value);
  const epoch = typeof value === "number" && value > 1e8 && value < 1e10;
  if (isoTime || (epoch && TIME_NAME.test(path))) return "time";
  if (typeof value === "number") return /(^|[._])id$|Id$/.test(path) ? "text" : "number";
  return typeof value === "string" && /<(p|div|br|span|a|ul|li)\b/i.test(value) ? "html" : "text";
};

/** The records' fields, read from one pasted reply of the API. */
export const readSample = (text: string) => {
  let reply: unknown;
  try {
    reply = JSON.parse(text);
  } catch (exc: any) {
    throw new Error(`The sample is not valid JSON: ${exc.message}`);
  }
  // A single record is a sample too.
  const list = findList(reply) || (isObject(reply) ? { items: "", rows: [reply] } : null);
  if (!list) throw new Error("No list of records was found in the sample.");

  const values = new Map<string, unknown>();
  const collect = (item: Record<string, unknown>, prefix: string, depth: number) => {
    for (const [key, value] of Object.entries(item)) {
      if (!/^[A-Za-z0-9_$@-]+$/.test(key)) continue;
      const path = prefix ? `${prefix}.${key}` : key;
      if (isObject(value)) {
        if (depth < 3) collect(value, path, depth + 1);
      } else if (!Array.isArray(value) || !value.some((entry) => typeof entry === "object")) {
        if (values.get(path) === undefined || values.get(path) === null) values.set(path, value);
      }
    }
  };
  list.rows.slice(0, 20).forEach((row) => collect(row, "", 0));

  const paths = [...values.keys()];
  const used = new Set<string>();
  const fields = paths.map((path): DraftField => {
    let name = path.replace(/[^A-Za-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
    if (!/^[A-Za-z]/.test(name) || RESERVED.has(name.toLowerCase())) name = `field_${name}`;
    while (used.has(name.toLowerCase())) name = `${name}_2`;
    used.add(name.toLowerCase());
    const value = values.get(path);
    const kind = kindOf(path, value);
    const textual = kind === "html" || (kind === "text" && typeof value === "string");
    return { ...emptyField(), name, path, kind, searchable: kind === "html" || (textual && TEXT_NAME.test(path)) };
  });
  const times = fields.filter((field) => field.kind === "time").map((field) => field.path);
  return {
    items: list.items,
    paths,
    fields,
    id: paths.find((path) => path === "id") || paths.find((path) => /^(key|uuid|_id)$/.test(path)) || paths.find((path) => /(_id|Id)$/.test(path)) || "",
    updated: times.find((path) => /updated|modified|changed/i.test(path)) || times[0] || "",
  };
};
