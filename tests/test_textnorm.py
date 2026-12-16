"""Tests for lwds.textnorm."""
from __future__ import annotations

import re
import time

import pytest

from lwds import textnorm


def test_fold_strips_accents_and_case():
    assert textnorm.fold("Ação ÑANDÚ Straße Ørsted") == "acao nandu strasse orsted"


def test_prepare_collapses_whitespace():
    assert textnorm.prepare("Rental\n\n  AGREEMENT\t2004") == "rental agreement 2004"


@pytest.mark.parametrize("noisy", [
    "inspection", "1nspect1on", "|nspecti0n", "insp ection", "insp- ection", "lnspcction",
    "inspectlon", "5nspection",
])
def test_fuzzy_matches_ocr_variants(noisy):
    pattern = re.compile(textnorm.fuzzy("Inspection"))
    if noisy.startswith("5"):
        assert not pattern.search(noisy)
    else:
        assert pattern.search(noisy)


@pytest.mark.parametrize("word,noisy", [("summary", "surnrnary"), ("model", "rnoclel"),
                                        ("clause", "dause"), ("value", "va1ve")])
def test_fuzzy_multi_letter_confusions(word, noisy):
    assert re.search(textnorm.fuzzy(word), noisy)


def test_fuzzy_short_words_stay_exact():
    assert textnorm.fuzzy("lot") == "lot"
    assert not re.search(textnorm.fuzzy("lot"), "1ot")


def test_fuzzy_has_no_unbounded_quantifiers():
    source = textnorm.fuzzy("documentation")
    assert "*" not in source and "+" not in source and "{" not in source


def test_compile_terms_labels_and_finditer():
    terms = textnorm.compile_terms(["Rental Agreement", "invoice"], fuzzy=False)
    text = textnorm.prepare("The RENTAL agreement and the Invoice; rental_agreement.doc")
    labels = [label for label, _ in terms.finditer(text)]
    assert labels == ["Rental Agreement", "invoice", "Rental Agreement"]
    assert terms.labels_in(text) == ["Rental Agreement", "invoice"]


def test_compile_terms_fuzzy_and_raw_regex():
    terms = textnorm.compile_terms(["re:acme\\s?ltd", "inventory"], fuzzy=True)
    text = textnorm.prepare("ACME Ltd sent the 1nvent0ry")
    assert terms.labels_in(text) == ["inventory", "re:acme\\s?ltd"]


def test_compile_terms_errors():
    with pytest.raises(ValueError):
        textnorm.compile_terms(["", "  "])
    with pytest.raises(ValueError):
        textnorm.compile_terms(["re:(unclosed"])
    with pytest.raises(ValueError):
        textnorm.term_regex("   ")


def test_snippet_cuts_and_marks():
    text = "a" * 50 + " target " + "b" * 50
    match = re.search("target", text)
    out = textnorm.snippet(text, match, width=10)
    assert out.startswith("...") and out.endswith("...") and "target" in out
    assert textnorm.snippet("x target", (2, 8), width=10) == "x target"


def test_any_match_and_split_terms():
    terms = textnorm.compile_terms(["alpha"])
    assert textnorm.any_match(None, "anything")
    assert textnorm.any_match(terms, "an alpha")
    assert not textnorm.any_match(terms, "beta")
    assert textnorm.split_terms(["a, b", "re:x,y", "c"]) == ["a", "b", "re:x,y", "c"]


def test_fuzzy_is_linear_on_adversarial_text():
    terms = textnorm.compile_terms(["illicitly illegal", "millimetre"], fuzzy=True)
    noise = ("il1| " * 50 + "- ") * 5000  # about 1 MB of confusable characters
    start = time.monotonic()
    list(terms.finditer(noise))
    assert time.monotonic() - start < 5.0


def test_terms_that_share_a_prefix_are_both_found():
    terms = textnorm.compile_terms(["contract", "contract renewal"])
    text = textnorm.prepare("The contract renewal was signed, another contract later")
    assert terms.labels_in(text) == ["contract", "contract renewal"]
    found = [(label, m.start()) for label, m in terms.finditer(text)]
    assert found == [("contract", 4), ("contract renewal", 4), ("contract", 41)]


def test_terms_without_singles_use_the_alternation():
    import re
    terms = textnorm.Terms(regex=re.compile("(?P<t0>ab)"), labels=("ab",))
    assert terms.labels_in("xx ab ab") == ["ab"]


def test_fold_fast_path_and_marks_outside_latin():
    assert textnorm.fold("PLAIN Ascii") == "plain ascii"
    assert textnorm.fold("\u05e9\u05c1\u05b8") == "\u05e9"  # Hebrew points are combining marks
    assert textnorm.fold("\ufb01le") == "file"


def test_prepared_windows_keep_each_match_once():
    text = " ".join(f"w{i} lease" for i in range(3000))
    terms = textnorm.compile_terms(["lease", "w2999 lease"])
    found = [label for prepared, core in textnorm.prepared_windows(text, 1000, 50)
             for label, m in terms.finditer(prepared) if core < 0 or m.start() < core]
    assert found.count("lease") == 3000 and found.count("w2999 lease") == 1
    assert list(textnorm.prepared_windows("Short Text")) == [("short text", -1)]
    hard = list(textnorm.prepared_windows("x" * 5000, 1000, 10))  # no whitespace: hard cuts
    assert sum(core if core >= 0 else len(p) for p, core in hard) == 5000


def test_utf8_stdio_reconfigures_real_streams(monkeypatch):
    import io
    import sys
    out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    inp = io.TextIOWrapper(io.BytesIO(b"caf\xc3\xa9\n"), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", inp)
    textnorm.utf8_stdio()
    sys.stdout.write("\u0142 \ud83d\n")
    sys.stdout.flush()
    assert out.buffer.getvalue() == "\u0142 \\ud83d\n".encode("utf-8")
    assert sys.stdin.readline() == "caf\u00e9\n"
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    textnorm.utf8_stdio()  # StringIO has no reconfigure: left alone


def test_fold_strips_astral_combining_marks():
    assert textnorm.fold("A\U0001F600\U0001D167b") == "a\U0001F600b"
