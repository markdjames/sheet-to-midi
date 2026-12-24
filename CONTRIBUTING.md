# Contributing

Bug reports, ideas and pull requests are welcome. For anything bigger than a small fix, open an
issue first so we can agree on the approach.

## Reporting a bad conversion

Recognition is done by [Audiveris](https://github.com/Audiveris/audiveris), so wrong or missing
notes are often a limit of its engine rather than a bug here. If the MusicXML looks right and
the MIDI is wrong, the bug is here.

Only attach scores you are allowed to share: public domain music in an edition that is also out
of copyright, or something you wrote yourself.

## Setting up

You need [uv](https://docs.astral.sh/uv/). [Running from source](README.md#running-from-source)
explains how to get Audiveris; most of the tests don't need it.

```sh
uv sync
uv run pytest
```

The tests that run the page's scripts need [Node](https://nodejs.org/), and are skipped
without it. Tests marked `audiveris` are skipped unless `AUDIVERIS_BIN` is set; CI runs them.

## Before opening a pull request

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

- Add tests for what you change. Fixtures must be small, and generated or public domain.
- Never copy Audiveris code into this repo or change the copy the app ships. It is AGPL-3.0, and
  this app only runs it as a separate program.
- The page has no build step and loads nothing from a CDN. Vendored scripts are listed, with
  their licences, in `src/sheet_to_midi/static/vendor/README.md`.

[CLAUDE.md](CLAUDE.md) describes how the code fits together. It is written for AI coding tools but
is the best overview for people too. It mentions Jira tickets and a "factory": those are the
maintainer's own automation, and you can ignore them.

By contributing you agree that your work is released under the [MIT licence](LICENSE).

## Releasing (maintainer)

1. Set `version` in `pyproject.toml`, run `uv lock`, and merge that to `main`. The "Mac app"
   workflow then builds and tests the app.
2. Tag the merged commit `v<version>` and push the tag, within 14 days, while the build is kept.
3. The Release workflow drafts a release with that build, Audiveris's source and checksums. Check
   it on the Releases page, write its notes and publish it.
