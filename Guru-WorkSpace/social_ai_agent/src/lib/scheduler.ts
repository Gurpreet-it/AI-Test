import cron from "node-cron";

export function startScheduler() {
  cron.schedule("0 9 * * *", async () => {
    console.log("[Scheduler] Running daily 9AM pipeline for both tracks...");
    try {
      const { runPipeline } = await import("@/agents/pipeline");
      const { ExcelManager } = await import("@/lib/ExcelManager");
      // Housekeeping: drop anything older than ~1 month before generating today's posts.
      const pruned = await ExcelManager.pruneOlderThan(30);
      if (pruned) console.log(`[Scheduler] Pruned ${pruned} item(s) older than 30 days`);
      // Sequential on purpose: one local model, one Excel file.
      await runPipeline("tech", "full");
      await runPipeline("hcl-unica", "full");
    } catch (err) {
      console.error("[Scheduler] Error:", err);
    }
  });
  console.log("[Scheduler] Started: daily at 9 AM (tech + hcl-unica)");
}
