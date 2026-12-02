import { DurableObject } from "cloudflare:workers";
import assetVersions from "./asset-versions.generated.json";

const PORT = 8080;
const PREVIEW_IDLE_TIMEOUT_MS = 5 * 60 * 1000;
const PRODUCTION_IDLE_TIMEOUT_MS = 15 * 60 * 1000;
const VISIT_WARM_WINDOW_MS = 24 * 60 * 60 * 1000;
const PRIVATE_CACHE = "private, no-store, max-age=0";
const STATUS_PATH = "/internal/site-request-status";
const OWNER_VIDEO = "assets/trade-shows/owner-welcome.mp4";
const VIDEO_HEADERS = ["Range", "If-Range", "If-None-Match", "If-Modified-Since", "If-Match", "If-Unmodified-Since"];
const PRODUCTION_SETTINGS = [
  "SITE_BASE_URL", "SITE_IMAGE_MEDIA_BASE_URL", "CLOUDFLARE_WEB_ANALYTICS_TOKEN",
  "GOOGLE_MAPS_PLACES_API_KEY", "GOOGLE_MAPS_API_KEY", "GRAPH_SENDER_UPN", "SMTP_USER",
  "AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "TENANT_ID", "CLIENT_ID", "CLIENT_SECRET",
  "EMAIL_TRANSPORT", "ORDER_BCC_EMAILS", "ORDER_EMAIL_WORKER_ENABLED", "ORDER_EMAIL_WORKER_TOKEN_SHA256",
  "ORDER_EMAIL_QUEUE_API_TOKEN", "ORDER_EMAIL_QUEUE_ACCOUNT_ID", "ORDER_EMAIL_QUEUE_ID",
  "ORDER_EMAIL_MAX_RETRIES", "ORDER_EMAIL_RETRY_DELAY_SECONDS", "ORDER_EMAIL_REQUEST_TIMEOUT_SECONDS",
];

function privateResponse(message, status, headers = {}) {
  return new Response(message, {
    status,
    headers: { ...headers, "Cache-Control": PRIVATE_CACHE, "X-Robots-Tag": "noindex" },
  });
}

function authorized(request, expected) {
  const encoder = new TextEncoder();
  const provided = encoder.encode(request.headers.get("Authorization") ?? "");
  const required = encoder.encode(expected);
  return provided.length === required.length && crypto.subtle.timingSafeEqual(provided, required);
}

function storefront(env) {
  return env.STOREFRONT.getByName(env.WORKER_VERSION.id);
}

function storefrontActivity(env) {
  return env.STOREFRONT.getByName("storefront-visitor-activity");
}

function ownerVideoRequest(request, url) {
  const headers = new Headers();
  for (const name of VIDEO_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const asset = new URL(url);
  asset.pathname = `/site_videos/${assetVersions[OWNER_VIDEO]}/owner-welcome.mp4`;
  asset.search = "";
  return new Request(asset, { method: request.method, headers });
}

async function staticResponse(request, env, url) {
  if (!url.pathname.startsWith("/static/") || !["GET", "HEAD"].includes(request.method)
      || request.headers.has("Range") || /\.(?:mp4|mov|webm|ogv|mp3|wav|m4a)$/i.test(url.pathname)) return null;
  const path = decodeURIComponent(url.pathname.slice("/static/".length));
  if (!Object.hasOwn(assetVersions, path)) return null;
  const asset = new URL(url);
  asset.pathname = url.pathname.slice("/static".length);
  asset.search = "";
  const headers = new Headers();
  for (const name of ["If-None-Match", "If-Modified-Since"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const response = await env.ASSETS.fetch(new Request(asset, { method: request.method, headers }));
  if (response.status !== 200 && response.status !== 304) return null;
  const result = new Response(response.body, response);
  result.headers.set("X-Storefront-Asset", "edge");
  result.headers.set("Cache-Control", url.searchParams.get("v") === assetVersions[path]
    ? "public, max-age=31536000, immutable"
    : "public, max-age=300, must-revalidate");
  return result;
}

export class Storefront extends DurableObject {
  starting;
  ready = false;

  async recordVisit() {
    await this.ctx.storage.put("lastVisit", Date.now());
  }

  async hasRecentVisit() {
    const lastVisit = await this.ctx.storage.get("lastVisit");
    return lastVisit !== undefined && Date.now() - lastVisit < VISIT_WARM_WINDOW_MS;
  }

  async fetch(request) {
    const container = this.ctx.container;
    if (!container.running) this.ready = false;
    if (!this.ready) {
      this.starting ??= this.startAndWait(container).finally(() => { this.starting = undefined; });
      await this.starting;
    }
    const url = new URL(request.url);
    url.protocol = "http:";
    url.host = "container";
    const forwarded = new Request(url, request);
    forwarded.headers.delete("Host");
    return container.getTcpPort(PORT).fetch(forwarded);
  }

  async startAndWait(container) {
    if (!container.running) {
      const { env } = this;
      const production = Boolean(env.STOREFRONT_HOST);
      container.start({
        image: container.images.storefront,
        instance: "basic",
        enableInternet: true,
        env: {
          DATABASE_URL: production ? env.DATABASE_URL : env.PREVIEW_DATABASE_URL,
          SECRET_KEY: production ? env.SECRET_KEY : env.PREVIEW_SESSION_KEY,
          STOREFRONT_PROXY: "cloudflare",
          CATALOG_MEDIA_BASE_URL: env.CATALOG_MEDIA_BASE_URL ?? "",
          REELS_WEBSITE_MANIFEST_URL: env.REELS_WEBSITE_MANIFEST_URL ?? "",
          SITE_STATUS_QUEUE_TOKEN: env.SITE_STATUS_QUEUE_TOKEN ?? "",
          ...(production ? {
            SITE_IMAGE_MEDIA_BASE_URL: env.SITE_IMAGE_MEDIA_BASE_URL ?? env.CATALOG_MEDIA_BASE_URL ?? "",
            ...Object.fromEntries(PRODUCTION_SETTINGS.filter(key => env[key] !== undefined).map(key => [key, env[key]])),
          } : { CLOUDFLARE_WEB_ANALYTICS_TOKEN: "" }),
        },
      });
    }
    await container.setInactivityTimeout(this.env.STOREFRONT_HOST
      ? PRODUCTION_IDLE_TIMEOUT_MS
      : PREVIEW_IDLE_TIMEOUT_MS);
    const port = container.getTcpPort(PORT);
    const deadline = Date.now() + 25_000;
    while (Date.now() < deadline) {
      try {
        const response = await port.fetch("http://container/_health", { signal: AbortSignal.timeout(1000) });
        await response.body?.cancel();
        if (response.ok) {
          this.ready = true;
          return;
        }
      } catch {
        // The port can be unavailable while Gunicorn and the database check start.
      }
      await scheduler.wait(250);
    }
    throw new Error("Storefront container did not become ready");
  }
}

export default {
  async scheduled(_controller, env) {
    if (!await storefrontActivity(env).hasRecentVisit()) {
      console.info("Storefront keep-warm skipped: no recent visit");
      return;
    }
    const response = await storefront(env).fetch("http://storefront.invalid/_health");
    await response.body?.cancel();
    if (!response.ok) throw new Error(`Storefront keep-warm health check failed: ${response.status}`);
    console.info("Storefront keep-warm health check passed");
  },
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const production = Boolean(env.STOREFRONT_HOST);
    if (production && url.hostname === `www.${env.STOREFRONT_HOST}`) {
      url.hostname = env.STOREFRONT_HOST;
      url.protocol = "https:";
      return Response.redirect(url, 301);
    }
    const restricted = url.hostname !== env.STOREFRONT_HOST;
    if (!env.SITE_STATUS_QUEUE_TOKEN || !(production ? env.DATABASE_URL && env.SECRET_KEY
      : env.PREVIEW_DATABASE_URL && env.PREVIEW_SESSION_KEY)) return privateResponse("Storefront is unavailable.", 503);
    if (restricted && (!env.PREVIEW_AUTHORIZATION || !authorized(request, env.PREVIEW_AUTHORIZATION))) {
      return privateResponse("Preview sign-in required.", 401, {
        "WWW-Authenticate": 'Basic realm="California Earrings Preview", charset="UTF-8"',
      });
    }
    if (url.pathname === STATUS_PATH) return privateResponse("Not found.", 404);
    if (restricted && production && !["GET", "HEAD"].includes(request.method)) {
      return privateResponse("This storefront preview is read only.", 405);
    }
    const forwarded = new Request(request);
    if (restricted) forwarded.headers.delete("Authorization");
    forwarded.headers.set("X-Forwarded-Host", url.host);
    forwarded.headers.set("X-Forwarded-Proto", url.protocol.slice(0, -1));
    forwarded.headers.set("X-Forwarded-For", request.headers.get("CF-Connecting-IP") ?? "");

    try {
      if (url.pathname === `/static/${OWNER_VIDEO}` && ["GET", "HEAD"].includes(request.method)) {
        const video = await env.PUBLIC_MEDIA.fetch(ownerVideoRequest(request, url)).catch(() => null);
        if (video && video.status !== 404 && video.status < 500) {
          const result = new Response(video.body, video);
          result.headers.set("Cache-Control", !restricted && (video.ok || video.status === 304)
            ? (url.searchParams.get("v") === assetVersions[OWNER_VIDEO]
              ? "public, max-age=31536000, immutable" : "public, max-age=300, must-revalidate")
            : PRIVATE_CACHE);
          if (restricted) result.headers.set("X-Robots-Tag", "noindex");
          return result;
        }
        await video?.body?.cancel();
      }
      const response = await staticResponse(request, env, url) ?? await storefront(env).fetch(forwarded);
      const result = new Response(response.body, response);
      const path = result.headers.get("X-Storefront-Status-Path");
      result.headers.delete("X-Storefront-Status-Path");
      if (path && (!production || !restricted)) {
        ctx.waitUntil(env.SITE_STATUS_QUEUE.send({ id: crypto.randomUUID(), at: new Date().toISOString(),
          path, status: response.status }).catch(() => console.error("Could not enqueue storefront page status")));
        if (production && response.status === 200 && request.headers.get("Sec-Fetch-Mode") === "navigate"
            && request.headers.get("Sec-Fetch-Dest") === "document"
            && !request.headers.get("Sec-Purpose")?.includes("prefetch")) {
          ctx.waitUntil(storefrontActivity(env).recordVisit()
            .catch(() => console.error("Could not record storefront activity")));
        }
      }
      if (restricted) {
        result.headers.set("Cache-Control", PRIVATE_CACHE);
        result.headers.set("X-Robots-Tag", "noindex");
      }
      return result;
    } catch {
      // Retries must remain the client's decision for checkout and other writes.
      return privateResponse("Storefront is temporarily unavailable.", 503);
    }
  },
  async queue(batch, env) {
    const response = await storefront(env).fetch(new Request(`https://storefront.invalid${STATUS_PATH}`, {
      method: "POST",
      headers: { "Authorization": `Bearer ${env.SITE_STATUS_QUEUE_TOKEN}`, "Content-Type": "application/json" },
      body: JSON.stringify(batch.messages.map(message => message.body)),
    }));
    await response.body?.cancel();
    if (!response.ok) throw new Error(`Could not record storefront page status: ${response.status}`);
  },
};
