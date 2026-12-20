import { query } from "./analytics/binding.mjs";
import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import assetVersions from "./asset-versions.generated.json";

const PORT = 8080;
const IDLE_TIMEOUT_MS = 15 * 60 * 1000;
const VISIT_WARM_WINDOW_MS = 24 * 60 * 60 * 1000;
const PRIVATE_CACHE = "private, no-store, max-age=0";
// A new policy needs one complete sweep, even if an earlier version ran today.
const RETENTION_KEY = "statusRetentionDay:v2";
const RETENTION_PATH = "/internal/status-retention";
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

function isStudio(path) {
  return path === "/tools/brand-media" || path.startsWith("/api/brand-media/");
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

// Only available to our storefront container via an outbound intercept.
export class Orders extends WorkerEntrypoint {
  async fetch(request) {
    try {
      const batch = await request.json();
      const db = this.env.ORDERS;
      const results = await db.batch(batch.map(([sql, args]) => db.prepare(sql).bind(...args)));
      if (results.some(result => !result.success)) throw new Error("Batch failed");
      return Response.json(results.map(result => result.results), {
        headers: { "Cache-Control": PRIVATE_CACHE },
      });
    } catch {
      // Never log SQL, credentials, private URLs, or bound customer data.
      console.error("Order database transaction failed");
      return new Response(null, { status: 503 });
    }
  }
}

export class Analytics extends WorkerEntrypoint {
  fetch(request) {
    return query(this.env.ANALYTICS, request);
  }
}

export class Storefront extends DurableObject {
  starting;
  ready = false;

  // The dedicated quota object survives container idle shutdowns and releases.
  // Keep only keyed address digests and start times, never media or job keys.
  async reserveUpload(address) {
    const encoder = new TextEncoder();
    const key = await crypto.subtle.importKey("raw", encoder.encode(this.env.SECRET_KEY),
      { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const client = await crypto.subtle.sign("HMAC", key, encoder.encode("studio/" + address));
    const { sql } = this.ctx.storage;
    sql.exec("CREATE TABLE IF NOT EXISTS starts (client BLOB, at INTEGER)");
    sql.exec("CREATE INDEX IF NOT EXISTS by_time ON starts(at)");
    sql.exec("CREATE INDEX IF NOT EXISTS by_client ON starts(client, at)");
    const now = Date.now();
    sql.exec("DELETE FROM starts WHERE at <= ?", now - 86400000);
    const { day, hour } = sql.exec(
      "SELECT count(*) AS day, count(CASE WHEN at > ? THEN 1 END) AS hour FROM starts WHERE client = ?",
      now - 3600000, client).one();
    if (hour >= Number(this.env.BRAND_HOUR || 100) || day >= Number(this.env.BRAND_DAY || 500)
        || sql.exec("SELECT count(*) AS n FROM starts").one().n >= Number(this.env.BRAND_GLOBAL_DAY || 5000)) {
      return false;
    }
    sql.exec("INSERT INTO starts VALUES (?, ?)", client, now);
    if (await this.ctx.storage.getAlarm() === null) {
      await this.ctx.storage.setAlarm(now + 86400000);
    }
    return true;
  }

  async alarm() {
    this.ctx.storage.sql.exec("DELETE FROM starts WHERE at <= ?", Date.now() - 86400000);
    const { oldest } = this.ctx.storage.sql.exec("SELECT min(at) AS oldest FROM starts").one();
    if (oldest !== null) await this.ctx.storage.setAlarm(oldest + 86400000);
  }

  async recordVisit() {
    await this.ctx.storage.put("lastVisit", Date.now());
  }

  async lastRetentionDay() {
    return this.ctx.storage.get(RETENTION_KEY);
  }

  async markRetentionDay(day) {
    await this.ctx.storage.put(RETENTION_KEY, day);
  }

  async hasRecentVisit() {
    const lastVisit = await this.ctx.storage.get("lastVisit");
    return lastVisit !== undefined && Date.now() - lastVisit < VISIT_WARM_WINDOW_MS;
  }

  async fetch(request) {
    const container = this.ctx.container;
    if (!container.running) this.ready = false;
    if (!this.ready) {
      this.starting ??= this.startAndWait(container, new URL(request.url).pathname).finally(() => { this.starting = undefined; });
      await this.starting;
    }
    const url = new URL(request.url);
    url.protocol = "http:";
    url.host = "container";
    const forwarded = new Request(url, request);
    forwarded.headers.delete("Host");
    return container.getTcpPort(PORT).fetch(forwarded);
  }

  async startAndWait(container, path) {
    if (!container.running) {
      const { env } = this;
      const studio = isStudio(path);
      let analyticsReady = false;
      let ordersReady = false;
      if (!studio) {
        try {
          await container.interceptOutboundHttp("orders.internal", this.ctx.exports.Orders({ props: {} }));
          ordersReady = true;
        } catch (error) {
          console.error("Order binding unavailable", error.name);
        }
        try {
          await container.interceptOutboundHttp("analytics.internal", this.ctx.exports.Analytics({ props: {} }));
          analyticsReady = true;
        } catch (error) {
          // Keep shopping and email available if the private analytics binding fails.
          console.error("Analytics binding unavailable", error.name);
        }
      }
      container.start({
        image: container.images.storefront,
        instance: studio ? "standard-4" : "basic",
        enableInternet: !studio,
        env: studio ? {
          ...Object.fromEntries(Object.entries(env).filter(([k, v]) => k.startsWith("BRAND_") && typeof v === "string")),
          BRAND_STUDIO: "1", STOREFRONT_PROXY: "cloudflare",
        } : {
          ANALYTICS_D1: analyticsReady ? "1" : "0",
          ORDERS_D1: ordersReady ? "1" : "0",
          SECRET_KEY: env.SECRET_KEY,
          STOREFRONT_PROXY: "cloudflare",
          CATALOG_MEDIA_BASE_URL: env.CATALOG_MEDIA_BASE_URL ?? "",
          REELS_WEBSITE_MANIFEST_URL: env.REELS_WEBSITE_MANIFEST_URL ?? "",
          SITE_STATUS_QUEUE_TOKEN: env.SITE_STATUS_QUEUE_TOKEN ?? "",
          SITE_IMAGE_MEDIA_BASE_URL: env.SITE_IMAGE_MEDIA_BASE_URL ?? env.CATALOG_MEDIA_BASE_URL ?? "",
          ...Object.fromEntries(PRODUCTION_SETTINGS.filter(key => env[key] !== undefined).map(key => [key, env[key]])),
        },
      });
    }
    await container.setInactivityTimeout(IDLE_TIMEOUT_MS);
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
    const activity = storefrontActivity(env);
    const day = new Intl.DateTimeFormat("en-CA", { timeZone: "America/Los_Angeles" }).format(new Date());
    const previous = await activity.lastRetentionDay();
    if (previous !== day) {
      const url = new URL(RETENTION_PATH, "https://storefront.invalid");
      if (!previous) url.searchParams.set("initial", "1");
      const response = await storefront(env).fetch(new Request(url, {
        method: "POST", headers: { Authorization: `Bearer ${env.SITE_STATUS_QUEUE_TOKEN}` },
      }));
      if (!response.ok) throw new Error(`Status retention failed: ${response.status}`);
      const { probes, discovery, expired } = await response.json();
      if (![probes, discovery, expired].every(Number.isSafeInteger)) throw new Error("Missing retention totals");
      await activity.markRetentionDay(day);
      console.info("Status retention completed", { day, probes, discovery, expired });
    }
    if (!await activity.hasRecentVisit()) {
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
    const { STOREFRONT_HOST: host, SECRET_KEY, SITE_STATUS_QUEUE_TOKEN } = env;
    if (host && url.hostname === `www.${host}`) {
      url.hostname = host;
      url.protocol = "https:";
      return Response.redirect(url, 301);
    }
    if (!(host && SECRET_KEY && SITE_STATUS_QUEUE_TOKEN)) {
      return privateResponse("Storefront is unavailable.", 503);
    }
    const restricted = url.hostname !== host;
    if (restricted && (!env.PREVIEW_AUTHORIZATION || !authorized(request, env.PREVIEW_AUTHORIZATION))) {
      return privateResponse("Preview sign-in required.", 401, {
        "WWW-Authenticate": 'Basic realm="California Earrings Preview", charset="UTF-8"',
      });
    }
    if (url.pathname === STATUS_PATH || url.pathname === RETENTION_PATH) return privateResponse("Not found.", 404);
    if (restricted && !["GET", "HEAD"].includes(request.method)) {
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
      if (isStudio(url.pathname)) {
        if (url.pathname === "/api/brand-media/jobs" && request.method === "POST") {
          const quotas = env.STOREFRONT.getByName("studio-upload-quotas");
          if (!await quotas.reserveUpload(request.headers.get("CF-Connecting-IP") || "unknown")) {
            return privateResponse(JSON.stringify({error: "Upload allowance reached. Try again later."}),
              429, {"Content-Type": "application/json"});
          }
        }
        forwarded.headers.delete("Cookie");
        forwarded.headers.delete("Authorization");
        return await env.STOREFRONT.getByName("studio-" + env.WORKER_VERSION.id).fetch(forwarded);
      }
      const response = await staticResponse(request, env, url) ?? await storefront(env).fetch(forwarded);
      const result = new Response(response.body, response);
      const path = result.headers.get("X-Storefront-Status-Path");
      result.headers.delete("X-Storefront-Status-Path");
      if (path && !restricted) {
        ctx.waitUntil(env.SITE_STATUS_QUEUE.send({ id: crypto.randomUUID(), at: new Date().toISOString(),
          path, status: response.status }).catch(() => console.error("Could not enqueue storefront page status")));
        if (response.status === 200 && request.headers.get("Sec-Fetch-Mode") === "navigate"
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
