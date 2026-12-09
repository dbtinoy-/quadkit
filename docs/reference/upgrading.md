# Upgrade and migration guide

How to move between Quadkit versions deliberately. The policy this page
operationalizes lives in the [support matrix](support-matrix.md) (stability
tiers, deprecation windows); the compatibility rules live in
[stability](stability.md).

## Routine minor upgrade

1. **Read the release notes** for every version you cross — deprecations
   are announced there first, before removal.
2. **Resolve compatible per-package releases.** Choose each distribution's
   released version, honor dependency bounds, and regenerate the application
   lockfile. Different version numbers are expected; equal numbers alone do
   not prove compatibility. Do not replace unavailable API floors with older
   packages or placeholders.
3. **Run your test suite before anything else.** Consult the exact candidate's
   wheel and hosted-CI receipts; a checkout or a passing local suite alone does
   not establish release readiness.
4. **Sweep deprecation warnings** emitted by your suite; each one names
   the replacement. A deprecated API stays functional for at least one
   full minor series, so you can migrate incrementally.
5. **Re-run the starter-template discipline**: config schema changes, if
   any, fail fast at boot with the offending section named — run one boot
   locally (`quadkit run` or your `main()`) rather than discovering it in
   production.

## Shared wheel namespace ownership

Older distributions may both own `quadkit/py.typed` or
`quadkit/ai/__init__.py`. Installing or uninstalling one can overwrite or
remove a file used by another. New candidate wheels assign the root marker to
`quadkit` and the AI initializer to `quadkit-ai`; AI leaf wheels provide their
own subpackages and type markers without owning the shared files. The AI root
API, such as `quadkit.ai.AIModule`, requires `quadkit-ai`; leaf-only installs
expose their leaf namespace but not that root API.

For cutover, **create a fresh environment**, install a mutually compatible,
published set of new wheels, verify the installed module paths and required
imports, then deploy the tested environment. Do not mix old overlapping wheels
with new wheels or assume an in-place upgrade/uninstall preserves shared files;
rebuild rather than reusing an environment that has held old distributions.
Check release notes and index availability first: source candidate versions do
not prove publication. The wheel ownership check compares archive paths and
normalized library destinations; it does not prove all installer, platform,
generated-entrypoint, or dependency interactions safe.

## Major version upgrade

Major versions may remove previously deprecated APIs. The sequence is the
same as above, plus:

- Expect to act on every deprecation warning your last passing suite
  printed on the previous major; they are the exact migration list.
- Re-check the [support matrix](support-matrix.md) — Python version floors
  can move on major versions.
- If you pinned integration extras, re-resolve them; extras are validated
  in CI but third-party pins may tighten.

## Staying current by construction

Release requirements include wheel build, clean-env install, module import
walk, public tests, docs accuracy gates, and starter templates from the exported
tree. Consult dated receipts rather than assuming a candidate has passed them.
CLI environment checks and assisted upgrades are
[roadmap candidates](../governance/roadmap.md) —
until they land, the five steps above are the supported path. Whether a
configuration is supported can also be verified against the
[secure configuration](../security/secure-configuration.md) checklist
after any upgrade touching deployment inputs.
