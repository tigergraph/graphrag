# Phase 0 | Local GraphRAG baseline

28 December 2026 · Windows · GraphRAG 2.0.4 · `b4bda957a812` · `feature/tigergraph-chat-history`

**Phase 0 complete.** The original 2.0.4 deployment at [localhost](http://localhost/) passed login, provider tests, multi-turn chat, recall after a browser refresh and trace export. The operator confirmed the SQLite database and four server trace files. The live containers came from the sibling checkout at the same commit. The separate Compose override for this fork was validated offline only.

The goal is to exercise the original chat path and locate its records before any changes to persistence. The assignment and proposed design are background material. No migration, access-control change, ingestion or agent change is part of this run.

## Repository and machine

The [README](../../../README.md#prerequisites) requires Docker with Compose or Kubernetes, TigerGraph 4.2+ and a usable model provider for completion and embedding. For this Windows setup, Docker Desktop uses WSL 2 and Linux x86-64 containers. The [root Compose file](../../../docker-compose.yml) builds from this fork and leaves TigerGraph commented out. The [tutorial Compose file](../../../docs/tutorials/docker-compose.yml) includes Community Edition 4.2.2. Using the existing database avoids a second database process and a full database import.

| Component | Role | Existing loopback port | Separate Phase 0 port |
| --- | --- | ---: | ---: |
| nginx | Serves the UI and proxies the API and WebSocket | 80 | 18080 |
| `graphrag-ui/` | React chat, setup and trace views | 3000 | 13000 |
| `graphrag/` | FastAPI authentication, chat and trace handling | 8000 | 18000 |
| `ecc/` | Document processing, extraction and graph building | 8001 | 18001 |
| `chat-history/` | Go service for conversations, messages and feedback | 8002 | 18002 |
| TigerGraph Community 4.2.2 | Authentication, graphs and vector search | 14240 | shared |
| Ollama | Local model endpoint | 11434 | shared |

`common/` provides the shared Python configuration, models, prompts and database clients. `docs/tutorials/` contains deployable examples and `docs/data/` contains the optional demo archive and JSONL. `report-service/`, Kubernetes, MCP servers, external SQL databases and a host Go toolchain are outside this Compose path. Python and Node run inside the images. Host Python 3.11+ is useful for the optional demo.

**Found locally** — Git 2.51.0, Docker 28.5.2, Compose 2.40.3, Ubuntu and Docker Desktop under WSL 2, 22 Docker CPUs and roughly 15.4 GiB of Docker RAM. Windows had about 31.5 GiB of RAM and 246 GiB free on C at inspection. Python 3.13.9, Node 24.14.0 and Ollama 0.13.0 were available. The installed models were `llama3.1:latest` and `gpt-oss:20b`. A local Ollama embedding request with Llama 3.1 returned 4,096 values. This tests the interface only. A populated graph must use the embedding model and dimensions it was built with.

## Restart the verified local deployment

If the original containers are stopped, start the database first so the API can authenticate. Run these commands in PowerShell.

```powershell
docker start tigergraph
docker exec -it tigergraph bash -ic 'gadmin status'
docker exec -it tigergraph bash -ic 'gsql ls'
```

Verify that GSQL is online and check whether `PhaseZeroBaseline` exists. On the empty instance, GPE and GSE initially showed Warmup. Creating the empty graph brought both online. Only if the graph is missing, run `gsql "CREATE GRAPH PhaseZeroBaseline()"` inside the TigerGraph shell. Then start the remaining services and verify the API and history endpoint.

```powershell
docker start chat-history graphrag-ecc graphrag graphrag-ui nginx
Invoke-RestMethod http://localhost/ui/version
Invoke-RestMethod http://localhost:8002/
```

Sign in at [localhost](http://localhost/). In **Server Configuration > LLM Config**, use **Test Connection** to check provider access. The test makes real requests to the configured services. Keep the existing private configuration in place.

## Optional separate setup from this checkout

1. Start Docker Desktop in Linux container mode. Verify the engine, Compose plugin and ports before allocating another stack. A running project named `graphrag` already owned all six standard ports. It was started from the sibling checkout under `TigerGraph RAG\graphrag`, at the same Git revision. The API, ECC and UI reported 2.0.4. The Go image has no equivalent version endpoint.

```powershell
docker info --format '{{.OSType}} {{.Architecture}}'
docker compose version
docker compose ls
docker ps --format '{{.Names}} {{.Status}} {{.Ports}}'
ollama list
```

2. Reuse the existing TigerGraph instance. Check `http://127.0.0.1:14240/restpp/echo` and confirm a successful GraphRAG login before relying on database readiness. An HTTP response alone does not establish GSQL readiness. Use the existing TigerGraph login privately in the UI. To start an already created, stopped database container, run `docker start tigergraph`. For a clean machine without a database, follow the [standalone database instructions](../../../README.md#use-standalone-tigergraph-instance-if-preferred) with port 14240 bound to loopback. Never run the demo's full import against a shared database.

3. Start Ollama on Windows if it is stopped. Run `ollama pull llama3.1` only if that model is missing. Using a local model avoids copying a hosted provider key. The previous deployment has its own Gemini configuration. Leave it private. On Windows the two tracked files in `configs/` are plain-text Git symlink targets (36 and 44 bytes here). Use real files under the ignored `tests/history/baseline/runtime/` directory to keep the checkout intact. The following PowerShell creates those files from the repository root on a fresh setup. Skip this step when the runtime files already exist to preserve any local settings.

```powershell
New-Item -ItemType Directory -Path tests/history/baseline/runtime -Force | Out-Null
Copy-Item docs/tutorials/configs/nginx.conf tests/history/baseline/runtime/nginx.conf
$config = Get-Content docs/tutorials/configs/server_config.json -Raw | ConvertFrom-Json
$config.db_config.hostname = 'http://host.docker.internal'
$ollama = 'http://host.docker.internal:11434'
$config.llm_config = @{
  token_limit = 0
  authentication_configuration = @{}
  embedding_service = @{
    embedding_model_service = 'ollama'
    model_name = 'llama3.1:latest'
    base_url = $ollama
    dimensions = 4096
  }
  completion_service = @{
    llm_service = 'ollama'
    llm_model = 'llama3.1:latest'
    base_url = $ollama
    model_kwargs = @{ temperature = 0 }
    prompt_path = './common/prompts/openai_gpt4/'
  }
}
$config | ConvertTo-Json -Depth 12 | Set-Content -Encoding Ascii tests/history/baseline/runtime/server_config.json
```

4. Validate the merged service definitions and start the separate project. The [override](compose.local.yaml) supplies distinct names, loopback ports and configuration mounts. It preserves the default history and trace locations. Docker Desktop resolves `host.docker.internal` to the Windows host. The five application services communicate by Compose service name. The commands use cached images to avoid replacing the running project's image tags.

```powershell
$stack = @('compose', '-p', 'tg-assignment-phase0', '-f', 'docker-compose.yml', '-f', 'tests/history/baseline/compose.local.yaml')
docker @stack config --quiet
docker @stack up -d --no-build --pull never
docker @stack ps
Invoke-RestMethod http://127.0.0.1:18080/ui/version
Invoke-RestMethod http://127.0.0.1:18002/
```

On a fresh install, acquire matching release images first. Check the versions returned above because the repository uses mutable `latest` tags. Use `docker @stack stop` and `docker @stack start` to preserve the same containers. Avoid `down`, removal or forced recreation if the chat or trace records matter.

## How to repeat the functional check

1. Open [the verified deployment](http://localhost/) or [the optional separate stack](http://127.0.0.1:18080/) and sign in. Select `PhaseZeroBaseline` or create it through Setup if absent. An empty graph is sufficient for a greeting with the agent's direct-response path. It cannot validate document retrieval.
2. Start a new conversation and send “Hello! Please say hello in one short sentence.” A successful answer and a recorded error are distinct outcomes. Check both the text and the trace.
3. Reload the page, reopen the conversation and compare the prompt and reply. The list comes from `GET /ui/user/{user_id}`, and the contents from `GET /ui/conversation/{conversation_id}`. Verify the system message points to the user message via `parent_id`.
4. Open Trace Logs as the same superuser who sent the turn. Match `GET /ui/trace/{message_id}` to the **system** message, conversation, prompt and answer. Check elapsed time, steps and any error. A successful HTTP status alone is insufficient.
5. Keep credentials, full traces and chat exports private. Use INFO logging. Do not put keys in tracked configuration, terminal history or this report.

## What the original application stores

- [UI routes](../../../graphrag/app/routers/ui.py) implement HTTP queries and WebSocket chat. They write a user message, run the agent, write a system message and save a trace. History write errors are caught, so a reply by itself cannot demonstrate persistence.
- [The Go service](../../../chat-history/main.go) reads `CONFIG_FILES`. Its [config struct](../../../chat-history/config/config.go) expects `chat_config`, matching the tutorial JSON. The README's example uses a different section name. [GORM with SQLite](../../../chat-history/db/db.go) stores conversations and messages in `/app/chats.db`. [History routes](../../../chat-history/routes/routes.go) use the Basic username for identity. This is an observation about the existing trust boundary. No adversarial tests were run.
- Traces are JSON files under `TRACE_LOGS_DIR`, by default `/code/trace_logs/<message_id>.json`. On save the service attempts to clean up files over 30 days old. Reads require both superuser status and matching ownership. Application request logs are separate.
- The Compose mounts cover configuration and the TigerGraph data volume. The SQLite file and trace directory sit in their respective container writable layers. Restarting the same containers can retain them. Recreating containers can lose them even when the TigerGraph volume survives.

## Recorded observations

| Check | Evidence |
| --- | --- |
| Original local stack | Six containers were already up. nginx, UI version, API OpenAPI, ECC version, chat-history health and TigerGraph REST++ echo all returned HTTP 200. |
| Application login | `POST /ui/ui-login` succeeded. The login had the trace-reading role. `GET /ui/admin/embedding_store_status` reported `ok`. The first login showed zero graphs. |
| Graph selection | Requested the empty graph `PhaseZeroBaseline` through the UI API. The create request timed out after 155 seconds, but a separate login returned the new graph. No demo import was performed. |
| First chat attempt | The authenticated WebSocket returned a conversation ID. The response stalled, the direct history lookup returned zero rows at the time checked and there was no trace directory yet. This attempt did not establish persistence. |
| Diagnosis | A temporary container stayed in Created state. Docker networking operations and an API thread were blocked in Linux `netlink_dump`. The configured hosted model did not return an answer. No inference about key validity can be drawn. |
| Local model | A direct localhost Ollama generation request with the synthetic prompt returned HTTP 200 and a nonempty response in 11.36 seconds. This isolates the provider test from GraphRAG. |
| Existing trace tests | 7 error-trace, 25 structural-trace and 9 trace-output tests passed in the 2.0.4 API image. These checks cover code paths independently of provider availability. |
| Separate deployment | Validated the Compose merge and confirmed all five published ports bind to 127.0.0.1. Git ignored the runtime files and the tracked application tree was unchanged. |

The tests were run from the fork via standard input in separate Python processes. To repeat with the default container, run the following from the repository root. Change the container name to `phase0-graphrag` to use the isolated stack.

```powershell
foreach ($suite in 'test_chat_error_trace','test_structural_trace','test_trace_output_note') {
  Get-Content -Raw -Encoding UTF8 "graphrag/tests/$suite.py" |
    ForEach-Object { [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($_)) } |
    docker exec -i -e PYTHONDONTWRITEBYTECODE=1 graphrag python -c "import base64,sys;exec(compile(base64.b64decode(sys.stdin.read()),'test.py','exec'))"
}
```


## Recovery and live validation on the original stack

After Windows restarted WSLService, the operator confirmed that WSL 2 and Docker were responding again. The six original containers were stopped. Starting the existing TigerGraph container and then the five application containers restored the original deployment at http://localhost/. The separate Phase 0 Compose project above is an optional setup, not the source of the live results.

1. The operator confirmed the login page and API/ECC version 2.0.4. The Gemini connection tests passed for completion, chat and embeddings. The embedding model was reported as `gemini-embedding-001`. The exact chat model ID was not verified from the export.
2. After recovery, `gsql "ls"` listed no graphs despite the earlier login result. The operator ran `gsql "CREATE GRAPH PhaseZeroBaseline()"` and verified the new empty graph with `gsql "ls"`. All 16 services were Online and Running, including GPE and GSE. No documents were ingested.
3. The UI showed a successful introduction and name recall. The downloaded follow-up trace shows that the chatbot used history and recalled the correct name. The lookup output contained three prior query/response pairs, including one earlier error response followed by two successful exchanges. The earlier error's cause is unknown.
4. The export reported 2.278 seconds total, with Entry at 1,653 ms, Lookup History at 2 ms and Generate Answer at 621 ms. It recorded 1,953 input and 46 output tokens. The lookup time measures the agent step, not SQLite latency. This is a single observation, not a benchmark.
5. The [trace UI](../../../graphrag-ui/src/pages/TraceLogs.tsx) constructs the export and generates its own session label. Its history evidence is in the Lookup History output. The UI can fall back to navigation state, so the export alone cannot establish disk persistence or prove a browser reload occurred. It includes earlier chat content and should remain private.

**Browser refresh passed** — The operator confirmed that the chatbot correctly recalled the name after a browser refresh. This verifies continuity across a page reload. A container restart was not tested with this conversation.

### Storage verification passed

The operator ran the following commands against the original containers on 28 December 2026. These checks show file metadata without exposing conversation contents.

```powershell
docker exec chat-history ls -lh /app/chats.db
docker exec graphrag sh -c 'ls -lt /code/trace_logs/*.json | head -5'
```

| Container | Observed storage | Evidence |
| --- | --- | --- |
| `chat-history` | `/app/chats.db` | SQLite file, 32 KiB, modified at 07:18 |
| `graphrag` | `/code/trace_logs/*.json` | Four UUID-named JSON files from 07:13 to 07:18, ranging from 1,161 to 5,869 bytes |

The listing establishes the storage locations. The timestamp-based export was not matched to a specific server UUID. The baseline covers browser refresh and server-side file presence. It does not establish durability across container replacement. No application source, history schema or authorization behavior was changed.
