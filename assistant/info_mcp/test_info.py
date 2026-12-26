"""Parsing of dictionary, papers and rates, without the network."""
import json
import urllib.error

import info_mcp as i

NOUN = """== See ({{Sprache|Deutsch}}) ==
=== {{Wortart|Substantiv|Deutsch}}, {{m}} ===

{{Deutsch Substantiv Übersicht
|Genus=m
|Nominativ Plural=Seen
}}

*{{en}}: [1] {{Ü|en|lake}}
=== {{Wortart|Substantiv|Deutsch}}, {{f}} ===

{{Deutsch Substantiv Übersicht
|Genus=f
}}

*{{en}}: [1] {{Ü|en|sea}}
"""


def test_word_with_two_genders(monkeypatch):
    monkeypatch.setattr(i, "_get", lambda *a, **q: {"parse": {"wikitext": NOUN}})
    got = i.german_word("der See")["entries"]
    assert [(e["article"], e["english"]) for e in got] == [("der", ["lake"]), ("die", ["sea"])] and got[0]["plural"] == "Seen"


def test_unknown_word_and_dead_service(monkeypatch):
    monkeypatch.setattr(i, "_get", lambda *a, **q: {"error": {}})
    assert "spelling" in i.german_word("xyz")["error"]

    def down(*a, **q):
        raise urllib.error.URLError("x")
    monkeypatch.setattr(i, "_get", down)
    monkeypatch.setattr(i, "_raw", down)
    assert not i.german_word("Haus")["ok"] and not i.papers("x")["ok"] and not i.currency(1, "EUR")["ok"]


def test_papers_fall_back_when_arxiv_is_down(monkeypatch):
    def down(*a, **q):
        raise TimeoutError
    monkeypatch.setattr(i, "_raw", down)
    work = {"title": "T", "publication_date": "2026-01-01", "authorships": [], "id": "x", "primary_location": None, "abstract_inverted_index": {"b": [1], "a": [0]}}
    monkeypatch.setattr(i, "_get", lambda *a, **q: json.loads(json.dumps({"results": [work]})))
    got = i.papers("small language models")
    assert got["source"] == "OpenAlex" and got["papers"][0]["abstract"] == "a b" and got["papers"][0]["link"] == "x"


def test_currency(monkeypatch):
    monkeypatch.setattr(i, "_get", lambda *a, **q: {"rates": {"INR": 100.0}, "date": "2026-12-24"})
    assert i.currency(11904, "eur")["result"] == "11,904.00 EUR = 1,190,400.00 INR" and "three-letter" in i.currency(1, "euros")["error"]
