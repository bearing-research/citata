# Schema upgrades

A database that holds confirmed versions cannot be rebuilt from its files every time the schema changes, so every
change to `kb.sql`, `search.sql`, `bm25.sql` or `pg_search.sql` after the baseline comes with an upgrade here:

1. Change the schema file, so that `citata init` makes the new schema directly.
2. Add `<name>.sql` here: the statements that bring a database made before the change to the same state. It runs in
   one transaction. It must not weaken an append-only control (AGENTS.md, rule 6); where it has to disable a trigger
   to backfill a new column, it re-enables it in the same file. Where it touches an optional index, it checks
   `to_regclass('kb.search_bm25')` or `to_regclass('kb.search_text')` first.
3. Append `<name>` to `UPGRADES` in `citata/db.py` (the order they run in; names carry no number).
4. Add a test that makes the before state, runs `citata.db.upgrade`, and checks the result against a fresh database.

`citata init` records the baseline and every upgrade listed as applied. `citata upgrade` applies the missing ones
in order and records each. The servers refuse to start on a database whose upgrades differ from the code's.
