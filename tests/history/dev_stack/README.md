# Phase 1.5 | Fork development deployment

The [Phase 0 report](../baseline/README.md) describes the original local deployment. The [codebase map](../../../CODEBASE_MAP.md) identifies the chat and trace paths exercised here. Run the following commands from the fork root using PowerShell with Docker Desktop running in Linux container mode.

## Build and launch

1. Build the four application images with [Build-DevImages.ps1](Build-DevImages.ps1). The script packages tracked regular files from the requested commit, uses the existing Dockerfiles and assigns a tag that contains the commit and build timestamp. The build context excludes private runtime files. On Windows the source snapshot skips repository symlinks. The Dockerfiles copy the actual source directories and Compose mounts runtime configuration separately. The script requires Git, Python 3.12 or newer and Docker Compose.

```powershell
.\tests\history\dev_stack\Build-DevImages.ps1
```

2. On first setup, copy the configuration from the original running API container directly into the ignored development directory. Use the same local database and LLM credentials. The copy contains secrets. Limit access to the workstation account and keep the file out of logs, chat and Git. The original setup used global model settings and had no per-graph server configuration.

```powershell
$destination = 'tests/history/dev_stack/runtime/configs'
New-Item -ItemType Directory -Force $destination | Out-Null
if (Test-Path "$destination/server_config.json") { throw 'A development config already exists' }
docker cp graphrag:/code/configs/server_config.json "$destination/server_config.json"
if ($LASTEXITCODE) { throw 'Could not copy private local configuration' }
Copy-Item docs/tutorials/configs/nginx.conf "$destination/nginx.conf"
@'
import json
from pathlib import Path
p = Path("tests/history/dev_stack/runtime/configs/server_config.json")
config = json.loads(p.read_text(encoding="utf-8-sig"))
config["db_config"]["hostname"] = "http://host.docker.internal"
config["graphrag_config"]["chat_history_api"] = "http://chat-history:8002"
config["graphrag_config"]["enable_consistency_checker"] = False
for key, path in {"apiPort":"8002","dbPath":"/data/chats.db","dbLogPath":"/data/db.log"}.items():
    config["chat_config"][key] = path
p.write_text(json.dumps(config, indent=2)+"\n", encoding="utf-8")
print("Private runtime configuration prepared.")
'@ | python -
if ($LASTEXITCODE) { throw 'Could not prepare development configuration' }
git check-ignore "$destination/server_config.json"
```

3. Load the build record and start the isolated project. The [Compose override](compose.dev.yaml) places the API, ECC, UI and nginx on ports 18000, 18001, 13000 and 18080 on loopback. The history service uses port 8002 inside the project network. TigerGraph is shared through Docker Desktop’s host gateway. SQLite and traces have separate named volumes scoped to the development project.

```powershell
$build = Get-Content tests/history/dev_stack/runtime/build.json -Raw | ConvertFrom-Json
$env:PHASE15_TAG = $build.tag
$env:PHASE15_REV = $build.revision
$env:PHASE15_SOURCE = $build.source
$compose = @('compose', '-p', 'tg-assignment-dev', '-f', 'docker-compose.yml', '-f', 'tests/history/dev_stack/compose.dev.yaml')
docker @compose config --quiet
docker @compose up -d --no-build --pull never
docker @compose ps
Invoke-RestMethod http://127.0.0.1:18080/ui/version
```

4. Open [the development UI](http://127.0.0.1:18080/) and sign in with your existing local TigerGraph credentials. Use the existing `PhaseZeroBaseline` graph. Send two synthetic turns in one conversation, then verify the history list, message detail and trace. Use the owning superuser to read traces. Check that the prior messages and trace remain available after restarting the development project.

## Verify, restart and rebuild

Check that each development container's immutable image ID matches its tag and that the image carries the source revision.

```powershell
foreach ($service in 'graphrag','graphrag-ecc','chat-history','graphrag-ui') {
    $ref = "graphrag-fork/${service}:$env:PHASE15_TAG"
    $running = docker inspect --format '{{.Image}}' "tgdev-$service"
    $built = docker image inspect --format '{{.Id}}' $ref
    $labels = docker image inspect --format '{{json .Config.Labels}}' $ref | ConvertFrom-Json
    $revision = $labels.'org.opencontainers.image.revision'
    if (!$running -or !$built -or $running -ne $built -or $revision -ne $env:PHASE15_REV) {
        throw "Image mismatch for $service"
    }
    "$service $running $revision"
}
```

For a same-image restart, restart the application services first. Check that the API and UI respond, then restart nginx so it resolves the current upstream addresses. The first attempt to restart all five services together returned HTTP 502 through nginx even after the direct API recovered. Restarting only development nginx restored the proxy route.

```powershell
docker @compose restart chat-history graphrag-ecc graphrag graphrag-ui
# If either check fails during startup, wait briefly and repeat it.
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:18000/openapi.json | Select-Object StatusCode
Invoke-RestMethod http://127.0.0.1:13000/version.json
docker @compose restart nginx
Invoke-RestMethod http://127.0.0.1:18080/ui/version
```

For a future build, rerun the build script, reload the new build record and rerun `up` for the development project. Applying new image tags recreates the affected **development** containers. The named volumes retain their history and traces. Restarting alone retains the current image. Use the same project name to retain the same volumes.

## Validation results

The development stack is running on [localhost port 18080](http://127.0.0.1:18080/). All four image IDs matched the running containers and carried revision `b4bda957a812c1f27db0711c42328697fbef729c`. Their common tag is `dev-b4bda957a812-20261228143508`. Docker reused eligible build layers. Nginx uses the original base image in a separate container.

| Service | Running image ID prefix |
| --- | --- |
| GraphRAG API | `sha256:f35c194f6af5` |
| ECC | `sha256:9e6bb4523512` |
| Chat history | `sha256:df97b3f5dfbe` |
| React UI | `sha256:affef60d3a1f` |

| Check | Observed result |
| --- | --- |
| Isolation | Five development containers ran on a separate Compose network. The Go history service had no host port. All six original container and image IDs matched before and after validation. |
| Health and configuration | nginx served the UI shell and static version JSON with HTTP 200. The API and ECC reported 2.0.4. TigerGraph and the Go history endpoint responded from inside the development API container. The copied configuration used `gemini-3.5-flash-lite` for completion and chat and `gemini-embedding-001` for embeddings. |
| Login | `POST /ui/ui-login` returned HTTP 200 and listed the existing `PhaseZeroBaseline` graph for the trace-owning superuser. |
| Chat | Classic and Agentic both answered an introduction and correctly recalled the fictitious name on the second turn through the UI WebSocket. An earlier Agentic run with a different synthetic code had one unanswered turn and failed recall. The equivalent name scenario passed on retry. |
| History and trace | Each successful run appeared in the user list. Detail returned two user and two system messages, with correct reply parent links. Both traces returned HTTP 200 and matched the expected conversation, system message and owner. |
| Restart persistence | After restarting the five development containers and restoring nginx, fresh authenticated HTTP calls retrieved the same Classic message IDs, parent links and both trace records. A new WebSocket resumed that conversation, recalled the name and produced another trace. SQLite was observed at `/data/chats.db`. |

The first Windows build archived `VERSION` with CRLF. The UI published a trailing carriage return in its version field, which caused the API version summary to report the UI version as `unknown`. The UI served normally and its running image ID was verified separately. The rebuild script disables that conversion, and the resulting Git archive was verified to contain the LF version file. The running build still has the metadata discrepancy.

The validation used the browser-facing HTTP and WebSocket endpoints and checked the UI assets. Browser clicks, container replacement, populated-graph retrieval and a separate embedding request were outside the checks performed. Application source and the original containers and storage were left intact.
