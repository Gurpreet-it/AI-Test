import { randomUUID } from "crypto";
import { ExcelManager } from "@/lib/ExcelManager";
import { generate } from "@/lib/llm";
import { fetchAiQaHeadlines, fetchUnicaHeadlines, Headline } from "@/lib/research";
import { AgentResult, ContentBrand, ContentRow } from "@/lib/types";

// Offline fallback pools (used for Unica always, and for AI & QA when the web lookup fails).
const TECH_KEYWORDS = [
  "QA", "MCP", "RAG", "LLM", "AI Agents", "n8n", "LangFlow", "Crew AI",
  "DeepEval", "LangChain", "AI Harness", "LLM Eval", "Agent vs Skill",
  "Skill vs Prompt", "Prompt Engineering", "Tool Use", "Embeddings", "How to Test GenAI",
  "Context Window", "Token Management", "Function Calling", "GenAI Testing", "Local LLM",
  "Model Evaluation", "Prompt Optimization",
] as const;

const UNICA_KEYWORDS = [
  "Unica Campaign", "Unica Interact", "Unica Journey", "Unica Plan",
  "Unica Deliver", "Unica Optimize", "Unica+ Campaign", "Unica+ Journey",
  "Campaign Management", "Customer Journey Orchestration", "Email Marketing Automation",
  "Omnichannel Marketing", "Real-time Personalization", "Audience Segmentation",
] as const;

/** Strip quotes / markdown / numbering the model likes to wrap titles in. */
function cleanTitle(raw: string): string {
  const firstLine = raw.split("\n").map((l) => l.trim()).find(Boolean) ?? "";
  return firstLine
    .replace(/^(title|topic)\s*[:\-]\s*/i, "")
    .replace(/^\d+[.)]\s*/, "")
    .replace(/^["'“”‘’*#\s]+|["'“”‘’*#\s.]+$/g, "")
    .trim();
}

function parseJson(text: string): Record<string, unknown> | null {
  const a = text.indexOf("{");
  const b = text.lastIndexOf("}");
  if (a < 0 || b <= a) return null;
  try {
    return JSON.parse(text.slice(a, b + 1)) as Record<string, unknown>;
  } catch {
    return null;
  }
}

interface WebTopic {
  topic: string;
  research: string;
  sourceLabel: string;
}

/**
 * Picks a topic from fresh web headlines. The model chooses one item and writes an angle and key
 * points; the saved "research" text (angle + points + source links) is later fed to ContentWriter.
 */
async function topicFromWeb(brand: ContentBrand, headlines: Headline[], used: string[]): Promise<WebTopic | null> {
  const list = headlines.slice(0, 10);
  const numbered = list
    .map((h, i) => `[${i + 1}] ${h.title} — ${h.source}, ${h.date}${h.detail ? `\n    ${h.detail}` : ""}`)
    .join("\n");
  const avoid = used.length ? `\nAlready covered (do not repeat):\n${used.slice(-15).map((t) => `- ${t}`).join("\n")}\n` : "";

  const prompt =
    brand === "hcl-unica"
      ? `You are a B2B product marketer for HCL Unica and Unica+ (the AI-first MarTech platform).
Below are recent real news items about HCL Unica from the web.
${numbered}
${avoid}
Choose the ONE item that would make the most useful LinkedIn post educating marketers about Unica / Unica+. Then return ONLY this JSON:
{
 "pick": <number of the chosen item>,
 "topic": "specific, value-focused post title, max 14 words, in your own words (always write \\"Unica+\\", never \\"Unica Plus\\")",
 "angle": "2-3 sentences: what the post should explain and the business takeaway for the reader",
 "keyPoints": ["4 to 6 short points to cover, using ONLY facts stated in the chosen item plus well-established general marketing-automation knowledge"]
}
Strict rules: Do NOT invent statistics, numbers, pricing, feature names, certifications, or roadmap/timeline claims. Keep capabilities general unless the item clearly states them. Do not present any named customer as an endorsement or imply partnership beyond what the item says.`
      : `You are a practical AI/QA engineer who writes LinkedIn posts for working engineers.
Below are recent real posts from the web about AI and software testing / QA.
${numbered}
${avoid}
Choose the ONE item that would make the most useful, easy-to-grasp LinkedIn post for QA and AI engineers (practical, not academic). Then return ONLY this JSON:
{
 "pick": <number of the chosen item>,
 "topic": "specific, opinionated post title, max 14 words, in your own words (not a copy of the headline)",
 "angle": "2-3 sentences: what the post should explain and the practical takeaway for the reader",
 "keyPoints": ["4 to 6 short points the post should cover, drawn from the chosen item or well-established general knowledge. Do NOT invent statistics, quotes, product features or numbers."]
}`;

  const raw = parseJson(await generate(prompt, { temperature: 0.6, json: true }));
  if (!raw) return null;

  const idx = Number(raw.pick) - 1;
  const chosen = Number.isInteger(idx) && idx >= 0 && idx < list.length ? list[idx] : null;
  const topic = cleanTitle(String(raw.topic ?? ""));
  const angle = String(raw.angle ?? "").replace(/\s+/g, " ").trim();
  const points = (Array.isArray(raw.keyPoints) ? raw.keyPoints : [])
    .map((p) => String(p).replace(/\s+/g, " ").trim())
    .filter(Boolean)
    .slice(0, 6);
  if (!chosen || !topic || !angle || points.length < 2) return null;

  const others = list.filter((h) => h !== chosen).slice(0, 2);
  const research = [
    `Angle: ${angle}`,
    "Key points:",
    ...points.map((p) => `- ${p}`),
    "",
    "Source:",
    `${chosen.title} (${chosen.source}, ${chosen.date}) ${chosen.url}`,
    ...(others.length
      ? ["", "Also read:", ...others.map((h) => `${h.title} (${h.source}, ${h.date}) ${h.url}`)]
      : []),
  ].join("\n");

  return { topic, research, sourceLabel: `${chosen.source}: ${chosen.title}` };
}

export class TopicGenerator {
  /**
   * @param customTopic  When provided, the model is NOT asked for a topic: the user's own
   *                     topic is saved as-is and the rest of the pipeline runs on it.
   */
  async run(brand: ContentBrand = "tech", customTopic?: string): Promise<AgentResult> {
    const today = new Date().toISOString().split("T")[0];
    const newRow = (topic: string, research = ""): ContentRow => ({
      id: randomUUID(),
      brand,
      date: today,
      topic,
      linkedinPost: "",
      igScript: "",
      status: "Pending",
      promptFile: "",
      research,
    });

    try {
      const custom = customTopic?.replace(/\s+/g, " ").trim().slice(0, 500);
      if (custom) {
        const row = newRow(custom);
        await ExcelManager.appendRow(row);
        return { success: true, message: `Topic (yours): ${custom}`, data: row };
      }

      const existing = await ExcelManager.readAll(brand);
      const used = existing.map((r) => r.topic);
      const seenUrls = existing.map((r) => r.research).join("\n");
      const isUnica = brand === "hcl-unica";
      const pool = isUnica ? UNICA_KEYWORDS : TECH_KEYWORDS;
      // Curated modules/keywords not yet covered by an existing topic.
      const unused = pool.filter((kw) => !used.some((t) => t.toLowerCase().includes(kw.toLowerCase())));

      // Generate a topic from the curated keyword list (TopicGenerator's own pool).
      const fromPool = async (note = ""): Promise<AgentResult> => {
        const active = unused.length > 0 ? unused : [...pool];
        const keyword = active[Math.floor(Math.random() * active.length)];
        const avoid = used.length
          ? `\nDo not repeat or paraphrase these existing topics:\n${used.slice(-15).map((t) => `- ${t}`).join("\n")}`
          : "";
        const prompt = isUnica
          ? `You are a B2B product marketer for HCL Unica and Unica+. Write ONE specific LinkedIn topic title about "${keyword}", framed around a business outcome or use case. Max 14 words. Always write "Unica+" not "Unica Plus".${avoid}\nReturn ONLY the title, no quotes, no explanation.`
          : `You are a practical AI/QA engineer writing for working engineers. Write ONE specific, easy-to-grasp LinkedIn topic title about "${keyword}" that hints at a concrete insight or trade-off. Max 14 words. Avoid academic or overly theoretical angles.${avoid}\nReturn ONLY the title, no quotes, no explanation.`;
        const topic = cleanTitle(await generate(prompt, { temperature: 0.9 }));
        if (!topic) throw new Error("Ollama returned an empty topic");
        const row = newRow(topic);
        await ExcelManager.appendRow(row);
        return { success: true, message: `Topic (${keyword}): ${topic}${note}`, data: row };
      };

      // Try the web; returns null (never throws) if unavailable or nothing usable.
      const fromWeb = async (): Promise<AgentResult | null> => {
        try {
          const headlines = isUnica ? await fetchUnicaHeadlines() : await fetchAiQaHeadlines();
          const fresh = headlines.filter((h) => !seenUrls.includes(h.url));
          if (fresh.length < 3) return null;
          const web = await topicFromWeb(brand, fresh, used);
          if (!web) return null;
          const row = newRow(web.topic, web.research);
          await ExcelManager.appendRow(row);
          return { success: true, message: `Topic (from the web): ${web.topic}  ←  ${web.sourceLabel}`, data: row };
        } catch {
          return null;
        }
      };

      if (isUnica) {
        // Unica: curated module list first; web news only once the list is exhausted.
        if (unused.length > 0) return await fromPool();
        return (await fromWeb()) ?? (await fromPool(" (curated list fully used; web backup unavailable — reused a module)"));
      }

      // Tech: web-first, curated list as fallback.
      return (await fromWeb()) ?? (await fromPool(" (used the built-in list)"));
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      return { success: false, message: `TopicGenerator failed: ${msg}` };
    }
  }
}
