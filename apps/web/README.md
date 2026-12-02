# Localized public website

The Astro build reads the seven JSON documents under `release/current`. The included snapshot uses the fictional Vorntek equipment catalogue and contains English, French and Arabic routes. The root site and Chinese pages share its stylesheet, public inquiry form and assets.

With Node 22.23.4 or later, run the following commands from this directory.

```sh
npm ci
npm run build
npm run stage
```

The staging command copies the generated pages into `../website` and tracks them in `snapshot-routes.json`. The normal Docker build serves those files. To generate a new example snapshot for comparison, run `python scripts/example_release.py <new-directory>`.
