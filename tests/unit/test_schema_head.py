from boardwatch.store.db import schema_revision


def test_head_is_the_companies_removed_at_revision() -> None:
    """Pinned deliberately: a new migration must state its new head here, not inherit it.

    Bumping this line is the acknowledgement that the head moved.
    `p_form_questions` creates `posting_form_questions`, one row per posting version whose
    Greenhouse application form has been fetched (T91): the fetched `questions[]` payload and
    when it was read. Keyed on the VERSION because a revised requisition is a new subject
    everywhere else in this store and its form may have been revised with it; it stores the
    payload and never the match, so the closed catalog in `delivery/form_questions.py` can gain a
    surface and take effect on the next reconcile with no board re-asked. A CREATE TABLE with one
    FK to `posting_versions` and nothing referencing it, so no rebuild and no child to orphan.
    It follows `p_body_precondition_checks`, which records every posting version the lane-body
    precondition has judged, PASS or FAIL, keyed on the detector's FINGERPRINT — without a durable
    record of a successful check, `eligibility/preflight.py::_pending` could never re-reach a
    body it had already evaluated, and the marker catalog would be decorative.
    """
    # T186 B1 added `p_target_countries` (the `target_countries` profile column) on top of it,
    # and T199 `p_board_scans_lane` (the lane that wrote a `board_scans` row) on top of that,
    # and T291 `p_corpus_indexes` (the corpus-wide reads, from indexes) on top of that,
    # and D-670 `p_runs_incremental` (scoped runs and the first-seen index) on top of that.
    # Verified application destinations are independent of provider URL refreshes, and D-686
    # `p_board_scans_status_index` (the "ever completed a scan" read, from an index) sits on top,
    # and T319 `p_quarantine_last_drained` (a re-held body keeps its drain) on that, and T334
    # `p_empty_guarded` (the guard's own scan flag, which the death-probe drain counts) on that, and
    # T340 `p_head_shadow` (the head-scan shadow: listing, head and missed pages) on that, and
    # T353 `p_scan_manifests` (what each scan was asked to do, for `run --continue-scan`) on that,
    # and T355 `p_http_cache_gate_key` (the listing gate a stored validator was learned under) on that,
    # and D-710 `p_listing_runs` (how many newest-first date runs a full listing was) on top,
    # and T363 `p_eligibility_snapshots` (each eligibility snapshot stored once) on that, and T364
    # `p_posting_blobs` (each posting's body and payload in a side table) on that, and
    # `perf_eligibility_evaluations_llm` (a partial index on the final gate's rows) on that, and
    # T343 `p_board_fetch_cost` (each board scan's requests, request seconds and details) on that,
    # and T340 `p_board_scans_head` (`head` in the scan status CHECK, `runs.boards_head`) on top.
    # T340 slice 2 `p_board_windows` (each armed board's drained-listing watermark, and the window
    # bound a scan row was filtered on) on that, and T340 slice 3 `p_board_scans_head_scan` (a scan
    # row that listed only the board's head) on top.
    # T354 `p_pending_details` (a Workday listing row whose detail failed or was deferred, held
    # for a bounded retry, never a posting) on top of `perf_support_posting_location`.
    # Review round 1: `upgrade()`'s index creation is checked independently of the
    # table's presence, so an interrupted run's retry still gets the index.
    # T524 `p_companies_removed_at` (when a person took a board off) on top of that.
    assert schema_revision() == "p_companies_removed_at"
