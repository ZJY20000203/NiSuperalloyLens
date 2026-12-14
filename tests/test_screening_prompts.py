"""Regression checks for screening prompts, rule prefilter and exports."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from src.screening.classify import llm, prompts
from src.screening.classify.base import ClassificationError, Verdict
from src.screening.classify.prefilter import prefilter

RECORD = {"paper_id": "doi:10.1/x", "title": "Creep of CMSX-4 at 1100 C",
          "journal": "Acta", "year": "2020", "abstract": "We measured {title} creep life of CMSX-4."}

ANSWER = json.dumps({"reason": "SC superalloy creep tests.", "material": "ni_superalloy",
                     "alloy_form": "single_crystal", "alloys": "CMSX-4", "main_topic": "creep",
                     "study_type": "experimental", "doc_kind": "research",
                     "evidence": "creep life", "tier": "include"})


class _Resp:
    status_code = 200

    def __init__(self, content, finish="stop"):
        self._body = {"choices": [{"message": {"content": content}, "finish_reason": finish}]}

    def json(self):
        return self._body


class _Session:
    def __init__(self, content, finish="stop"):
        self.content, self.finish, self.payloads = content, finish, []

    def post(self, url, headers, json, timeout):
        self.payloads.append(json)
        return _Resp(self.content, self.finish)


def _classifier(session):
    return llm.LLMClassifier(api_key="k", model="m", base_url="https://h/v1", session=session, retries=1)


class PromptTests(TestCase):
    def test_three_versions_share_placeholders(self):
        self.assertEqual(set(prompts.PROMPTS), {"ni-screen-lite", "ni-screen-std", "ni-screen-full"})
        for rubric in prompts.PROMPTS.values():
            for field in ("{title}", "{journal}", "{year}", "{abstract}"):
                self.assertEqual(rubric.count(field), 1)
        self.assertIn(prompts.EXAMPLES, prompts.PROMPTS["ni-screen-full"])
        self.assertNotIn(prompts.EXAMPLES, prompts.PROMPTS["ni-screen-std"])

    def test_prompt_substitutes_once_and_keeps_full_abstract(self):
        self.assertIn("A" * 20000, llm.build_prompt({**RECORD, "abstract": "A" * 20000}))
        self.assertIn("We measured {title} creep", llm.build_prompt(RECORD))


class ClassifierTests(TestCase):
    def test_payload_verdict_and_facets(self):
        session = _Session(ANSWER)
        verdict = _classifier(session).classify(RECORD)
        payload = session.payloads[0]
        self.assertEqual((payload["max_tokens"], payload["temperature"]), (6000, 0.0))
        self.assertEqual(verdict.label, "relevant")
        self.assertEqual(verdict.facets["alloys"], "CMSX-4")
        self.assertIn("[evidence: creep life]", verdict.reason)

    def test_lite_answer_without_facets(self):
        verdict = _classifier(_Session(json.dumps({"reason": "r", "tier": "gray"}))).classify(RECORD)
        self.assertEqual((verdict.label, verdict.facets), ("gray", None))

    def test_invalid_or_truncated_answers_fail(self):
        for session in (_Session(ANSWER, finish="length"), _Session('{"reason": "r", "tier": "maybe"}'),
                        _Session("not json")):
            with self.assertRaises(ClassificationError):
                _classifier(session).classify(RECORD)

    def test_identity_tracks_prompt_and_settings(self):
        ident = llm.LLMClassifier.identity_for("m", "https://h/v1")
        self.assertEqual(ident["prompt_version"], prompts.PROMPT_VERSION)
        self.assertEqual(ident["rubric"], prompts.RUBRIC)
        self.assertEqual(ident["max_tokens"], 6000)
        self.assertEqual(llm.LLMClassifier(api_key="sk-secret-xyz", model="m", base_url="https://h/v1",
                                           session=_Session(ANSWER)).cache_identity(), ident)

    def test_prefilter_excludes_without_model_call(self):
        session = _Session(ANSWER)
        verdict = _classifier(session).classify({**RECORD, "title": "RETRACTED ARTICLE: Creep of IN718"})
        self.assertEqual(verdict.label, "irrelevant")
        self.assertTrue(verdict.method.startswith("rule:"))
        self.assertEqual(session.payloads, [])


class PrefilterTests(TestCase):
    def test_signals(self):
        for title in ("RETRACTED ARTICLE: Creep of IN718", "Erratum to: Creep", "Correction to: Creep",
                      "Retraction Note: Creep", "Editorial", "Preface", "Expression of Concern: X"):
            self.assertIsNotNone(prefilter({"title": title}), title)
        for title in ("Correction of segregation in single crystals",
                      "Creep of retracted dislocation networks", "Effect of Re on creep"):
            self.assertIsNone(prefilter({"title": title}), title)
        self.assertIsNotNone(prefilter({"title": "X", "doc_type": "review"}))
        self.assertIsNotNone(prefilter({"title": "X", "abstract": "This article has been retracted at the request"}))


class VerdictTests(TestCase):
    def test_facets_must_be_dict(self):
        with self.assertRaises(ValueError):
            Verdict("gray", "r", "m", facets=["x"])


class ExportAndCompareTests(TestCase):
    def test_selected_order_priority_and_compare(self):
        from src.screening import runner
        from src.screening.compare import evaluate, load_results

        class Fake(llm.LLMClassifier):
            model = "fake"

            def __init__(self):
                pass

            def cache_identity(self):
                return {"name": "fake", "v": 1}

            def cache_input(self, record):
                return {"t": record["title"]}

            def classify(self, record):
                label = {"a": "gray", "b": "relevant", "c": "irrelevant"}[record["title"]]
                return Verdict(label, "r", "fake", facets={"k": record["title"]})

        with TemporaryDirectory() as tmp:
            corpus = Path(tmp) / "corpus.jsonl"
            corpus.write_text("".join(json.dumps({"paper_id": f"doi:10.1/{t}", "title": t, "abstract": "x"}) + "\n"
                                      for t in "abc"), encoding="utf-8")
            root = Path(tmp) / "screens"
            with mock.patch("src.screening.runner.Progress"):
                summary = runner.run_corpus_screen("p", Fake(), workers=1, corpus=corpus, root=root,
                                                   paper_ids={"doi:10.1/a", "doi:10.1/b", "doi:10.1/c"})
            self.assertTrue(summary["complete"])
            rows = [json.loads(x) for x in (root / "p" / "selected.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["title"] for r in rows], ["b", "a"])
            self.assertEqual([r["download_priority"] for r in rows], [1, 2])
            self.assertEqual(rows[0]["facets"], {"k": "b"})

            gold = {f"doi:10.1/{t}": {"useful": True, "gold_tier": "gray" if t == "a" else None, "note": ""}
                    for t in "abc"}
            metrics = evaluate(gold, load_results(root / "p"))
            self.assertEqual(metrics["false_excl"], "1/3=33.3%")
            self.assertEqual(metrics["tier_agree"], "1/1=100.0%")
