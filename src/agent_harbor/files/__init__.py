"""`harbor-files`: the caller-neutral file pipeline core (the design notes, FP phase 1 part 1).

One LaunchAgent service (miniowner, gui/<uid>) that owns `files.sqlite` (internal disk) and is
the only Agent Harbor process that writes the file library on HomeData.

    caller --spool/API--> front (hash, real type, dedupe, land in inbox)
                          -> lanes (W9, files/lanes/: PDF + image, file_enrich via the worker)
                          -> exit (rules seam, proposal, decision, copy + verify, .meta.json,
                                   delete inbox copy only after the filed hash verifies)
                          -> catalog (FTS5) + index files

Modules:
  settings     paths and limits (FilesConfig)
  store        files.sqlite connection + its own numbered migrations (files/migrations/)
  paths        scopes and every HomeData path, built by code only
  callers      caller registry, per-caller tokens (Keychain), scope checks
  homedata     UUID guard + bounded (timeout) HomeData calls, fail closed
  spool        hand-off files in (`spool/files-in/<caller>/`) and events out (`files-out/`)
  front        ingest: validate, hash, type, dedupe, land
  exit         rules seam -> proposal -> decision -> file with verified hash
  catalog      FTS5 search and reads, always filtered by the caller's scopes
  index_files  INDEX.md / INDEX.csv per scope and category
  resources    memory / swap / disk gates and one-heavy-step-at-a-time
  rules        the RuleLookup seam (rules live in agent.sqlite, table `rule`, domain 'files'; W22)
  service      the loop (spool scan, resume, index rebuild, prune)
  api          localhost HTTP API (127.0.0.1 only, bearer token per caller)

Night 1 (2026-10-27): merged but OFF. Nothing installs or loads the LaunchAgent; W11 does in night 2.
"""
