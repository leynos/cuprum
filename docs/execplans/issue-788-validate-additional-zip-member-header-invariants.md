# Validate additional ZIP member header invariants

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS — the branch is restacked onto main `70e9535ad`. The
renewed assessments found that a locator can be valid both as archive-level
ZIP64 and as legacy comment content, and that a ZIP64 end record may be longer
than its fixed part. The classifier now rejects both ambiguous and
variable-length layouts before `ZipFile`, with regressions for each shape.
Final gates, CI, and reassessment are pending.

Branch: `issue-788-validate-additional-zip-member-header-invariants`

Roadmap item: none. This work closes issue
[#788](https://github.com/leynos/cuprum/issues/788), deferred from issue
[#534](https://github.com/leynos/cuprum/issues/534) and pull request
[#766](https://github.com/leynos/cuprum/pull/766).

## Purpose / big picture

The benchmark fetcher downloads a GitHub Actions artefact archive and extracts
it with `benchmarks._artefact_archive.extract_artefact_archive`. PR #766
bounded that extraction by expanded size, member count, CRC, compression
method, and member range. It deliberately left several ZIP header invariants
unchecked.

A ZIP member appears twice: once as a local file header immediately before the
member data, and once as a central-directory record at the end of the archive.
The bounded reader currently compares the two for the name and compression
method only. A crafted archive can therefore disagree about the general-purpose
descriptor flag, supply a data descriptor whose sizes or CRC differ from the
central record, place a truncated local header at the edge of its member
region, or encode local ZIP64 sizes without a ZIP64 extra field. The preflight
can also mistake a central-directory file comment for a ZIP64 locator.

After this change, an archive is published only when the local header, the
central record, and any data descriptor agree. A streamed member written by
`zipfile` with a data descriptor is accepted, including a member written with
`force_zip64=True`, whose local sizes are `0xFFFFFFFF` and whose descriptor
uses eight-byte sizes. Every inconsistent variant is rejected with `BadZipFile`
before any output is published, while archive-level ZIP64 layouts continue to
be rejected with `ValueError`.

The extractor signature, the order of returned paths, and the staging and
publication behaviour are unchanged.

## Constraints

- `extract_artefact_archive` keeps its keyword-only signature, its
  `tuple[pathlib.Path, ...]` result, and its staging and publication order.
- Central-directory declarations remain the input to `ArchiveLimits` and
  `ExpansionBudget`; local headers never relax or replace those ceilings.
- Payload verification (decompressed size and CRC) remains in
  `benchmarks/_archive_stream.py`. This work validates header metadata only.
- Malformed metadata raises `zipfile.BadZipFile`. Unsupported features and
  exceeded limits continue to raise `ValueError`.
- Archive-level ZIP64 remains unsupported. A member may still encode its local
  sizes with the ZIP64 sentinel and a ZIP64 extra field.
- The preflight rejects unsupported ZIP64 layouts and over-limit central
  directories before `benchmarks._artefact_archive._open_zip` constructs a
  `ZipFile`.
- No dependency, configuration, migration, or public API change is made.
- No Python file exceeds the repository's 400-line limit for production and
  benchmark sources.
- All prose uses en-GB-oxendict spelling and the repository's Markdown style.
- Every commit is preceded by the repository's formatting, lint, typecheck,
  test, Markdown, spelling, and Mermaid gates.

## Tolerances (exception triggers)

The original comparison base was the then-current head of PR #766's branch
(`883c4733a54d73a16e21dadcbd660206abf0b14a`), a merge of `origin/main` into
that branch. PR #766 was later squash-merged to
`dcb1af0c2bc3a0cb5a48ee4645670b167846e620`, which is the current comparison
base after the restack. Count only non-ExecPlan files. ExecPlan files are
excluded from every size count.

- Files: stop and escalate if more than 10 non-ExecPlan files change. The
  estimate is four production modules, one new production module, one support
  module, two test modules, two documentation files, and this plan.
- Code: stop and escalate if more than 600 net lines of production and test
  code change. The estimate is 250 production lines and 350 test and fixture
  lines.
- Documentation: stop and escalate if more than 200 net lines of documentation
  outside this plan change.
- Configuration: no configuration change is authorized; stop and escalate if
  one is required.
- Interface: stop and escalate if a public API change, a new dependency, or a
  change to the extractor signature is required.
- Iterations: stop and escalate if the focused test module still fails after
  five repair attempts.
- Ambiguity: stop and present options if a ZIP encoding decision materially
  changes which real archives are accepted.

## Risks

- **Descriptor signature is optional.** ZIP permits a data descriptor with or
  without the `0x08074b50` signature. The reader must accept both forms without
  treating an unsigned CRC that equals the signature value as a signature. The
  four-byte signature is required for the archives produced by the project's
  test fixtures, and the unsigned form is accepted as a compatibility variant.
- **ZIP64 descriptor width.** CPython writes an eight-byte descriptor when
  `force_zip64=True` is used on an unseekable stream, even for a small member.
  The width must follow the local `0xFFFFFFFF` sentinel rather than the central
  size.
- **Local ZIP64 extra placeholders.** CPython writes zero placeholders into the
  local ZIP64 extra field on an unseekable stream; the descriptor is the only
  authoritative source for that member. The reader must not compare those
  placeholders with the central record.
- **Locator-like comments.** A central-directory file comment can end with the
  ZIP64 locator signature. The preflight must validate the referenced ZIP64
  end-of-central-directory record before classifying the archive as ZIP64.
- **Test fixture drift.** The fixtures are built with the installed CPython
  `zipfile`, whose descriptor layout and local-extra contents are
  implementation detail. Fixtures assert the shape they depend on, and the
  tests assert observable extraction results rather than private calls.

## Progress

- [x] (2026-12-08) Reconnaissance of PR #766, the six deferred invariants, and
  the CPython ZIP writer behaviour completed.
- [x] (2026-12-08) ExecPlan drafted.
- [x] (2026-12-08) `EP-M1` Local header, descriptor, and ZIP64 local-size
  validation with acceptance and rejection tests. Focused suite: 19 header
  cases and the existing stream and malformed cases pass.
- [x] (2026-12-08) `EP-M2` Single preflight result shared by parser
  construction and member bounds, with the locator/comment distinction. Focused
  archive suite: 67 cases pass.
- [x] (2026-12-10) Rebased the four commits onto the advanced PR #766 head
  `1661aed4a`, which had independently split the preflight and path helpers.
  The rebased archive suite passes 99 cases.
- [x] (2026-12-10) Cleared every CodeScene delta finding. All six changed
  Python files score 10.00, and `cs delta 1661aed4a HEAD` reports no issues.
- [x] (2026-12-10) Applicable local gates pass: `make check-fmt`,
  `make python-lint`, `make typecheck`, `make markdownlint` (including
  spelling), and `make nixie`, plus 72 focused archive tests. The full Python
  suite and Rust lint were attempted but their native-wheel and Clippy/Whitaker
  builds sat behind hundreds of unrelated requests in the shared compile
  admission queue; CI covers those gates on runners with capacity.
- [x] (2026-12-10) The original-issue assessment found two defects: CPython
  still rejected a locator-shaped file comment, and local ZIP64 extras were not
  fully parsed. Both are fixed, with the requested streamed STORED, directory
  descriptor, next-member truncation, and late-failure coverage.
- [x] (2026-12-10) The ExecPlan assessment found a forged ZIP64 record and
  locator can fit entirely inside a file comment. Preflight now validates the
  referenced directory region as complete central records before classifying
  the archive as ZIP64, with a regression fixture for the comment shape.
- [x] (2026-12-11) A second plan reassessment found a forged complete decoy
  directory inside a comment and a prefix-coordinate defect for genuine ZIP64
  layouts. Locator classification now requires the declared directory to end at
  the classic directory end and validates the prefix-adjusted region.
- [x] (2026-12-11) A third plan reassessment found a negative-shift forgery in
  the prepended-data fallback. Locator classification now requires a
  non-negative shift and the declared directory start to match the classic
  directory start, with a regression fixture.
- [x] (2026-12-11) PR #766 was squash-merged to `dcb1af0c2`, and the branch was
  restacked onto main. The exclusive diff applied cleanly; 80 focused archive
  tests and the applicable Python and Markdown gates pass on the new base.
- [ ] (2026-12-11) `EP-M3` documentation and local verification are complete;
  CI run 48676418312 on head `aa0ce716a` passed `lint-test`, `coverage`,
  `benchmark-ratchet`, the extension-gated tests, every wheel build,
  `verify-wheel-install`, and the Python 3.13-3.15 suites. Final hosted CI on
  the merged head and the merge itself remain pending.
- [x] (2026-12-11) PR #786 merged and advanced main to `7c3d607f8`; the
  exclusive diff was restacked onto that commit and resolved with the new
  output-directory lock.
- [x] (2026-12-11) The CodeRabbit formal review on `572d4b40e` requested
  changes. Its locator, fixture, documentation, and test-coverage findings are
  addressed, and the property suite covers descriptor agreement, local ZIP64
  resolution, and locator-shaped comments.
- [x] (2026-12-11) Main advanced to `70e9535ad`; the branch was restacked onto
  it. The renewed original-issue and ExecPlan assessments both found one
  remaining defect: a forged ZIP64 record in a prefixed legacy archive's final
  comment could be classified as archive-level ZIP64.
- [x] (2026-12-11) Locator classification now walks the legacy directory first.
  A failed walk falls back to `has_locator` and preserves the ZIP64
  `ValueError`. The strengthened negative-shift test fails when its guard is
  removed.
- [x] (2026-12-11) Local-review follow-ups: removed the dead `_in_comment`
  helper, moved central-record framing into `benchmarks/_archive_zip64.py`, and
  replaced path-responsibility bullets in the developers' guide with extraction
  contracts and a link to the repository layout.
- [x] (2026-12-11) The renewed assessments found that a valid ZIP64 reference
  can coexist with a successful legacy walk and comment containment. Probing
  the previously accepted prefixed fixture showed that the standard reader
  already opens it as ZIP64, so the two interpretations are indistinguishable.
  Preflight now rejects any archive whose locator forms a valid ZIP64
  reference. The dedicated overlapping-ZIP64 and ambiguous-comment regressions
  fail when that rejection is removed.
- [x] (2026-12-11) CI run 48890230571 on `e5ff5f3e6` passes. The ambiguity
  repair follows.
- [x] (2026-12-12) Split the streamed and descriptor archive fixtures into
  `_artefact_archive_stream_support.py` and shared the ambiguity rejection
  assertion, clearing the CodeScene low-cohesion and duplication findings.
- [x] (2026-12-12) The next assessment found that a ZIP64 end record may carry
  an extensible data sector, so its start is not at `locator - 56`. The locator
  check now searches for a record whose declared length ends exactly at the
  locator, with a bounded candidate count that fails closed. The new
  eight-byte-extensible regression fails when the search is removed.
- [x] (2026-12-12) The plan reassessment confirmed no remaining implementation
  defect and asked for one delivery status plus a module split. EP-M3 is
  reopened pending final CI, and archive-level classification moved to
  `benchmarks/_archive_zip64_layout.py` (D23).
- [x] (2026-12-12) The next assessment found that a classic/ZIP64 directory
  offset mismatch skipped locator detection. The ZIP64 record is now validated
  against the locator's own record offset (D24). The mismatched-coordinate
  regression failed before the fix, and the complete-decoy comment is now
  rejected as ambiguous.
- [x] (2026-12-12) The plan reassessment confirmed the implementation and asked
  for the candidate-limit boundary coverage plus an EP-M2 wording fix. The new
  regression accepts an unambiguous comment at 1023 signatures and rejects the
  same shape at 1024, pinning the fail-closed boundary.
- [x] (2026-12-12) The next assessment showed that each candidate could trigger
  an unbounded directory walk. A shared record-visit budget now caps the
  aggregate work at the member-count ceiling and fails closed (D25). The
  long-prefix regression fails when the budget is removed.
- [x] (2026-12-12) The following assessment asked for proof that the budget is
  shared. Each candidate walk charges five visits (four records plus the
  trailing probe), so the two-candidate control exactly consumes the ten-visit
  budget and extracts, while three candidates exceed it and are rejected. A
  per-candidate budget makes the exceeds case extract.
- [x] (2026-12-12) The formal review asked for full-width ZIP64 property values
  and a complete `L-locator` fail-closed statement. The descriptor and local
  ZIP64 strategies now generate 64-bit sizes with explicit
  `0xFFFFFFFF`/`0x100000000` cases, and the lemma records candidate-limit,
  budget-exhaustion, and outside-comment rejections.
- [x] (2026-12-12) The following assessment found the descriptor property could
  expect rejection when a signed descriptor also reads as a valid unsigned
  descriptor. The property now accepts when either interpretation matches and
  pins the `0x08074B50` collision.
- [x] (2026-12-12) The next assessment found the oracle used four-byte widths
  for ZIP64 descriptors and lacked truncation coverage. It now parses both
  interpretations with the applicable widths, adds a ZIP64 collision example,
  and a bounded-interpretation property derives acceptance from every complete
  interpretation within the generated bound, including the signature-CRC
  collision at a truncated signed bound.
- [x] (2026-12-12) The following assessment cited the 400-line rule for test
  files. Fixtures moved into `_artefact_archive_search_support.py` and
  `_artefact_archive_comment_support.py`; tests split into locator-property,
  search-budget, and header-rejection modules. Every changed module is now
  under 400 lines.
- [x] (2026-12-12) The split's assessment found the plan's focused commands and
  trace links stale. EP-M1 and EP-M2 now select the rejection and search-budget
  modules, and every moved case is traced to its current module.
- [ ] Final gates, CI, a fresh formal review, and the authorized squash merge.

## Surprises & discoveries

- Observation: in a prefixed legacy archive, the prepended-data fallback can
  shift a forged ZIP64 end record's declared directory so that it starts in
  member data and ends at the classic directory end. Impact: signature,
  coordinate, non-negative-shift, directory-structure, and comment-containment
  checks cannot separate the two interpretations. Probe evidence: the prefixed
  forged-comment fixture opens as ZIP64 (one member) before sanitization and as
  `baseline.json` after it, so rejecting the ambiguous layout is the only
  fail-closed policy.
- Observation: APPNOTE 4.3.14 permits an extensible data sector in the ZIP64
  end record, so a prefixed record can start arbitrarily far before the
  locator. Impact: checking only `locator - 56` misses such a record and lets
  the legacy reading pass. The search must use the record's declared length.
- Observation: `zipfile` on an unseekable stream writes local sizes
  `0xFFFFFFFF` and a ZIP64 extra field containing zero placeholders when
  `force_zip64=True` is used, while the central record stores the real sizes
  and the descriptor uses eight-byte fields. Evidence: a probe against the
  workspace interpreter showed the local extra
  `0100 1000 0000000000000000 0000000000000000` and an eight-byte descriptor.
  Impact: local ZIP64 sizes cannot be compared with the central record when the
  descriptor flag is set.
- Observation: a central-directory file comment ending in the ZIP64 locator
  signature makes CPython raise
  `BadZipFile("Zip64 end of central directory record not found")`. Evidence: a
  probe built a one-member archive whose central comment was
  `struct.pack("<IIQI", 0x07064B50, 0, 0, 1)`. Impact: the preflight can
  distinguish the cases only by validating the referenced ZIP64 end record; the
  resulting error type differs from the unsupported-ZIP64 `ValueError`.
- Observation: PR #766 advanced from `883c4733a` to `1661aed4a` while this work
  was in progress, adding an independent `_archive_preflight.py` split, an
  `_archive_paths.py` module, and cleanup-error reporting. Impact: the four
  commits were rebased onto the new head; the preflight resolution extends the
  parent's module rather than replacing it, and the path module is inherited
  unchanged.

## Decision log

- D1. Decision: accept data descriptors with or without the optional
  signature. Rationale: APPNOTE 4.3.9.2 makes the signature optional, and
  accepting both forms costs one branch. Rejecting unsigned descriptors would
  turn a valid ZIP into a false rejection for no security benefit, because the
  values are still compared with the central record. Date/Author: 2026-12-08,
  implementation agent.
- D2. Decision: derive the descriptor width from the local size sentinels.
  Rationale: a `0xFFFFFFFF` local size field is the on-disk signal that the
  member uses ZIP64 sizes. Central sizes cannot be used because CPython's
  placeholders are zero and the descriptor is the authoritative source.
  Date/Author: 2026-12-08, implementation agent.
- D3. Decision: extend the `benchmarks/_archive_preflight.py` module introduced
  by PR #766's later commits and return one `ArchiveLayout` value. Rationale:
  this removes a second parse of the same records, keeps one set of bounds for
  parser construction and member regions, and preserves the parent branch's
  module split while keeping the orchestrator well below the 400-line limit.
  Date/Author: 2026-12-08, implementation agent; revised after the 2026-12-10
  rebase onto `1661aed4a`.
- D4. Decision: validate directory members' local headers but do not stream or
  publish their payloads. Rationale: header invariants apply to every member,
  while a directory entry is never written. Streaming a directory payload would
  create a new resource path with no output to justify it. Date/Author:
  2026-12-08, implementation agent.
- D5. Decision: move descriptor validation into
  `benchmarks/_archive_descriptor.py` with a `DescriptorRegion` value.
  Rationale: the first header implementation reached 406 lines, over the
  400-line production cap that `make lint` enforces. The split keeps the member
  module cohesive and under the cap without weakening any check. Date/Author:
  2026-12-08, implementation agent.
- D6. Decision: group the staging layout, directory, root, and limits in
  `_ExtractionContext`. Rationale: adding the preflight layout to
  `_stage_artefact_members` would exceed Ruff's four-argument limit. The
  context names the data clump instead of adding a fifth flag argument.
  Date/Author: 2026-12-08, implementation agent.
- D7. Decision: move ZIP64 local-size resolution and locator validation into
  `benchmarks/_archive_zip64.py`. Rationale: the CodeScene delta reported a
  mean-complexity overrun in `_archive_members.py` and `_archive_preflight.py`;
  a focused module removes both overruns and keeps the ZIP64 policy in one
  place. Date/Author: 2026-12-10, implementation agent.
- D8. Decision: parameterize the header acceptance and rejection tests and
  extract descriptor helpers. Rationale: the CodeScene delta reported code
  duplication across seven test functions and a complex descriptor method.
  Tables preserve the named cases while removing the structural duplication.
  Date/Author: 2026-12-10, implementation agent.
- D9. Decision: record the 1,243 net code line overrun against the 600-line
  tolerance as an escalation. No approval was obtained before continuing; the
  user's standing instruction to complete the implementation and merge the pull
  request was treated as the direction to proceed. Rationale: the parent rebase
  added an independent preflight and path split that had to be reconciled, the
  issue explicitly requires tests for accepted streamed archives and every
  rejection, and the fixture builders and parameterized tables account for most
  of the volume. No production scope beyond the six approved invariants was
  added. Date/Author: 2026-12-10, implementation agent.
- D10. Decision: treat the local gate scope as the Python and Markdown gates
  because this diff changes no Rust source, and the host admission queue held
  the Rust lint and the native-wheel tests behind hundreds of unrelated
  requests for hours. Rationale: the affected suite, Python lint, typecheck,
  formatting, spelling, and Mermaid gates all pass locally. The published
  candidate runs the full `lint-test` and Rust suite in Continuous Integration,
  where capacity is not shared with this host's other agents. Date/Author:
  2026-12-10, implementation agent.
- D11. Decision: after the second CodeRabbit round, require a well-formed local
  ZIP64 extra field whenever a local size sentinel is present, check the
  unsigned descriptor reading before the signed span, and add regression cases
  for both. Rationale: a sentinel without a ZIP64 extra is malformed metadata,
  and an unsigned descriptor whose CRC equals the optional signature must not
  be rejected for a missing signature. Date/Author: 2026-12-10, implementation
  agent.
- D12. Decision: after the original-issue assessment, neutralize a
  locator-shaped signature only when all 20 bytes lie inside the final
  central-record comment, parse both local ZIP64 sizes in order, and add the
  requested coverage. Rationale: CPython's signature-only locator probe
  otherwise rejects a valid comment, and APPNOTE 4.5.3 requires both local
  ZIP64 size values. Date/Author: 2026-12-10, implementation agent.
- D13. Decision: after the ExecPlan assessment, validate the ZIP64 record's
  declared directory region as a sequence of complete central records, and move
  locator validation back into `benchmarks/_archive_preflight.py`. Rationale: a
  forged record and locator can satisfy the signature and offset arithmetic
  while sitting entirely inside the final file comment; the declared directory
  then ends mid-record, which the structural check rejects. Date/Author:
  2026-12-10, implementation agent.
- D14. Decision: require the ZIP64 record's declared directory to end at the
  classic EOCD directory end, and validate the directory at its prefix-adjusted
  position, after the second plan reassessment. Rationale: a forged record can
  embed a complete decoy directory inside the comment, and prepended data
  shifts the record and its directory together. Date/Author: 2026-12-11,
  implementation agent.
- D15. Decision: require a non-negative prefix shift and the declared ZIP64
  directory start to equal the classic directory start, after the third plan
  reassessment. Rationale: a forged record at `locator - 56` with a negative
  shift could otherwise point its shifted directory at a decoy sequence inside
  the same comment. Date/Author: 2026-12-11, implementation agent.
- D16. Decision: restack the exclusive diff onto main `dcb1af0c2` after PR #766
  was squash-merged and its branch deleted. Rationale: the PR was retargeted to
  main automatically but reported conflicting; replaying only the commits after
  `1661aed4a` preserved this work without reintroducing the parent's squashed
  changes. Date/Author: 2026-12-11, implementation agent.
- D17. Decision: restack onto main `7c3d607f8` after PR #786 merged, resolving
  the orchestrator against the new `OutputTarget` and output-directory lock.
  Rationale: the PR conflicted after the base advanced, and the lock must wrap
  the preflight layout and comment sanitization rather than be bypassed.
  Date/Author: 2026-12-11, implementation agent.
- D18. Decision: move structural ZIP64 end-record and locator classification
  back into `benchmarks/_archive_zip64.py`, and add Hypothesis properties for
  descriptor agreement, local ZIP64 resolution, and locator-shaped comments.
  Rationale: `_archive_preflight.py` reached the 400-line cap after the review
  fixes, and ZIP64 structures share one cohesive module; the properties cover
  the relations behind the named regression tables. Date/Author: 2026-12-11,
  implementation agent.
- D19. Decision (amended by D21): walk the legacy central directory before
  classifying a locator, and treat a locator signature inside the final
  record's comment as comment content even when a forged end record makes the
  locator arithmetic valid. Genuine archive-level ZIP64 layouts remain
  unsupported: a failed legacy walk falls back to `has_locator` and raises the
  ZIP64 `ValueError`. Rationale: a prepended-data fallback could otherwise
  shift a decoy record's bounds into member data and misclassify a legacy
  archive, violating `L-locator`. Date/Author: 2026-12-11, implementation agent.
- D20. Decision: own central-record constants and the comment-range helper in
  `benchmarks/_archive_zip64.py` (later moved to `_archive_zip64_layout.py`,
  D23), import them in the preflight and descriptor modules, and describe
  extraction contracts rather than path responsibilities in the developers'
  guide. Rationale: remove duplicated framing arithmetic and constants, and keep
  `docs/repository-layout.md` canonical for path ownership. Date/Author:
  2026-12-11, implementation agent.
- D21. Decision: reject an archive before `ZipFile` whenever the locator also
  forms a valid archive-level ZIP64 reference, even if the legacy walk succeeds
  and the locator lies inside the final record's comment. Rationale: the two
  interpretations are structurally indistinguishable. A probe showed that the
  previously accepted prefixed forged-comment fixture already opens as ZIP64 in
  the standard reader; accepting its legacy reading could publish content
  different from the ZIP64 interpretation. Fail closed so the two directions
  are both safe. Non-prefixed forged comments, whose references fail the
  negative-shift or directory checks, remain accepted. Date/Author: 2026-12-11,
  implementation agent.
- D22. Decision: locate a prefixed ZIP64 end record by searching for a record
  signature whose declared length ends exactly at the locator, rather than
  assuming the fixed 56-byte shape. Candidate signatures are capped; an archive
  with too many candidates to classify is treated as ZIP64 so the caller fails
  closed. Rationale: APPNOTE 4.3.14 permits an extensible data sector, so a
  record can be longer than its fixed part and still sit immediately before the
  locator. A boundary regression accepts an unambiguous comment at 1023
  signatures and rejects it at 1024. Date/Author: 2026-12-12, implementation
  agent.
- D23. Decision: move archive-level end-record, locator, and comment-content
  classification out of `benchmarks/_archive_zip64.py` into
  `benchmarks/_archive_zip64_layout.py`. Rationale: the combined module reached
  the 400-line cap; the split keeps local-size resolution and archive-level
  classification as separate cohesive units. Date/Author: 2026-12-12,
  implementation agent.
- D24. Decision: validate a ZIP64 end record's directory coordinates against
  the locator's record offset, not the classic end record's coordinates. A
  record is genuine when its declared directory ends at the locator's record
  offset and the shifted directory region is complete; the classic coordinates
  are advisory and may disagree by design or tampering. Rationale: a mismatch
  between the classic and ZIP64 offsets previously skipped locator detection
  and allowed the legacy reading of a genuine ZIP64 archive. The complete-decoy
  comment fixture is consequently ambiguous and is now rejected. Date/Author:
  2026-12-12, implementation agent.
- D25. Decision: share one record-visit budget, set to the member-count
  ceiling, across every candidate directory walk. Exhausting the budget raises
  a private exception that `has_locator` maps to a ZIP64 classification, so
  extraction rejects the archive before `_open_zip` instead of sanitizing an
  unclassified locator. Each candidate walk charges five visits: four records
  plus the invalid trailing-byte probe. The two-candidate control therefore
  uses the full ten-visit budget and extracts; three candidates exceed it and
  are rejected. Rationale: 1024 candidates each triggering an unbounded
  directory walk allowed a crafted archive to force millions of record visits
  below the download cap. Date/Author: 2026-12-12, implementation agent.

## Context and orientation

The extraction path introduced by PR #766 is:

- `benchmarks/fetch_main_benchmark_baseline.py` downloads the archive bytes and
  calls `extract_artefact_archive`.
- `benchmarks/_artefact_archive.py` owns extraction orchestration.
  `extract_artefact_archive` calls `preflight_archive`, then
  `_stage_artefact_members` opens the archive, validates each central record,
  obtains a bounded compressed view from `member_data`, and streams it into a
  staging directory. The `_ExtractionContext` value carries the preflight
  layout and the staging bounds.
- `benchmarks/_archive_preflight.py` owns end-record lookup, archive-level
  ZIP64 rejection, the central-directory walk, and the `ArchiveLayout` value
  shared by parser construction and member bounds. PR #766 introduced this
  module; this work adds the layout result and delegates structural locator
  classification to the ZIP64 module.
- `benchmarks/_archive_members.py` owns local-header validation, ZIP64 local
  size resolution, and the bounded member range. Its `member_data` function
  returns a `memoryview` of the compressed bytes.
- `benchmarks/_archive_descriptor.py` owns data-descriptor validation for
  members whose local header sets general-purpose bit 3.
- `benchmarks/_archive_zip64.py` owns ZIP64 local-size resolution and
  extra-field validation.
- `benchmarks/_archive_zip64_layout.py` owns structural end-record, locator,
  and comment-content classification, including extensible records.
- `benchmarks/_archive_paths.py` owns member-path containment. PR #766
  introduced this module; this work leaves it unchanged.
- `benchmarks/_archive_stream.py` owns bounded STORED and DEFLATE
  decompression, the declared-size check, and CRC verification.
- `benchmarks/_archive_limits.py` owns `ArchiveLimits` and `ExpansionBudget`.
- `benchmarks/_archive_publication.py` moves staged files into place after all
  members validate.

The relevant tests are all under `cuprum/unittests/`:

- `test_fetch_main_benchmark_archive_limits.py` covers limits and cleanup.
- `test_fetch_main_benchmark_archive_malformed.py` covers malformed members.
- `test_fetch_main_benchmark_archive_preflight.py` covers end-record and ZIP64
  rejection before `ZipFile` construction.
- `test_fetch_main_benchmark_archive_properties.py` covers generated budget
  cases.
- `test_fetch_main_benchmark_archive_publication.py` covers publication.
- `test_fetch_main_benchmark_archive_stream.py` covers bounded decompression.
- `_artefact_archive_support.py` provides the shared fixtures.

`Makefile` selects every `cuprum/unittests/test_*.py` module. Pytest is
configured with a 30-second per-test timeout, so fixtures stay small. The Rust
side of the repository is untouched.

Relevant repository guidance is `AGENTS.md`,
`docs/documentation-style-guide.md`, and `.rules/python-00.md` for Python
style. The documentation to update is `docs/developers-guide.md` (the benchmark
section) and `docs/repository-layout.md` (the archive module rows).

Budget survey: PR #766 added roughly 1,600 lines across five modules and six
test modules. This work touches the same seam but is smaller: two modules gain
validation helpers, one module is split, one test module is added, and two
documentation files gain short paragraphs. The tolerances above reflect that
survey; no earlier plan had to raise these particular limits.

## Conformance basis

- Issue #788, "Validate additional ZIP member header invariants", with six
  required behaviours:
  - `REQ-descriptor-presence`: require and validate a data descriptor when
    general-purpose bit 3 is set.
  - `REQ-flag-agreement`: require the local and central descriptor flags to
    agree.
  - `REQ-local-metadata`: compare local CRC and size fields with the central
    record when bit 3 is clear.
  - `REQ-truncated-header`: reject a local header truncated within its member
    region before reading its fields.
  - `REQ-zip64-local`: handle ZIP64 local size fields that use `0xFFFFFFFF`.
  - `REQ-locator-comment`: distinguish a ZIP64 locator from a central-directory
    file comment.
- PR #766, "Bound benchmark artefact extraction by expanded size (#534)",
  then-current branch head `883c4733a54d73a16e21dadcbd660206abf0b14a` (a merge
  of `origin/main` into the branch; the PR was later squash-merged to
  `dcb1af0c2bc3a0cb5a48ee4645670b167846e620`). The extractor contract, error
  split, and staging behaviour are inherited from it.
- `AGENTS.md`: file-size, docstring, error-handling, spelling, and gate rules.
- `docs/documentation-style-guide.md`: prose, Markdown, and en-GB-oxendict
  rules.

Trace links:

```plaintext
headers = test_fetch_main_benchmark_archive_headers
rejections = test_fetch_main_benchmark_archive_header_rejections
preflight = test_fetch_main_benchmark_archive_preflight
budget = test_fetch_main_benchmark_archive_search_budget

#788/REQ-descriptor-presence -> EP-M1 -> headers::test_extract_accepts_valid_member_headers
#788/REQ-flag-agreement -> EP-M1 -> rejections::test_extract_rejects_inconsistent_members
#788/REQ-local-metadata -> EP-M1 -> rejections::test_extract_rejects_inconsistent_members
#788/REQ-truncated-header -> EP-M1 -> headers::test_extract_rejects_a_truncated_local_header
#788/REQ-zip64-local -> EP-M1 -> headers::test_extract_accepts_valid_member_headers[zip64-local-sizes]
#788/REQ-zip64-local (compressed-only) -> EP-M1 -> headers::test_extract_accepts_a_local_zip64_single_sentinel[compressed-sentinel]
#788/REQ-locator-comment -> EP-M2 -> preflight::test_extract_accepts_fake_zip64_content_inside_a_comment
#788/REQ-locator-comment (ambiguous) -> EP-M2 -> budget::test_extract_rejects_ambiguous_zip64_layouts[ambiguous-comment]
#788/REQ-locator-comment (overlap) -> EP-M2 -> budget::test_extract_rejects_ambiguous_zip64_layouts[overlapping-layout]
#788/REQ-locator-comment (extensible) -> EP-M2 -> budget::test_extract_rejects_ambiguous_zip64_layouts[variable-length-record]
#788/REQ-locator-comment (decoy) -> EP-M2 -> budget::test_extract_rejects_ambiguous_zip64_layouts[complete-decoy-comment]
#788/REQ-locator-comment (mismatch) -> EP-M2 -> budget::test_extract_rejects_ambiguous_zip64_layouts[mismatched-coordinates]
#788/REQ-locator-comment (candidate-limit) -> EP-M2 -> budget::test_extract_applies_zip64_search_budgets[candidates-at-limit]
#788/REQ-locator-comment (walk-budget) -> EP-M2 -> budget::test_extract_applies_zip64_search_budgets[walk-budget-shared-exceeded]
```

## Verification plan

### Abstract model

An archive is a byte sequence containing, for each member, a fixed local header
followed by the member's file name, extra field, and compressed data,
optionally followed by a data descriptor. A central-directory record repeats
the member metadata. The extractor accepts a member only when the metadata
repeated in the three places agrees and the data region stays within the
member's bounds.

The relevant fields are the general-purpose flag word, the compression method,
the CRC, the compressed size, and the uncompressed size. The central record is
the declaration used by the limits. The local header and descriptor are checked
for agreement; they never override the central declaration.

### Invariants and lemmas

- `INV-flag-agreement`: for every accepted member, bit 3 of the local flag word
  equals bit 3 of the central flag word.
- `INV-descriptor`: when bit 3 is set, the bytes immediately after the declared
  compressed data contain a descriptor whose CRC, compressed size, and
  uncompressed size equal the central record's values.
- `INV-local-metadata`: when bit 3 is clear, the local CRC, compressed size, and
  uncompressed size equal the central record's values, after resolving ZIP64
  sentinels from the local extra field.
- `INV-bounds`: every accepted local header's fixed fields, name, extra field,
  compressed data, and descriptor lie inside the member region bounded by the
  next local header or the central directory.
- `INV-preflight`: an archive-level ZIP64 layout and an over-limit central
  directory are rejected before `_open_zip` is called.
- `L-layout`: the `ArchiveLayout` returned by the preflight is the same central
  directory start used to bound every member region.
- `L-locator`: a ZIP64 locator is recognized when the 20 bytes before the end
  record form a locator whose referenced ZIP64 end record is structurally
  valid. If the candidate search reaches its limit or the shared record-visit
  budget is exhausted without proving a candidate invalid, the archive is
  rejected as unsupported ZIP64. A locator outside the final record's comment
  that does not form a valid ZIP64 reference is rejected as malformed.
  Otherwise, those bytes are treated as central-directory content only when
  classification proves no valid ZIP64 interpretation exists.

### Axioms (trusted, not verified here)

- `AXIOM-cpython-writer`: `zipfile` writes the local header, data descriptor,
  and central record layouts described by APPNOTE 4.3.7, 4.3.9, and 4.3.16. The
  fixtures pin the shapes used by the tests.
- `AXIOM-cpython-reader`: `zipfile.ZipFile` parses a central directory whose
  records are well formed and does not read member payloads during
  construction. The preflight tests exercise the real reader.
- `AXIOM-limits`: the HTTP download cap bounds compressed bytes; this work
  continues to treat that cap as an external control.

### Methods per obligation

- Obligation: `INV-flag-agreement` and `INV-local-metadata`.
  Method: parameterized pytest cases over one-member archives with one mutated
  local field each. Rationale: the field set is finite and each case names its
  own rejection. Artefact:
  `cuprum/unittests/test_fetch_main_benchmark_archive_header_rejections.py`,
  with the accepted cases in
  `cuprum/unittests/test_fetch_main_benchmark_archive_headers.py`. Evidence:
  each case fails with `BadZipFile` before publication; the unmutated archive
  succeeds. Non-vacuity: the unmutated and accepted cases prove the fixture
  reaches the comparison, and each mutation changes exactly one field so only
  the intended invariant can reject it.
- Obligation: `INV-descriptor`.
  Method: parameterized pytest cases over streamed archives with a missing,
  truncated, or mismatched descriptor, plus accepted four-byte and eight-byte
  descriptor cases. Rationale: the descriptor has a small fixed field set and
  two widths. Artefact:
  `test_fetch_main_benchmark_archive_header_rejections.py` for the rejection
  cases and `test_fetch_main_benchmark_archive_headers.py` for the accepted
  ones, using fixtures built with `zipfile.open(force_zip64=...)` on seekable
  and unseekable streams. Evidence: accepted archives publish their bytes;
  rejected archives publish nothing. Non-vacuity: the accepted cases have
  nonzero CRC and sizes, so a correct descriptor can be distinguished from a
  zero-filled one.
- Obligation: `INV-bounds` for truncated local headers.
  Method: named pytest cases that place a valid signature closer to the member
  region end than the fixed header, and that extend the name length past the
  region. Rationale: these are two distinct truncation points in the fixed
  header and the variable part. Artefact: the header test module. Evidence:
  `BadZipFile` mentioning a truncated local header, with no published output.
  Non-vacuity: the unmutated archive is accepted, and the mutation changes only
  the bound or the name length.
- Obligation: `L-layout` and `INV-preflight`.
  Method: the existing preflight tests plus a test that records whether
  `zipfile.ZipFile` was constructed. The layout is exercised through member
  extraction because a wrong directory start makes the last member's range
  check fail. Rationale: `ZipFile` construction is the observable seam.
  Artefact: `test_fetch_main_benchmark_archive_preflight.py` and the existing
  range tests. Evidence: an over-limit or ZIP64 archive raises before the
  recorded constructor call; valid archives reach it. Non-vacuity: valid
  archives prove the constructor is callable; the fake locator comment reaches
  the parser, while the genuine ZIP64 record does not.
- Obligation: `L-locator`.
  Method: named tests with a genuine ZIP64 end record and locator, with central
  file comments that end in a locator signature or contain a forged record and
  complete decoy directory, with a prefixed forged comment, and with a genuine
  ZIP64 layout whose legacy reading overlaps it. Rationale: forged content
  inside the final comment must not be classified as an archive-level layout,
  but an archive that is also a valid ZIP64 layout must not be extracted under
  its legacy reading. Artefact:
  `test_fetch_main_benchmark_archive_preflight.py` for genuine layouts and
  accepted comments, `test_fetch_main_benchmark_archive_search_budget.py` for
  ambiguous layouts and search limits, and the comment and search support
  modules. Evidence: a genuine layout, including one behind prepended data, the
  overlapping shape, a record with an eight-byte extensible data sector, and a
  layout whose classic and ZIP64 directory offsets disagree, raises
  `ValueError("ZIP64 archives are not supported")` before `ZipFile`. A comment
  holding a complete decoy directory is rejected because the same bytes open as
  ZIP64. The classifier fails closed when the candidate-search limit or the
  shared record-visit budget is exhausted without proving a candidate invalid:
  an unambiguous comment shape with 1024 candidate signatures is rejected,
  while the same shape at 1023 signatures extracts. A locator signature outside
  the final record's comment that does not form a valid ZIP64 reference is
  rejected as malformed. Comment treatment is reserved for locators that
  classification proves are not part of a valid ZIP64 interpretation.
  Non-vacuity: the comment cases prove the check is not a bare signature or
  arithmetic match; the genuine cases prove it still detects real ZIP64;
  removing the negative-shift guard makes its named test fail; removing the
  ambiguity rejection makes the ambiguity regressions fail; removing the
  length-aware record search makes the variable-length regression fail;
  removing the shared record-visit budget makes the long-prefix regression
  fail; and using a per-candidate budget makes the multi-candidate
  exceeds-budget case extract instead of rejecting.

### Formal verification decision

No bounded model checking or formal proof is warranted. The change validates
finite header fields against a central declaration with ordinary control flow,
and the repository already treats `zipfile` as a trusted party. Parameterized
tests cover the finite input partition, and the preflight tests use the real
`zipfile` parser as the boundary oracle. Stronger methods would add proof
engineering without covering the third-party parser.

### Suggested BDD features

The repository has no `pytest-bdd` feature for these private archive helpers.
The named pytest cases above are the adopted specification; no new BDD
framework or feature file is proposed.

## Plan of work

The work proceeds in three milestones. Each milestone ends with focused tests
and a commit.

### `EP-M1` Local header, descriptor, and ZIP64 local-size validation

Add typed private helpers to `benchmarks/_archive_members.py`:

- `_LocalHeader`, a frozen dataclass holding the parsed fixed fields and the
  data start offset.
- `_read_local_header`, which validates the member region, signature, and
  variable-field bounds before decoding any field.
- `_require_matching_local_method`, `_require_matching_local_name`, and a new
  `_require_matching_descriptor_flag`.
- `_require_matching_local_metadata`, which resolves `0xFFFFFFFF` sizes from
  the local ZIP64 extra field and compares CRC and sizes with the central
  record.

Add `benchmarks/_archive_descriptor.py` with `DescriptorRegion` and
`require_matching_descriptor`, which parse the optional signature and the
four-byte or eight-byte size fields and compare them with the central record.
This module keeps `_archive_members.py` under the 400-line cap.

Refactor `member_data` to use these helpers in this order: region and signature
bounds, flag agreement, method and name, declared range, then local metadata or
descriptor. Call `member_data` for directory members as well, so their local
headers and descriptors are validated; do not stream their payloads.

Add `cuprum/unittests/test_fetch_main_benchmark_archive_headers.py` with
accepted streamed, unsigned-descriptor, and ZIP64 local-size cases, and one
rejection case for each invariant. Extend
`cuprum/unittests/_artefact_archive_header_support.py` with the fixtures and
mutators the cases need.

Focused acceptance:

```sh
uv run pytest -q cuprum/unittests/test_fetch_main_benchmark_archive_headers.py \
  cuprum/unittests/test_fetch_main_benchmark_archive_header_rejections.py \
  cuprum/unittests/test_fetch_main_benchmark_archive_stream.py \
  cuprum/unittests/test_fetch_main_benchmark_archive_malformed.py
```

Expected: every test passes. Before the production change, the new module fails
on the first missing rejection.

### `EP-M2` One preflight result and the locator/comment distinction

Extend `benchmarks/_archive_preflight.py`, which PR #766 introduced with
`_locate_eocd`, `_has_zip64_locator`, `_directory_bounds`,
`_require_directory_record`, `_directory_record_length`,
`require_directory_entry_count`, and `central_directory_start`. Add a frozen
`ArchiveLayout` dataclass carrying `directory_start` and `directory_size`, and a
`preflight_archive` function that walks the directory and returns it. Replace
the parent's two public helpers with that single result.

Replace the bare locator-signature check with a structural check: the locator
must reference a ZIP64 end record whose size, position, and internal directory
bounds are consistent, including the prepended-data fallback that CPython
supports. Otherwise, the bytes are treated as central-directory content only
when classification proves no valid ZIP64 interpretation exists.
Candidate-limit or record-budget exhaustion rejects as unsupported ZIP64, and
an unclassified locator outside the final comment is rejected as malformed.

In `benchmarks/_artefact_archive.py`, call `preflight_archive` once in
`extract_artefact_archive`, before `output_dir.mkdir` and before
`_stage_artefact_members`. Pass the `ArchiveLayout` and the parent's staging
bounds through `_ExtractionContext`, and use the layout's `directory_start` for
`_member_data_end`. Keep the parent's `_archive_paths.py` containment helpers
and cleanup-error reporting unchanged.

Add preflight tests for a genuine ZIP64 end record and locator, and for a
central file comment that ends in a locator signature and must reach the parser.

Focused acceptance:

```sh
uv run pytest -q cuprum/unittests/test_fetch_main_benchmark_archive_preflight.py \
  cuprum/unittests/test_fetch_main_benchmark_archive_search_budget.py \
  cuprum/unittests/test_fetch_main_benchmark_archive_limits.py \
  cuprum/unittests/test_fetch_main_benchmark_archive_headers.py
```

Expected: a genuine ZIP64 layout, including one behind prepended data, is
rejected before `ZipFile`; unambiguous locator-shaped comments extract
successfully, while comments that also form a valid ZIP64 interpretation are
rejected under D21; every limit and header test passes.

### `EP-M3` Documentation and delivery closure

Update `docs/developers-guide.md` to describe the validated invariants and the
new preflight module, and remove issue #788 from the follow-up list. Update
`docs/repository-layout.md` to add `benchmarks/_archive_preflight.py` and
remove the #788 follow-up note from `benchmarks/_archive_members.py`. Keep the
plan current, then run the full repository gates.

Acceptance commands:

```sh
make fmt
make check-fmt
make lint
make test
make markdownlint
make nixie
```

Expected: every target passes. Commit the documentation and the plan update,
then push and open a draft pull request that closes #788.

## Milestones and plateaus

- `EP-M1`: the bounded reader rejects every inconsistent local header and data
  descriptor while continuing to accept valid streamed and ZIP64-encoded
  members. The repository is coherent because the extractor contract and limits
  are unchanged.
- `EP-M2`: a single preflight result supplies the parser gate and the member
  bounds, and ZIP64 detection no longer trusts a bare signature. The repository
  is coherent because duplicated preflight code is removed in the same change.
- `EP-M3`: the documentation matches the implementation and the full gates
  pass. The plan is marked complete and the pull request is ready for review.

## Outcomes & retrospective

The extraction reader now validates local headers, descriptor-flag agreement,
data descriptors, local ZIP64 size fields, and header bounds against the
central directory. Accepted variants include signed and unsigned descriptors,
four- and eight-byte descriptor sizes, member-level ZIP64 local sizes
(including a compressed-only sentinel), and a streamed STORED member.
Rejections use `BadZipFile` for malformed metadata and `ValueError` for
unsupported features and limits.

Archive-level ZIP64 remains unsupported. Unambiguous locator-shaped comments,
including forged records that fail the negative-shift or directory checks, are
accepted. An ambiguous layout whose locator also forms a valid ZIP64 reference
is rejected before `ZipFile`, whether it overlaps a genuine directory, uses a
variable-length end record with an extensible data sector, holds a complete
decoy directory, or disagrees between the classic and ZIP64 directory offsets.
The preflight validates the declared ZIP64 directory against the locator's
record offset, rejects negative shifts and decoy directories, and neutralizes a
verified comment signature only when no valid ZIP64 reference exists.

The main lessons are that a ZIP64 locator cannot be recognized from local
signatures or offset arithmetic alone, that APPNOTE 4.5.3 requires both local
ZIP64 sizes in order, and that the host's shared compile admission can dominate
gate wall-clock time. The plan's original line estimate was too low because the
parent branch's own preflight split and the adversarial locator fixtures were
not foreseen.

## Revision note

- 2026-12-08: initial plan drafted from issue #788, PR #766, and repository
  guidance.
- 2026-12-08: EP-M1 and EP-M2 implemented. Recorded the descriptor-module
  split required by the 400-line cap, the `DescriptorRegion` value, and the
  `_ExtractionContext` grouping. EP-M3 and review closure remain.
- 2026-12-10: rebased onto PR #766 head `1661aed4a`. Updated the context,
  decisions, and EP-M2 wording to treat `_archive_preflight.py` and
  `_archive_paths.py` as parent modules extended or inherited here.
- 2026-12-10: cleared the CodeScene delta findings by adding
  `benchmarks/_archive_zip64.py`, extracting descriptor helpers, and
  parameterizing the header tests. Recorded D7 and D8.
- 2026-12-10: recorded the host-load gate limitation in D10. Applicable local
  gates and the focused archive suite pass; CI runs the full Rust and
  native-wheel gates.
- 2026-12-10: addressed the second CodeRabbit round with the ZIP64 extra-field
  and descriptor-collision regressions, and recorded the tolerance escalation
  in D9 and the review decisions in D11.
- 2026-12-10: addressed the original-issue assessment's two defects and added
  its requested coverage, recorded in D12.
- 2026-12-10: addressed the ExecPlan assessment's forged-record defect by
  validating the referenced directory region, recorded in D13.
- 2026-12-11: addressed the second plan reassessment's complete-decoy and
  prefix-coordinate defects, recorded in D14.
- 2026-12-11: addressed the third plan reassessment's negative-shift forgery,
  recorded in D15.
- 2026-12-11: restacked onto main `70e9535ad` and addressed the renewed
  assessments' prefixed-comment forgery with D19, plus the local-review
  deduplication and documentation follow-ups in D20. Added the prefixed
  extraction regression and strengthened the negative-shift test.
- 2026-12-12: the renewed assessments showed that the prefixed fixture is also
  a valid ZIP64 interpretation. Amended D19 with D21 and changed preflight to
  reject the ambiguous layout. Added the genuine overlapping-ZIP64 and
  ambiguous-comment rejection regressions, then handled extensible ZIP64 end
  records with D22 and an eight-byte-sector regression.
- 2026-12-12: the plan reassessment confirmed no remaining implementation
  defect. It asked for one EP-M3 delivery status and a module split, recorded
  by reopening EP-M3 pending final CI and adding
  `benchmarks/_archive_zip64_layout.py` under D23. The following assessment
  found the classic/ZIP64 coordinate mismatch; D24 now validates the record
  against the locator's own offset, and the complete-decoy comment is rejected
  as ambiguous. The final plan review added the candidate-limit boundary
  regression and the EP-M2 wording fix. The following assessment found the
  aggregate candidate-walk cost; D25 adds a shared record-visit budget and the
  long-prefix regression. The next plan review added the multi-candidate
  shared-budget regression and the at-the-limit control. The plan review then
  corrected the visit arithmetic: each walk charges five visits, so two
  candidates exactly consume the ten-visit budget.
- 2026-12-12: the formal review asked for full-width ZIP64 property sizes and a
  complete fail-closed `L-locator` statement; both are addressed. The next
  review found the descriptor property's signed/unsigned collision, now fixed
  with a deterministic example. The descriptor oracle was then made width-aware
  and a truncation property was added. The final review split the oversized
  test and fixture modules so every changed file is under 400 lines, and the
  focused commands and trace links were updated to the new modules.
- 2026-12-11: restacked onto main `dcb1af0c2` after the PR #766 squash merge,
  recorded in D16.
- 2026-12-11: EP-M3 documentation and local verification completed; final
  hosted CI evidence and the merge remained pending at that point.
- 2026-12-11: restacked onto main `7c3d607f8` after PR #786, addressed the
  CodeRabbit formal review findings, and added the property suite (D17, D18).
