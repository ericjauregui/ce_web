import { DurableObject } from "cloudflare:workers";

const resumeScheduledSyncAt = Date.parse("2027-01-01T11:00:00Z");

const alertCheckCron = "*/5 * * * *";
const alertCheckStartsAt = Date.parse("2026-12-02T08:20:00Z");
const alertCheckEndsAt = Date.parse("2026-12-02T10:00:00Z");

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

  async checkAlert() {
    const token = this.env.REELS_EMAIL_SENDING_TOKEN;
    if (!token) throw new Error("Reel alert email token is missing");
    const sql = this.ctx.storage.sql;
    sql.exec("CREATE TABLE IF NOT EXISTS alert_check (id INTEGER PRIMARY KEY)");
    if (!sql.exec("INSERT OR IGNORE INTO alert_check VALUES (1) RETURNING id").toArray().length) return;
    const container = this.ctx.container;
    container.start({
      image: container.images.base,
      instance: "basic",
      enableInternet: true,
      entrypoint: ["python", "-c",
        "from cloudflare_sync import send_failure_alert; send_failure_alert(RuntimeError(), test=True); print('Test alert accepted by SMTP relay', flush=True)"],
      env: {
        REELS_ALERT_FROM: this.env.REELS_ALERT_FROM,
        REELS_ALERT_EMAIL: this.env.REELS_ALERT_EMAIL,
        REELS_EMAIL_SENDING_TOKEN: token,
      },
    });
    await container.monitor();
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
          REELS_ALERT_FROM: this.env.REELS_ALERT_FROM,
          REELS_EMAIL_SENDING_TOKEN: this.env.REELS_EMAIL_SENDING_TOKEN ?? "",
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
    if (controller.cron === alertCheckCron) {
      if (controller.scheduledTime >= alertCheckStartsAt && controller.scheduledTime < alertCheckEndsAt
          && Date.now() < alertCheckEndsAt) {
        await env.REEL_SYNC.getByName("email-alert-check-20261202").checkAlert();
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
