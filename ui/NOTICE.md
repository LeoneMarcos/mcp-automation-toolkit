# Third-party material in the harness UI

Build-time tools (not shipped, not run by the harness): Tailwind CSS and `@tailwindcss/cli` 4.1.17
(MIT). The compiled `static/app.css` is generated from `ui/input.css`; see docs/harness.md.

Files served by the harness and copied from other projects:

| File | Source | License |
|---|---|---|
| `static/inter.woff2` | Inter Variable, latin subset, via `@fontsource-variable/inter` 5.2.8 | SIL Open Font License 1.1 (Copyright 2016 The Inter Project Authors, https://github.com/rsms/inter) |
| `static/icons.svg` | Selected icons from Lucide, via `lucide-static` 0.552.0 (`ui/make-icons.mjs`) | ISC (Copyright Lucide Contributors; portions Cole Bemis 2013-2023, MIT) |

The component classes in `ui/input.css` follow the anatomy and token names of shadcn/ui (MIT),
adapted to plain HTML. No code was copied from other component libraries.
