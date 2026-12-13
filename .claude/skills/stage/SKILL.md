---
name: stage
description: Report fleetctl's current build stage — its exit criterion, how close the repo is, what is out of scope, and any code already built ahead of it. Use when asked what stage the project is in or what is in scope for a stage.
argument-hint: "[stage id, e.g. S2]"
disable-model-invocation: true
---

Describe stage `$ARGUMENTS` if given, otherwise the current one.

1. Read the status table in the `build-stages` skill.
2. Report the stage, its exit criterion, and how close the repo is to meeting it.
3. List what is explicitly **out** of scope until a later stage.
4. Flag any code already in the repo that belongs to a later stage — building ahead is the failure
   this skill exists to catch.

Do not propose work from a later stage without saying so plainly.
