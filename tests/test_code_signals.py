"""The bounded Python patch scanner (pure, not connected to ingestion)."""

import random

import pytest
from app.services.deep import code_signals as cs
from app.services.deep.code_signals import (
    MAX_ADDED_CHARS,
    MAX_ADDED_LINES,
    MAX_COMMIT_CHARS,
    MAX_COMMIT_FILES,
    MAX_COMMIT_LINES,
    MAX_LINE_CHARS,
    STATUS_BUDGET,
    STATUS_EXTRACTED,
    STATUS_FAILED,
    STATUS_INCOMPLETE,
    STATUS_NO_PATCH,
    STATUS_OVERSIZED,
    FileSignals,
    PatchedFile,
    Scan,
    eligible,
    extract,
    extract_commit,
    tokenize,
)


def codes(source: str) -> set[str]:
    return Scan(source.split("\n")).codes


def patch(*lines: str) -> str:
    return "@@ -1 +1 @@ def context():\n" + "\n".join(f"+{line}" for line in lines)


# ---------------------------------------------------------------------- codes


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import torch", {"i:torch"}),
        ("import torch.nn as nn, numpy as np", {"i:torch", "i:numpy"}),
        ("from torch.utils import data", {"i:torch"}),
        ("from sklearn.svm import (\n    SVC,\n    SVR\n)", {"i:sklearn.svm"}),
        ("from sklearn import metrics", {"i:sklearn.metrics"}),
        ("from sklearn.svm import SVC, \\\n    SVR", {"i:sklearn.svm"}),
        # A bracket whose end is not in the patch hides no later import.
        ("from os import (\n    path,\nimport torch", {"i:torch"}),
        ("import requests", set()),
        ("from . import torch", set()),
        ("class Net(nn.Module):", {"cls_module"}),
        ("class FocalLoss(nn.Module):", {"cls_loss"}),
        ("class Images(\n    Dataset\n):", {"cls_dataset"}),
        ("class Page(View):", set()),
        ("class Module(PClass):", set()),
        ("class Dataset:", set()),
        ("x = nn.Linear(3, 4)", {"layer"}),
        ("x = nn.Conv2d(3, 4, 1)", {"layer"}),
        ("x = nn.functional(3)", set()),
        ("x = layers.Conv2D(8, 3)", {"layer"}),
        ("from keras.layers import Dense as D\nD(3)", {"i:keras", "layer"}),
        ("m = Sequential([])", {"sequential"}),
        ("    def forward(self, x):", {"def_forward"}),
        ("def backprop_step(x):", {"def_backward"}),
        ("self.weights[i] -= self.lr * grad", {"weight_update"}),
        ("b -= learning_rate * db", {"weight_update"}),
        ("weights -= step", set()),
        ("balance = weights - lr", set()),
        ("loss.backward()", {"backward"}),
        ("optimizer.step()", {"opt_step"}),
        ("scaler.step(optimizer)", {"opt_step"}),
        ("env.step(action)", set()),
        ("with tf.GradientTape() as tape:", {"autograd"}),
        ("g = jax.grad(f)", {"autograd"}),
        ("model.fit(x, y)", {"fit"}),
        ("LogisticRegression(C=2).fit(x, y)", {"fit"}),
        ("models[name].fit(x)", {"fit"}),
        ("scaler.fit(x)", {"fit_prep"}),
        ("le.fit(y)", {"fit_prep"}),
        ("StandardScaler().fit(x)", {"fit_prep", "sk_prep"}),
        ("window.fitness(x)", set()),
        ("trainer = SFTTrainer(model=m)", {"trainer"}),
        ("trainer.train()", {"train_call"}),
        ("model.train(data=cfg)", {"train_call"}),
        ("model.train(\n    data=cfg\n)", {"train_call"}),
        ("model.train()", set()),
        ("agent.learn(100)", {"learn_call"}),
        ("GridSearchCV(m, grid)", {"search_cv"}),
        ("cross_val_score(m, x, y)", {"metric_call"}),
        ("metrics.f1_score(y, p)", {"metric_call"}),
        (
            "print(auc(y, p))\nfrom sklearn.metrics import roc_auc_score as auc",
            {"i:sklearn.metrics", "metric_call"},
        ),
        (
            "from sklearn.metrics.pairwise import cosine_similarity as cs\ncs(a, b)",
            {"i:sklearn.metrics"},
        ),
        ("model.evaluate(x)", {"evaluate_call"}),
        ("async def run_validation(m):", {"def_eval"}),
        ("def evaluate_model(m):", {"def_eval"}),
        ("def evaluated(m):", set()),
        ("correct += 1", {"score_calc"}),
        ("val_loss = 0", {"score_calc"}),
        ("acc = (pred == labels).float().mean()", {"score_calc"}),
        ("acc = (pred == y).mean()", {"score_calc"}),
        ("DataLoader(ds)", {"dataloader"}),
        ("StratifiedKFold(5)", {"split"}),
        ("ds = tf.data.Dataset", {"tf_data"}),
        ("CountVectorizer()", {"vectorizer"}),
        ("load_dataset('x').map(f)", {"load_dataset", "map_call"}),
        ("AutoModel.from_pretrained('x')", {"from_pretrained"}),
        (
            "from transformers import pipeline as p\np('ner')",
            {"i:transformers", "hf_pipeline"},
        ),
        ("pipeline('ner')", set()),
        ("spacy.load('en')", {"pretrained_obj"}),
        ("torch.jit.load(f)", {"load_weights"}),
        ("json.load(f)", set()),
        ("with torch.no_grad():", {"no_grad"}),
        ("model.predict_proba(x)", {"predict"}),
    ],
)
def test_codes_of_a_construct(source, expected):
    assert codes(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "# loss.backward()",
        "x = 'loss.backward()'",
        'x = "it\'s loss.backward()"',
        "x = 'don\\'t loss.backward()'",
        '"""\nloss.backward()\nimport torch\n"""',
        "'''loss.backward()'''",
        'x = f"{1}" "loss.backward()',
    ],
)
def test_strings_and_comments_are_not_code(source):
    assert codes(source) == set()


def test_code_after_a_string_is_read():
    assert codes('"""doc\nmore""" ; loss.backward()') == {"backward"}
    assert codes('s = """a""" + """b"""\nloss.backward()') == {"backward"}


def test_only_added_lines_are_read():
    text = "@@ -1 +1 @@ a.backward()\n import torch\n-a.fit(x)\n+a.predict(x)"
    assert extract(text, 1) == FileSignals(STATUS_EXTRACTED, ("predict",))


# -------------------------------------------------------------------- privacy


def test_no_source_text_can_become_a_code():
    marker = "Zx9Secret"
    source = [
        f"import {marker}, torch.{marker} as {marker}2",
        f"from sklearn import {marker}",
        f"from sklearn.{marker} import {marker}",
        f"class {marker}Loss(nn.Module, {marker}):",
        f"{marker}Trainer({marker}).fit('{marker}')  # {marker}",
        f"def test_{marker}(): correct += {marker}",
    ]
    found = extract(patch(*source), len(source))
    assert found.status == STATUS_EXTRACTED and found.codes
    assert marker.lower() not in repr(found).lower()
    assert set(found.codes) <= cs.CODES


def test_random_text_gives_only_listed_codes_and_never_fails():
    words = [
        *"import from class def as ( ) [ ] . , : = == -= += \\ ' \" # \n \t".split(" "),
        "é",
        "名",
        "0x1f",
        *("nn sklearn torch fit backward Module data tf lr weights y".split()),
        '"""',
        "'''",
        "\x00",
        "\u2028",
        "",
    ]
    rng = random.Random(5)
    for _ in range(400):
        text = "".join(rng.choice(words) + rng.choice(["", " "]) for _ in range(120))
        found = extract(patch(*text.split("\n")))
        assert found.status == STATUS_EXTRACTED
        assert set(found.codes) <= cs.CODES


# --------------------------------------------------------- limits and failures


def test_patches_that_cannot_be_read():
    assert extract(None, 5) == FileSignals(STATUS_NO_PATCH)
    assert extract(patch("import torch"), 2) == FileSignals(STATUS_INCOMPLETE)
    assert extract("@@ -1 +0,0 @@\n-x", 0) == FileSignals(STATUS_EXTRACTED)
    within = ["import torch"] * MAX_ADDED_LINES
    assert extract(patch(*within)).status == STATUS_EXTRACTED
    assert extract(patch(*within, "x")) == FileSignals(STATUS_OVERSIZED)
    wide = ["x" * 1024] * (MAX_ADDED_CHARS // 1024)
    assert extract(patch(*wide)).status == STATUS_EXTRACTED
    assert extract(patch(*wide, "x")) == FileSignals(STATUS_OVERSIZED)
    context = "\n " + "x" * cs.MAX_PATCH_CHARS
    assert extract(patch("x") + context) == FileSignals(STATUS_OVERSIZED)


def test_a_line_over_the_limit_is_blank():
    call = "loss.backward()"
    longest = call + " " * (MAX_LINE_CHARS - len(call))
    assert codes(longest) == {"backward"}
    assert codes(longest + " ") == set()


def test_a_docstring_may_start_or_end_in_a_line_over_the_limit():
    wide = "x" * MAX_LINE_CHARS
    assert codes(f'"""doc\n{wide} """\nloss.backward()') == {"backward"}
    assert codes(f'{wide} """doc\nloss.backward()') == set()
    assert codes(f'"""doc\n{wide}\nloss.backward()') == set()


def test_commit_limits_and_skipped_files():
    one = PatchedFile("a/b.py", patch("import torch"), 1)
    files = [one._replace(path=f"m{n}.py") for n in range(MAX_COMMIT_FILES + 1)]
    found = extract_commit([one._replace(path="notes.md"), *files])
    assert "notes.md" not in found
    assert [s.status for s in found.values()] == [STATUS_EXTRACTED] * (
        MAX_COMMIT_FILES
    ) + [STATUS_BUDGET]

    big = patch(*["x = 1"] * MAX_ADDED_LINES)
    fit = MAX_COMMIT_LINES // (MAX_ADDED_LINES + 1)
    found = extract_commit(
        PatchedFile(f"m{n}.py", big, MAX_ADDED_LINES) for n in range(fit + 1)
    )
    assert [s.status for s in found.values()].count(STATUS_EXTRACTED) == fit
    assert found[f"m{fit}.py"].status == STATUS_BUDGET

    # Few lines, but long ones.
    wide = patch(*["x" * MAX_LINE_CHARS] * 100)
    fit = MAX_COMMIT_CHARS // len(wide)
    found = extract_commit(PatchedFile(f"m{n}.py", wide, 100) for n in range(fit + 1))
    assert [s.status for s in found.values()].count(STATUS_EXTRACTED) == fit


def test_a_failing_file_does_not_stop_the_others(monkeypatch, caplog):
    real = cs.extract

    def failing(text, additions):
        if "secret" in text:
            raise ValueError(text)
        return real(text, additions)

    monkeypatch.setattr(cs, "extract", failing)
    found = extract_commit(
        [
            PatchedFile("a.py", patch("secret"), 1),
            PatchedFile("b.py", patch("import torch"), 1),
        ]
    )
    assert found == {
        "a.py": FileSignals(STATUS_FAILED),
        "b.py": FileSignals(STATUS_EXTRACTED, ("i:torch",)),
    }
    assert not caplog.records


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("train.py", True),
        ("src/Model.PY", True),
        ("latest/contest.py", True),
        ("notebook.ipynb", False),
        ("tests/train.py", False),
        ("src/test_train.py", False),
        ("src/train_test.py", False),
        ("conftest.py", False),
        ("venv/lib/x.py", False),
        ("a/node_modules/x.py", False),
    ],
)
def test_eligible(path, expected):
    assert eligible(path) is expected


# --------------------------------------------------------------- bounded work


def fill(text: str) -> list[str]:
    """As much of a repeated text as one file may hold."""
    line = (text * MAX_LINE_CHARS)[:MAX_LINE_CHARS]
    long = [line] * (MAX_ADDED_CHARS // MAX_LINE_CHARS)
    width = MAX_ADDED_CHARS // MAX_ADDED_LINES
    many = [line[:width]] * MAX_ADDED_LINES
    return long if len(text) % 2 else many


def long_lines(text: str) -> list[str]:
    return [(text * MAX_LINE_CHARS)[:MAX_LINE_CHARS]] * (
        MAX_ADDED_CHARS // MAX_LINE_CHARS
    )


HOSTILE = {
    "spaces": fill(" ") + [""] * 1000,
    "tabs": ["\t" * 40] * MAX_ADDED_LINES,
    "blank lines": [""] * MAX_ADDED_LINES,
    "one word": fill("a"),
    "underscores": fill("_"),
    "short words": fill("a "),
    "opening brackets": fill("("),
    "closing brackets": fill(")"),
    "calls": fill("a("),
    "nested fits": fill("fit("),
    "fits on brackets": fill(").fit("),
    "chained fits": fill("x().fit(a "),
    "trains without argument": [".train("] * MAX_ADDED_LINES,
    "trains, then blank lines": [".train(", *[""] * 60] * 24,
    "dots": fill("."),
    "dotted names": fill("a."),
    "updates": fill("-="),
    "updates by a long chain": fill("a.a.-="),
    "updates of a long chain": fill("a-=lr."),
    # The costliest texts found by a search over 65,640 of them.
    "learning rates": long_lines("-=lr"),
    "learning rates first": long_lines("lr-="),
    "comparisons": fill("==y))."),
    "escapes": fill("'\\"),
    "backslashes": fill("\\"),
    "single quotes": fill("'"),
    "triple quotes": fill('"""'),
    "unclosed triple quotes": ['"""a'] * MAX_ADDED_LINES,
    "comments": fill("#"),
    "unclosed imports": ["from x import (a,"] * MAX_ADDED_LINES,
    "one unclosed import": ["from x import (", *fill("a,")[1:]],
    "imports": ["import a, b, c, d as e"] * MAX_ADDED_LINES,
    "import commas": ["import " + "," * 36] * MAX_ADDED_LINES,
    "unclosed classes": ["class A(B,"] * MAX_ADDED_LINES,
    "evaluation names": ["def " + "_eval" * 7 + "("] * MAX_ADDED_LINES,
    "wide text": fill("é名"),
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_operations_grow_linearly_with_hostile_input(name):
    """Counted, not timed, so the result is the same on every machine."""
    lines = HOSTILE[name]
    assert extract(patch(*lines)).status == STATUS_EXTRACTED
    counts = [Scan(lines[: len(lines) * n // 4]).operations for n in (1, 2, 4)]
    fixed = Scan([]).operations
    first, half, full = (count - fixed for count in counts)
    assert half <= 2.1 * first + 2 * cs.WINDOW
    assert full <= 2.1 * half + 2 * cs.WINDOW
    # Each token costs at most a fixed number of looks at others.
    tokens = len(tokenize(lines).text)
    assert full <= (2 + 7 + 2 * cs.WINDOW) * tokens


def test_the_token_pattern_never_gives_back_what_it_consumed():
    """A plain ``*`` or ``+`` in it could backtrack."""
    pattern = cs.TOKEN_RE.pattern.replace("\\#", "").replace("[-+*/]=", "")
    for i, char in enumerate(pattern):
        if char in "*+" and pattern[i - 1] not in "*+?":
            assert pattern[i + 1] == "+", pattern[i - 8 : i + 2]
    longest = "a" * MAX_LINE_CHARS
    assert tokenize([longest]).text == ["_", "\n"]
