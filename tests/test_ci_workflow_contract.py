from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml


def _load_ci_workflow():
    return yaml.load(
        Path(".github/workflows/ci.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def _matches_ci_path_pattern(path: str, pattern: str) -> bool:
    """Match the exact paths, * and ** globs used in this workflow."""
    regex = re.escape(pattern)
    regex = regex.replace(r"\*\*/", "(?:.*/)?")
    regex = regex.replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(regex, path) is not None


def _path_filter_matches(event_filter, changed_files: list[str]) -> bool:
    if "paths" not in event_filter:
        ignored_patterns = event_filter.get("paths-ignore", [])
        return any(
            not any(
                _matches_ci_path_pattern(path, pattern) for pattern in ignored_patterns
            )
            for path in changed_files
        )

    # GitHub evaluates `paths` in order; a positive match can re-include a path
    # excluded by an earlier negative pattern. One included file runs the job.
    for path in changed_files:
        included = False
        for pattern in event_filter["paths"]:
            if _matches_ci_path_pattern(path, pattern.removeprefix("!")):
                included = not pattern.startswith("!")
        if included:
            return True
    return False


def _assert_test_job_fetches_full_history(workflow) -> None:
    test_job = workflow["jobs"]["test"]
    run_test_steps = [
        step for step in test_job["steps"] if step.get("name") == "Run tests"
    ]
    assert len(run_test_steps) == 1
    assert shlex.split(run_test_steps[0]["run"]) == [
        "uv",
        "run",
        "pytest",
        "tests/",
        "-v",
        "--tb=short",
    ]

    checkout_steps = [
        step
        for step in test_job["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]

    assert len(checkout_steps) == 1
    assert checkout_steps[0].get("with", {}).get("fetch-depth") == "0"


def test_ci_workflow_uses_ordered_paths_for_runtime_document_exceptions() -> None:
    workflow = _load_ci_workflow()

    expected_excluded_paths = {
        "!.codex/**",
        "!.beads/**",
        "!docs/**",
        "!*.md",
        "!**/*.md",
    }

    for event in ("push", "pull_request"):
        event_filter = workflow["on"][event]
        assert event_filter["branches"] == ["main"]
        assert "paths-ignore" not in event_filter
        assert expected_excluded_paths.issubset(event_filter["paths"])

    assert "changes" in workflow["jobs"]
    assert "changes" in workflow["jobs"]["deploy"]["needs"]
    assert "needs.changes.outputs.deploy == 'true'" in workflow["jobs"]["deploy"]["if"]


@pytest.mark.parametrize("event", ["push", "pull_request"])
@pytest.mark.parametrize(
    ("changed_files", "expected_run"),
    [
        pytest.param(["docs/faq.md"], True, id="faq-alone"),
        pytest.param(
            ["docs/04-sales-dialogue-guidelines.md"], True, id="sales-rules-alone"
        ),
        pytest.param(
            ["docs/faq.md", "docs/reports/receipt.md"], True, id="faq-and-report"
        ),
        pytest.param(["docs/reports/receipt.md"], False, id="report-markdown-only"),
        pytest.param(["docs/reports/receipt.html"], False, id="report-html-only"),
        pytest.param(["docs/ops/runbook.md"], False, id="ordinary-doc-only"),
        pytest.param(["docs/faq.md.backup"], False, id="faq-backup-only"),
        pytest.param(["README.md"], False, id="root-markdown-only"),
        pytest.param(["src/README.md"], False, id="nested-markdown-only"),
        pytest.param([".codex/orchestrator.toml"], False, id="orchestration-only"),
        pytest.param([".beads/issues.jsonl"], False, id="tracker-only"),
        pytest.param(
            [".codex/stages/ci/summary.md", ".beads/issues.jsonl"],
            False,
            id="orchestration-and-tracker",
        ),
        pytest.param(["src/main.py"], True, id="source-only"),
        pytest.param(["tests/test_ci_workflow_contract.py"], True, id="test-only"),
        pytest.param([".github/workflows/ci.yml"], True, id="workflow-only"),
        pytest.param(
            ["src/main.py", "docs/reports/receipt.md"], True, id="source-and-report"
        ),
        pytest.param(
            ["docs/reports/receipt.md", "src/main.py"], True, id="report-and-source"
        ),
        pytest.param([], False, id="no-changed-files"),
    ],
)
def test_ci_path_filters_run_only_when_an_included_file_changed(
    event: str, changed_files: list[str], expected_run: bool
) -> None:
    workflow = _load_ci_workflow()

    assert _path_filter_matches(workflow["on"][event], changed_files) is expected_run


def test_ci_test_job_fetches_full_history_for_scope_provenance() -> None:
    workflow = _load_ci_workflow()

    _assert_test_job_fetches_full_history(workflow)


def test_the_pgvector_retrieval_claim_has_an_automatic_gate() -> None:
    """`tj-qfsy`. The central `tj-rcg5` claim had no gate at all.

    One test exercises it -- the producer going through
    `src.rag.pipeline.search_products` on real exact pgvector, with no ANN
    index and no database residue -- and it skips itself whenever
    `SEMANTIC_EVIDENCE_DATABASE_URL` is unset, which is CI and every default
    local run. The audit had to reproduce it by hand on a throwaway container.
    """

    workflow = _load_ci_workflow()
    job = workflow["jobs"]["semantic-evidence"]

    assert "pgvector/pgvector" in job["services"]["pgvector"]["image"]
    database_url = job["env"]["SEMANTIC_EVIDENCE_DATABASE_URL"]
    assert database_url.startswith("postgresql+asyncpg://")
    # `_validate_local_database_url` refuses anything else.
    assert "@127.0.0.1:" in database_url
    assert "/treejar_semantic_evidence" in database_url

    run_steps = [
        step
        for step in job["steps"]
        if step.get("name") == "Run the pgvector retrieval integration test"
    ]

    assert len(run_steps) == 1
    command = run_steps[0]["run"]
    assert "test_producer_runs_pinned_bge_through_real_exact_pgvector_search" in command
    # A skipped test reports success. That is the exact shape of the hole this
    # job closes, so the step has to read the outcome rather than the exit code.
    assert "1 passed" in command


def test_the_pinned_model_is_fetched_before_a_run_that_cannot_fetch_it() -> None:
    """`PinnedEmbeddingEngine` passes `local_files_only=True`.

    The pin is offline by design: it never downloads, it only reads what is
    already in `HF_HOME`. The first run of this job proved it -- an empty cache
    failed in 1.7s with "couldn't connect to huggingface.co", because nothing
    had put the model there. The fetch step and the cache have to name the same
    revision, or the cache key promises a model the fetch does not place.
    """

    workflow = _load_ci_workflow()
    steps = workflow["jobs"]["semantic-evidence"]["steps"]
    names = [step.get("name") for step in steps]

    assert names.index("Fetch the pinned embedding model") < names.index(
        "Run the pgvector retrieval integration test"
    )

    fetch = steps[names.index("Fetch the pinned embedding model")]["run"]
    cache = next(
        step for step in steps if step.get("name") == "Cache the pinned embedding model"
    )
    revision = "5617a9f61b028005a4858fdac845db406aefb181"

    assert revision in fetch
    assert revision in cache["with"]["key"]
    # Verified against the loader rather than guessed: the suite passes with
    # `onnx/` absent, and every other file in the pinned snapshot is fetched.
    assert "pytorch_model.bin" in fetch
    assert "onnx" not in fetch


def test_the_semantic_gate_runs_on_every_change_to_what_it_guards() -> None:
    workflow = _load_ci_workflow()
    classify = "".join(
        step["run"]
        for step in workflow["jobs"]["changes"]["steps"]
        if step.get("id") == "classify"
    )

    assert "scripts/corpus_bridge/" in classify
    assert "src/rag/" in classify
    assert "semantic=true" in classify
    assert "semantic=false" in classify

    job = workflow["jobs"]["semantic-evidence"]

    assert "changes" in job["needs"]
    assert "needs.changes.outputs.semantic == 'true'" in job["if"]
    assert workflow["jobs"]["changes"]["outputs"]["semantic"]


def test_ci_full_test_command_contract_rejects_narrowed_command() -> None:
    workflow = _load_ci_workflow()
    run_test_steps = [
        step
        for step in workflow["jobs"]["test"]["steps"]
        if step.get("name") == "Run tests"
    ]

    assert len(run_test_steps) == 1
    run_test_steps[0]["run"] = "uv run pytest tests/test_ci_workflow_contract.py -q"

    with pytest.raises(AssertionError):
        _assert_test_job_fetches_full_history(workflow)


def test_ci_deploy_package_prunes_non_runtime_files() -> None:
    workflow = _load_ci_workflow()
    package_steps = [
        step
        for step in workflow["jobs"]["deploy"]["steps"]
        if step.get("name") == "Package release artifact"
    ]

    assert len(package_steps) == 1
    script = package_steps[0]["run"]

    for removed_path in (
        "release/.codex",
        "release/.github",
        "release/tests",
        "release/AGENTS.md",
        "release/CLAUDE.md",
        "release/GEMINI.md",
    ):
        assert removed_path in script

    for kept_doc in (
        "faq.md",
        "04-sales-dialogue-guidelines.md",
        "05-company-values.md",
        "08-manager-evaluation-criteria.md",
        "metrics.md",
    ):
        assert kept_doc in script

    assert "entrypoint.sh" in script
    assert "docker-maintenance.sh" in script
