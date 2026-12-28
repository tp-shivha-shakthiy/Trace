# M2.9 Applied ML evidence assessment

`GET /api/v1/me/assessments/ml` (owner only). Rules: `app/services/ml_assessment.py`,
version `m2.9-ml-2`. **Experimental.** It reads the records deep sync already stores
and reports metadata that suggests ML work; it never verifies the code. No frontend.

The response carries `experimental: true`. It must not feed developer comparisons,
rankings or aggregate summaries; a test fails if any other backend module uses it.

## What counts

A file is credited only when all of these agree:

1. its path follows a convention of ML code;
2. its nearest Python manifest declares a fitting library, or no manifest says
   anything about dependencies (then at most `limited`);
3. the subject line of one of your commits to that file describes ML work;
4. your stored commits did not remove or rename it later.

Names other software uses too (`models/`, `data/`, `metrics/`, `model.py`) also need
a credited training, evaluation or inference file in the same project, and no
database library.

| Strength | Meaning |
|---|---|
| `insufficient` | No file meets the conditions |
| `limited` | At least one does |
| `moderate` | In one repository, 3+ files under a declared library, introduced by 2+ commits and described in 2+ |

`strong` is never given. The backend rule gives it for two independent
repositories; for ML, two retyped tutorials would earn it.

## What stored metadata cannot establish

| Question | Why | What TRACE does |
|---|---|---|
| Does the code do what the message says? | File contents and patches are not stored | Caps at `moderate`, shows the matched words |
| Is it original, a retyped tutorial, copied or generated? | A new history looks like new work | Credits nothing in repositories or directories named as learning material; otherwise cannot tell |
| Which library does a project without a manifest use? | `setup.py` is not parsed | At most `limited` |
| Was a Transformers model trained or only used? | A manifest shows neither | Needs training words in the message for anything but inference |
| Did someone else delete the file? | Only your commits are stored | The file still counts |
| What does a notebook do? | Cells and outputs are not stored | Lists it, never counts it |
| Was a model trained well, or deployed? | No results are stored | Not assessed |

## Known errors

- **False positives:** an ML word in a commit that also changes a misleadingly named
  file (`train_timetable.py`, "Add delay classifier") credits that file.
- **False negatives:** 92 of 102 labelled contributions in the evaluation below.
  Unknown file names, vague messages ("Updated DL pipeline", "fix bugs") and first
  commits are missed.

`insufficient` means that the records do not show the work, not that it was not done.

## Blind evaluation (2026-12-28)

56 public repositories came from seeded random GitHub searches: ML projects, ordinary
software, and likely false positives. None had been used to write the rules. For each
repository's owner, five kinds of work were labelled from the code, without seeing
commit messages or TRACE's output. The labels were saved before the rules ran. Nine
unclear decisions were left out, leaving 271.

`m2.9-ml-1`, unchanged during the evaluation, detected **10 of 102 labelled
owner-category contributions (9.8% recall)**. An owner-category contribution is one kind
of work by one repository owner. This describes these repositories and labels only; it
is not an estimate for ML work in general.

| Kind of work | Correct | False positives | Missed | Recall |
|---|---|---|---|---|
| Modelling | 2 | 0 | 11 | 15% |
| Training | 5 | 0 | 20 | 20% |
| Evaluation | 2 | 0 | 20 | 9% |
| Data preparation | 1 | 0 | 22 | 4% |
| Inference | 0 | 0 | 19 | 0% |
| **All** | **10** | **0** | **92** | **9.8%** |

5 of the 33 owners with ML work got any credit; none got `moderate`.

Why the 92 were missed: no file name matched (49), the message did not describe ML work
(30, three with another cause too), the work was only in the first commit (12), the file
was removed later (1).

Of the 7 owners with ML work and no dependency information, 2 got `limited`, correctly.

### Retained data

`m2_9_evaluation_labels.csv` has the 56 repositories, every label, and the
`m2.9-ml-2` result for each. The labels were recovered after the working files were
deleted; their SHA-256 matches the one recorded before scoring.

- The commits were recorded after the evaluation, not during it. Scoring at those
  commits gives the same totals.
- The scoring scripts are not kept. To repeat it, give `assess()` the owner's commits,
  files and messages up to the listed commit, and the manifests at that commit.
- A repository that is deleted or rewritten can no longer be checked. The searches
  cannot be repeated, because GitHub's results change.

### Limits of this evaluation

- **Few positives.** 10 of 10 credits were right, but the 95% interval for precision is
  about 72-100%, and for recall 5-17%. Decisions about one owner are related, so the
  real uncertainty is larger. Inference precision and `moderate` are untested.
- **One labeller.** The author of the rules made every label. Nobody checked them.
- **Full history.** Owners' whole histories were used, not TRACE's sync window.
- **The earlier 22-repository check is not independent.** The vocabulary was revised
  after its commit messages, and the TRACE owner's, had been read. Do not cite it as
  evidence of accuracy.

### Correction after the evaluation

`m2.9-ml-2` removes terms added after reading the TRACE owner's commits: normalisation
layers, channel and spatial attention, and "training loop", "pipeline" and "run". It
also removes bare "ML" and "DL": those name a field, not work, and no independent data
supported them.

**Post-correction evaluation, not a fresh holdout:** the same 56 repositories and labels
gave the same results for every owner and kind of work (again 10 of 102). It shows only that the removed
terms earned nothing there. New accuracy claims need new repositories.

On the TRACE owner's 15 public repositories (reconstructed from Git, not production):

| | `m2.9-ml-1` | `m2.9-ml-2` |
|---|---|---|
| Modelling | `moderate` | `insufficient` |
| Training | `moderate` (11 files) | `limited` (3 files) |
| Evaluation | `limited` | `insufficient` |
| Data preparation, inference | `insufficient` | `insufficient` |

The rules were not adjusted to restore these. Two of the three files rely on "LSTM", a
standard architecture name that was kept although the owner's commits had been seen
before it was written. Without it, training would still be `limited`.

## Separate issue: first commits

The shared engine (`commit_exclusion` in `app/services/assessment/attribution.py`)
excludes commits without recorded parents, because it cannot tell a first commit from an
incomplete record. This caused 12 of the 92 misses and applies to the backend assessment
too. It is unchanged here: changing it would alter backend results and needs its own review.
