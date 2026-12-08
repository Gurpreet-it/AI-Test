import { generate } from "@/lib/llm";
import { AgentResult, ContentRow } from "@/lib/types";

const words = (t: string) => t.split(/\s+/).filter(Boolean).length;

export class ContentWriter {
  private ask(prompt: string): Promise<string> {
    return generate(prompt, { temperature: 0.7 });
  }

  async run(row: ContentRow): Promise<AgentResult> {
    try {
      const isUnica = row.brand === "hcl-unica";
      const audience = isUnica
        ? "marketing leaders and campaign managers using HCL Unica / Unica+"
        : "working QA, DevOps and AI engineers";
      const voice = isUnica
        ? "Focus on business outcomes and concrete capabilities. Do not invent metrics, customer names, pricing or roadmap claims."
        : "Keep it practical and beginner-friendly. Explain ideas in plain words. Do not invent statistics, quotes or product features.";
      const exampleHint = isUnica
        ? "a realistic campaign or customer-journey scenario walked through step by step"
        : "a concrete, realistic example (a test scenario, workflow, prompt or snippet described in words) walked through step by step";

      // Only AI & QA topics found on the web carry research; custom topics and Unica do not.
      const research = row.research.trim()
        ? `\nBackground research — use it to stay accurate and current. Do not copy its phrasing and do not add facts beyond it and well-established general knowledge:\n${row.research.trim()}\n`
        : "";

      const linkedinPrompt = `Write a detailed LinkedIn post of 380-450 words for ${audience} about: "${row.topic}".
${research}
${voice}
Write 6-8 short paragraphs separated by blank lines, in this order:
1. A sharp opening line that names the problem or the surprise.
2. What is going on — the core idea, explained in plain words.
3. Why it matters in day-to-day work.
4. ${exampleHint}.
5. The common mistake or trade-off people overlook.
6. A practical takeaway — what to actually do differently, stated as a direct point.
7. A closing line that lands the main idea with conviction and leaves the reader with a sharp thought.
Ending rules — the conclusion must feel earned, specific and confident:
- End on a statement, not a question. Do NOT tack on an engagement-bait question ("What do you think?", "What would that look like in practice?").
- Do NOT end with a homework assignment or challenge ("This week, try…", "Give it a go…", "Pick one endpoint and…").
- Banned closing phrases: "you might be surprised", "at the end of the day", "the bottom line", "food for thought", "only time will tell".
- The last line should tie back to the specific topic — not a generic motivational sign-off.
Style: clean flowing prose, em-dashes, a confident opinionated voice. No hashtags, no bullet points, no emojis, no headings, no numbering.
Return ONLY the post text.`;

      let linkedinPost = await this.ask(linkedinPrompt);
      // Small local models sometimes stop early — ask once more for a fuller version.
      if (words(linkedinPost) < 300) {
        const retry = await this.ask(
          `${linkedinPrompt}\n\nYour previous draft was only ${words(linkedinPost)} words. Write the full 380-450 word version, with every numbered part developed.`
        );
        if (words(retry) > words(linkedinPost)) linkedinPost = retry;
      }

      const igScript = await this.ask(
        `Create a detailed 10-slide Instagram carousel for ${audience} about: "${row.topic}".
${research}
${voice}
Format every slide exactly as:
SLIDE <n>
HEADLINE: <max 8 words>
BODY: <2-3 complete sentences, 25-40 words, explaining the point with a specific detail or example>
Slide 1 is a hook, slides 2-9 each teach one distinct point (build a logical story), slide 10 is a call to action.
After slide 10 add:
CAPTION: <a 2-3 sentence post caption>
Return ONLY the slides and the caption.`
      );

      if (!linkedinPost || !igScript) throw new Error("Ollama returned empty content");

      return {
        success: true,
        message: `Content written (${words(linkedinPost)}-word post, 10-slide carousel): ${row.topic}`,
        data: { linkedinPost, igScript },
      };
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      return { success: false, message: `ContentWriter failed: ${msg}` };
    }
  }
}
