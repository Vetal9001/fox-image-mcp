/**
 * FOX MEDIA — image MCP server for DARK TRACE (Cloudflare Workers, Free plan). Version 0.2.1
 *
 * Model:  @cf/black-forest-labs/flux-2-klein-4b (weights Apache 2.0), up to 4 reference images.
 * Auth:   /mcp — (1) header `x-api-key: <API_KEY>` if the Claude connector supports request headers,
 *               (2) otherwise OAuth 2.1 + PKCE S256 (Claude custom connector "Sign in"), gated by OWNER_PASSWORD.
 *         /export/* — header `x-export-key: <EXPORT_KEY>` or `Authorization: Bearer <EXPORT_KEY>` (render pulls APPROVED images).
 *         /admin/revoke-all — header `x-api-key: <API_KEY>`.
 *         No secret ever travels in a URL. Image links are HMAC-signed, short-lived capabilities.
 * Budget: Durable Object ledger reserves the worst-case Neuron cost atomically BEFORE each call.
 *         Production budget DAILY_PRODUCTION_BUDGET (7000); hard ceiling DAILY_NEURON_CAP (8000),
 *         reachable only with use_reserve=true; never above the free 10000.
 * Store:  Workers KV holds the model's Base64 text as-is (no decode/re-encode on generation), with TTL.
 *         Approved images are pulled by the render container into private project files.
 *         Optional GitHub archive is OFF unless GITHUB_TOKEN + GITHUB_REPO are set.
 * No secrets live in this file or in wrangler.jsonc.
 */
import { DurableObject } from "cloudflare:workers";
import { Buffer } from "node:buffer";
import {
  OAuthProvider,
  getOAuthApi,
  AuthorizationError,
  CimdFetchError,
  type ConsentDescription,
} from "@cloudflare/workers-oauth-provider";

export interface Env {
  AI: Ai;
  IMAGES_KV: KVNamespace;
  OAUTH_KV: KVNamespace;
  LEDGER: DurableObjectNamespace<Ledger>;
  PUBLIC_URL: string;
  DAILY_PRODUCTION_BUDGET: string;
  DAILY_NEURON_CAP: string;
  DAILY_IMAGE_CAP: string;
  LINK_TTL_HOURS: string;
  ACCESS_TOKEN_TTL: string;
  ARCHIVE_MAX_MB: string;
  GITHUB_REPO: string;
  GITHUB_BRANCH: string;
  // secrets (dashboard only)
  API_KEY?: string;
  EXPORT_KEY?: string;
  OWNER_PASSWORD?: string;
  LINK_SECRET?: string;
  GITHUB_TOKEN?: string;
}

const MODEL = "@cf/black-forest-labs/flux-2-klein-4b";
// Official Workers AI price list: 26.05 Neurons per output 512x512 tile, 5.37 per input tile.
// The tile-counting rule is not published, so the guard reserves the upper bound
// (each side rounded up to whole tiles). Replace with measured values after the live test.
const NEURONS_OUT_TILE = 26.05;
const NEURONS_IN_TILE = 5.37;
const FREE_NEURONS_PER_DAY = 10_000;
const MIN_SECRET = 32;

export type Preset = "draft" | "final" | "final_lite" | "ref";
export const PRESETS: Record<Preset, { w: number; h: number; ttlDays: number }> = {
  draft: { w: 576, h: 1024, ttlDays: 7 }, // 9:16 preview
  final: { w: 1088, h: 1920, ttlDays: 30 }, // 9:16; renderer crops 4 px per side -> 1080x1920
  final_lite: { w: 864, h: 1536, ttlDays: 30 }, // 9:16, exactly 6 tiles; renderer upscales x1.25
  ref: { w: 496, h: 496, ttlDays: 30 }, // < 512x512, usable as a reference image
};
export const tilesUpper = (w: number, h: number) => Math.ceil(w / 512) * Math.ceil(h / 512);
export const tilesArea = (w: number, h: number) => Math.ceil((w * h) / (512 * 512));
export const costUpper = (w: number, h: number, refs: number) => tilesUpper(w, h) * NEURONS_OUT_TILE + refs * NEURONS_IN_TILE;
export const costLower = (w: number, h: number, refs: number) => tilesArea(w, h) * NEURONS_OUT_TILE + refs * NEURONS_IN_TILE;
const utcDay = () => new Date().toISOString().slice(0, 10);
const r2 = (n: number) => Math.round(n * 100) / 100;

type ImageRow = {
  id: string; created: string; preset: string; w: number; h: number; refs: number; cost: number;
  prompt: string; mime: string; b64_len: number; approved: number; exported: string | null; archived: string | null;
  b64_sha256: string;
};

// ---------------------------------------------------------------- Ledger: budget, image index, login throttle
export class Ledger extends DurableObject<Env> {
  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    const sql = ctx.storage.sql;
    sql.exec(`CREATE TABLE IF NOT EXISTS usage(day TEXT PRIMARY KEY, neurons REAL NOT NULL, images INTEGER NOT NULL)`);
    sql.exec(`CREATE TABLE IF NOT EXISTS images(id TEXT PRIMARY KEY, created TEXT, preset TEXT, w INTEGER, h INTEGER,
      refs INTEGER, cost REAL, prompt TEXT, mime TEXT, b64_len INTEGER, approved INTEGER DEFAULT 0,
      exported TEXT, archived TEXT, b64_sha256 TEXT)`);
    sql.exec(`CREATE TABLE IF NOT EXISTS logins(hour TEXT PRIMARY KEY, n INTEGER NOT NULL)`);
  }
  private today() {
    const day = utcDay();
    const row = this.ctx.storage.sql
      .exec<{ neurons: number; images: number }>(`SELECT neurons, images FROM usage WHERE day=?`, day).toArray()[0];
    return { day, neurons: row?.neurons ?? 0, images: row?.images ?? 0 };
  }
  /**
   * Check-and-reserve in one synchronous step. A Durable Object runs one event at a time and this
   * method has no `await`, so parallel callers cannot interleave between the check and the write.
   */
  reserve(cost: number, limit: number, imageCap: number) {
    const t = this.today();
    if (t.neurons + cost > limit || t.images + 1 > imageCap) return { ok: false as const, ...t, limit, imageCap };
    this.ctx.storage.sql.exec(
      `INSERT INTO usage(day, neurons, images) VALUES(?, ?, 1)
       ON CONFLICT(day) DO UPDATE SET neurons = neurons + excluded.neurons, images = images + 1`, t.day, cost);
    return { ok: true as const, day: t.day, neurons: t.neurons + cost, images: t.images + 1, limit, imageCap };
  }
  refund(day: string, cost: number) {
    this.ctx.storage.sql.exec(
      `UPDATE usage SET neurons = MAX(0, neurons - ?), images = MAX(0, images - 1) WHERE day=?`, cost, day);
  }
  usage() { return this.today(); }
  addImage(r: Omit<ImageRow, "created" | "approved" | "exported" | "archived">) {
    this.ctx.storage.sql.exec(
      `INSERT INTO images(id, created, preset, w, h, refs, cost, prompt, mime, b64_len, b64_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?)`,
      r.id, new Date().toISOString(), r.preset, r.w, r.h, r.refs, r.cost, r.prompt, r.mime, r.b64_len, r.b64_sha256);
  }
  getImage(id: string) {
    return this.ctx.storage.sql.exec(`SELECT * FROM images WHERE id=?`, id).toArray()[0] as ImageRow | undefined;
  }
  approve(id: string) {
    return this.ctx.storage.sql.exec(`UPDATE images SET approved=1 WHERE id=?`, id).rowsWritten > 0;
  }
  /** Withdraw approval while the image has not been exported or archived yet. */
  unapprove(id: string) {
    const row = this.getImage(id);
    if (!row) return "unknown";
    if (row.exported || row.archived) return "locked";
    this.ctx.storage.sql.exec(`UPDATE images SET approved=0 WHERE id=?`, id);
    return "ok";
  }
  markExported(id: string) {
    return this.ctx.storage.sql.exec(
      `UPDATE images SET exported=? WHERE id=? AND approved=1`, new Date().toISOString(), id).rowsWritten > 0;
  }
  /** Reserve an archive path once; refuses a second archive of the same image or a reused path. */
  claimArchive(id: string, path: string) {
    const taken = this.ctx.storage.sql.exec(`SELECT id FROM images WHERE archived=?`, path).toArray().length > 0;
    const row = this.getImage(id);
    if (taken || !row || row.archived) return false;
    this.ctx.storage.sql.exec(`UPDATE images SET archived=? WHERE id=? AND archived IS NULL`, path, id);
    return true;
  }
  releaseArchive(id: string) { this.ctx.storage.sql.exec(`UPDATE images SET archived=NULL WHERE id=?`, id); }
  list(limit: number, onlyPendingExport = false) {
    const where = onlyPendingExport ? `WHERE approved=1 AND exported IS NULL` : ``;
    return this.ctx.storage.sql.exec(
      `SELECT id, created, preset, w, h, refs, cost, mime, approved, exported, archived, b64_sha256, substr(prompt,1,80) AS prompt
       FROM images ${where} ORDER BY created DESC LIMIT ?`, limit).toArray();
  }
  loginAttempts(recordFailure: boolean) {
    const hour = new Date().toISOString().slice(0, 13);
    if (recordFailure) {
      this.ctx.storage.sql.exec(`INSERT INTO logins VALUES(?, 1) ON CONFLICT(hour) DO UPDATE SET n = n + 1`, hour);
    }
    return this.ctx.storage.sql.exec<{ n: number }>(`SELECT n FROM logins WHERE hour=?`, hour).toArray()[0]?.n ?? 0;
  }
}
const ledger = (env: Env) => env.LEDGER.get(env.LEDGER.idFromName("main"));

// ---------------------------------------------------------------- helpers
async function hmac(secret: string, data: string) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return Buffer.from(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(data))).toString("base64url");
}
function safeEqual(a: string, b: string) {
  const x = new TextEncoder().encode(a), y = new TextEncoder().encode(b);
  return x.length === y.length && crypto.subtle.timingSafeEqual(x, y);
}
const secretOk = (given: string | null, expected?: string) =>
  !!expected && expected.length >= MIN_SECRET && given !== null && safeEqual(given, expected);
/** Password version: a keyed fingerprint of OWNER_PASSWORD stored in each grant; a new password invalidates all grants. */
async function passwordVersion(env: Env) {
  return (await hmac(env.LINK_SECRET || "no-link-secret", `pwv:${env.OWNER_PASSWORD || ""}`)).slice(0, 22);
}
async function signedUrl(env: Env, id: string) {
  const hours = Math.min(Math.max(Number(env.LINK_TTL_HOURS) || 24, 1), 168);
  const exp = Math.floor(Date.now() / 1000) + hours * 3600;
  return `${env.PUBLIC_URL}/img/${id}?exp=${exp}&sig=${await hmac(env.LINK_SECRET!, `img:${id}:${exp}`)}`;
}
/** Detect the type from the first Base64 characters, so the image is never decoded to find it. */
export function mimeFromB64(b64: string) {
  if (b64.startsWith("/9j/")) return "image/jpeg";
  if (b64.startsWith("iVBORw0KGgo")) return "image/png";
  if (b64.startsWith("UklGR")) return "image/webp";
  return "application/octet-stream";
}
const extOf = (mime: string) => (mime === "image/png" ? "png" : mime === "image/webp" ? "webp" : "jpg");
const ID_RE = /^[a-f0-9]{16}$/;
const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,59}$/;
const FOLDER_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,39}(\/[A-Za-z0-9][A-Za-z0-9_-]{0,39}){0,2}$/;

// ---------------------------------------------------------------- tools
const TOOLS = [
  {
    name: "generate_image",
    description:
      "Generate an original image with FLUX.2 klein 4B on Cloudflare's free tier. Presets: draft 576x1024 (9:16 preview), " +
      "final 1088x1920 (9:16, cropped to 1080x1920 by the renderer), final_lite 864x1536 (9:16, cheaper, upscaled by the renderer), " +
      "ref 496x496 (style/character plate usable as a reference). reference_ids: up to 4 ids of ref images. " +
      "Stops at the daily production budget; use_reserve=true allows the reserve up to the hard cap. " +
      "DARK TRACE rules: never depict real, identifiable people; images are AI illustrations, not real photos; do not strip Content Credentials.",
    inputSchema: {
      type: "object",
      properties: {
        prompt: { type: "string", minLength: 3, maxLength: 2000 },
        preset: { type: "string", enum: ["draft", "final", "final_lite", "ref"], default: "draft" },
        reference_ids: { type: "array", items: { type: "string" }, maxItems: 4 },
        use_reserve: { type: "boolean", default: false },
      },
      required: ["prompt"],
    },
  },
  { name: "get_usage", description: "Today's (UTC) reserved Neurons, budget, hard cap and how many more images fit.", inputSchema: { type: "object", properties: {} } },
  {
    name: "list_images", description: "List recent images with ids, presets, approval, export and archive status.",
    inputSchema: { type: "object", properties: { limit: { type: "integer", minimum: 1, maximum: 50, default: 20 } } },
  },
  {
    name: "approve_image", description: "Mark an image as approved for production. Only approved images can be exported to the renderer or archived.",
    inputSchema: { type: "object", properties: { id: { type: "string" } }, required: ["id"] },
  },
  {
    name: "unapprove_image", description: "Withdraw approval of an image that has not yet been exported to project files or archived.",
    inputSchema: { type: "object", properties: { id: { type: "string" } }, required: ["id"] },
  },
  {
    name: "get_image_link", description: "Fresh HMAC-signed link to an image (default 24 h), e.g. for Canva upload. The link is a capability: do not post it publicly.",
    inputSchema: { type: "object", properties: { id: { type: "string" } }, required: ["id"] },
  },
  {
    name: "archive_image",
    description: "Optional, off unless configured: copy an APPROVED image into the private GitHub archive. Never overwrites; each image archives once.",
    inputSchema: {
      type: "object",
      properties: { id: { type: "string" }, name: { type: "string" }, folder: { type: "string" } },
      required: ["id", "name"],
    },
  },
];

type ToolResult = { content: Array<Record<string, unknown>>; isError?: boolean };
const text = (t: string, isError = false): ToolResult => ({ content: [{ type: "text", text: t }], isError });
const json = (o: unknown): ToolResult => text(JSON.stringify(o, null, 2));

function limits(env: Env) {
  const hard = Math.min(Number(env.DAILY_NEURON_CAP) || 8000, FREE_NEURONS_PER_DAY);
  const budget = Math.min(Number(env.DAILY_PRODUCTION_BUDGET) || 7000, hard);
  const imageCap = Number(env.DAILY_IMAGE_CAP) || 40;
  return { hard, budget, imageCap };
}

export async function callTool(env: Env, name: string, args: Record<string, any>): Promise<ToolResult> {
  const L = ledger(env);
  const { hard, budget, imageCap } = limits(env);
  const id = typeof args.id === "string" ? args.id : "";

  switch (name) {
    case "get_usage": {
      const u = await L.usage();
      const imagesLeft = Math.max(0, imageCap - u.images);
      const fit = (p: Preset, cap: number) =>
        Math.min(imagesLeft, Math.max(0, Math.floor((cap - u.neurons) / costUpper(PRESETS[p].w, PRESETS[p].h, 0))));
      return json({
        day_utc: u.day, reserved_neurons: r2(u.neurons), production_budget: budget, hard_cap: hard,
        free_allocation: FREE_NEURONS_PER_DAY, images_today: u.images, image_cap: imageCap, images_left: imagesLeft,
        fit_in_budget: Object.fromEntries((Object.keys(PRESETS) as Preset[]).map((p) => [p, fit(p, budget)])),
        fit_in_hard_cap: Object.fromEntries((Object.keys(PRESETS) as Preset[]).map((p) => [p, fit(p, hard)])),
        note: "Worst-case estimate. Compare with the Workers AI dashboard during the live test.",
      });
    }
    case "list_images":
      return json(await L.list(Math.min(Math.max(Number(args.limit) || 20, 1), 50)));
    case "unapprove_image": {
      if (!ID_RE.test(id)) return text("Bad image id.", true);
      const r = await L.unapprove(id);
      return r === "ok" ? text(`Approval withdrawn for ${id}.`)
        : text(r === "locked" ? "Already exported or archived: approval can no longer be withdrawn here. Remove the file from project files manually." : "Unknown image id.", true);
    }
    case "approve_image":
      if (!ID_RE.test(id)) return text("Bad image id.", true);
      return (await L.approve(id)) ? text(`Approved ${id}.`) : text("Unknown image id.", true);
    case "get_image_link": {
      if (!ID_RE.test(id) || !(await L.getImage(id))) return text("Unknown image id.", true);
      return text(await signedUrl(env, id));
    }
    case "archive_image":
      return archiveImage(env, id, args);
    case "generate_image":
      return generate(env, args, { hard, budget, imageCap });
  }
  return text(`Unknown tool ${name}`, true);
}

async function generate(env: Env, args: Record<string, any>, lim: { hard: number; budget: number; imageCap: number }): Promise<ToolResult> {
  const L = ledger(env);
  const preset = String(args.preset || "draft") as Preset;
  if (!Object.hasOwn(PRESETS, preset)) return text("Unknown preset.", true);
  const prompt = String(args.prompt || "").trim();
  if (prompt.length < 3 || prompt.length > 2000) return text("Prompt must be 3-2000 characters.", true);
  const refIds: string[] = Array.isArray(args.reference_ids) ? args.reference_ids.map(String) : [];
  if (refIds.length > 4) return text("At most 4 reference images.", true);

  // References are small (<512x512): decoding them is required to send multipart bytes.
  const refs: Uint8Array[] = [];
  for (const rid of refIds) {
    const meta = ID_RE.test(rid) ? await L.getImage(rid) : undefined;
    if (!meta || meta.w >= 512 || meta.h >= 512) return text(`Reference ${rid} must be an image made with preset ref (<512x512).`, true);
    const b64 = await env.IMAGES_KV.get(`img:${rid}`, "text");
    if (!b64) return text(`Reference ${rid} expired from storage.`, true);
    refs.push(Buffer.from(b64, "base64"));
  }

  const { w, h, ttlDays } = PRESETS[preset];
  const cost = costUpper(w, h, refs.length);
  const limit = args.use_reserve === true ? lim.hard : lim.budget;
  const res = await L.reserve(cost, limit, lim.imageCap);
  if (!res.ok) {
    const which = limit === lim.hard ? "hard cap" : "production budget (use_reserve=true to use the reserve)";
    return text(`Daily ${which} reached: UTC ${res.day}, ~${Math.round(res.neurons)} reserved + ${r2(cost)} needed > ${limit} ` +
      `Neurons, or ${res.images}/${lim.imageCap} images. Nothing was generated. Resets 00:00 UTC.`, true);
  }

  let b64: string;
  try {
    const form = new FormData();
    form.append("prompt", prompt);
    form.append("width", String(w));
    form.append("height", String(h));
    refs.forEach((r, i) => form.append(`input_image_${i}`, new Blob([r]), `ref${i}.png`));
    const body = new Response(form);
    const out = (await (env.AI as any).run(MODEL, {
      multipart: { body: body.body, contentType: body.headers.get("content-type") },
    })) as { image?: unknown };
    if (typeof out?.image !== "string" || out.image.length < 100) throw new Error("empty model response");
    b64 = out.image;
  } catch (e) {
    await L.refund(res.day, cost);
    return text(`Generation failed; the reserved budget was returned. ${(e as Error).message}`, true);
  }

  // Store the model's Base64 text as-is: no decode, no re-encode on the generation path.
  const mime = mimeFromB64(b64);
  const newId = crypto.randomUUID().replace(/-/g, "").slice(0, 16);
  const b64_sha256 = Buffer.from(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(b64))).toString("hex");
  // The model call was made (and probably billed in Neurons), so the reservation is NOT refunded on storage errors.
  try {
    await env.IMAGES_KV.put(`img:${newId}`, b64, { expirationTtl: ttlDays * 86400, metadata: { mime } });
  } catch (e) {
    return text(`Image was generated but could not be stored (KV): ${(e as Error).message}. Budget stays spent; nothing saved.`, true);
  }
  try {
    await L.addImage({ id: newId, preset, w, h, refs: refs.length, cost, prompt, mime, b64_len: b64.length, b64_sha256 });
  } catch (e) {
    await env.IMAGES_KV.delete(`img:${newId}`).catch(() => {}); // no orphan file without an index entry
    return text(`Image was generated but could not be indexed: ${(e as Error).message}. Stored copy removed; budget stays spent.`, true);
  }

  const info = {
    id: newId, preset, width: w, height: h, references: refs.length, mime,
    approx_file_kb: Math.round((b64.length * 3) / 4 / 1024),
    reserved_neurons: r2(cost), today_reserved: r2(res.neurons), limit_used: limit,
    link: await signedUrl(env, newId), kept_days: ttlDays,
    label: "AI illustration — not a real photograph",
    next: "approve_image when the frame is accepted; approved frames are pulled into project files by the renderer.",
  };
  const content: Array<Record<string, unknown>> = [{ type: "text", text: JSON.stringify(info, null, 2) }];
  // Inline preview only for small presets (Base64 passed through unchanged), to keep mobile results light.
  if (preset === "draft" || preset === "ref") content.push({ type: "image", data: b64, mimeType: mime });
  return { content };
}

async function archiveImage(env: Env, id: string, args: Record<string, any>): Promise<ToolResult> {
  if (!env.GITHUB_TOKEN || !env.GITHUB_REPO) return text("GitHub archive is off (not configured). Approved images go to project files instead.", true);
  const L = ledger(env);
  const name = String(args.name || "");
  const folder = String(args.folder || utcDay().slice(0, 7));
  if (!ID_RE.test(id)) return text("Bad image id.", true);
  if (!NAME_RE.test(name)) return text("name: letters, digits, _ and - only (max 60).", true);
  if (!FOLDER_RE.test(folder)) return text("folder: up to 3 segments of letters, digits, _ and -; no dots or leading slash.", true);
  const img = await L.getImage(id);
  if (!img) return text("Unknown image id.", true);
  if (!img.approved) return text("Only approved images can be archived. Call approve_image first.", true);
  const maxBytes = (Number(env.ARCHIVE_MAX_MB) || 8) * 1024 * 1024;
  if ((img.b64_len * 3) / 4 > maxBytes) return text("Image is larger than ARCHIVE_MAX_MB.", true);
  const b64 = await env.IMAGES_KV.get(`img:${id}`, "text");
  if (!b64) return text("Image expired from KV storage.", true);
  const path = `dark-trace/${folder}/${name}_${id}.${extOf(img.mime)}`;
  if (!(await L.claimArchive(id, path))) return text("Already archived, or that path is taken. Nothing overwritten.", true);
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/contents/${path.split("/").map(encodeURIComponent).join("/")}`;
  const headers = { Authorization: `Bearer ${env.GITHUB_TOKEN}`, "User-Agent": "fox-image-mcp", Accept: "application/vnd.github+json" };
  // Without a `sha`, GitHub refuses to replace an existing file (422), so this can never overwrite.
  const r = await fetch(url, {
    method: "PUT", headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify({ message: `archive ${id} (${img.preset} ${img.w}x${img.h})`, content: b64, branch: env.GITHUB_BRANCH || "main" }),
  });
  if (!r.ok) {
    await L.releaseArchive(id);
    return text(r.status === 422 ? "A file already exists at that path. Nothing overwritten." : `GitHub archive failed: HTTP ${r.status}`, true);
  }
  return text(`Archived to ${env.GITHUB_REPO}:${path}`);
}

// ---------------------------------------------------------------- minimal MCP (Streamable HTTP, JSON responses)
const SUPPORTED_PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26"];
async function handleMcp(request: Request, env: Env): Promise<Response> {
  if (request.method !== "POST") return new Response("Method Not Allowed", { status: 405, headers: { Allow: "POST" } });
  let msg: any;
  try { msg = await request.json(); } catch { return rpcError(null, -32700, "Parse error"); }
  if (Array.isArray(msg)) return rpcError(null, -32600, "Batching not supported");
  if (msg?.id === undefined || msg?.id === null) return new Response(null, { status: 202 }); // notification
  const { id, method, params } = msg;
  switch (method) {
    case "initialize": {
      const asked = params?.protocolVersion;
      return rpcResult(id, {
        protocolVersion: SUPPORTED_PROTOCOLS.includes(asked) ? asked : SUPPORTED_PROTOCOLS[0],
        capabilities: { tools: { listChanged: false } },
        serverInfo: { name: "fox-image-mcp", version: "0.2.1" },
        instructions: "DARK TRACE image studio. Draft first; final only for accepted frames; approve_image when accepted. Check get_usage before batches. Never depict real identifiable people.",
      });
    }
    case "ping": return rpcResult(id, {});
    case "tools/list": return rpcResult(id, { tools: TOOLS });
    case "tools/call":
      try { return rpcResult(id, await callTool(env, String(params?.name), params?.arguments ?? {})); }
      catch (e) { return rpcResult(id, text(`Server error: ${(e as Error).message}`, true)); }
    default: return rpcError(id, -32601, "Method not found");
  }
}
const rpcResult = (id: unknown, result: unknown) => Response.json({ jsonrpc: "2.0", id, result });
const rpcError = (id: unknown, code: number, message: string) =>
  Response.json({ jsonrpc: "2.0", id, error: { code, message } }, { status: code === -32700 ? 400 : 200 });

// ---------------------------------------------------------------- signed image links (decode happens only here)
async function serveImage(request: Request, env: Env, id: string): Promise<Response> {
  const u = new URL(request.url);
  const exp = Number(u.searchParams.get("exp"));
  const sig = u.searchParams.get("sig") || "";
  if (!env.LINK_SECRET || env.LINK_SECRET.length < MIN_SECRET) return new Response("Links disabled", { status: 503 });
  if (!Number.isInteger(exp) || exp < Date.now() / 1000) return new Response("Link expired", { status: 403 });
  if (!safeEqual(sig, await hmac(env.LINK_SECRET, `img:${id}:${exp}`))) return new Response("Forbidden", { status: 403 });
  const { value, metadata } = await env.IMAGES_KV.getWithMetadata<{ mime: string }>(`img:${id}`, "text");
  if (!value) return new Response("Not found", { status: 404 });
  return new Response(Buffer.from(value, "base64"), {
    headers: { "Content-Type": metadata?.mime || "application/octet-stream", "Cache-Control": "private, no-store",
      "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer" },
  });
}

// ---------------------------------------------------------------- export for the render container (header auth)
async function handleExport(request: Request, env: Env, pathname: string): Promise<Response> {
  // Key in a header only: x-export-key, or "Authorization: Bearer <EXPORT_KEY>" if the environment's
  // Network secret can only inject the standard Authorization header. Never accepted from the URL.
  const auth = request.headers.get("authorization");
  const given = request.headers.get("x-export-key") ?? (auth?.startsWith("Bearer ") ? auth.slice(7) : null);
  if (!secretOk(given, env.EXPORT_KEY)) return new Response("Unauthorized", { status: 401 });
  const L = ledger(env);
  // Lets the owner confirm that the Network secret reaches the Worker, without the key being echoed anywhere.
  if (pathname === "/export/ping" && request.method === "GET") return Response.json({ export_key: "accepted" });
  if (pathname === "/export/list" && request.method === "GET") return Response.json(await L.list(50, true));
  const m = pathname.match(/^\/export\/([a-f0-9]{16})(\/done)?$/);
  if (!m) return new Response("Not found", { status: 404 });
  const img = await L.getImage(m[1]);
  if (!img || !img.approved) return new Response("Not approved", { status: 403 });
  if (m[2] && request.method === "POST") return Response.json({ ok: await L.markExported(img.id) });
  if (!m[2] && request.method === "GET") {
    const b64 = await env.IMAGES_KV.get(`img:${img.id}`, "text");
    if (!b64) return new Response("Expired", { status: 410 });
    // Base64 text as stored: the container decodes it, the Worker spends no CPU on it.
    return new Response(b64, { headers: { "Content-Type": "text/plain", "X-Image-Mime": img.mime,
      "X-Image-Name": `${img.id}.${extOf(img.mime)}`, "X-B64-SHA256": img.b64_sha256 || "", "Cache-Control": "no-store" } });
  }
  return new Response("Method Not Allowed", { status: 405 });
}

// ---------------------------------------------------------------- OAuth sign-in page (owner password)
const esc = (v: string) => v.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
function signInPage(d: ConsentDescription, handle: string) {
  return `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>FOX image studio — sign in</title>
<body style="font-family:system-ui;max-width:28rem;margin:2rem auto;padding:0 1rem">
<h2>Allow ${esc(d.clientName)} to use the FOX image studio?</h2>
<p>${d.clientDomain ? `Published by <b>${esc(d.clientDomain)}</b>.` : "This app registered itself; its name is not verified."}
Access will be sent to <b>${esc(d.redirectHost)}</b>.</p>
${d.redirectIsLoopback ? "<p><b>Access goes to an app on a computer.</b> Continue only if you started this.</p>" : ""}
<form method="post"><input type="hidden" name="handle" value="${esc(handle)}">
<label>Owner password<br><input type="password" name="password" autocomplete="current-password" style="width:100%;font-size:1.1rem"></label>
<p><button name="decision" value="approve">Allow</button> <button name="decision" value="deny">Deny</button></p></form>`;
}
const plain = (msg: string, status: number) => new Response(msg, { status, headers: { "Content-Type": "text/plain; charset=utf-8" } });

async function authorize(request: Request, env: Env & { OAUTH_PROVIDER: any }): Promise<Response> {
  const oauth = env.OAUTH_PROVIDER;
  try {
    if (request.method === "GET") {
      const req = await oauth.parseAuthRequest(request);
      // OAuth 2.1: PKCE is mandatory, and only S256.
      if (!req.codeChallenge || req.codeChallengeMethod !== "S256") return plain("PKCE with S256 is required.", 400);
      const details = await oauth.describeConsent(req);
      const consent = await oauth.beginConsent(req);
      consent.headers.set("Content-Type", "text/html; charset=utf-8");
      consent.headers.set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'");
      return new Response(signInPage(details, consent.handle), { headers: consent.headers });
    }
    if (request.method === "POST") {
      const form = await request.formData();
      const handle = String(form.get("handle") || "");
      if (form.get("decision") !== "approve") {
        const denied = await oauth.denyConsent(request, handle);
        return new Response(null, { status: 302, headers: denied.headers });
      }
      const L = ledger(env);
      if ((await L.loginAttempts(false)) >= 5) return plain("Too many attempts. Try again next hour.", 429);
      if (!env.OWNER_PASSWORD || env.OWNER_PASSWORD.length < 12 || !safeEqual(String(form.get("password") || ""), env.OWNER_PASSWORD)) {
        await L.loginAttempts(true);
        return plain("Wrong password. Go back to Claude and connect again.", 401);
      }
      const approved = await oauth.approveConsent(request, handle, { scope: ["mcp"] });
      const { redirectTo } = await oauth.completeAuthorization({
        request: approved.request, userId: "owner", metadata: {}, scope: approved.request.scope,
        props: { userId: "owner", pwv: await passwordVersion(env) },
      });
      approved.headers.set("Location", redirectTo);
      return new Response(null, { status: 302, headers: approved.headers });
    }
    return plain("Method Not Allowed", 405);
  } catch (error) {
    if (error instanceof AuthorizationError && error.redirectTo) return Response.redirect(error.redirectTo, 302);
    if (error instanceof AuthorizationError || error instanceof CimdFetchError) {
      return plain(error instanceof AuthorizationError ? error.description : "This app could not be verified.", 400);
    }
    throw error;
  }
}

/** Revoke every OAuth grant of the owner (all Claude sessions). */
async function revokeAllGrants(env: Env) {
  const api = getOAuthApi(providerOptions(env), env);
  let n = 0, cursor: string | undefined;
  do {
    const page = await api.listUserGrants("owner", { cursor });
    for (const g of page.items) { await api.revokeGrant(g.id, "owner"); n++; }
    cursor = page.cursor;
  } while (cursor);
  return n;
}
/** POST /admin/revoke-all — header x-api-key only. */
async function revokeAll(request: Request, env: Env): Promise<Response> {
  if (request.method !== "POST") return plain("Method Not Allowed", 405);
  if (!secretOk(request.headers.get("x-api-key"), env.API_KEY)) return plain("Unauthorized", 401);
  return Response.json({ revoked: await revokeAllGrants(env) });
}

const defaultHandler = {
  async fetch(request: Request, env: any): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (pathname === "/authorize") return authorize(request, env);
    const m = pathname.match(/^\/img\/([a-f0-9]{16})$/);
    if (m && request.method === "GET") return serveImage(request, env, m[1]);
    if (pathname === "/") return plain("FOX image MCP. Endpoint: /mcp", 200);
    return plain("Not found", 404);
  },
};
const mcpApiHandler = {
  async fetch(request: Request, env: any, ctx: any) {
    // Sessions issued before the last OWNER_PASSWORD change are revoked on first use.
    if (ctx?.props?.pwv !== (await passwordVersion(env))) {
      await revokeAllGrants(env);
      return new Response("Session ended: owner password changed. Sign in again.", {
        status: 401, headers: { "WWW-Authenticate": 'Bearer error="invalid_token"' },
      });
    }
    return handleMcp(request, env);
  },
};

function providerOptions(env: Env): any {
  return {
    apiRoute: "/mcp",
    apiHandler: mcpApiHandler,
    defaultHandler,
    authorizeEndpoint: "/authorize",
    tokenEndpoint: "/oauth/token",
    clientRegistrationEndpoint: "/oauth/register",
    scopesSupported: ["mcp"],
    requiredScopes: ["mcp"],
    accessTokenTTL: Math.max(Math.floor(Number(env.ACCESS_TOKEN_TTL) || 3600), 60), // KV minimum is 60 s
    refreshTokenTTL: 30 * 86400,
    clientRegistrationTTL: 30 * 86400,
    resourceMetadata: { resource: `${env.PUBLIC_URL}/mcp`, authorization_servers: [env.PUBLIC_URL] },
    clientIdMetadataDocumentEnabled: true,
  };
}
let provider: OAuthProvider<Env> | null = null;
function getProvider(env: Env) {
  if (!provider) provider = new OAuthProvider<Env>(providerOptions(env));
  return provider;
}

export default {
  async fetch(request: Request, rawEnv: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    const { pathname } = url;
    // Until PUBLIC_URL is set to the real address, use this Worker's own https origin (no extra owner step).
    const env: Env = !rawEnv.PUBLIC_URL || rawEnv.PUBLIC_URL.includes("example.workers.dev")
      ? { ...rawEnv, PUBLIC_URL: url.origin } : rawEnv;
    if (pathname.startsWith("/export/")) return handleExport(request, env, pathname);
    if (pathname === "/admin/revoke-all") return revokeAll(request, env);
    // Mode 1: static header on /mcp (Claude "Request headers", when available to the account).
    const key = request.headers.get("x-api-key");
    if (pathname === "/mcp" && key !== null) {
      return secretOk(key, env.API_KEY) ? handleMcp(request, env) : plain("Unauthorized", 401);
    }
    // Mode 2: OAuth 2.1 (Claude custom connector sign-in).
    return getProvider(env).fetch(request, env, ctx);
  },
} satisfies ExportedHandler<Env>;
