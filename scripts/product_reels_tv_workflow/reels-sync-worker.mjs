import { DurableObject } from "cloudflare:workers";

const resumeScheduledSyncAt = Date.parse("2027-01-01T11:00:00Z");

const earlySyncCron = "*/5 * * * *";
const earlySyncStartsAt = Date.parse("2026-11-28T07:40:00Z");
const earlySyncEndsAt = Date.parse("2026-11-28T10:00:00Z");
const earlySyncName = "recent-scan-bootstrap-20261128";

const containerInactivityMs = 70 * 60 * 1000;

export class ReelSync extends DurableObject {
  currentRun;

  constructor(ctx, env) {
    super(ctx, env);
    if (ctx.container?.running) {
      void ctx.blockConcurrencyWhile(() => ctx.container.setInactivityTimeout(containerInactivityMs));
    }
  }

  run(scheduledTime, checkOnly) {
    this.currentRun ??= this.runOnce(scheduledTime, checkOnly).finally(() => {
      this.currentRun = undefined;
    });
    return this.currentRun;
  }

  async runEarly(scheduledTime) {
    const sql = this.ctx.storage.sql;
    sql.exec("CREATE TABLE IF NOT EXISTS early_sync_claim (id INTEGER PRIMARY KEY)");
    const claim = sql.exec("INSERT OR IGNORE INTO early_sync_claim VALUES (1) RETURNING id");
    if (claim.toArray().length === 0) return;
    console.log("Claimed production reel checkpoint bootstrap", new Date(scheduledTime).toISOString());
    await this.run(scheduledTime, false);
  }

  async runOnce(scheduledTime, checkOnly) {
    const container = this.ctx.container;
    if (!container.running) {
      const { CLOUDFLARE_R2_CE_REELS_ACCESS_KEY, CLOUDFLARE_R2_CE_REELS_SECRET } = this.env;
      if (!CLOUDFLARE_R2_CE_REELS_ACCESS_KEY || !CLOUDFLARE_R2_CE_REELS_SECRET) {
        throw new Error("R2 credentials are missing");
      }
      container.start({
        image: container.images.base,
        instance: "basic",
        enableInternet: true,
        env: {
          CLOUDFLARE_R2_CE_REELS_ACCESS_KEY,
          CLOUDFLARE_R2_CE_REELS_SECRET,
          REELS_MEDIA_BASE_URL: this.env.REELS_MEDIA_BASE_URL,
          REELS_ALERT_EMAIL: this.env.REELS_ALERT_EMAIL,
          SMTP_HOST: this.env.SMTP_HOST,
          SMTP_PORT: this.env.SMTP_PORT,
          SMTP_USER: this.env.SMTP_USER,
          SMTP_PASS: this.env.SMTP_PASS,
          REELS_SYNC_RUN_ID: new Date(scheduledTime).toISOString(),
          REELS_SYNC_CHECK_ONLY: checkOnly ? "1" : "0",
        },
      });
      await container.setInactivityTimeout(containerInactivityMs);
    }
    if (checkOnly) {
      await container.monitor();
      return;
    }
    this.ctx.waitUntil(container.monitor().catch((error) => {
      console.error("Reel sync container failed", error);
    }));
  }
}

export default {
  async scheduled(controller, env) {
    if (controller.cron === earlySyncCron) {
      if (controller.scheduledTime >= earlySyncStartsAt && controller.scheduledTime < earlySyncEndsAt
          && Date.now() < earlySyncEndsAt) {
        await env.REEL_SYNC.getByName(earlySyncName).runEarly(controller.scheduledTime);
      }
      return;
    }
    if (controller.cron !== "0 11 1 * *") {
      await env.REEL_SYNC.getByName("read-only-check").run(controller.scheduledTime, true);
      return;
    }
    if (controller.scheduledTime < resumeScheduledSyncAt) {
      console.log("Skipping reel sync until January 1, 2027 at 11:00 UTC");
      return;
    }
    await env.REEL_SYNC.getByName("monthly").run(controller.scheduledTime, false);
  },
};
