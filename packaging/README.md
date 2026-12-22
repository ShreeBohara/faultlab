# Building and checking a release

```bash
./packaging/build.sh            # both distributions, faultlab and effectsafe, into dist/
./scripts/check_install.sh      # build, install in fresh environments, run both tasks, prove the check can fail
```

Both need [uv](https://docs.astral.sh/uv/). Neither uploads anything or calls a model.

- Commit first: only a clean commit is built, so a forgotten file can neither ship nor hide.
- `pyproject.toml` (root) and `effectsafe/pyproject.toml` list what ships. Anything not listed stays out.
- Versions live in `faultlab/__init__.py` and `effectsafe/__init__.py`. `faultlab` pins `effectsafe` exactly, so change that
  pin together with the `effectsafe` version.
- `orders_checks/` holds the small package files around the orders checks. The checks themselves have one copy, in
  `backend/app`; the build copies three files from there byte for byte. `faultlab/referee/legacy.py` pins their sha256 and
  runs nothing else, so a deliberate change to one of the two contract files needs its new sha256 there.
- The check searches every file of the four archives for credentials, email addresses and folders on somebody's computer. It
  names the file and the rule, never the text it found.
- `expected_digests.json` holds the two task fingerprints. A change there means saved evidence names another task: never
  update it only to make a check pass.
- Build through `build.sh`. A wheel built straight from the `effectsafe/` folder has no licence file.
