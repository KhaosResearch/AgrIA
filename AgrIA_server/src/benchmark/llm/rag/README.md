"""RAG evaluation dataset for the ``cap_query`` node.

Curated from the regulatory corpus under ``assets/LLM_assets/context/files``.
Each line is one JSON object:

- ``id``: stable case id (used in the per-case CSV and the answers folder).
- ``lang``: language of the question (``es`` / ``en``).
- ``question``: the farmer-style question sent to the node.
- ``reference_answer``: curated ground truth (used by RAGAS
  ``answer_correctness``). Keep it factual and grounded in the corpus.
- ``relevant_sources``: file names (under ``context/files``) whose ingested
  chunks contain the answer; the harness maps them to the exact KB chunks used
  as RAGAS ``reference_contexts``.

Target size for the paper: 50-100 questions (mix of ES/EN, rules, rates,
deadlines, penalties). The 10 cases below are the verified seed.
"""
