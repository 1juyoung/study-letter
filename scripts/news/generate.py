"""기술 뉴스 레터를 만든다.

흐름
1. RSS 수집: 긱뉴스·블로그(본문 있음)와 한국경제(제목만)
2. 긱뉴스·블로그: AI 요약(JSON, 30개씩) → 검사 → 실패 항목만 1번 재생성 → 그래도 실패면 제외
3. 신문(한국경제·매일경제·전자신문): AI가 제목만 보고 PT·토론 이슈 기사를 고름 → 토론 후보 순서대로 기사 본문을 가져와
   토론 주제 정리(배경 지식, 3분 PT 뼈대, 꼬리질문 포함) → 검사
4. 오늘의 용어: 꼭 알아야 할 용어(term-bank.json에서 아직 안 나온 것 3개) + 레터 본문에 나온 용어(AI가 2~3개 풀이 → 검사)
5. 마크다운 저장 → TOPICS.md 갱신 → 알림용 출력(GITHUB_OUTPUT)

로컬 테스트 (레포 파일은 건드리지 않고 결과만 out 파일로 저장):
    GEMINI_API_KEY=... python scripts/news/generate.py --out /tmp/news-test.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import gemini  # noqa: E402
from fetch import BLOG_SOURCES, Article, collect, fetch_article_text  # noqa: E402
from verify import check_batch, check_debate, check_terms  # noqa: E402

KST = timezone(timedelta(hours=9))
HERE = Path(__file__).parent
ROOT = HERE.parents[1]
LETTER_DIR = ROOT / "public" / "letters" / "news"
TOPICS_FILE = ROOT / "TOPICS.md"
PROMPT = (HERE / "prompt.md").read_text(encoding="utf-8")
PROMPT_HEADLINES = (HERE / "prompt_headlines.md").read_text(encoding="utf-8")
PROMPT_DEBATE = (HERE / "prompt_debate.md").read_text(encoding="utf-8")
PROMPT_TERMS = (HERE / "prompt_terms.md").read_text(encoding="utf-8")
TERM_BANK = json.loads((HERE / "term-bank.json").read_text(encoding="utf-8"))
BANK_PER_DAY = 3  # 꼭 알아야 할 용어 개수 (하루마다 분야를 돌려 가며)
APP_URL = "https://1juyoung.github.io/study-letter/"
BATCH = 30
MAX_PICKS = 10  # 이슈 헤드라인 최대 개수
MAX_WINDOW = timedelta(days=3)  # 며칠 동안 레터가 안 나갔어도 최대 3일치만 정리


# ---------- 기간 ----------

def last_generated_at() -> datetime | None:
    files = sorted(LETTER_DIR.glob("????-??-??.md"))
    if not files:
        return None
    m = re.search(r"^generated_at:\s*(\S+)", files[-1].read_text(encoding="utf-8"), re.M)
    return datetime.fromisoformat(m.group(1)) if m else None


def window(now: datetime) -> tuple[datetime, datetime]:
    since = last_generated_at() or now - timedelta(days=1)
    return max(since, now - MAX_WINDOW), now


# ---------- 긱뉴스·블로그 요약 ----------

def build_prompt(articles: list[Article], feedback: dict[str, list[str]] | None = None) -> str:
    parts = [PROMPT, "\n[원문]"]
    for a in articles:
        parts.append(f"\n[{a.id}] 출처: {a.source}\n제목: {a.title}\n내용: {a.text or '(내용 없음)'}")
    if feedback:
        parts.append("\n[이전 답변에서 어긴 규칙 — 이번에는 반드시 고쳐서 다시 쓴다]")
        for sid, errs in feedback.items():
            parts.append(f"- {sid}: {' / '.join(errs)}")
    return "\n".join(parts)


def summarize(articles: list[Article], api_key: str, models: list[str]) -> tuple[dict[str, dict], dict[str, list[str]]]:
    by_id = {a.id: a for a in articles}
    sources = {a.id: f"{a.title}\n{a.text}" for a in articles}
    passed: dict[str, dict] = {}
    failed: dict[str, list[str]] = {}

    for i in range(0, len(articles), BATCH):
        batch = articles[i:i + BATCH]
        result = gemini.call(build_prompt(batch), gemini.ITEMS_SCHEMA, api_key, models)
        ok, errors = check_batch(result.get("items", []), {a.id: sources[a.id] for a in batch})
        passed.update(ok)

        if errors:  # 실패한 항목만 어긴 규칙을 알려 주고 1번 다시
            for sid, errs in errors.items():
                print(f"  재생성 {sid}: {' / '.join(errs)}", file=sys.stderr)
            retry = [by_id[sid] for sid in errors]
            result = gemini.call(build_prompt(retry, errors), gemini.ITEMS_SCHEMA, api_key, models)
            ok, errors = check_batch(result.get("items", []), {a.id: sources[a.id] for a in retry})
            passed.update(ok)
            failed.update(errors)
            for sid, errs in errors.items():
                print(f"  검사 실패로 제외 {sid} ({by_id[sid].title[:30]}): {' / '.join(errs)}", file=sys.stderr)
    return passed, failed


MAX_BLOG_HIGHLIGHTS = 2


def pick_highlights(articles: list[Article], items: dict[str, dict]) -> list[str]:
    """긱뉴스는 1개(면접 포인트가 있는 글 우선), 블로그 글은 AI가 고른 것 중 최신 2개."""
    geek, blog = [], []
    for a in articles:
        item = items.get(a.id)
        if not item or not item.get("highlight") or item.get("insufficient"):
            continue
        (blog if a.source in BLOG_SOURCES else geek).append(a.id)
    geek.sort(key=lambda sid: not items[sid].get("interview_points"))
    return geek[:1] + blog[-MAX_BLOG_HIGHLIGHTS:]


def refill_geek_highlight(articles: list[Article], items: dict[str, dict], api_key: str, models: list[str]) -> None:
    """긱뉴스에서 고른 글이 검사에 걸려 빠졌으면, 통과한 글 중에서 다시 1개를 골라 자세히 쓰게 한다."""
    if any(items[sid].get("highlight") for sid in items if not sid_is_blog(sid, articles)):
        return
    candidates = [a for a in articles if a.source == "긱뉴스" and a.id in items and not items[a.id].get("insufficient")]
    if not candidates:
        return
    sources = {a.id: f"{a.title}\n{a.text}" for a in candidates}
    note = ("\n[이번 요청] 위 원문 중 기술 면접에 나오거나 공부에 가장 도움 될 글 정확히 1개만 highlight를 true로 하고 "
            "easy_summary, why_it_matters, interview_points를 쓴다. 나머지는 highlight를 false로 한다.")
    for attempt in range(2):
        result = gemini.call(build_prompt(candidates) + note, gemini.ITEMS_SCHEMA, api_key, models)
        ok, _ = check_batch(result.get("items", []), sources)
        picked = [sid for sid, item in ok.items() if item.get("highlight")]
        if picked:
            items[picked[0]] = ok[picked[0]]
            print(f"  자세히 볼 글 다시 고름: {picked[0]}", file=sys.stderr)
            return
        print(f"  자세히 볼 글 다시 고르기 실패({attempt + 1}회)", file=sys.stderr)


def sid_is_blog(sid: str, articles: list[Article]) -> bool:
    return next((a.source in BLOG_SOURCES for a in articles if a.id == sid), False)


# ---------- 신문: 이슈 헤드라인 + 토론 주제 ----------

def pick_headlines(headlines: list[Article], api_key: str, models: list[str]) -> tuple[list[str], list[str]]:
    if not headlines:
        return [], []
    prompt = PROMPT_HEADLINES + "\n[제목]\n" + "\n".join(f"[{h.id}] ({h.source}) {h.title}" for h in headlines)
    result = gemini.call(prompt, gemini.HEADLINES_SCHEMA, api_key, models)
    valid = {h.id for h in headlines}
    picks = list(dict.fromkeys(p for p in result.get("picks", []) if p in valid))[:MAX_PICKS]
    debate_picks = list(dict.fromkeys(p for p in result.get("debate_picks", []) if p in valid))[:3]
    return picks, debate_picks


def first_debate(candidates: list[Article], api_key: str, models: list[str]) -> tuple[Article | None, dict | None]:
    """토론 후보를 순서대로 시도한다. 본문을 못 가져오거나 검사를 통과 못 하면 다음 후보로."""
    for article in candidates:
        debate = make_debate(article, api_key, models)
        if debate:
            return article, debate
    return None, None


def make_debate(article: Article, api_key: str, models: list[str]) -> dict | None:
    body = fetch_article_text(article.link)
    if len(body) < 300:  # 본문을 못 가져왔거나 너무 짧으면 토론 주제 없이 진행
        print(f"  토론 주제: 기사 본문이 부족해서 건너뛰어요 ({article.source})", file=sys.stderr)
        return None
    source_text = f"{article.title}\n{body}"
    prompt = f"{PROMPT_DEBATE}\n[원문]\n제목: {article.title}\n본문: {body}"
    feedback: list[str] = []
    for attempt in range(2):
        full = prompt + (f"\n\n[이전 답변에서 어긴 규칙 — 이번에는 반드시 고친다]\n- " + "\n- ".join(feedback) if feedback else "")
        debate = gemini.call(full, gemini.DEBATE_SCHEMA, api_key, models)
        if debate.get("insufficient"):
            print("  토론 주제: AI가 쟁점이 없다고 판단해서 건너뛰어요", file=sys.stderr)
            return None
        feedback = check_debate(debate, source_text)
        if not feedback:
            return debate
        print(f"  토론 주제 검사 실패({attempt + 1}회): {' / '.join(feedback)}", file=sys.stderr)
    return None


# ---------- 오늘의 용어 ----------

def covered_terms() -> dict[str, str]:
    """지난 레터들의 front matter terms: 에서 이미 다룬 용어와 마지막으로 다룬 날짜를 모은다."""
    seen: dict[str, str] = {}
    for f in sorted(LETTER_DIR.glob("????-??-??.md")):
        m = re.search(r"^terms:\s*(.+)$", f.read_text(encoding="utf-8").split("\n---", 1)[0], re.M)
        if m:
            for t in m.group(1).split(" | "):
                if t.strip():
                    seen[t.strip()] = f.stem
    return seen


def pick_bank_terms(now: datetime, covered: dict[str, str]) -> list[dict]:
    """term-bank.json에서 날짜마다 분야를 돌려 가며, 분야별로 아직 안 다룬(없으면 가장 오래전에 다룬) 용어를 1개씩 고른다."""
    cats = TERM_BANK["categories"]
    start = now.date().toordinal() % len(cats)
    picked = []
    for i in range(min(BANK_PER_DAY, len(cats))):
        cat = cats[(start + i) % len(cats)]
        pool = [t for t in TERM_BANK["terms"] if t["category"] == cat]
        pool.sort(key=lambda t: covered.get(t["term"], ""))  # 안 다룬 것("")이 먼저, 그다음 오래된 순
        if pool:
            picked.append(pool[0])
    return picked


def letter_text_for_terms(items: dict[str, dict], highlights: list[str], headlines: list[Article],
                          picks: list[str], debate: dict | None) -> str:
    parts = []
    if debate:
        parts += [debate.get("issue", ""), debate.get("background", ""), debate.get("why_now", "")]
        parts += list(debate.get("pros") or []) + list(debate.get("cons") or []) + list(debate.get("basics") or [])
    for sid in highlights:
        parts += [items[sid].get("easy_summary", ""), items[sid].get("why_it_matters", "")]
    head_by_id = {h.id: h for h in headlines}
    parts += [head_by_id[h].title for h in picks]
    return "\n".join(p for p in parts if p)


def make_letter_terms(text: str, exclude: set[str], api_key: str, models: list[str]) -> list[dict]:
    if len(text) < 100:
        return []
    prompt = (f"{PROMPT_TERMS}\n[이미 다룬 용어]\n{', '.join(sorted(exclude)) or '(없음)'}"
              f"\n\n[오늘 레터 본문]\n{text}")
    try:
        result = gemini.call(prompt, gemini.TERMS_SCHEMA, api_key, models)
    except RuntimeError as e:  # 용어 풀이가 실패해도 레터는 나간다
        print(f"::warning::오늘의 용어 생성 실패: {e}", file=sys.stderr)
        return []
    terms, dropped = check_terms(result.get("terms", []), text, exclude)
    for d in dropped:
        print(f"  용어 제외 {d}", file=sys.stderr)
    return terms[:3]


# ---------- 마크다운 ----------

def md_text(text: str) -> str:
    return text.replace("|", "\\|").replace("[", "\\[").replace("]", "\\]").strip()


def tags(a: Article, item: dict) -> str:
    return " ".join(f"`{t}`" for t in [a.source] + list(item.get("categories", [])[1:]))


def render(now: datetime, articles: list[Article], items: dict[str, dict], highlights: list[str],
           failed: dict[str, list[str]], headlines: list[Article], picks: list[str],
           debate_article: Article | None, debate: dict | None,
           bank_terms: list[dict], letter_terms: list[dict]) -> tuple[str, str, str]:
    by_id = {a.id: a for a in articles}
    head_by_id = {h.id: h for h in headlines}
    listed = [a for a in articles if a.id in items]

    if debate:
        title = f"오늘의 토론 주제: {debate['issue'].strip()}"
    elif highlights:
        title = f"기술 뉴스: {items[highlights[0]]['one_line'].strip()}"
    else:
        title = "기술 뉴스"
    summary = f"새 글 {len(listed)}개, 이슈 헤드라인 {len(picks)}개" + (", 토론 주제 1개" if debate else "")
    all_terms = [t["term"].replace("|", "/").strip() for t in bank_terms + letter_terms]
    if all_terms:
        summary += f", 용어 {len(all_terms)}개"

    lines = ["---", f"title: {title.replace(chr(10), ' ')}", f"summary: {summary}",
             f"generated_at: {now.isoformat(timespec='seconds')}"]
    if all_terms:
        lines.append(f"terms: {' | '.join(all_terms)}")
    lines += ["---", ""]
    ai_note = "(AI 정리 · 원문 근거 아님)"

    if debate and debate_article:
        lines += ["## 오늘의 토론 주제", "", f"### {debate['issue'].strip()}", "",
                  f"`{debate_article.source}` {md_text(debate_article.title)}", "",
                  "**무슨 일이에요?**", "", debate["background"].strip(), ""]
        if debate.get("why_now", "").strip():
            lines += ["**왜 지금 이슈예요?**", "", debate["why_now"].strip(), ""]
        basics = [b.strip() for b in debate.get("basics") or [] if b.strip()]
        if basics:
            lines += [f"**먼저 알아 둘 배경 지식** {ai_note}", ""] + [f"- {b}" for b in basics] + [""]
        for label, key in (("찬성", "pros"), ("반대", "cons")):
            reasons = [r.strip() for r in debate.get(key) or [] if r.strip()]
            if reasons:
                lines += [f"**{label}**", ""] + [f"- {r}" for r in reasons] + [""]
        general = [r.strip() for r in debate.get("counter_general") or [] if r.strip()]
        if general:
            lines += ["**반대편에서 나올 만한 논리** (AI가 일반적으로 정리한 내용이라 원문 근거가 아니에요)", ""]
            lines += [f"- {r}" for r in general] + [""]
        if debate.get("pt_angle", "").strip():
            lines += ["**PT로 풀어 본다면** (AI가 제안한 관점이라 원문 근거가 아니에요)", "",
                      debate["pt_angle"].strip(), ""]
        outline = debate.get("pt_outline") or {}
        if all(str(outline.get(k, "")).strip() for k in ("problem", "cause", "solution", "effect")):
            lines += [f"**3분 PT 뼈대** {ai_note}", ""]
            for n, (label, key) in enumerate((("문제", "problem"), ("원인", "cause"),
                                              ("해결책", "solution"), ("기대 효과", "effect")), 1):
                lines.append(f"{n}. **{label}** — {str(outline[key]).strip()}")
            lines.append("")
        follow = [q for q in debate.get("follow_ups") or [] if q.get("question", "").strip()]
        if follow:
            lines += [f"**예상 꼬리질문** {ai_note}", ""]
            for q in follow:
                lines += [f"- **Q.** {q['question'].strip()}", f"  - {q.get('answer_hint', '').strip()}"]
            lines.append("")
        if debate.get("job_link", "").strip():
            lines += [f"> **내 직무와 연결하면** {debate['job_link'].strip()}", ""]
        lines += [f"[원문 보기]({debate_article.link})", ""]

    if bank_terms or letter_terms:
        lines += ["## 오늘의 용어", ""]
        groups = [("꼭 알아 둘 용어", bank_terms, None), ("오늘 레터에 나온 용어", letter_terms, ai_note)]
        for heading, terms, note in groups:
            if not terms:
                continue
            lines += [f"**{heading}**" + (f" {note}" if note else ""), ""]
            for t in terms:
                tag = f" `{t['category']}`" if t.get("category") else ""
                full = f" ({md_text(t['full_name'])})" if (t.get("full_name") or "").strip() else ""
                lines += [f"### {md_text(t['term'])}{full}", ""]
                if tag:
                    lines += [tag.strip(), ""]
                lines += [t["meaning"].strip(), ""]
                if (t.get("example") or "").strip():
                    lines += [f"- **쉽게 말하면** {t['example'].strip()}"]
                if (t.get("interview_use") or "").strip():
                    lines += [f"- **면접에서는** \"{t['interview_use'].strip()}\""]
                lines.append("")

    if highlights:
        lines += ["## 자세히 볼 글", ""]
        for sid in highlights:
            a, item = by_id[sid], items[sid]
            lines += [f"### {md_text(a.title)}", "", tags(a, item), "", item["easy_summary"].strip(), ""]
            if item.get("why_it_matters"):
                lines += [f"> {item['why_it_matters'].strip()}", ""]
            if item.get("interview_points"):
                lines += ["**면접 포인트** (AI가 일반 개념으로 정리한 내용이라 원문 근거가 아니에요)", ""]
                for p in item["interview_points"]:
                    lines += [f"- **Q.** {p['question'].strip()}", f"  - {p['answer_hint'].strip()}"]
                lines.append("")
            lines += [f"[원문 보기]({a.link})", ""]

    if picks:
        lines += ["## 오늘의 이슈 헤드라인", "", "PT·토론 면접 주제가 될 만한 신문 기사예요.", ""]
        lines += [f"- [{md_text(head_by_id[h].title)}]({head_by_id[h].link}) `{head_by_id[h].source}`" for h in picks] + [""]

    rest = [a for a in listed if a.id not in highlights]
    if rest:
        lines += ["## 한눈에 보기", ""]
        for cat in gemini.CATEGORIES:
            group = [a for a in rest if items[a.id]["categories"][0] == cat]
            if not group:
                continue
            lines += [f"### {cat}", ""]
            for a in group:
                item = items[a.id]
                one = "원문 내용이 짧아 요약하지 않았어요" if item.get("insufficient") else item["one_line"].strip()
                lines.append(f"- [{md_text(a.title)}]({a.link}) — {md_text(one)} {tags(a, item)}")
            lines.append("")

    if failed:
        lines += ["---", "", f"- 원문과 맞는지 검사를 통과하지 못한 글 {len(failed)}개는 요약하지 않았어요."]
        lines += [f"  - [{md_text(by_id[sid].title)}]({by_id[sid].link})" for sid in failed] + [""]

    return "\n".join(lines), title, summary


def update_topics(date: str, debate: dict | None, highlights: list[str], articles: list[Article]) -> None:
    by_id = {a.id: a for a in articles}
    names = [f"토론: {md_text(debate['issue'])}"] if debate else []
    names += [md_text(by_id[sid].title) for sid in highlights]
    text = TOPICS_FILE.read_text(encoding="utf-8")
    marker = re.search(r"<!-- news-topics.*?-->\n\|[^\n]*\|\n\|[-| ]+\|\n", text)
    if not marker:
        print("::warning::TOPICS.md에서 표 위치를 찾지 못했어요", file=sys.stderr)
        return
    row = f"| {date} | {', '.join(names) or '(자세히 본 글 없음)'} |\n"
    TOPICS_FILE.write_text(text[:marker.end()] + row + text[marker.end():], encoding="utf-8")


def write_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for k, v in values.items():
            f.write(f"{k}={v.replace(chr(10), ' ')}\n")


# ---------- main ----------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="레포 파일 대신 이 경로에만 저장 (로컬 테스트용)")
    ap.add_argument("--skip-if-exists", action="store_true", help="오늘 레터가 이미 있으면 아무것도 하지 않음 (재시도 예약용)")
    args = ap.parse_args()

    today = datetime.now(KST).strftime("%Y-%m-%d")
    if args.skip_if_exists and (LETTER_DIR / f"{today}.md").exists():
        print(f"오늘({today}) 레터가 이미 있어서 건너뛰어요.", file=sys.stderr)
        write_output(created="false")
        return 0

    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("GEMINI_API_KEY가 없어요.", file=sys.stderr)
        return 1
    models = gemini.candidate_models(os.environ.get("GEMINI_MODEL"))

    now = datetime.now(KST)
    date = now.strftime("%Y-%m-%d")
    since, until = window(now)
    print(f"기간: {since.isoformat(timespec='minutes')} ~ {until.isoformat(timespec='minutes')}", file=sys.stderr)

    articles, headlines = collect(since, until)
    if not articles and not headlines:
        print("새 글이 없어서 레터를 만들지 않아요.", file=sys.stderr)
        write_output(created="false")
        return 0

    items, failed = summarize(articles, api_key, models) if articles else ({}, {})
    refill_geek_highlight(articles, items, api_key, models)
    highlights = pick_highlights(articles, items)

    picks, debate_picks = pick_headlines(headlines, api_key, models)
    head_by_id = {h.id: h for h in headlines}
    debate_article, debate = first_debate([head_by_id[d] for d in debate_picks], api_key, models)

    covered = covered_terms()
    bank_terms = pick_bank_terms(now, covered)
    exclude = set(covered) | {t["term"] for t in bank_terms}
    letter_terms = make_letter_terms(letter_text_for_terms(items, highlights, headlines, picks, debate),
                                     exclude, api_key, models)

    if not items and not picks:
        print("::error::레터에 넣을 글이 하나도 없어요.", file=sys.stderr)
        write_output(created="false", failed="true")
        return 1

    markdown, title, summary = render(now, articles, items, highlights, failed, headlines, picks, debate_article, debate,
                                      bank_terms, letter_terms)

    if args.out:
        Path(args.out).write_text(markdown, encoding="utf-8")
        print(f"저장: {args.out} ({summary}, 검사 실패 {len(failed)}개)", file=sys.stderr)
        return 0

    LETTER_DIR.mkdir(parents=True, exist_ok=True)
    (LETTER_DIR / f"{date}.md").write_text(markdown, encoding="utf-8")
    update_topics(date, debate, highlights, articles)
    write_output(created="true", date=date, title=title, body=summary, url=f"{APP_URL}#/letters/news/{date}")
    print(f"저장: public/letters/news/{date}.md ({summary}, 검사 실패 {len(failed)}개)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
