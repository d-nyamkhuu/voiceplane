## What and why

<!-- What does this change, and what problem does it solve? Link the issue if there is one. -->

## How it was tested

<!-- Commands you ran, and anything you checked by hand (kind cluster, dashboard, a real call). -->

## Checklist

- [ ] `make lint` and `make test` pass, with tests added for new behaviour or the bug fixed
- [ ] `make helm-lint` passes (if `charts/` changed)
- [ ] `cd dashboard && npm run lint && npm test && npm run build` passes (if `dashboard/` changed)
- [ ] Schema changes in `db.py` come with an Alembic revision
- [ ] Docs under `docs/` or `README.md` are updated, and `CHANGELOG.md` for user-visible changes
