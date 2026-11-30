#!/usr/bin/env python3
"""
QazNews Spectrum — анализ.

1. Кластеризация статей в «истории» (одно событие = одна история):
   TF-IDF по заголовкам + косинусная близость, жадная кластеризация по времени, затем слияние близких кластеров.
2. Для каждой истории: распределение по группам (шкала независимости), достоверность, владельцы,
   кто сообщил первым и с каким опозданием писали остальные, почти одинаковые заголовки,
   слепое пятно по формуле (адаптация формулы Ground News).
3. Сводная аналитика по СМИ: доля главных историй, которые каждое СМИ осветило; как часто было первым.

Вход: data/articles.json  →  Выход: data/stories.json
"""
import hashlib
import re
import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from heapq import heappop, heappush
from pathlib import Path

from textutil import STOP, add_into, cosine, jaccard, normalize, stem, tfidf_vectors, tokens

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
# Шкала слева направо: государственные → лояльные → нейтральные (Tengrinews) → независимые.
GROUPS = ["gov", "loyal", "neutral", "independent"]

JOIN_T = 0.30        # статья присоединяется к истории, если близость к центроиду ≥ порога
MERGE_T = 0.36       # слияние двух историй
ENTITY_MERGE_T = 0.2 # слияние, если у историй одно и то же ключевое слово-сущность
WINDOW_H = 48        # статьи дальше 48 ч от истории не присоединяются
MIN_SOURCES = 3      # история попадает в ленту, если о ней написали ≥ 3 разных СМИ
DUP_T = 0.6          # «почти одинаковый заголовок» (Жаккар)

OWNERSHIP = {  # категории владельцев (аналог Ground News: Government, Corporation, Independent...)
    "gov": "Государство",
}

TOPIC_RULES = [
    ("Выборы", ["выбор", "маслихат", "избират", "кандидат", "агиткампан", "әділет", "партия", "осдп", "ауыл"]),
    ("Коррупция и суды", ["суд", "приговор", "арест", "задерж", "кнб", "коррупц", "хищен", "прокурат"]),
    ("Экономика", ["тенге", "доллар", "банк", "налог", "бюджет", "газ", "прибыл", "кредит", "депозит", "инвест", "экспорт", "байтерек", "производств"]),
    ("Погода", ["погод", "снег", "метел", "мороз", "штормов", "гололед", "непогод", "дожд"]),
    ("Спорт", ["кайрат", "кубок", "чемпион", "биатлон", "лыж", "бокс", "матч", "лиги", "футбол", "теннис"]),
    ("Происшествия", ["пожар", "дтп", "погиб", "умер", "избиен", "розыск", "экстрадир", "разбой", "полиц"]),
    ("Политика", ["токаев", "президент", "путин", "глава государства", "правительств", "министр", "аким"]),
    ("Общество", []),
]


def parse_ts(s):
    return datetime.fromisoformat(s) if s else None


def load_sources():
    from collector import load_config
    cfg = load_config()
    src = {s["id"]: s for s in cfg["sources"]}
    for s in src.values():
        s.setdefault("ownership", OWNERSHIP.get(s["group"], "Частное / не раскрыто"))
        if "RFE/RL" in s.get("owner", ""):
            s["ownership"] = "Иностранное гос. финансирование"
    return cfg["groups"], src


def guess_topic(text):
    t = " " + text.lower().replace("ё", "е")
    scores = Counter()
    for name, keys in TOPIC_RULES:
        for k in keys:
            scores[name] += len(re.findall(r"[\s«\"(]" + re.escape(k), t))
    best = scores.most_common(1)
    return best[0][0] if best and best[0][1] else "Общество"


def _cluster_candidates(vector, postings):
    """Без общего токена косинусная близость равна нулю."""
    candidates = set()
    for term in vector:
        candidates.update(postings.get(term, ()))
    return candidates


def cluster(articles):
    docs = [tokens(a["title"] + " " + (a.get("snippet") or "")[:200]) for a in articles]
    vecs = tfidf_vectors(docs)
    order = sorted(range(len(articles)), key=lambda i: articles[i]["published"] or "")
    clusters = []  # {"members": [...], "acc": {}, "cent": {}, "last": dt}
    postings = defaultdict(set)
    for i in order:
        vector = vecs[i]
        ts = parse_ts(articles[i]["published"])
        best, best_sim = None, 0.0
        # Порядок при равных оценках такой же, как при обходе всех кластеров.
        for idx in sorted(_cluster_candidates(vector, postings)):
            c = clusters[idx]
            if ts and c["last"] and abs((ts - c["last"]).total_seconds()) > WINDOW_H * 3600:
                continue
            sim = cosine(vector, c["cent"])
            if sim > best_sim:
                best, best_sim = idx, sim
        if best is not None and best_sim >= JOIN_T:
            c = clusters[best]
            c["members"].append(i)
            add_into(c["acc"], vector)
            c["cent"] = normalize(c["acc"])
            if ts and (not c["last"] or ts > c["last"]):
                c["last"] = ts
        else:
            best = len(clusters)
            clusters.append({"members": [i], "acc": dict(vector), "cent": dict(vector), "last": ts})
        for term in vector:
            postings[term].add(best)

    return _merge_clusters(clusters, postings), vecs, docs


def _merge_clusters(clusters, postings):
    """После слияния пересчитывает только пары с изменившимся центроидом."""
    queue = []
    versions = [0] * len(clusters)

    def offer(left, right):
        a, b = clusters[left], clusters[right]
        sim = cosine(a["cent"], b["cent"])
        if sim >= MERGE_T or (sim >= ENTITY_MERGE_T and shared_entity(a, b)):
            heappush(queue, (left, right, versions[left], versions[right]))

    for left, cluster in enumerate(clusters):
        for right in _cluster_candidates(cluster["cent"], postings):
            if right > left:
                offer(left, right)

    # Индексы не сдвигаются, поэтому первая подходящая пара та же, что при полном
    # переборе. Версии позволяют пропустить оценки, устаревшие после слияния.
    while queue:
        left, right, old_left, old_right = heappop(queue)
        if versions[left] != old_left or versions[right] != old_right:
            continue
        a, b = clusters[left], clusters[right]
        a["members"] += b["members"]
        add_into(a["acc"], b["acc"])
        a["cent"] = normalize(a["acc"])
        for term in b["cent"]:
            postings[term].remove(right)
            postings[term].add(left)
        clusters[right] = None
        versions[left] += 1
        versions[right] += 1

        for neighbor in _cluster_candidates(a["cent"], postings):
            if neighbor < left:
                offer(neighbor, left)
            elif neighbor > left:
                offer(left, neighbor)

    return [cluster for cluster in clusters if cluster is not None]


def top_term(c):
    """Самое «весомое» слово истории (обычно имя/название: «казатомпром», «бокаев»)."""
    return max(c["cent"].items(), key=lambda kv: kv[1])[0] if c["cent"] else None


GEO = ("област", "жамбыл", "алмат", "астан", "шымкент", "караганд", "актоб", "атырау", "мангист", "уральск", "павлодар",
       "костана", "туркестан", "кызылорд", "акмолин", "жетыс", "улытау", "восточн", "западн", "северн", "южн",
       "казахстанск", "район", "город", "столиц", "российск", "россии")


def shared_entity(a, b, k=4):
    """Есть ли у двух историй общее длинное ключевое слово среди k самых весомых (название компании, фамилия)."""
    ta = {t for t, _ in sorted(a["cent"].items(), key=lambda kv: -kv[1])[:k] if len(t) >= 7 and not t.startswith(GEO)}
    tb = {t for t, _ in sorted(b["cent"].items(), key=lambda kv: -kv[1])[:k] if len(t) >= 7 and not t.startswith(GEO)}
    return bool(ta & tb)


def percents(counts):
    total = sum(counts.values())
    if not total:
        return {g: 0 for g in counts}
    raw = {g: 100 * c / total for g, c in counts.items()}
    res = {g: int(v) for g, v in raw.items()}
    for g in sorted(raw, key=lambda g: raw[g] - res[g], reverse=True)[: 100 - sum(res.values())]:
        res[g] += 1
    return res


def eligible_groups(active, sources):
    """Группы, для которых слепое пятно имеет смысл: в выборке ≥ 2 активных СМИ группы,
    либо группа и состоит из одного СМИ, и оно активно (нейтральный Tengrinews).
    Значение — число активных СМИ группы."""
    configured = Counter(s["group"] for s in sources.values())
    return {g: len(ss) for g, ss in active.items() if len(ss) >= 2 or (len(ss) == 1 and configured[g] == 1)}


def blindspots_for(story, eligible):
    """Все слепые пятна истории — для каждой группы шкалы отдельно:
       • в истории ≥ 4 разных СМИ, доля источников с низкой достоверностью ≤ 35 %;
       • от группы G — не больше 1 источника и ≤ 10 % охвата; у группы из одного СМИ (Tengrinews) —
         ни одного, и только если об истории написали ≥ 6 СМИ;
       • группа G есть в выборке (eligible_groups), иначе это не пятно, а нехватка данных.
    Несколько групп могут одновременно почти не замечать историю — тогда пятен несколько."""
    if story["sources_count"] < 4:
        return []
    if story["factuality"].get("low", 0) / max(1, story["sources_count"]) > 0.35:
        return []
    out = []
    for g in GROUPS:
        if g not in eligible:
            continue
        single = eligible[g] == 1  # группа из одного СМИ: пропуск заметен только у крупной истории
        if single and story["sources_count"] < 6:
            continue
        if len(story["sources_by_group"][g]) <= (0 if single else 1) and story["percents"][g] <= 10:
            out.append(g)
    return out


def blindspot_for(story, active_groups):
    """Первое слепое пятно (совместимость со старым форматом данных)."""
    found = blindspots_for(story, active_groups if isinstance(active_groups, dict) else dict.fromkeys(active_groups, 2))
    return found[0] if found else None


WORD = re.compile(r"[A-Za-zА-Яа-яЁёӘәҒғҚқҢңӨөҰұҮүҺһІі-]{5,}")
NUMBER = re.compile(r"(?<![\w.,])\d[\d\s]{0,6}(?:[.,]\d+)?\s?(?:%|процент\w*|млрд|млн|трлн|тыс\.?|тысяч\w*|тенге|долл\w*|"
                    r"человек|граждан\w*|лет|год\w*|раз|км|тонн\w*|кг|га|случа\w+|дет\w+|погиб\w*|пострадав\w*)", re.I)


GENERIC = {stem(w) for w in """января февраля марта апреля мая июня июля августа сентября октября ноября декабря
понедельник вторник среда среду четверг пятница пятницу суббота субботу воскресенье сегодня вчера завтра часов минут
является являются перед нужно знать стало стали также заявил заявили сообщает сообщили отметил отметила рассказал
рассказала подробности фотографирования which будет будут после может могут которые который которая более менее
очень своих свою своей сейчас время теперь почему только передает передаёт корреспондент tengrinews""".split()}
YEAR = re.compile(r"^(19|20)\d\d\s?год", re.I)


def _norm_num(text):
    return re.sub(r"\s+", " ", text.replace("\u00a0", " ")).strip().lower()


def group_angles(members):
    """Без ИИ: чем подача каждой группы отличается от остальных.
    headline — заголовок, ближе всего к общему для группы; terms — слова, которые эта группа
    употребляет заметно чаще других; numbers — цифры, которые встречаются только в её публикациях."""
    by_group = defaultdict(list)
    for a in members:
        by_group[a["group"]].append(a)

    def text_of(a, size=1500):
        full = (a.get("fulltext") or {}).get("text") or a.get("snippet") or ""
        return a["title"] + " " + full[:size]

    words, nums, seen = {}, {}, {}
    for g, arts in by_group.items():
        counter, numbers = Counter(), {}
        for a in arts:
            found = set()
            for w in WORD.findall(text_of(a, 300)):  # слова — из заголовка и лида
                low = w.lower().replace("ё", "е").strip("-")
                if low not in STOP and len(low) >= 5 and stem(low) not in GENERIC:
                    found.add(stem(low))
                    seen.setdefault(stem(low), Counter())[w if not w.isupper() else w] += 1
            counter.update(found)  # в скольких публикациях группы встречается слово
            for n in NUMBER.findall(text_of(a)):
                if not YEAR.match(n.strip()):
                    numbers.setdefault(_norm_num(n), (n.strip(), a["id"]))
        words[g], nums[g] = counter, numbers
    total = Counter()
    for c in words.values():
        total.update(c)
    out = {}
    for g, arts in by_group.items():
        n_g, n_other = len(arts), max(1, len(members) - len(arts))
        title_toks = [set(tokens(a["title"])) for a in arts]
        best = max(range(len(arts)), key=lambda i: (sum(len(title_toks[i] & t) for t in title_toks), -i))
        scored = []
        for st, c in words[g].items():
            share_g = c / n_g
            share_o = (total[st] - c) / n_other
            if c >= max(1, (n_g + 2) // 3) and share_g >= 2 * share_o + 0.15 and (n_g > 1 or share_o == 0):
                scored.append((share_g - share_o, seen[st].most_common(1)[0][0]))
        other_nums = {k for h, ns in nums.items() if h != g for k in ns}
        only = [v for k, v in nums[g].items() if k not in other_nums][:4]
        first = min(arts, key=lambda a: a.get("published") or "")
        out[g] = {"headline": arts[best]["title"], "headline_source": arts[best]["source"],
                  "terms": [w for _, w in sorted(scored, reverse=True)[:5]],
                  "numbers": [{"text": t, "article": aid} for t, aid in only],
                  "first": {"source": first["source"], "published": first.get("published")},
                  "articles": len(arts)}
    return out


def build_story(members, sources, groups, active_groups, title=None):
    """Собирает метрики истории из списка статей (используется и после ИИ-проверки)."""
    members = sorted(members, key=lambda a: a["published"] or "")
    src_ids = {a["source_id"] for a in members}
    first_by_src = {}
    for a in members:
        first_by_src.setdefault(a["source_id"], a)
    counts = Counter(sources[s]["group"] for s in src_ids)
    counts = {g: counts.get(g, 0) for g in GROUPS}
    sbg = {g: sorted({sources[s]["name"] for s in src_ids if sources[s]["group"] == g}) for g in GROUPS}
    t0 = parse_ts(members[0]["published"])
    timeline = []
    for sid, a in sorted(first_by_src.items(), key=lambda kv: kv[1]["published"] or ""):
        ts = parse_ts(a["published"])
        timeline.append({"source": a["source"], "group": a["group"], "published": a["published"],
                         "lag_min": round((ts - t0).total_seconds() / 60) if ts and t0 else None})
    toks = {a["id"]: tokens(a["title"]) for a in members}
    dups = []
    for x in range(len(members)):
        for y in range(x + 1, len(members)):
            a, b = members[x], members[y]
            if a["source_id"] != b["source_id"] and jaccard(toks[a["id"]], toks[b["id"]]) >= DUP_T:
                dups.append([a["id"], b["id"]])
    pct = percents(counts)
    lead = max(GROUPS, key=lambda g: (pct[g], -GROUPS.index(g)))
    sid = hashlib.md5("|".join(sorted(a["id"] for a in members[:3])).encode()).hexdigest()[:10]
    story = {
        "id": sid,
        "title": title or members[0]["title"],
        "topic": guess_topic(" ".join(a["title"] for a in members)),
        "first_published": members[0]["published"],
        "updated": members[-1]["published"],
        "sources_count": len(src_ids),
        "articles_count": len(members),
        "counts": counts,
        "percents": pct,
        "lead": {"group": lead, "pct": pct[lead]},
        "sources_by_group": sbg,
        "factuality": dict(Counter(sources[s]["factuality"] for s in src_ids)),
        "ownership": dict(Counter(sources[s]["ownership"] for s in src_ids)),
        "timeline": timeline,
        "duplicates": dups,
        "articles": members,
        "ai": None,
    }
    story["angles"] = group_angles(members)
    eligible = active_groups if isinstance(active_groups, dict) else dict.fromkeys(active_groups, 2)
    story["blindspots"] = blindspots_for(story, eligible)
    story["blindspot"] = story["blindspots"][0] if story["blindspots"] else None
    story["notes"] = make_notes(story, groups)
    return story


def media_stats(stories, arts, sources, source_status):
    active = defaultdict(set)
    for a in arts:
        active[a["group"]].add(a["source_id"])
    top = stories[:30]
    src_stats = {}
    for sid, s in sources.items():
        covered = [st for st in top if any(a["source_id"] == sid for a in st["articles"])]
        lags = [t["lag_min"] for st in covered for t in st["timeline"] if t["source"] == s["name"] and t["lag_min"] is not None]
        src_stats[sid] = {
            "articles": sum(1 for a in arts if a["source_id"] == sid),
            "top_covered": len(covered), "top_total": len(top),
            "coverage_pct": round(100 * len(covered) / len(top)) if top else 0,
            "first_count": sum(1 for st in stories if st["timeline"] and st["timeline"][0]["source"] == s["name"]),
            "median_lag_min": round(statistics.median(lags)) if lags else None,
            "status": source_status.get(sid, {}),
        }
    group_cov = {}
    for g in GROUPS:
        missed = [st["id"] for st in top if st["counts"][g] == 0]
        group_cov[g] = {"active_outlets": len(active.get(g, ())), "missed": missed,
                        "covered_pct": round(100 * (len(top) - len(missed)) / len(top)) if top else 0}
    return src_stats, group_cov


def analyze(articles_doc, min_sources=MIN_SOURCES):
    groups, sources = load_sources()
    arts = [a for a in articles_doc["articles"] if a["source_id"] in sources]
    for a in arts:
        s = sources[a["source_id"]]
        a.update({"source": s["name"], "group": s["group"], "factuality": s["factuality"],
                  "ownership": s["ownership"], "domain": s["domain"]})
    clusters, vecs, _ = cluster(arts)
    active = defaultdict(set)
    for a in arts:
        active[a["group"]].add(a["source_id"])
    active_groups = eligible_groups(active, sources)

    stories = []
    for c in clusters:
        if len({arts[i]["source_id"] for i in c["members"]}) < min_sources:
            continue
        central = max(c["members"], key=lambda i: cosine(vecs[i], c["cent"]))  # самый «типичный» заголовок
        stories.append(build_story([arts[i] for i in c["members"]], sources, groups, active_groups, arts[central]["title"]))
    stories.sort(key=lambda s: (s["sources_count"], s["articles_count"], s["updated"] or ""), reverse=True)
    src_stats, group_cov = media_stats(stories, arts, sources, articles_doc.get("source_status", {}))
    return {
        "meta": {**articles_doc.get("meta", {}),
                 "analyzed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "articles": len(arts), "stories": len(stories),
                 "active_sources": sum(1 for v in src_stats.values() if v["articles"]),
                 "active_groups": sorted(active_groups),
                 "params": {"JOIN_T": JOIN_T, "MERGE_T": MERGE_T, "MIN_SOURCES": min_sources, "DUP_T": DUP_T}},
        "groups": groups,
        "sources": [{**{k: v for k, v in s.items() if k != "fetch"}, "stats": src_stats[sid]} for sid, s in sources.items()],
        "group_coverage": group_cov,
        "stories": stories,
        "briefing": None,
    }


def refresh_after_ai(result, articles_doc):
    """Пересчитывает истории после того, как ИИ отметил статьи «не по теме»."""
    groups, sources = load_sources()
    arts = [a for a in articles_doc["articles"] if a["source_id"] in sources]
    active = defaultdict(set)
    for a in arts:
        active[a["group"]].add(a["source_id"])
    active_groups = eligible_groups(active, sources)
    out = []
    for st in result["stories"]:
        ai = st.get("ai")
        if ai and ai.get("offtopic_ids"):
            keep = [a for a in st["articles"] if a["id"] not in set(ai["offtopic_ids"])]
            if len({a["source_id"] for a in keep}) < result["meta"]["params"]["MIN_SOURCES"]:
                continue
            new = build_story(keep, sources, groups, active_groups, st["title"])
            new["id"], new["ai"] = st["id"], ai
            st = new
        if ai:
            st["title"] = ai.get("headline") or st["title"]
            st["topic"] = ai.get("topic") or st["topic"]
        out.append(st)
    out.sort(key=lambda s: (s["sources_count"], s["articles_count"], s["updated"] or ""), reverse=True)
    result["stories"] = out
    result["meta"]["stories"] = len(out)
    src_stats, group_cov = media_stats(out, arts, sources, articles_doc.get("source_status", {}))
    for s in result["sources"]:
        s["stats"] = src_stats[s["id"]]
    result["group_coverage"] = group_cov
    return result


def fmt_lag(m):
    if m is None:
        return "—"
    if m < 60:
        return f"{m} мин"
    return f"{m // 60} ч {m % 60:02d} мин" if m % 60 else f"{m // 60} ч"


def make_notes(st, groups):
    notes = []
    tl = st["timeline"]
    if tl:
        notes.append(f"Первым сообщил {tl[0]['source']} ({groups[tl[0]['group']].lower()}).")
        for g in ("gov", "independent"):
            first_g = next((t for t in tl if t["group"] == g), None)
            if first_g and first_g is not tl[0] and first_g["lag_min"] and first_g["lag_min"] >= 60:
                notes.append(f"{groups[g]} СМИ подключились через {fmt_lag(first_g['lag_min'])}.")
    for g in ("gov", "independent"):
        if st["counts"][g] == 0:
            notes.append(f"{groups[g]} СМИ не освещали эту историю.")
    if st["duplicates"]:
        ids = {i for pair in st["duplicates"] for i in pair}
        notes.append(f"{len(ids)} материалов с почти одинаковыми заголовками — вероятен общий первоисточник (пресс-релиз).")
    return notes


def main():
    doc = json.loads((DATA / "articles.json").read_text(encoding="utf-8"))
    res = analyze(doc)
    (DATA / "stories.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    m = res["meta"]
    print(f"Статей: {m['articles']} · историй (≥{MIN_SOURCES} СМИ): {m['stories']} · активных СМИ: {m['active_sources']}")
    for s in res["stories"][:15]:
        bs = f"  [слепые пятна: {', '.join(res['groups'][g] for g in s['blindspots'])}]" if s["blindspots"] else ""
        print(f"  {s['sources_count']:>2} СМИ  {s['percents']}  {s['title'][:70]}{bs}")


if __name__ == "__main__":
    main()
