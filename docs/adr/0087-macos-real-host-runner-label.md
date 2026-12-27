# ADR-0087: macOS real-host runner label

- Status: Accepted
- Date: 2026-12-26
- Tracks: #3802
- Supersedes: ADR-0075 (runner-label clause only)
- Related: ADR-0075

## Context

ADR-0075 specifies `hephaestus-codex-realhost` in its clean-host evidence
runner-label clause. The macOS evidence lane and its operator enrollment use
`hephaestus-isolation-realhost`. ADR-0075 is Accepted and cannot be edited.

## Decision

`hephaestus-isolation-realhost` supersedes only the runner-label clause in
ADR-0075. The clean-preflight and real-host evidence jobs use this sole custom
runner label with the standard `self-hosted`, `macOS`, and `ARM64` labels.
Every other ADR-0075 decision remains unchanged.

## Alternatives considered

- Edit ADR-0075. Rejected because an Accepted ADR is immutable.
- Keep `hephaestus-codex-realhost`. Rejected because the evidence lane uses
  `hephaestus-isolation-realhost`.

## Consequences

The repository CI operator enrolls the clean bare-metal Apple Silicon evidence
runner with `hephaestus-isolation-realhost`. The former custom label does not
select this evidence lane. ADR-0075 remains the authority for every other
clause.
