#!/usr/bin/env python3
"""
Полный цикл: сбор → анализ → ИИ-сравнение → сборка сайта.

  python3 run.py                       # свежие новости за 2 дня
  python3 run.py --window 7d           # за неделю
  python3 run.py --query "НДС" -w 30d  # одна тема за месяц
  python3 run.py --offline             # без сбора, по уже скачанному data/articles.json
  python3 run.py --no-ai               # без OpenRouter
"""
import argparse
import json
import sys
import time
import traceback
from pathlib import Path

import ai
import analyzer
import collector
import fulltext

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
WEB = ROOT / "web"


def pipeline(query=None, window="2d", offline=False, use_ai=True, ai_top=15, log=print, *, fetch_texts=False):
    snapshot = DATA / "articles.json"
    if offline:
        doc = json.loads(snapshot.read_text(encoding="utf-8-sig"))
        log(f"1/4 Офлайн: {len(doc['articles'])} статей из data/articles.json ({doc['meta'].get('collected_at')})")
        if fetch_texts:
            sources = {src["id"]: src for src in collector.load_config()["sources"]}
            restored = collector.restore_saved_texts(doc["articles"], DATA / "raw", sources)
            if restored:
                log(f"    Восстановлено текстов из локального архива: {restored}")
            collector.recover_publisher_links(doc["articles"], sources, log=log)
            fulltext.enrich_articles(doc["articles"], sources, log=log)
            collector.write_atomic(snapshot, json.dumps(doc, ensure_ascii=False, indent=1))
    else:
        log(f"1/4 Сбор: запрос={query or '—'}, окно={window}, публичные тексты")
        doc = collector.collect(query, window, log=log)
        if not doc["articles"]:
            if not snapshot.exists():
                raise RuntimeError("Ленты пусты, сохранённого набора статей нет")
            doc = json.loads(snapshot.read_text(encoding="utf-8-sig"))
            if (doc["meta"].get("query"), doc["meta"].get("window")) != (query, window):
                raise RuntimeError("Ленты пусты, сохранённый набор относится к другому запросу или периоду")
            log(f"    Ленты пусты. Использую сохранённые {len(doc['articles'])} статей")
        else:
            collector.save(doc)
            log(f"    собрано {len(doc['articles'])} статей за {doc['meta']['seconds']} с")
    log("2/4 Анализ: кластеризация и метрики")
    start = time.perf_counter()
    res = analyzer.analyze(doc, min_sources=2 if query else analyzer.MIN_SOURCES)
    log(f"    историй: {res['meta']['stories']} за {time.perf_counter() - start:.2f} с")
    session = None
    if use_ai:
        try:
            session = ai.Session()
        except (OSError, ValueError) as error:
            log(f"3/4 ИИ пропущен: {error}")
            res["meta"]["ai_status"] = f"ИИ пропущен: {error}"
    if session:
        log(f"3/4 ИИ-сравнение ({session.cfg['model']}), историй: {min(ai_top, len(res['stories']))}")
        if not session.cfg["key"]:
            log("    OPENROUTER_API_KEY отсутствует. Проверяю сохранённые ответы")
        ai.enrich(res, top=ai_top, log=log, session=session)
        res = analyzer.refresh_after_ai(res, doc)
        res["briefing"] = ai.briefing(res, log=log, session=session)
        res["meta"]["ai_model"] = session.cfg["model"]
        res["meta"]["ai_requests"] = session.calls
        res["meta"]["ai_cache_hits"] = session.hits
        res["meta"]["ai_stopped"] = session.stopped
        done = sum(1 for st in res["stories"] if st.get("ai"))
        res["meta"]["ai_stories"] = done
        if not session.cfg["key"]:
            res["meta"]["ai_status"] = "нет OPENROUTER_API_KEY в .env"
        elif session.stopped and not done:
            res["meta"]["ai_status"] = session.stopped
        log(f"    ИИ: сравнений готово — {done}, запросы — {session.calls}, ответы из кэша — {session.hits}"
            + (f". Остановка: {session.stopped}" if session.stopped else ""))
    elif not use_ai:
        log("3/4 ИИ пропущен (--no-ai)")
        res["meta"]["ai_status"] = "ИИ выключен (--no-ai)"
    collector.write_atomic(DATA / "stories.json", json.dumps(res, ensure_ascii=False, indent=1))
    build_static(res)
    log("4/4 Готово: data/stories.json, web/index.html")
    return res


def build_static(res):
    """web/index.html — тот же сайт с вшитыми данными: открывается без сервера (двойным кликом)."""
    tpl = (WEB / "app.html").read_text(encoding="utf-8")
    data = json.dumps(res, ensure_ascii=False).replace("</", "<\\/")
    collector.write_atomic(WEB / "index.html", tpl.replace("window.__DATA__ = null;", f"window.__DATA__ = {data};", 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", "-q")
    ap.add_argument("--window", "-w", default="2d")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--fetch-texts", action="store_true", help="в режиме --offline дополнить сохранённые статьи по прямым ссылкам")
    ap.add_argument("--no-ai", action="store_true")
    ap.add_argument("--ai-top", type=int, default=15)
    args = ap.parse_args()
    if args.ai_top < 0:
        ap.error("--ai-top должен быть 0 или больше")
    if args.fetch_texts and not args.offline:
        ap.error("--fetch-texts используется вместе с --offline")
    if not collector.window_to_delta(args.window):
        ap.error("--window: укажите положительное число часов или дней, например 12h или 2d")
    try:
        pipeline(args.query, args.window, args.offline, not args.no_ai, args.ai_top,
                 log=lambda line: print(line, flush=True), fetch_texts=args.fetch_texts)
    except KeyboardInterrupt:
        print("Обновление остановлено", file=sys.stderr)
        return 130
    except Exception as error:
        print(f"Сборка остановилась: {error}", file=sys.stderr, flush=True)
        try:
            collector.write_atomic(DATA / "run_error.log", traceback.format_exc())
            print(f"Подробности: {DATA / 'run_error.log'}", file=sys.stderr)
        except OSError:
            traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
