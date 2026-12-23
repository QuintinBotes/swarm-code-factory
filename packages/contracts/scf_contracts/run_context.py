"""Where a governed workflow run's context records what was verified.

The worker writes these keys and the attestation service reads them (#175), so
both import the names from here rather than repeating them.
"""

from __future__ import annotations

__all__ = [
    "CHECKS_KEY",
    "CRITERIA_KEY",
    "CRITERION_PROOF_CHECK",
    "DELIVERY_KEY",
    "HELD_OUT_CHECK",
    "HELD_OUT_DRAFTING_KEY",
    "HELD_OUT_KEY",
    "INDEPENDENT_REVIEW_CHECK",
    "INSTRUCTION_FILES_KEY",
    "KNOWLEDGE_FAILED_KEY",
    "MERGE_GUARD_KEY",
    "MODEL_FALLBACK_KEY",
    "PLAN_KEY",
    "POLICY_HELD_KEY",
    "POLICY_SHA256_KEY",
    "PRECONDITIONS_UNMET_KEY",
    "PR_GROUP_KEY",
    "PULL_REQUESTS_KEY",
    "PULL_REQUEST_KEY",
    "RED_TEAM_CHECK",
    "REPOSITORIES_KEY",
    "REVIEWS_KEY",
    "REVISION_BRANCHES_KEY",
    "REVISION_BRANCH_KEY",
    "SCOPE_KEY",
    "SPEC_FACTS_TOLD_KEY",
    "TESTS_MODIFIED_KEY",
    "TEST_INTEGRITY_KEY",
]

#: Each check attempt's evidence: command ids, outcomes and the head commit (#172).
CHECKS_KEY = "checks"
#: The merge guard's last read of CI and the spec on the head commit (#280): the one
#: place the CI verdict is kept, for the guard and the attestation alike (#394).
MERGE_GUARD_KEY = "merge_guard"
#: The plan its plan gate asks a person to approve (#727): steps, decisions and the
#: hash the approval's audit entry names; or ``{"missing"}``, why none was written.
PLAN_KEY = "plan"
#: Why ``policy_loaded`` is unmet, or null when it is met (#272).
POLICY_HELD_KEY = "policy_not_loaded"
#: The preconditions that keep an agent from running, as last read (#793).
PRECONDITIONS_UNMET_KEY = "preconditions_unmet"
#: The names of the knowledge sources that have never synced because their syncs fail (#830).
KNOWLEDGE_FAILED_KEY = "knowledge_failed"
#: The pull request the run opened, ``{"number", "url"}``; its issue is told of it (#278).
PULL_REQUEST_KEY = "pull_request"
#: How a run whose target asks for ``branch`` delivery ended: ``{"mode", "branch",
#: "commit", "status"}``, ``pushed`` or ``not_configured`` (kept in the mirror) (#931).
DELIVERY_KEY = "delivery"
#: Every pull request a run opened when it opened more than one, a list shaped
#: like :data:`PULL_REQUEST_KEY`; its issue's comment lists them all (#379).
PULL_REQUESTS_KEY = "pull_requests"
#: A run over several repositories (#381): ``{"merge_order", "unchanged"}``, the order its
#: pull requests merge in and the repositories its agent left as they were.
PR_GROUP_KEY = "pr_group"
#: On the objective's context and the agent run's artifacts, one entry per repository of
#: a run over several (#381): its mirror, base, branch and commits.
REPOSITORIES_KEY = "repositories"
#: Which changes of the facts behind its spec the run's pull request already names (#775):
#: ``{"digest", "tries", "told"}``.
SPEC_FACTS_TOLD_KEY = "spec_facts_told"
#: Each independent review's verdict, findings and model ids (#173).
REVIEWS_KEY = "reviews"
#: The check id the independent review is reported under (#173).
INDEPENDENT_REVIEW_CHECK = "independent_review"
#: The check id the red-team verdict is reported under, beside the declared checks.
RED_TEAM_CHECK = "red_team"
#: The check id the held-out scenarios are reported under, as one check (#286).
HELD_OUT_CHECK = "held_out_scenarios"
#: On the run, why the verifier drafted nothing (#258); on a check attempt, the
#: held-out verdict and counts ``{"verdict", "defined", "passed", "failed"}`` (#286).
#: Never scenario ids or titles.
HELD_OUT_KEY = "held_out"
#: What each drafting step of the verifier did (#258), by its idempotency key:
#: ``{"scenario_ids", "dropped", "reason"}``, and ``unsure`` when it doubted its drafts.
HELD_OUT_DRAFTING_KEY = "held_out_drafting"
#: The check id each acceptance criterion's proof is reported under, as one check (#384).
CRITERION_PROOF_CHECK = "criterion_proof"
#: On a check attempt, each criterion's proof: ``{"id", "kind", "tests", "before",
#: "after", "verdict", "reason"}`` (#384).
CRITERIA_KEY = "criteria"
#: On a check attempt, the ``test_integrity`` gate's verdict and its count of each
#: kind of finding (#390): ``{"verdict", "deleted_test_file", "removed_test", ...}``.
TEST_INTEGRITY_KEY = "test_integrity"
#: On a check attempt, the test files the change modifies without weakening them
#: (#390): the independent reviewer reads their diffs first.
TESTS_MODIFIED_KEY = "tests_modified"
#: On a check attempt, the ``scope`` gate's result (#396): ``passed`` within the task's
#: ``allowed_paths``, ``undeclared`` when the task has none and ``write_rules`` passed,
#: ``failed``, ``could_not_verify`` or ``out_of_scope``.
SCOPE_KEY = "scope"
#: On a check attempt, the agent instruction files the change touches (#396).
INSTRUCTION_FILES_KEY = "instruction_files"
#: On a check attempt, the declared mutation testing on the lines the change adds (#401):
#: ``{"status": "ran", "killed", "survived", "no_coverage", "timed_out", "survivors"}``,
#: ``{"status": "not_run", "reason"}`` or ``{"status": "none_declared"}``. It blocks nothing.
MUTATION_KEY = "mutation"
#: The run artifact that says a fallback model took over: ``{"from", "to", ...}`` (#944).
MODEL_FALLBACK_KEY = "model_fallback"
#: The run artifact with the SHA-256 hex digest of the policy file at the commit the run's
#: policy is read at (#1068). Absent when that commit has no policy file.
POLICY_SHA256_KEY = "policy_sha256"
#: Server-owned objective context: the branch and head a revision continues from (#387).
REVISION_BRANCH_KEY = "revision_branch"
#: The same for a run over several repositories, by repository (#381).
REVISION_BRANCHES_KEY = "revision_branches"
