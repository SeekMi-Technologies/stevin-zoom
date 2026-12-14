// One container, always the same instance: the bot can be in one meeting at a time.
import { Container, getContainer } from "@cloudflare/containers";

export { ContainerProxy } from "@cloudflare/containers";

interface Env {
  ZOOM: DurableObjectNamespace<Zoom>;
  MEETINGS: R2Bucket;
  ZOOM_CLIENT_ID: string;
  ZOOM_CLIENT_SECRET: string;
  ELEVENLABS_API_KEY: string;
  ZOOM_HOOK_KEY_NOTES: string;
  ZOOM_HOOK_KEY_DELEGATION?: string;
  OPENAI_API_KEY?: string;
  ZOOM_MCP_TOKEN: string;
}

const SECRETS = [
  "ZOOM_CLIENT_ID",
  "ZOOM_CLIENT_SECRET",
  "ELEVENLABS_API_KEY",
  "ZOOM_HOOK_KEY_NOTES",
  "ZOOM_HOOK_KEY_DELEGATION",
  "OPENAI_API_KEY",
  "ZOOM_MCP_TOKEN",
] as const;

// The container's disk is wiped on every restart, so mirror.py keeps the meeting files in
// R2 through this handler: `GET /` lists keys, `GET` and `PUT /<key>` read and write one.
// A read carries the upload time, which the restored file takes as its own.
async function meetingStore(request: Request, env: Env) {
  const key = decodeURIComponent(new URL(request.url).pathname.slice(1));
  if (request.method === "PUT") {
    await env.MEETINGS.put(key, await request.arrayBuffer());
    return new Response(null, { status: 204 });
  }
  if (request.method !== "GET") return new Response("Method not allowed", { status: 405 });
  if (key) {
    const object = await env.MEETINGS.get(key);
    if (!object) return new Response("Not found", { status: 404 });
    return new Response(object.body, { headers: { "Last-Modified": object.uploaded.toUTCString() } });
  }
  const keys: string[] = [];
  let cursor: string | undefined;
  do {
    const page = await env.MEETINGS.list({ cursor });
    keys.push(...page.objects.map(object => object.key));
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor);
  return Response.json(keys);
}

const LINK_DAYS = 30;
const WAKE_MS = 240_000;

function escapeHtml(text: string) {
  return text.replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]!);
}

function sameText(a: string, b: string) {
  const left = new TextEncoder().encode(a);
  const right = new TextEncoder().encode(b);
  return left.byteLength === right.byteLength && crypto.subtle.timingSafeEqual(left, right);
}

// The transcript page for people, read straight from R2 so it opens while the container
// sleeps. Each meeting has its own unguessable token; the link expires after LINK_DAYS.
async function transcriptPage(env: Env, runId: string, token: string) {
  const missing = new Response("Not found", { status: 404 });
  if (!/^[0-9a-f]{12}$/.test(runId)) return missing;
  const secret = await env.MEETINGS.get(`meetings/${runId}/token`);
  if (!secret || Date.now() - secret.uploaded.getTime() > LINK_DAYS * 86400_000) return missing;
  if (!sameText((await secret.text()).trim(), token)) return missing;
  const [transcript, ended] = await Promise.all([
    env.MEETINGS.get(`meetings/${runId}/transcript.md`),
    env.MEETINGS.get(`meetings/${runId}/meeting_ended.json`),
  ]);
  const topic = ended ? (await ended.json<{ meeting: { topic: string } }>()).meeting.topic : "";
  const title = escapeHtml(topic || "Meeting transcript");
  const page = `<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
${ended ? "" : '<meta http-equiv="refresh" content="5">'}<title>${title}</title>
<style>body{font:15px/1.6 system-ui,sans-serif;max-width:820px;margin:2rem auto;padding:0 1rem;color:#222}
pre{white-space:pre-wrap;word-break:break-word;font:inherit}small{color:#777}</style></head>
<body><h1>${title}</h1><small>${ended ? "Meeting ended" : "Recording, refreshes every 5 seconds"}</small>
<pre>${escapeHtml(transcript ? await transcript.text() : "")}</pre></body></html>`;
  return new Response(page, {
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Robots-Tag": "noindex",
      "Referrer-Policy": "no-referrer",
    },
  });
}

export class Zoom extends Container<Env> {
  defaultPort = 8080;
  // A meeting gets no requests while it runs, so the idle timer has to outlast one.
  sleepAfter = "2h";
  enableInternet = true;

  constructor(ctx: DurableObjectState<{}>, env: Env) {
    super(ctx, env);
    this.envVars = Object.fromEntries(
      SECRETS.flatMap(name => (env[name] ? [[name, env[name]!]] : [])),
    );
  }

  // Waking takes about two minutes, far longer than the library waits by default; a
  // request that arrives during it is held, not failed.
  override async fetch(request: Request) {
    if ((await this.getState()).status !== "healthy") {
      try {
        await this.startAndWaitForPorts({
          ports: this.defaultPort,
          cancellationOptions: { instanceGetTimeoutMS: WAKE_MS, portReadyTimeoutMS: WAKE_MS, abort: request.signal },
        });
      } catch (error) {
        return new Response(`Container did not start: ${error}`, { status: 503 });
      }
    }
    return super.fetch(request);
  }

  onStop(stop: { exitCode: number; reason: string }) {
    console.log(`container stopped: exit ${stop.exitCode}, ${stop.reason}`);
  }

  onError(error: unknown) {
    console.error("container error:", error);
  }
}

// Assigned, not declared as a static field: a field would shadow the setter that registers it.
Zoom.outboundByHost = { "meetings.store": meetingStore };

export default {
  async fetch(request: Request, env: Env) {
    const path = new URL(request.url).pathname;
    const link = request.method === "GET" && path.match(/^\/t\/([^/]+)\/([^/]+)$/);
    if (link) return transcriptPage(env, link[1], link[2]);
    if (path !== "/mcp" && path !== "/healthz") return new Response("Not found", { status: 404 });
    return getContainer(env.ZOOM, "main").fetch(request);
  },
};
