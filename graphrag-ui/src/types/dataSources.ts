export interface JiraSource {
  id: string;
  type: "jira_cloud";
  enabled: boolean;
  display_name: string;
  connection: {
    site_url: string;
    email: string;
    api_token: string;
    cloud_id?: string | null;
  };
  scope: {
    project_keys: string[];
    created_after?: string | null;
    updated_after?: string | null;
    status_categories?: Array<"new" | "indeterminate" | "done">;
    jql_extra: string;
    include_comments: boolean;
    story_points_field?: string | null;
  };
  token_available?: boolean;
  sync: {
    overlap_seconds: number;
    checkpoint?: string | null;
    last_tested_at?: string | null;
    last_started_at?: string | null;
    last_completed_at?: string | null;
    last_error?: string | null;
    last_issue_count: number;
  };
}

export type ZendeskTicketStatus =
  | "new"
  | "open"
  | "pending"
  | "hold"
  | "solved"
  | "closed";

export interface ConfluenceSource {
  id: string;
  type: "confluence";
  enabled: boolean;
  display_name: string;
  token_available?: boolean;
  sync_running?: boolean;
  connection: {
    site: string;
    email: string;
    api_token?: string;
  };
  scope: {
    space_keys?: string[];
    content_types?: Array<"page" | "blogpost">;
    updated_after?: string | null;
  };
  sync: {
    overlap_seconds: number;
    checkpoint?: string | null;
    last_content_id?: string | null;
    failed_content_ids?: string[];
    pending_comment_content_ids?: string[];
    last_tested_at?: string | null;
    last_started_at?: string | null;
    last_completed_at?: string | null;
    last_error?: string | null;
    last_link_error?: string | null;
    last_page_count: number;
    progress_checked?: number;
    progress_written?: number;
    progress_phase?: string | null;
  };
}

export interface JiraSchemaStatus {
  status:
    | "not_initialized"
    | "not_installed"
    | "incomplete"
    | "conflict"
    | "installed";
  missing: Record<string, string[]>;
  conflicts: string[];
  install?: {
    status: "queued" | "running" | "completed" | "failed";
    error?: string | null;
  } | null;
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
}

export interface ConnectorType {
  type: string;
  label: string;
  store_secrets: boolean;
  connection: ConnectorField[];
  filters: ConnectorFilter[];
  ui: Record<string, string | undefined>;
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
