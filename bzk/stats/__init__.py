"""The statistics layer — pluggable by construction.

**No statistical test is privileged by the schema.** `Analysis.test` is a recorded string that
nothing downstream branches on; tests register here against a common interface and are selected per
analysis. Imputation registers the same way, because it *is* part of this layer and never the
adapter's: adapters emit measured values and nulls; what to do about the nulls is an analysis
decision that must be recorded.

**Written from the specification, not transcribed from the authors' notebook.**
`bzk/sources/pxd018299_baseline.py` is a deliberate transcription of that notebook's cells; it
establishes that the transcription is faithful. It cannot establish that this pipeline is correct,
because copied arithmetic agreeing with itself is guaranteed. So this module is built from the
method specification, in polars and numpy, and the notebook is something to *compare against*
afterwards. Where the two disagree, that is a finding about the two routes and not a defect to tune
away.
"""

from bzk.stats.fdr import FDR_METHODS, benjamini_hochberg
from bzk.stats.imputation import IMPUTATION_METHODS, ImputationOutcome, downshifted_normal
from bzk.stats.perseus_s0 import PerseusOutcome, PerseusS0Error, perseus_s0
from bzk.stats.registry import TESTS, RegisteredTest, TestResult, presence_filter
from bzk.stats.tests import S0, student_t, student_t_s0, welch_t, welch_t_s0

__all__ = [
    "FDR_METHODS",
    "IMPUTATION_METHODS",
    "S0",
    "TESTS",
    "ImputationOutcome",
    "PerseusOutcome",
    "PerseusS0Error",
    "RegisteredTest",
    "TestResult",
    "benjamini_hochberg",
    "downshifted_normal",
    "perseus_s0",
    "presence_filter",
    "student_t",
    "student_t_s0",
    "welch_t",
    "welch_t_s0",
]
