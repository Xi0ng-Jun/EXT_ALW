"""External optimization baselines (GEPA, Meta-Harness) on AnalogLayoutWorld.

Shared evaluation layer against harness_builder commit 23123b4 (feat/hb-alw):

- ``alw_ext.asi``          frozen Actionable Side Information extractor (public run outputs only)
- ``alw_ext.lint_harness`` static candidate-harness lint (no Docker, no model)
- ``alw_ext.common_eval``  cached, deadline-guarded batch evaluation via ``Runner.run`` and
                           the deterministic 12/12 winner freeze

``asi`` and ``lint_harness`` import nothing from ``harness_builder``; ``common_eval`` imports
it lazily-at-module-level, so put ``<harness-builder>/src`` on ``PYTHONPATH`` before using it.
"""

__all__ = ["asi", "lint_harness", "common_eval"]

DEFAULT_EXPECTED_RESPONSE_MODEL = "deepseek-v4-1-flash-261017"
V0_HASH_PREFIX = "1ed4a20019e7"
HB_COMMIT = "23123b4bc2a0b325ab56b97a296469c67d782551"
