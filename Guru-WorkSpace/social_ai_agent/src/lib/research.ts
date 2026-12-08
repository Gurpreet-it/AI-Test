/**
 * Web research for the AI & QA track.
 *
 * Uses two public, documented, key-less JSON APIs (no scraping):
 *   - Hacker News search  https://hn.algolia.com/api
 *   - DEV Community       https://developers.forem.com/api
 * Everything is best-effort: any failure just yields fewer (or zero) results, and the caller
 * falls back to its offline keyword pool.
 */

export interface Headline {
  title: string;
  url: string;
  /** Display source: "Hacker News", "DEV", or a news publication for Unica. */
  source: string;
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Short summary when the source provides one */
  detail: string;
  score: number;
}

const UA = "ContentForge/1.0 (local content research tool)";
const TIMEOUT_MS = 8000;

const HN_QUERIES = [
  "LLM testing",
  "AI agents testing",
  "AI test automation",
  "LLM evaluation",
  "RAG evaluation",
  "AI code review quality",
  "prompt testing",
  "Playwright AI",
  "flaky tests AI",
  "MCP testing",
];
const DEV_TAGS = ["testing", "qa", "ai", "llm", "aiagents", "automation", "playwright", "devops"];

const AI_RE = /\b(ai|a\.i\.|llms?|gpt\w*|agents?|agentic|genai|copilot|claude|gemini|rag|mcp|prompts?|model|models|embeddings?|ollama|openai|anthropic)\b/i;
const QA_RE = /(test|\bqa\b|quality|eval|bug|flaky|playwright|selenium|cypress|automation|validat|benchmark|hallucinat|guardrail|regression|observab)/i;

const pick = <T,>(arr: T[], n: number): T[] =>
  [...arr].sort(() => Math.random() - 0.5).slice(0, n);

const strip = (s: unknown, max: number): string =>
  String(s ?? "")
    .replace(/<[^>]+>/g, " ")
    .replace(/&quot;/g, '"')
    .replace(/&#x27;|&#39;/g, "'")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, max);

async function getJson(url: string): Promise<unknown> {
  const res = await fetch(url, {
    headers: { "User-Agent": UA, Accept: "application/json" },
    signal: AbortSignal.timeout(TIMEOUT_MS),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function fromHackerNews(query: string, sinceDays: number): Promise<Headline[]> {
  const since = Math.floor(Date.now() / 1000) - sinceDays * 86400;
  const url =
    "https://hn.algolia.com/api/v1/search?tags=story&hitsPerPage=15" +
    `&query=${encodeURIComponent(query)}` +
    `&numericFilters=${encodeURIComponent(`created_at_i>${since},points>8`)}`;
  const json = (await getJson(url)) as { hits?: Record<string, unknown>[] };
  return (json.hits ?? [])
    .map((h) => {
      const id = String(h.objectID ?? "");
      return {
        title: strip(h.title, 160).replace(/^Show HN:\s*/i, ""),
        url: String(h.url || (id ? `https://news.ycombinator.com/item?id=${id}` : "")),
        source: "Hacker News" as const,
        date: String(h.created_at ?? "").slice(0, 10),
        detail: strip(h.story_text, 320),
        score: Number(h.points ?? 0) + Number(h.num_comments ?? 0) * 0.5,
      };
    })
    .filter((h) => h.title && h.url);
}

async function fromDev(tag: string, topDays: number): Promise<Headline[]> {
  const url = `https://dev.to/api/articles?tag=${encodeURIComponent(tag)}&top=${topDays}&per_page=20`;
  const json = (await getJson(url)) as Record<string, unknown>[];
  return (Array.isArray(json) ? json : [])
    .map((a) => ({
      title: strip(a.title, 160),
      url: String(a.url ?? ""),
      source: "DEV" as const,
      date: String(a.published_at ?? a.published_timestamp ?? "").slice(0, 10),
      detail: strip(`${a.description ?? ""} [tags: ${a.tags ?? ""}]`, 320),
      score: Number(a.positive_reactions_count ?? 0) * 0.6 + Number(a.comments_count ?? 0),
    }))
    .filter((h) => h.title && h.url);
}

// ─── Unica news (Bing News RSS — public, key-less) ──────────────────────────

const UNICA_QUERIES = ["HCL Unica+", "HCL Unica marketing", "HCLSoftware Unica", "HCL Unica MarTech"];
const UNICA_RE = /unica/i;

/** Pull the real article URL out of a Bing News click-redirect link. */
function unwrapBingLink(link: string): string {
  const decoded = link.replace(/&amp;/g, "&");
  const m = decoded.match(/[?&]url=([^&]+)/);
  if (m) {
    try {
      return decodeURIComponent(m[1]);
    } catch {
      /* fall through */
    }
  }
  return decoded;
}

const tag = (block: string, name: string): string => {
  const m = block.match(new RegExp(`<${name}[^>]*>([\\s\\S]*?)</${name}>`, "i"));
  return m ? m[1].replace(/<!\[CDATA\[|\]\]>/g, "").trim() : "";
};

function parseRssItems(xml: string): { title: string; link: string; description: string; pubDate: string; source: string }[] {
  const items: { title: string; link: string; description: string; pubDate: string; source: string }[] = [];
  const re = /<item>([\s\S]*?)<\/item>/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(xml))) {
    const b = m[1];
    items.push({
      title: tag(b, "title"),
      link: tag(b, "link"),
      description: tag(b, "description"),
      pubDate: tag(b, "pubDate"),
      source: tag(b, "News:Source"),
    });
  }
  return items;
}

async function getText(url: string): Promise<string> {
  const res = await fetch(url, {
    headers: { "User-Agent": UA, Accept: "application/rss+xml, application/xml, text/xml" },
    signal: AbortSignal.timeout(TIMEOUT_MS),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.text();
}

async function fromBingNews(query: string): Promise<Headline[]> {
  const xml = await getText(`https://www.bing.com/news/search?q=${encodeURIComponent(query)}&format=rss`);
  const now = Date.now();
  return parseRssItems(xml)
    .map((it) => {
      const ts = Date.parse(it.pubDate);
      const ageDays = Number.isNaN(ts) ? 9999 : Math.max(0, (now - ts) / 86400000);
      return {
        title: strip(it.title, 160),
        url: unwrapBingLink(it.link),
        source: strip(it.source, 40) || "News",
        date: Number.isNaN(ts) ? "" : new Date(ts).toISOString().slice(0, 10),
        detail: strip(it.description, 320),
        // Newer = higher. Ages past ~2 years score ~0.
        score: Math.max(0, 1 - ageDays / 730),
      };
    })
    .filter((h) => h.title && h.url);
}

/** Recent HCL Unica / Unica+ news, newest first. Never throws. */
export async function fetchUnicaHeadlines(): Promise<Headline[]> {
  const settled = await Promise.allSettled(UNICA_QUERIES.map(fromBingNews));
  const all = settled.flatMap((r) => (r.status === "fulfilled" ? r.value : []));

  const seen = new Set<string>();
  return all
    .filter((h) => {
      if (!UNICA_RE.test(`${h.title} ${h.detail}`)) return false; // must actually mention Unica
      const key = h.title.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
      if (seen.has(h.url) || seen.has(key)) return false;
      seen.add(h.url);
      seen.add(key);
      return true;
    })
    .sort((a, b) => (b.date > a.date ? 1 : b.date < a.date ? -1 : b.score - a.score));
}

/** Recent, relevant AI + QA/testing posts, best first. Never throws. */
export async function fetchAiQaHeadlines(): Promise<Headline[]> {
  const jobs: Promise<Headline[]>[] = [
    ...pick(HN_QUERIES, 4).map((q) => fromHackerNews(q, 45)),
    ...pick(DEV_TAGS, 4).map((t) => fromDev(t, 30)),
  ];
  const settled = await Promise.allSettled(jobs);
  const all = settled.flatMap((r) => (r.status === "fulfilled" ? r.value : []));

  const seen = new Set<string>();
  return all
    .filter((h) => {
      const blob = `${h.title} ${h.detail}`;
      if (!AI_RE.test(blob) || !QA_RE.test(blob)) return false; // must be about BOTH AI and QA/testing
      const key = h.title.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
      if (seen.has(h.url) || seen.has(key)) return false;
      seen.add(h.url);
      seen.add(key);
      return true;
    })
    .sort((a, b) => b.score - a.score);
}
