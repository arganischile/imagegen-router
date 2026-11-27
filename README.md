# imagegen-router

A tiny, dependency-free Python CLI that generates images with **quota-aware fallback**:
it uses your Codex CLI image generation while you have quota (cost: $0), and the moment
Codex answers "usage limit reached" it switches to the APIMART image API (`gpt-image-2`)
**without interrupting a running batch**. When Codex's reset time passes, it tries Codex again.

*Español: router de generación de imágenes. Usa Codex mientras haya cuota y salta solo a APIMART cuando se agota, sin cortar la tanda.*

## Why

Batch image jobs (ad creatives, product shots, textures) die halfway when a subscription
quota runs out, and every retry against an exhausted quota wastes ~20 s. This tool:

- detects the quota-exhausted message and **parses the reset time** from it,
- stores it in a small `state.json` so every worker thread (and later runs) skip the dead lane,
- re-does *that* image on the fallback lane and continues the batch,
- infers the image size (`1024x1024`, `1024x1536`, `1536x1024`) from the aspect ratio mentioned in the prompt (`9:16`, `4:5`, `16:9`, "vertical", "landscape"...).

Standard library only. Python 3.8+. Windows, macOS and Linux.

## Install

```bash
git clone https://github.com/arganischile/imagegen-router
cd imagegen-router
cp .env.example .env      # put your APIMART_API_KEY in it
```

Requirements: the [`codex`](https://github.com/openai/codex) CLI on your `PATH`
(optional: without it, everything goes through APIMART) and an APIMART key for the fallback.

## Usage

Single image:

```bash
python imagegen.py --prompt-file hero.txt --out out/hero.png
python imagegen.py --prompt "a red ceramic mug, studio light, 4:5" --out out/mug.png
```

Batch: a `_targets.json` mapping image name → output path, and one `<name>.txt` prompt per image next to it:

```json
{ "hero": "out/hero.png", "mug": "out/mug.png" }
```

```bash
JOBS=5 python imagegen.py --targets _targets.json --all       # everything
JOBS=5 python imagegen.py --targets _targets.json --missing   # only files that don't exist yet
python imagegen.py --status                                    # which lane is active, when Codex returns
python imagegen.py --reset                                     # forget the block, retry Codex
```

Environment variables: `JOBS` (parallelism, default 5), `IMAGEGEN_FORCE=codex|apimart`,
`IMAGEGEN_APIMART_MODEL`, `APIMART_API_KEY`.

As a library:

```python
from imagegen import generate
lane = generate("a red apple, 1:1", "apple.png")   # "codex" | "apimart" | None
```

## Tests

```bash
pip install pytest
pytest
```

## Notes

- Never commit your `.env`; it is git-ignored.
- The tool does not evade any limit: it just uses a second, paid provider you configure when the first one tells you its quota is over.
- Prompts are passed verbatim, as UTF-8.

## Contributing

Issues and PRs welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). Ideas: more fallback providers,
a config file, retries with backoff, a `--dry-run`.

## License

MIT
