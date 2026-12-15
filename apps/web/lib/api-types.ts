// AUTO-GENERATED from docs/openapi.json by scripts/generate_web_types.py — do not edit by hand.
/* eslint-disable */

export interface ApiEndpoint_40a49e9b { method: "GET"; path: "/api/v2/audit"; summary: "Audit Timeline"; }
export interface ApiEndpoint_3be2134a { method: "GET"; path: "/api/v2/budget"; summary: "Budget Status"; }
export interface ApiEndpoint_4163d975 { method: "GET"; path: "/api/v2/channels"; summary: "List Channels"; }
export interface ApiEndpoint_6b6c9a92 { method: "GET"; path: "/api/v2/channels/{channel_id}/health"; summary: "Channel Health"; }
export interface ApiEndpoint_cfa11626 { method: "POST"; path: "/api/v2/channels/{channel_id}/sync"; summary: "Wake Channel Sync"; }
export interface ApiEndpoint_a00e475d { method: "GET"; path: "/api/v2/conversations"; summary: "List Conversations"; }
export interface ApiEndpoint_2d13d85e { method: "GET"; path: "/api/v2/conversations/{conv_id}"; summary: "Conversation Detail"; }
export interface ApiEndpoint_fa585413 { method: "GET"; path: "/api/v2/conversations/{conv_id}/evidence/trace/{trace_id}"; summary: "Conversation Trace Evidence"; }
export interface ApiEndpoint_080e89d7 { method: "POST"; path: "/api/v2/conversations/{conv_id}/graph-runs"; summary: "Start Graph"; }
export interface ApiEndpoint_e400021b { method: "GET"; path: "/api/v2/deliveries/{delivery_id}"; summary: "Get Delivery"; }
export interface ApiEndpoint_e1dfaa77 { method: "POST"; path: "/api/v2/deliveries/{delivery_id}/reconcile"; summary: "Reconcile Delivery Http"; }
export interface ApiEndpoint_7e6cac92 { method: "GET"; path: "/api/v2/events"; summary: "Event Stream"; }
export interface ApiEndpoint_bd6bc88d { method: "GET"; path: "/api/v2/graph-runs/{run_id}"; summary: "Fetch Graph"; }
export interface ApiEndpoint_77e61024 { method: "POST"; path: "/api/v2/graph-runs/{run_id}/approve"; summary: "Approve Graph Run"; }
export interface ApiEndpoint_40c3347c { method: "GET"; path: "/api/v2/knowledge/search"; summary: "Knowledge Search"; }
export interface ApiEndpoint_4f42e239 { method: "GET"; path: "/api/v2/me"; summary: "Me"; }
export interface ApiEndpoint_28df90a1 { method: "POST"; path: "/api/v2/memberships/{membership_id}/disable"; summary: "Disable Membership"; }
export interface ApiEndpoint_d9bd93a8 { method: "GET"; path: "/api/v2/runs/{run_id}/evidence"; summary: "Run Evidence"; }
export interface ApiEndpoint_a3200c15 { method: "GET"; path: "/api/v2/stock"; summary: "Stock Read"; }
export interface ApiEndpoint_f1c5f28d { method: "POST"; path: "/api/v2/tenants/current/pause-outbound"; summary: "Pause Outbound"; }
export interface ApiEndpoint_81266bd5 { method: "POST"; path: "/api/v2/tenants/current/resume-outbound"; summary: "Resume Outbound"; }
export interface ApiEndpoint_856b0345 { method: "GET"; path: "/api/v2/tools/catalog"; summary: "Tool Catalog"; }
export interface ApiEndpoint_4a162439 { method: "GET"; path: "/auth/login"; summary: "Oidc Login"; }
export interface ApiEndpoint_e34c95fa { method: "POST"; path: "/auth/logout"; summary: "Logout"; }
export interface ApiEndpoint_1bad252d { method: "GET"; path: "/metrics"; summary: "Metrics Endpoint"; }

export const API_V2_ENDPOINTS = [
  { method: "GET", path: "/api/v2/audit", summary: "Audit Timeline" },
  { method: "GET", path: "/api/v2/budget", summary: "Budget Status" },
  { method: "GET", path: "/api/v2/channels", summary: "List Channels" },
  { method: "GET", path: "/api/v2/channels/{channel_id}/health", summary: "Channel Health" },
  { method: "POST", path: "/api/v2/channels/{channel_id}/sync", summary: "Wake Channel Sync" },
  { method: "GET", path: "/api/v2/conversations", summary: "List Conversations" },
  { method: "GET", path: "/api/v2/conversations/{conv_id}", summary: "Conversation Detail" },
  { method: "GET", path: "/api/v2/conversations/{conv_id}/evidence/trace/{trace_id}", summary: "Conversation Trace Evidence" },
  { method: "POST", path: "/api/v2/conversations/{conv_id}/graph-runs", summary: "Start Graph" },
  { method: "GET", path: "/api/v2/deliveries/{delivery_id}", summary: "Get Delivery" },
  { method: "POST", path: "/api/v2/deliveries/{delivery_id}/reconcile", summary: "Reconcile Delivery Http" },
  { method: "GET", path: "/api/v2/events", summary: "Event Stream" },
  { method: "GET", path: "/api/v2/graph-runs/{run_id}", summary: "Fetch Graph" },
  { method: "POST", path: "/api/v2/graph-runs/{run_id}/approve", summary: "Approve Graph Run" },
  { method: "GET", path: "/api/v2/knowledge/search", summary: "Knowledge Search" },
  { method: "GET", path: "/api/v2/me", summary: "Me" },
  { method: "POST", path: "/api/v2/memberships/{membership_id}/disable", summary: "Disable Membership" },
  { method: "GET", path: "/api/v2/runs/{run_id}/evidence", summary: "Run Evidence" },
  { method: "GET", path: "/api/v2/stock", summary: "Stock Read" },
  { method: "POST", path: "/api/v2/tenants/current/pause-outbound", summary: "Pause Outbound" },
  { method: "POST", path: "/api/v2/tenants/current/resume-outbound", summary: "Resume Outbound" },
  { method: "GET", path: "/api/v2/tools/catalog", summary: "Tool Catalog" },
  { method: "GET", path: "/auth/login", summary: "Oidc Login" },
  { method: "POST", path: "/auth/logout", summary: "Logout" },
  { method: "GET", path: "/metrics", summary: "Metrics Endpoint" },
] as const;

export type ApiV2Endpoint = (typeof API_V2_ENDPOINTS)[number];
export type Json = string | number | boolean | null | { [k: string]: Json } | Json[];
export interface MeResponse { user: { id: string; alias: string; name: string; email: string }; role: string; permissions: string[]; tenant: { id: string; slug: string; name: string }; csrf_token: string; auth_method: string; features: Record<string, boolean | string>; clock: string; }
export interface ConversationDetail { id: string; stage: string; control_mode: string; priority_score: number; next_action: string; requirements_revision: number; [k: string]: unknown; }
