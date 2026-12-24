export interface SchemaStatus {
  status:
    | "not_initialized"
    | "not_installed"
    | "incomplete"
    | "conflict"
    | "installed";
  missing: Record<string, string[]>;
  conflicts: string[];
  /** What installing adds on top of the graph's current schema. */
  preview?: SchemaPreview;
  install?: {
    status: "queued" | "running" | "completed" | "failed";
    error?: string | null;
  } | null;
}

export type SchemaChange = "new" | "extended" | "exists";

export interface SchemaAttribute {
  name: string;
  type?: string;
}

export interface SchemaPreview {
  vertices: {
    name: string;
    description?: string;
    attributes: SchemaAttribute[];
    state: SchemaChange;
    adds: string[];
  }[];
  edges: {
    name: string;
    description?: string;
    pairs: { from: string; to: string }[];
    attributes: SchemaAttribute[];
    state: SchemaChange;
    adds: string[];
  }[];
}

/** A connector as its definition describes it (GET /ui/{graph}/connector-types). */
export interface ConnectorField {
  name: string;
  label: string;
  kind: "text" | "email" | "url" | "secret";
  required: boolean;
  locked: boolean;
  placeholder?: string;
}

export interface ConnectorFilter {
  name: string;
  label: string;
  placeholder?: string;
  op: "in" | "include_exclude" | "range" | "query";
  value_kind: "string" | "email" | "date" | "enum" | "text";
  choices: string[];
  resolve: boolean;
  required: boolean;
  // The values can be loaded from the source (spaces, projects).
  load_choices?: boolean;
}

export interface ConnectorType {
  type: string;
  label: string;
  store_secrets: boolean;
  connection: ConnectorField[];
  filters: ConnectorFilter[];
  ui: Record<string, string | undefined>;
  // Added to this graph from the UI (a custom connector).
  custom?: boolean;
}

export interface ConnectorSource {
  id: string;
  type: string;
  enabled: boolean;
  display_name: string;
  token_available?: boolean;
  sync_running?: boolean;
  connection: Record<string, string>;
  scope: Record<string, any>;
  sync: {
    overlap_seconds: number;
    checkpoint?: string | null;
    last_key?: string | null;
    failed_ids?: string[];
    pending_ids?: string[];
    last_tested_at?: string | null;
    last_started_at?: string | null;
    last_completed_at?: string | null;
    last_error?: string | null;
    last_link_error?: string | null;
    last_record_count: number;
    progress_checked?: number;
    progress_written?: number;
    progress_phase?: string | null;
  };
}

/** A vertex type every connector can use by name (framework/shared_types.json). */
export interface SharedType {
  name: string;
  description: string;
  fields: { name: string; label: string }[];
}

/** What a trial read of a few records would store (framework/check.py). */
export interface RecordCheckResult {
  ok: boolean;
  records_read: number;
  types: { name: string; count: number; id?: string; attributes?: Record<string, unknown>; text?: string }[];
  edges: Record<string, number>;
  problems: string[];
  notes: string[];
}
