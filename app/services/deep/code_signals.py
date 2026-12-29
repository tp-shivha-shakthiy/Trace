"""Which machine-learning constructs the added lines of a Python patch use.

Input: the text of one file's patch, as GitHub's commit detail sends it.
Output: codes from the fixed list ``CODES`` ("backward", "i:torch"), never a
name, string or line of the source. Nothing here stores, logs or raises
anything that contains patch text.

A code says what the lines appear to use. It does not say that the code ran,
works, or is original.

**Bounded work.** A regular expression over a whole patch can take seconds on
hostile text and cannot be interrupted, so none is used on more than one line.
Each line is split once into tokens by a pattern that never gives back what it
has consumed; one pass over the tokens then looks at no more than ``WINDOW``
neighbours of a token. ``Scan.operations`` counts those visits and looks, and
the tests check that it grows linearly. The limits below cap the input. Neither
bounds the time, which depends on the machine, and running this in a thread does
not free the interpreter lock.

``signal_store`` runs this during deep sync, when code signals are enabled.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import NamedTuple

# Stored with the codes later: raise it when the same patch may give others.
EXTRACTOR_VERSION = 1

MAX_ADDED_LINES = 1_500
MAX_ADDED_CHARS = 64 * 1024
# Longer lines are data or minified code, and are read as blank.
MAX_LINE_CHARS = 500
MAX_PATCH_CHARS = 1024 * 1024
MAX_COMMIT_FILES = 100
MAX_COMMIT_LINES = 20_000
MAX_COMMIT_CHARS = 1024 * 1024
# Tokens looked at before or after one, at most.
WINDOW = 64
# Longer names match no rule, and are not compared.
MAX_NAME_CHARS = 64

STATUS_EXTRACTED = "extracted"
STATUS_NO_PATCH = "no_patch"
STATUS_INCOMPLETE = "incomplete_patch"
STATUS_OVERSIZED = "oversized"
STATUS_BUDGET = "budget_skipped"
STATUS_FAILED = "failed"

SKIPPED_DIRS = frozenset(
    ".venv .ipynb_checkpoints env node_modules site-packages test tests third_party "
    "vendor venv".split()
)

# ------------------------------------------------------------------- vocabulary

LIBRARIES = frozenset(
    "catboost datasets deepface diffusers easyocr evaluate face_recognition fastai "
    "fastembed faster_whisper flax imblearn insightface jax joblib keras lightgbm "
    "lightning llama_cpp mediapipe mlx mlx_whisper numpy onnxruntime openvino optax "
    "paddle paddleocr peft pickle pytorch_lightning sb3_contrib sentence_transformers "
    "sklearn spacy stable_baselines3 statsmodels tensorflow tf_keras tflite_runtime "
    "timm torch torch_geometric torchaudio torchmetrics torchvision transformers trl "
    "ultralytics unsloth vllm whisper whisperx xgboost".split()
)
# scikit-learn's modules say what it is used for. Only these: the imported name
# itself is source text.
SKLEARN_MODULES = frozenset(
    "base calibration cluster compose covariance cross_decomposition datasets "
    "decomposition discriminant_analysis dummy ensemble feature_extraction "
    "feature_selection gaussian_process impute inspection isotonic kernel_ridge "
    "linear_model manifold metrics mixture model_selection multiclass multioutput "
    "naive_bayes neighbors neural_network pipeline preprocessing random_projection "
    "semi_supervised svm tree utils".split()
)
IMPORT_CODES = {name: f"i:{name}" for name in LIBRARIES}
SKLEARN_CODES = {name: f"i:sklearn.{name}" for name in SKLEARN_MODULES}


def _each(code: str, names: str) -> dict[str, str]:
    return dict.fromkeys(names.split(), code)


# name( -> code, whatever stands before the name.
CALLS = {
    **_each("metric_call", "cross_val_score cross_validate evaluate_policy"),
    **_each("layer", "GCNConv GATConv SAGEConv"),
    **_each("sequential", "Sequential"),
    **_each("autograd", "GradientTape value_and_grad"),
    **_each("search_cv", "GridSearchCV RandomizedSearchCV"),
    **_each("dataloader", "DataLoader"),
    **_each("split", "train_test_split TimeSeriesSplit random_split"),
    **_each(
        "sk_prep",
        "StandardScaler MinMaxScaler RobustScaler LabelEncoder OneHotEncoder "
        "OrdinalEncoder SimpleImputer ColumnTransformer SMOTE KNNImputer "
        "PolynomialFeatures",
    ),
    **_each("vectorizer", "TfidfVectorizer CountVectorizer HashingVectorizer"),
    **_each(
        "tf_data",
        "ImageDataGenerator image_dataset_from_directory to_categorical "
        "pad_sequences RandomHorizontalFlip RandomCrop RandomResizedCrop "
        "RandomRotation",
    ),
    **_each("load_dataset", "load_dataset"),
    **_each("ort_session", "InferenceSession compile_model"),
    **_each("yolo", "YOLO"),
    **_each(
        "pretrained_obj",
        "SentenceTransformer CrossEncoder TextEmbedding WhisperModel FaceAnalysis "
        "PaddleOCR Llama",
    ),
    **_each("load_weights", "load_model"),
    **_each("no_grad", "no_grad inference_mode"),
}
# .name( -> code.
METHODS = {
    **_each("backward", "backward"),
    **_each("learn_call", "learn"),
    **_each("evaluate_call", "evaluate"),
    **_each("val_call", "val"),
    **_each("map_call", "map"),
    **_each("from_pretrained", "from_pretrained"),
    **_each("generate", "generate"),
    **_each("transcribe", "transcribe"),
    **_each("load_weights", "load_state_dict"),
    **_each("predict", "predict predict_proba"),
    **_each("encode", "encode"),
}
# owner.name( -> code.
QUALIFIED = {
    ("jax", "grad"): "autograd",
    ("scaler", "step"): "opt_step",
    ("trainer", "train"): "train_call",
    ("easyocr", "Reader"): "pretrained_obj",
    ("spacy", "load"): "pretrained_obj",
    ("whisper", "load_model"): "pretrained_obj",
    ("joblib", "load"): "load_weights",
    ("pickle", "load"): "load_weights",
    ("torch", "load"): "load_weights",
    ("jit", "load"): "load_weights",
}
# Calls of an imported name: where it comes from -> code.
METRIC_MODULES = ("sklearn.metrics", "torchmetrics")
KERAS_LAYERS = ("tensorflow.keras.layers", "keras.layers", "keras.src.layers")
HF_PIPELINES = frozenset({"transformers.pipeline", "diffusers.DiffusionPipeline"})

NN_LAYERS = frozenset(
    "Linear Embedding Parameter MultiheadAttention LayerNorm Dense".split()
)
NN_LAYER_PREFIXES = ("Conv", "LSTM", "GRU", "RNN", "Transformer", "BatchNorm")
KERAS_LAYER_NAMES = frozenset("Dense LSTM GRU Embedding Flatten".split())
MODULE_BASES = frozenset(
    "Module LightningModule PreTrainedModel Model MessagePassing Layer "
    "BaseFeaturesExtractor".split()
)
DATASET_BASES = frozenset(
    "Dataset IterableDataset LightningDataModule TensorDataset ImageFolder "
    "InMemoryDataset".split()
)
METRIC_SUFFIXES = ("_score", "_error", "_matrix", "_report")
PREPARATION_NAMES = frozenset({"le", "sc", "ohe"})
PREPARATION_PARTS = (
    "scal encod vector tokeniz imput pca tfidf umap reducer transformer preproc "
    "selector binariz"
).split()
RATE_NAMES = ("lr", "learning_rate", "alpha", "eta")
SCORE_NAMES = frozenset(
    "correct ncorrect _correct n_correct total_correct num_correct val_loss "
    "test_loss".split()
)
SCORE_PREFIXES = ("val_acc", "test_acc")
LABEL_NAMES = frozenset("label labels target targets".split())
REDUCTIONS = ("sum", "float", "mean")
EVALUATION_NAME_RE = re.compile(
    r"(?:\w*_)?(?:evaluate|validate|eval|validation|test)"
    r"(?:_(?:model|epoch|step|one_epoch|policy|loop|agent)\w*)?"
)

CODES = frozenset(
    {
        *IMPORT_CODES.values(),
        *SKLEARN_CODES.values(),
        *CALLS.values(),
        *METHODS.values(),
        *QUALIFIED.values(),
        "cls_dataset",
        "cls_loss",
        "cls_module",
        "def_backward",
        "def_eval",
        "def_forward",
        "fit",
        "fit_prep",
        "hf_pipeline",
        "score_calc",
        "trainer",
        "weight_update",
    }
)

# --------------------------------------------------------------------- tokens

# Every repetition is possessive: what it consumed is never tried again.
TOKEN_RE = re.compile(
    r"(?P<space>\s++)"
    r"|[^\W\d]\w*+|\d\w*+"
    r'|(?P<triple>"""|\'\'\')'
    r"|(?P<skip>\#.*+|\"(?:[^\"\\]|\\.)*+\"?+|'(?:[^'\\]|\\.)*+'?+)"
    r"|[-+*/]=|==|."
)
TRIPLES = ('"""', "'''")
NEWLINE = "\n"
STRING = '""'


class Tokens(NamedTuple):
    text: list[str]
    # Whether white space (or a line's start) comes before the token.
    spaced: list[bool]


def tokenize(lines: Iterable[str]) -> Tokens:
    """Names, numbers and operators; strings become ``""``, comments vanish.

    A triple-quoted string may continue over lines. An unclosed ordinary
    string ends with its line.
    """
    text: list[str] = []
    spaced: list[bool] = []
    quote: str | None = None
    for line in lines:
        position = 0
        gap = True
        end = len(line)
        if end > MAX_LINE_CHARS:
            # Blank, except that a triple-quoted string may start or end in it.
            if quote is not None:
                quote = None if line.count(quote) % 2 else quote
            else:
                quote = next((q for q in TRIPLES if line.count(q) % 2), None)
            end = 0
        while position < end:
            if quote is not None:
                closed = line.find(quote, position)
                if closed < 0:
                    break
                position = closed + 3
                quote = None
                continue
            for match in TOKEN_RE.finditer(line, position):
                kind = match.lastgroup
                if kind == "space":
                    gap = True
                    continue
                if kind is None:
                    token = match.group()
                    if len(token) > MAX_NAME_CHARS:
                        token = "_"
                elif match.group()[0] == "#":
                    continue
                else:
                    token = STRING
                text.append(token)
                spaced.append(gap)
                gap = False
                if kind == "triple":
                    quote = match.group()
                    position = match.end()
                    break
            else:
                break
        text.append(NEWLINE)
        spaced.append(True)
    return Tokens(text, spaced)


# ----------------------------------------------------------------------- scan


class Scan:
    """One pass over a patch's tokens. ``codes`` is the result."""

    def __init__(self, lines: Iterable[str]) -> None:
        tokens = tokenize(lines)
        # Blank tokens on both sides, so that looking around needs no checks.
        pad = [NEWLINE] * (WINDOW + 1)
        self.text = [*pad, *tokens.text, *pad]
        self.spaced = [*[True] * len(pad), *tokens.spaced, *[True] * len(pad)]
        self.codes: set[str] = set()
        # Tokens visited plus neighbours looked at.
        self.operations = 0
        # Local names that hold a metric, a layer or a pipeline.
        self.metrics: set[str] = set()
        self.layers: set[str] = set()
        self.pipelines: set[str] = set()
        self._imports()
        self._constructs()

    # ---- imports: first, since a call may stand above its import in a patch

    def _imports(self) -> None:
        text = self.text
        self.operations += len(text)
        # "import", "from" (its module), "names" or None: where a statement is.
        state: str | None = None
        module: list[str] = []
        item: list[str] = []
        found: list[tuple[str, str]] = []
        bracket = False
        first = True
        for token in text:
            if state is None:
                if first and token in ("import", "from"):
                    state = token
                    module, item, found, bracket = [], [], [], False
                first = token == NEWLINE
                continue
            if state == "from":
                if token == "import":
                    state = "names"
                elif token == NEWLINE:
                    state, first = None, True
                else:
                    module.append(token)
                continue
            if bracket and (token == "(" or first and token in ("import", "from")):
                # The bracket's end is not in the patch: it imports nothing.
                state = None if token == "(" else token
                module, item, found, bracket = [], [], [], False
                first = False
                continue
            first = token == NEWLINE
            if token == "(" and state == "names" and not item and not found:
                bracket = True
            elif token == "," or token == ")" or token == NEWLINE:
                if token == NEWLINE and bracket:
                    continue
                if item:
                    found.append(self._imported(state, module, item))
                item = []
                if token != ",":
                    for local, origin in found:
                        self._import(local, origin)
                    state = None
            elif token != "\\":
                item.append(token)

    @staticmethod
    def _imported(state: str, module: list[str], item: list[str]) -> tuple[str, str]:
        """(local name, dotted origin) of one imported item."""
        alias = item[-1] if len(item) > 2 and item[-2] == "as" else None
        name = "".join(item[:-2] if alias else item)
        if state == "names":
            return alias or name, f"{''.join(module)}.{name}"
        return alias or name.partition(".")[0], name

    def _import(self, local: str, origin: str) -> None:
        library, _, rest = origin.partition(".")
        code = IMPORT_CODES.get(library)
        if library == "sklearn":
            code = SKLEARN_CODES.get(rest.partition(".")[0], code)
        if code is None:
            return
        self.codes.add(code)
        if origin.startswith(METRIC_MODULES) and "pairwise" not in origin:
            self.metrics.add(local)
        if origin.startswith(KERAS_LAYERS):
            self.layers.add(local)
        if origin in HF_PIPELINES:
            self.pipelines.add(local)

    # ---- everything else

    def _constructs(self) -> None:
        text = self.text
        # The class whose bases are being read: its name, else None.
        bases_of: str | None = None
        bases_from = 0
        for i in range(WINDOW + 1, len(text) - WINDOW - 1):
            token = text[i]
            self.operations += 1
            if bases_of is not None and i > bases_from:
                if token == ")":
                    bases_of = None
                elif token in MODULE_BASES:
                    name = bases_of.lower()
                    loss = "loss" in name or "criterion" in name
                    self.codes.add("cls_loss" if loss else "cls_module")
                elif token in DATASET_BASES:
                    self.codes.add("cls_dataset")
            if token == "(":
                self._call(i)
            elif token == "def":
                self._definition(i)
            elif token == "class":
                if text[i - 1] == NEWLINE and text[i + 2] == "(" and bases_of is None:
                    bases_of, bases_from = text[i + 1], i + 2
            elif token == "-=":
                self._weight_update(i)
            elif token in ("=", "==", "+="):
                self._score(i)
            elif token == "data":
                if (text[i - 2], text[i - 1], text[i + 1]) == ("tf", ".", "."):
                    self.codes.add("tf_data")

    def _call(self, i: int) -> None:
        """The brackets at ``i`` may call the name before them."""
        self.operations += 4
        text, codes = self.text, self.codes
        name = text[i - 1]
        if not (name[0].isalpha() or name[0] == "_"):
            return
        method = text[i - 2] == "."
        owner = text[i - 3] if method else ""
        for code in (
            CALLS.get(name),
            METHODS.get(name) if method else None,
            QUALIFIED.get((owner, name)),
        ):
            if code is not None:
                codes.add(code)
        if name in self.metrics or owner in self.metrics:
            codes.add("metric_call")
        elif owner == "metrics" and name.endswith(METRIC_SUFFIXES):
            codes.add("metric_call")
        if (
            name in self.layers
            or (
                owner == "nn"
                and (name in NN_LAYERS or name.startswith(NN_LAYER_PREFIXES))
            )
            or (
                owner in ("layers", "L")
                and (name in KERAS_LAYER_NAMES or name.startswith("Conv"))
            )
        ):
            codes.add("layer")
        if name in self.pipelines:
            codes.add("hf_pipeline")
        if name.endswith("KFold"):
            codes.add("split")
        elif name.endswith("Trainer"):
            codes.add("trainer")
        if not method:
            return
        if name == "step" and "opt" in owner:
            codes.add("opt_step")
        elif name in ("fit", "fit_predict"):
            receiver = self._receiver(i - 3)
            if receiver is not None:
                codes.add("fit_prep" if _prepares(receiver) else "fit")
        elif name == "train" and self._has_argument(i):
            codes.add("train_call")

    def _receiver(self, i: int) -> str | None:
        """What ``.fit(`` is called on: ``x`` in ``x.fit(`` and ``x(...).fit(``."""
        text = self.text
        last = text[i]
        if last == ")":
            for j in range(i - 1, i - WINDOW, -1):
                self.operations += 1
                if text[j] == "(":
                    if _is_word(text[j - 1]):
                        return text[j - 1]
                    break
                if text[j] in (")", NEWLINE):
                    break
            return last
        return last if last == "]" or _is_word(last) else None

    def _has_argument(self, i: int) -> bool:
        for j in range(i + 1, i + WINDOW):
            self.operations += 1
            if self.text[j] != NEWLINE:
                return self.text[j] != ")"
        return False

    def _definition(self, i: int) -> None:
        self.operations += 3
        text = self.text
        if text[i + 2] != "(" or not (
            text[i - 1] == NEWLINE or (text[i - 1] == "async" and text[i - 2] == "\n")
        ):
            return
        name = text[i + 1]
        if text[i - 1] == NEWLINE:
            if name == "forward":
                self.codes.add("def_forward")
            elif name == "backward" or name.startswith(("backprop", "back_prop")):
                self.codes.add("def_backward")
        if EVALUATION_NAME_RE.fullmatch(name):
            self.codes.add("def_eval")

    def _weight_update(self, i: int) -> None:
        """``weights -= lr * ...`` and its usual spellings."""
        text = self.text
        for j in range(i + 1, i + WINDOW):
            self.operations += 1
            token = text[j]
            if j > i + 1 and self.spaced[j] or not (token == "." or _is_word(token)):
                return
            if token.endswith(RATE_NAMES):
                break
        for j in range(i - 1, i - WINDOW, -1):
            self.operations += 1
            token = text[j]
            if token == NEWLINE:
                return
            if "weight" in token or "bias" in token or token[0] in "Wb":
                self.codes.add("weight_update")
                return
            if self.spaced[j]:
                return

    def _score(self, i: int) -> None:
        """``correct += ...``, ``val_loss = ...`` and ``(p == y).mean()``."""
        self.operations += 6
        text = self.text
        name = text[i - 1]
        if name in SCORE_NAMES or name.startswith(SCORE_PREFIXES):
            self.codes.add("score_calc")
        if text[i] != "==":
            return
        name, j = text[i + 1], i + 2
        if name not in LABEL_NAMES and name[0] != "y":
            return
        for _ in range(2):
            j += text[j] == ")"
        if text[j] == "." and text[j + 1].startswith(REDUCTIONS):
            self.codes.add("score_calc")


def _is_word(token: str) -> bool:
    return token[0].isalnum() or token[0] == "_"


def _prepares(receiver: str) -> bool:
    name = receiver.lower()
    return name in PREPARATION_NAMES or any(p in name for p in PREPARATION_PARTS)


# -------------------------------------------------------------- files, commits


class PatchedFile(NamedTuple):
    path: str
    # None: GitHub sent no patch.
    patch: str | None
    additions: int | None


@dataclass(frozen=True)
class FileSignals:
    status: str
    codes: tuple[str, ...] = ()


def eligible(path: str) -> bool:
    """A Python file that is neither a test nor someone else's code."""
    *directories, name = path.lower().split("/")
    stem = name.removesuffix(".py")
    return (
        name.endswith(".py")
        and not SKIPPED_DIRS.intersection(directories)
        and stem != "conftest"
        and not stem.startswith("test_")
        and not stem.endswith("_test")
    )


def added_lines(patch: str) -> list[str]:
    return [line[1:].rstrip("\r") for line in patch.split("\n") if line[:1] == "+"]


def extract(patch: str | None, additions: int | None = None) -> FileSignals:
    """The codes of one patch, or why it has none."""
    if patch is None:
        return FileSignals(STATUS_NO_PATCH)
    if len(patch) > MAX_PATCH_CHARS:
        return FileSignals(STATUS_OVERSIZED)
    lines = added_lines(patch)
    if additions is not None and additions != len(lines):
        return FileSignals(STATUS_INCOMPLETE)
    if len(lines) > MAX_ADDED_LINES or sum(map(len, lines)) > MAX_ADDED_CHARS:
        return FileSignals(STATUS_OVERSIZED)
    return FileSignals(STATUS_EXTRACTED, tuple(sorted(Scan(lines).codes)))


def extract_file(patch: str | None, additions: int | None) -> FileSignals:
    """``extract``, but a file that fails is reported as failed, without the
    error, whose text could quote the source."""
    try:
        return extract(patch, additions)
    except Exception:  # noqa: BLE001 - a patch must never stop its commit
        return FileSignals(STATUS_FAILED)


class CommitBudget:
    """What one commit's files may add up to."""

    def __init__(self) -> None:
        self._files = self._lines = self._chars = 0

    @staticmethod
    def _size(patch: str | None) -> tuple[int, int]:
        return (patch.count("\n+") + 1, len(patch)) if patch else (0, 0)

    def admits(self, patch: str | None) -> bool:
        """Whether the next file still fits. Counts it as one file."""
        lines, chars = self._size(patch)
        self._files += 1
        return (
            self._files <= MAX_COMMIT_FILES
            and self._lines + lines <= MAX_COMMIT_LINES
            and self._chars + chars <= MAX_COMMIT_CHARS
        )

    def charge(self, patch: str | None) -> None:
        lines, chars = self._size(patch)
        self._lines += lines
        self._chars += chars


def extract_commit(files: Iterable[PatchedFile]) -> dict[str, FileSignals]:
    """Signals of a commit's eligible files, within the commit's limits."""
    found: dict[str, FileSignals] = {}
    budget = CommitBudget()
    for path, patch, additions in files:
        if not eligible(path):
            continue
        if not budget.admits(patch):
            found[path] = FileSignals(STATUS_BUDGET)
            continue
        found[path] = extract_file(patch, additions)
        if found[path].status == STATUS_EXTRACTED:
            budget.charge(patch)
    return found
