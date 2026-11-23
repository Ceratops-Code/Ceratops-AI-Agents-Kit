# Release Action

Open **Actions → Release → Run workflow** on GitHub. Choose `main`, enter
the final version (for example, `1.2.3`), and enter the exact source commit
from `main`. Ship all source and version changes before starting Release.

The Ubuntu job accounts for the full repository test suite. It reuses
matching final results from the newest suitable immutable release with
`check_summary.json` whose tag is in the tested commit's history. The runner
executes checks without a reusable pass. If a check fails, the publication
job stays blocked. Fix the source through Promote and Ship, then request
a release of the new commit.

After the suite passes, GitHub tags the exact tested commit and publishes
the release with `check_summary.json` attached. The workflow's temporary
copy expires after seven days. The attachment stays with the published
release. Ceratops release cleanup always retains the latest published
release containing that file, regardless of age.

If publication stops partway, re-run the failed job from the same Actions
run while its summary is available. It uses the existing tag and completes
the draft. A tag already pointing to a different commit requires a different
version. Report the version and release URL after publication, or the failed
job and its run URL.
