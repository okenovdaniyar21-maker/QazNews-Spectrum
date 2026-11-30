"""ИИ-сравнение по шкале групп: формат ответа, ссылки на публикации, устойчивость к бесплатным моделям."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ai  # noqa: E402
import analyzer  # noqa: E402


def answer(content):
    return {"model": "free/model:free", "choices": [{"finish_reason": "stop", "message": {"content": content}}]}


def article(n, group, source, title, text=""):
    out = {"id": f"a{n}", "group": group, "source": source, "title": title, "url": f"https://ex.kz/{n}",
           "published": f"2026-11-27T1{n}:00:00+00:00"}
    if text:
        out["fulltext"] = {"status": "available", "text": text}
    return out


STORY = {"title": "Арест топ-менеджеров", "articles": [
    article(1, "loyal", "Zakon.kz", "Двух топ-менеджеров арестовали", "Суд арестовал двоих на два месяца. " * 30),
    article(2, "gov", "Kazinform", "КНБ сообщил об аресте сотрудников", "Комитет нацбезопасности сообщил. " * 30),
    article(3, "independent", "Власть", "Аресты в нацкомпании: что известно", "Сотрудник уволился в 2024 году. " * 30),
    article(4, "neutral", "Tengrinews", "КНБ подтвердил задержание", "По данным КНБ, задержаны двое. " * 30),
    article(5, "loyal", "NUR.KZ", "Двух топ-менеджеров арестовали", "Суд арестовал двоих на два месяца. " * 30),
]}

GOOD = {
    "headline": "Суд арестовал двух топ-менеджеров нацкомпании",
    "summary": ["Двое арестованы на два месяца [1][2]", "Ссылка на несуществующую публикацию [9]"],
    "views": {
        "gov": {"framing": "Официальное сообщение КНБ [2]", "details": ["Цитируется КНБ [2]"], "tone": "Официальный"},
        "loyal": {"framing": "Пересказ решения суда [1][5]", "details": [], "tone": "нейтральный"},
        "neutral": {"framing": "Подтверждение со ссылкой на КНБ [4]", "details": ["задержаны двое [4]"], "tone": "нейтральный"},
        "independent": {"framing": "Контекст увольнений [3]", "details": ["уволился в 2024 году [3]"], "tone": "критический"},
    },
    "common_ground": ["Арест на два месяца [1][2][4]"],
    "differences": ["Независимые добавляют контекст увольнений [3]"],
    "missing": [{"group": "gov", "what": "контекст увольнений"}, "independent: срок ареста"],
}


class PromptTests(unittest.TestCase):
    def test_prompt_follows_scale_and_balances_groups(self):
        articles, prompt = ai.build_prompt(STORY)
        order = [prompt.index(f"== {g} ") for g in ai.GROUP_RU]
        self.assertEqual(order, sorted(order), "группы идут по шкале: гос → лоял → нейтр → незав")
        self.assertNotIn("telegram", prompt.lower())
        self.assertEqual([a["group"] for a in articles], ["gov", "loyal", "loyal", "neutral", "independent"])
        self.assertEqual(prompt.count("Текст:"), 4, "перепечатка (NUR.KZ = Zakon.kz) передаётся только заголовком")
        for n, a in enumerate(articles, 1):
            self.assertIn(f"[{n}] {a['source']}", prompt)

    def test_result_keeps_only_real_groups_and_references(self):
        articles, _ = ai.build_prompt(STORY)
        data = ai._normalize_result(json.loads(json.dumps(GOOD)), ai.SCHEMA)
        self.assertTrue(ai._validate(data, ai.SCHEMA))
        out = ai._story_result(data, {"model": "m"}, articles)
        self.assertEqual(set(out["views"]), {"gov", "loyal", "neutral", "independent"})
        self.assertEqual(out["views"]["gov"]["tone"], "официальный")
        self.assertEqual(out["views"]["independent"]["emphasis"], ["уволился в 2024 году [3]"])
        self.assertEqual(out["summary"][1], "Ссылка на несуществующую публикацию")
        self.assertEqual(out["refs"], [a["id"] for a in articles])
        self.assertEqual(out["missing"], [{"group": "gov", "what": "контекст увольнений"},
                                          {"group": "independent", "what": "срок ареста"}])

    def test_old_string_views_still_accepted(self):
        old = {"headline": "H", "summary": ["S"], "views": {"gov": "Строкой", "loyal": ""}, "differences": []}
        data = ai._normalize_result(old, ai.SCHEMA)
        self.assertTrue(ai._validate(data, ai.SCHEMA))
        self.assertEqual(data["views"]["gov"]["framing"], "Строкой")


class FreeModelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (patch.object(ai, "CACHE", Path(tmp.name) / "c.sqlite3"), patch.object(ai.time, "sleep"),
                  patch.object(ai, "_next_request", 0.0), patch.object(ai, "_cooldown_until", 0.0)):
            p.start()
            self.addCleanup(p.stop)
        self.cfg = {"key": "k", "model": "free/model:free", "fallback": "openrouter/free", "limit": 5}

    def test_plain_attempt_when_json_modes_unsupported(self):
        import urllib.error
        unsupported = urllib.error.HTTPError(ai.API, 404, "no endpoints", {}, None)
        with patch.object(ai, "_post", side_effect=[unsupported, unsupported, answer(json.dumps(GOOD))]) as post:
            story = json.loads(json.dumps(STORY))
            ai.enrich({"stories": [story]}, session=ai.Session(self.cfg), log=Mock())
        third = post.call_args_list[2].args[0]
        self.assertNotIn("response_format", third)
        self.assertNotIn("provider", third)
        self.assertEqual(story["ai"]["headline"], GOOD["headline"])

    def test_slow_model_moves_to_next_attempt(self):
        with patch.object(ai, "_post", side_effect=[TimeoutError(), answer(json.dumps(GOOD))]) as post:
            story = json.loads(json.dumps(STORY))
            session = ai.Session(self.cfg)
            ai.enrich({"stories": [story]}, session=session, log=Mock())
        self.assertEqual(post.call_count, 2)
        self.assertIsNone(session.stopped)
        self.assertIn("ai", story)


class LatestComparisonTests(FreeModelTests):
    def test_comparison_survives_new_articles_between_model_runs(self):
        story = json.loads(json.dumps(STORY))
        with patch.object(ai, "_post", return_value=answer(json.dumps(GOOD))):
            ai.enrich({"stories": [story]}, session=ai.Session(self.cfg), log=Mock())
        self.assertNotIn("stale", story["ai"])
        # через 5 минут: в истории новая публикация, запросов к модели нет (бюджет 0)
        grown = json.loads(json.dumps(STORY))
        grown["articles"].append(article(6, "gov", "Хабар", "Новое сообщение", "Свежий текст. " * 20))
        other = {"title": "Другое событие", "articles": [article(9, "gov", "Kazinform", "Погода", "Снег.")]}
        with patch.object(ai, "_post") as post:
            ai.enrich({"stories": [grown, other]}, session=ai.Session({**self.cfg, "limit": 0}), log=Mock())
            post.assert_not_called()
        self.assertTrue(grown["ai"]["stale"])
        self.assertEqual(grown["ai"]["new_articles"], 1)
        self.assertEqual(grown["ai"]["headline"], GOOD["headline"])
        self.assertNotIn("ai", other, "чужое сравнение не подставляется в другую историю")

    def test_answers_cached_before_upgrade_are_reused(self):
        import sqlite3
        story = json.loads(json.dumps(STORY))
        with patch.object(ai, "_post", return_value=answer(json.dumps(GOOD))):
            ai.enrich({"stories": [story]}, session=ai.Session(self.cfg), log=Mock())
        with sqlite3.connect(ai.CACHE) as db:  # как до обновления: таблицы latest ещё не было
            db.execute("DROP TABLE latest")
        grown = json.loads(json.dumps(STORY))
        grown["articles"].append(article(7, "loyal", "КТК", "Ещё одна заметка", "Текст. " * 20))
        ai.enrich({"stories": [grown]}, session=ai.Session({**self.cfg, "limit": 0}), log=Mock())
        self.assertTrue(grown.get("ai", {}).get("stale"), "ответ из основной таблицы кэша найден по refs")


class RawArchiveTests(unittest.TestCase):
    def test_raw_snapshots_are_capped(self):
        import collector
        with tempfile.TemporaryDirectory() as tmp, patch.object(collector, "DATA", Path(tmp)):
            raw = Path(tmp) / "raw"
            raw.mkdir()
            for i in range(30):
                (raw / f"articles-20261128-{i:06d}.json").write_text("{}", encoding="utf-8")
            (raw / "keep-me.txt").write_text("x", encoding="utf-8")
            collector.save({"articles": [], "meta": {}})
            snaps = sorted(raw.glob("articles-*.json"))
            self.assertEqual(len(snaps), collector.RAW_KEEP)
            self.assertNotIn("articles-20261128-000000.json", [p.name for p in snaps])
            self.assertTrue((raw / "keep-me.txt").exists())


class BlindspotTests(unittest.TestCase):
    def story(self, by_group, low=0):
        names = {g: [f"{g}{i}" for i in range(n)] for g, n in by_group.items()}
        total = sum(by_group.values())
        percents = {g: round(100 * n / total) for g, n in by_group.items()}
        return {"sources_count": total, "factuality": {"low": low}, "sources_by_group": names, "percents": percents}

    def test_several_groups_can_miss_one_story(self):
        eligible = {"gov": 6, "loyal": 11, "neutral": 1, "independent": 6}
        st = self.story({"gov": 0, "loyal": 9, "neutral": 0, "independent": 1})  # 1 из 10 = 10 %
        self.assertEqual(analyzer.blindspots_for(st, eligible), ["gov", "neutral", "independent"])
        st = self.story({"gov": 3, "loyal": 3, "neutral": 1, "independent": 0})
        self.assertEqual(analyzer.blindspots_for(st, eligible), ["independent"])

    def test_single_outlet_group_only_on_big_stories(self):
        eligible = {"gov": 6, "loyal": 11, "neutral": 1, "independent": 6}
        small = self.story({"gov": 2, "loyal": 2, "neutral": 0, "independent": 1})
        self.assertNotIn("neutral", analyzer.blindspots_for(small, eligible))
        self.assertIn("neutral", analyzer.blindspots_for(self.story({"gov": 3, "loyal": 2, "neutral": 0, "independent": 1}), eligible))

    def test_no_blindspot_for_absent_or_unreliable(self):
        st = self.story({"gov": 0, "loyal": 5, "neutral": 0, "independent": 0})
        self.assertEqual(analyzer.blindspots_for(st, {"loyal": 11}), [])
        self.assertEqual(analyzer.blindspots_for(self.story({"gov": 0, "loyal": 5, "neutral": 0, "independent": 1}, low=3),
                                                 {"gov": 6, "loyal": 11, "independent": 6}), [])


class AngleTests(unittest.TestCase):
    def test_numbers_only_in_one_group(self):
        members = [
            article(1, "loyal", "Zakon.kz", "Суд арестовал топ-менеджеров", "Ущерб составил 42 млн тенге."),
            article(2, "gov", "Kazinform", "КНБ сообщил об аресте", "Арестованы два сотрудника."),
            article(3, "independent", "Власть", "Аресты в нацкомпании", "В деле фигурируют 12 человек."),
        ]
        angles = analyzer.group_angles(members)
        self.assertEqual([n["text"] for n in angles["loyal"]["numbers"]], ["42 млн"])
        self.assertEqual([n["text"] for n in angles["independent"]["numbers"]], ["12 человек"])
        self.assertEqual(angles["gov"]["numbers"], [])
        self.assertEqual(set(angles), {"loyal", "gov", "independent"})


if __name__ == "__main__":
    unittest.main()
