# Changelog

## [2.1.0]

### Changed
- **The Agentic engine answers with a Deep Agent by default.** The Deep Agent chooses its tools as it goes, keeps a to-do list for questions with several parts, and can hand research on graph data or on documents to helper agents. When nothing it finds directly answers the question, it says so, and any further help is marked as general guidance. The same applies when a question quotes an error message, setting or identifier that no search result contains. Instructions for one graph go in the new **Deep Agent** prompt under *Customize Prompts*. It uses the GraphRAG searches, read-only TigerGraph lookups and the graph's MCP tools, as the signed-in user. The new `agent_engine` setting selects the agent: `"default"` (the Deep Agent; used when the setting is absent), `"deepagent"` or `"legacy"`. To keep the Planned / Reactive agent, set `agent_engine` to `"legacy"`; `agent_style` and the planner settings apply only to that agent.
- **Uploaded and downloaded files are kept in the configs folder.** The files were kept inside the graphrag container and were lost when the container was recreated, for example on an upgrade. They are now kept in `configs/graph_docs/uploads/<graph>/` and `configs/graph_docs/downloads/<graph>/`, on the configs volume that every deployment mounts. Files kept by an earlier release are not moved.
- **A document's id includes the file extension.** Files with the same name and a different extension, such as `notes.md` and `notes.pdf`, got the same document id, and the second replaced the first. The id is now the full file name in lowercase; a file in a subfolder gets its path, with the folders joined by `__` (`2023__q1.pdf`). Documents ingested with an earlier release keep their ids; Stored Files shows their files as older versions, which can replace them.
- **Chunk section paths and summaries are stored in their own fields.** Each chunk's text started with its section path, so entity extraction treated the path as content, and a name in every path, such as the company name, became an entity linked to nearly every chunk. The chunk summary made during extraction was used for the embedding and then discarded. Chunk text now holds only the body; the section path and the summary are stored separately. Extraction reads the body only, the embedding uses the path, the summary and the body, and search results still show each chunk's section path. Graphs created before this release keep the previous form until they are updated in the Migration Assistant.
- **Classic and Planned agent answers separate the knowledge graph from general guidance.** When the retrieved passages were only related to the question, such as a similar error or a nearby topic, the answer presented them as the answer, and a setting that no passage mentions was reported only as missing from the context. The answer now says when the knowledge graph does not cover a question, puts any further help under "General guidance (not from the knowledge graph)", and says when the knowledge graph has no record of a named setting, field, API or command.
- **Service images are built on Python 3.13 and Debian 13.** The graphrag, graphrag-ecc and report-service images were built on Python 3.11.9 and Debian 12.7 from 2024, and each build had to download and install many system updates. They now use Python 3.13 on Debian 13. The UI image uses Node.js 24, and the chat-history image runs on Debian 13. numpy 2 is used in place of numpy 1.
- **Graph setup with a pasted schema checks it first and installs the queries once.** The setup installed every query before the domain schema existed, changed the schema under them, then installed the retrievers again one at a time, and its log was silent for many minutes. A pasted schema with an error, such as an edge to a vertex type it does not define, now stops the setup before the graph changes. The queries are installed in one batch after the domain types and connections exist, and the log shows when each setup step starts and ends.
- **GraphRAG Configuration chooses the agent of the Agentic engine.** The Deep Agent or the legacy Planned and Reactive agents could only be chosen in the configuration file. **Agent** under *General Settings*, next to **Answer Engine** at the top, now chooses them (`agent_engine`).
- **Customize Prompts shows the prompts the current settings use.** The page listed every prompt, including those of engines a graph does not use. Prompts are now grouped into Ingestion, Answers and Agents, and prompts that the Answer Engine and Agent settings do not use are hidden until **Show all prompts** is selected.
- **The Upload tab adds files and folders together.** Choose Files and Choose Folder each replaced the selection, so files and folders could not be uploaded in one go. **Add Files or Folders** adds files or a folder to the selection, and files and folders can be dropped onto the tab together.
- **`cypher_max_attempts` counts query runs, and its default is `5`.** The setting counted every generated query, also one that failed the query check and never ran. It now counts the generated queries that run (default `5`, was `10`); twice as many may be generated and checked. A query that times out runs once more with three times the time limit, and a query that returns no rows goes back to the model once.
- **The `openai` package is no longer held below version 3.** Regenerate actions could fail with "Event loop is closed" with `openai` 3.14.1 and later, so 2.0.4 held the package below version 3.
- **GraphRAG sends no sampling settings to Gemini models that ignore them.** Gemini 3.5 Flash-Lite, Gemini 3.6 and later, and Gemini 4 models ignore `temperature`, `top_p` and `top_k`, and Google says later models will reject them. GraphRAG now leaves these settings out for these models. Gemini 3 models before 3.6 can repeat text in a loop below temperature 1.0, and GraphRAG raised it to 1.0 only for agentic planning. They now use 1.0 for every call when a lower value is configured, as Google recommends.

### Added
- **GSQL queries as agent tools.** A question that a fixed GSQL query answers well was still answered with a generated query or a document search. A graph admin can now register GSQL queries as tools that the Deep Agent and the Planned and Reactive agents call by name. A query first gets a tool description: a `[GRAPHRAG_TOOL]` block with `Returns:`, `Use for:` and optional `Do not use for:` and `Output:` lines, written in TigerGraph or on the new **Query Tools** card, with a description for each parameter. On the same card, **Discover queries** lists the graph's queries whose description is valid and the others with the reason they were skipped, and an admin registers the ones to use. The registered tools are saved in `configs/graph_configs/<graph>/query_tools.json` with their parameters, so the agents find them without a TigerGraph call. Discover marks a registered tool whose query changed or was dropped. The card can also create a new query from its GSQL and install it then or later; installing could take a few minutes. A query that is not installed runs in interpreted mode, and an installed one runs faster. A query name can have at most 48 characters, and the queries that GraphRAG installs itself cannot become tools. Only a query that TigerGraph reports as read-only can be registered, and a registered tool whose query can now change data is not run. Tools run as the signed-in user, within the query time limit (`default_timeout`).
- **The Planned and Reactive agents and the Deep Agent prefer a matching registered query tool.** When a graph has registered query tools, their prompts describe them and say to use one when its description matches part of a question, with other tools for the remaining parts. The planner also writes each document search as a full question for that part only, on every graph that uses the Planned agent.
- **GSQL as the query language, chosen on the GraphRAG Configuration page.** The language of generated graph queries was set only with the `USE_CYPHER` environment variable, and with it off, a question that no installed query answered got no generated graph query. A new **Query Language** choice under *General Settings*, for all graphs or for one graph, selects openCypher or GSQL. With GSQL, every answer engine writes a read-only GSQL query, checks it with TigerGraph and runs it, the way it does with openCypher, and the Deep Agent gets a `run_gsql_query` tool that runs read-only GSQL it writes itself. A query that changes data or writes files is not run. New setting: `use_cypher` (default `true`); it takes precedence over `USE_CYPHER`. GSQL will be the default query language in a future release.
- **Docling document parser.** PDF extraction lost structure that chunks and answers need: heading levels, the reading order of multi-column pages, the layout of complex tables, and formulas, and it mixed page headers and footers into the text. A new **Document Parser** choice under *Ingestion Settings* on the GraphRAG Configuration page, for all graphs or for one graph, selects Default (the current extractors) or Docling. With Docling, PDF, Word, Excel (`.xlsx`), HTML, CSV and XML files keep their section headings, tables with merged cells or multi-level headers keep their rows, columns and captions, scanned pages and pages with damaged text are read, formulas are kept as LaTeX, and page headers, footers and logos are left out. Docling converts files several times slower than the default extractors and uses more CPU and memory. PowerPoint (`.pptx`) files can now be uploaded; they always use Docling. New setting: `document_parser` (default `"default"`). Docling and its models add about 1.5 GB to the graphrag image.
- **The Deep Agent remembers conversations and user preferences.** The Planned and Reactive agents keep nothing of a user between conversations. With the Deep Agent, a conversation continues where it left off, also after a restart. Lasting preferences a user states apply to that user's later conversations on the graph. Memory is private to each TigerGraph user, needs a username and password login, and is stored per graph in `configs/graph_data/<graph>/`. New `deep_agent` settings: `memory_backend` (`"sqlite"`), `long_term_memory` (`true`), `subagents` (`true`), `recursion_limit` (`80`), `allow_installed_queries` (`true`), `installed_query_allowlist` (`["*"]`) and `max_tool_output_chars` (`60000`).
- **Deep Agent REST API.** `POST /{graph}/agent/chat` asks a question and continues a conversation by id. `/{graph}/agent/threads` lists, reads and deletes the caller's conversations, `/{graph}/agent/memories` lists, reads, writes and deletes their long-term memories, and `/{graph}/agent/tools` lists the tools available on a graph. The bundled nginx also serves these routes on port 80.
- **Stored Files lists the documents kept for a graph and ingests the selected ones.** The ingest page could only ingest all uploaded or all downloaded files together, could not ingest a file again, and did not show which files were already in the graph. A new **Stored Files** tab lists the uploaded and downloaded files with their state against the graph: not ingested, ingested, changed, not verified, older version or conflict. Files can be selected one by one or by state, and ingested or deleted together. A file in conflict can be renamed. Files that an admin puts in another folder under `configs/graph_docs/`, such as `server/<graph>/`, are listed too, with their subfolders. A folder can be uploaded with its subfolders, and files downloaded from cloud storage keep their path below the prefix, so objects with the same name under different prefixes no longer overwrite each other. Files already in the graph load again only with **Override documents already in the graph**; an overridden older version stays in the graph, marked as outdated. The text that a file replaces is no longer searched. Ingest loads the content only, and a rebuild processes it. Files are ingested from Stored Files; Upload and Download from Cloud add them.
- **The Migration Assistant sets up document versions.** Each document records a checksum of its source file, and which documents a newer one replaces. Stored Files compares a file on disk with the graph by this checksum, so it knows whether a file is ingested without converting it again, and it notices a file that changed on disk. New graphs get this when they are created. For an existing graph, **Set up** under Document versions adds it; Stored Files needs it to compare files with the graph and to replace older versions.
- **Migration Assistant stores chunk section paths and summaries separately.** For a graph created before this release, the check reports that they are not stored separately, and **Store separately** adds the new fields, installs the graph's queries again and moves each chunk's section path out of its text. **Generate summaries** creates summaries for chunks that have none, with one model request per chunk.
- **Keyword search over documents, per graph.** Vector search can miss a passage whose wording is not similar to the question, such as a note that another passage refers to by name, or a table found by its labels, names and years. A new **Keyword Search** card on the Knowledge Graph Setup page turns keyword search (BM25) on for a graph and builds its index. Documents ingested later are added to the index within a minute, without building it again. The index takes about as much memory as the document text it covers, and a few times that while it is built. The index covers each chunk's section path and text, in any language: words with vowel or tone marks (such as Hindi, Thai, Arabic and Hebrew) are kept whole, and Chinese, Japanese, Korean, Thai, Lao, Khmer and Myanmar text is matched by pairs of characters. Other forms of a word match each other ("plans" and "plan") in the language of the documents, spellings with and without Arabic or Hebrew vowel points match, and a misspelled query word is searched as the closest word in the documents. An abbreviation that a document defines, such as "Return on Equity (ROE)", also finds its long form, and the other way round. Initials written in capitals, such as "MLK", also find the names in the documents with those initials, such as "Martin Luther King". When keyword search is on, hybrid search adds the keyword matches that hold most of the question's distinctive words, and the agentic engines can run a keyword search on their own, which also names the question's words that no passage contains. When a quoted error message, setting or identifier appears in no passage, the Deep Agent says that the knowledge graph does not cover it. Hybrid search then also has the chat model reorder its results by how directly each passage answers the question, which adds one model call per search. The graph schema does not change. New settings: `keyword_search` (default `false`, set per graph by the card), `keyword_language` (the language of Latin-script text; detected from the documents by default) and `rerank` (default: same as `keyword_search`). Keyword search returns up to `top_k` matches.
- **Ingest and rebuild report their time, model calls, tokens and cost.** Only chat answers showed model use, and the largest cost of a rebuild, entity extraction, was not recorded at all. Adding files, an ingest from Stored Files, a rebuild and **Generate summaries** now show the time, the number of model calls, the tokens and the cost when they finish, write one summary line to the log, and keep the last run of each kind for the graph. Token counts now also come from providers other than OpenAI.

### Fixed
- **Users who are not superusers can sign in and get their roles.** A user with roles on single graphs only could not sign in: the sign-in failed with a server error. GraphRAG also found no roles for a user who is not a superuser. A graph admin could not open the prompt and LLM settings of their graph, and such users who signed in with a secret or an API token shared one chat history. Such users now sign in to the graphs of their roles, GraphRAG reads the roles of every user, and it keeps the conversations of a secret or API-token sign-in under its TigerGraph user. Conversations saved by such sign-ins before the upgrade are no longer listed.
- **The UI answers that TigerGraph is busy during a schema change.** While TigerGraph ran a schema change or another catalog command, the UI's requests failed with a server error (500), also for users who were already signed in. They now get a busy answer (503) and can try again shortly. Chats that are already open continue.
- **Admins read all users' chat feedback with TigerGraph 4.** The chat-history service could not read the user's roles from TigerGraph 4, so an admin got only their own messages from the feedback API.
- **Agent mode shows document images.** An answer in Agent mode that used an image from a document showed a broken image; the Classic engine showed it. Answers from every engine now link images the same way, including presigned links on AWS Bedrock.
- **The Migration Assistant finds and repairs missing edge connections.** A graph whose community edge had no connections was reported as compatible, its community queries could not compile, and every later schema change on it failed. The check now lists the connections the schema lacks for entities and domain vertex types, and **Repair** adds them.
- **The Migration Assistant no longer reports new graphs with a domain schema as outdated.** On a graph set up with a domain schema, the community search queries were reported as outdated right after setup, and **Repair** installed them in a different form from setup. They are now reported as up to date, and **Repair** installs them as setup does.
- **Structured output from models that echo the JSON schema.** Some models, such as Gemini, return the schema wrapper `{"properties": {...}}` around the answer; the parser now unwraps it instead of failing.
- **Entity extraction finds entities with models that reply in parts.** Gemini 3, Claude with extended thinking and OpenAI reasoning models return their reply as a list of parts. Extraction read no entities from such replies, without an error, and image descriptions from these models were stored as raw reply data. Extraction and image descriptions now read the text of the reply. Extraction also combines a reply's JSON when it comes in several blocks, accepts small JSON mistakes such as trailing commas, and logs a warning when a reply cannot be read.

### Deprecated
- **The `USE_CYPHER` environment variable.** Set `use_cypher` in the GraphRAG configuration, or **Query Language** on the GraphRAG Configuration page, instead. `USE_CYPHER` applies only when `use_cypher` is not set, and will be removed in 3.0. The deployment files no longer set it; openCypher stays the default.
- **The `register_docs`, `list_registered_queries`, `upsert_docs`, `delete_docs`, `upsert_from_gsql`, `delete_from_gsql` and `retrieve_docs` endpoints.** They belong to an earlier design that kept query descriptions in the embedding store, and will be removed in a later release. Register installed queries as agent tools on the Query Tools card instead.

### Security
- **Agent memory and chat history are encrypted on disk.** Questions and answers were stored as plain text in the configs folder and in the chat-history database, so anyone who could read the files could read them. They are now always encrypted, and memory from an earlier release is encrypted after the upgrade. The keys are kept in `configs/graph_configs/`: a data key per graph and for the chat history, protected by a global key that is created on first start or mounted from a secret with `GRAPHRAG_ENCRYPTION_KEY_FILE`, or by a graph key for one graph. A new **Memory Encryption** page under Setup → Server Configuration rotates and restores keys and deletes the memory of a graph, also of graphs removed from TigerGraph; key actions are written to the audit log. Downloading a key and choosing an own key need a superuser. If a key is missing, the data stays locked until the right key is uploaded, so back up `configs/graph_configs/`. The chat-history service must be upgraded with GraphRAG.
- **UI and chat-history dependencies with known vulnerabilities are upgraded.** Dependency scans reported known vulnerabilities in packages of the UI and of the chat-history service. The UI no longer lists packages it does not use, and moves to vite 6, React Router 7 and i18next 27. The chat-history service moves to a newer version of its router library and builds with Go 1.27; building it needs Go 1.24 or later. The UI image and the chat-history build use the Node.js 24 and Go 1.27 security releases of December 2026. TigerGraph responses are parsed with jiter instead of orjson, which has known vulnerabilities without a fixed release.
- **The chat-history service checks who sends each request.** The service used the user name of a request without its password, so anyone who could reach the service could read, change and delete the conversations of other users. Each request is now checked with TigerGraph, as the user who sent it, and a user can list only their own conversations. A checked user is kept for `authCacheSeconds` (new `chat_config` setting, default `60`; `0` checks every request). If TigerGraph cannot be reached, chat history is not available. The provided Docker Compose files no longer publish port 8002: only GraphRAG reaches the service. A conversation whose messages name each other as their earlier message no longer stops the service.
- **The model's pyTigerGraph calls are never run as code.** A question could make the model write a pyTigerGraph function call that ran other code on the GraphRAG server. Such a call now runs only one of the listed functions, with plain values.
- **Generated openCypher queries that change data are refused.** A generated query with a comment or a quoted name could change data even though GraphRAG runs only queries that read. Such queries are now refused too.
- **Answers show only the images of the graph's documents.** An answer could show an image from any host, and the browser loaded it as soon as the answer appeared. Text in a document could make the model put data into such an image link. An image from another host now shows as its description.
- **Only a superuser can change the addresses of the build and chat-history services.** A globaldesigner could point GraphRAG at another host for the knowledge graph build service or the chat history, and GraphRAG then sent each user's sign-in to that host. Only a superuser can now change `ecc` and `chat_history_api`.
- **The server's API keys go only to the hosts they were saved for.** A graph admin who set the chat model of their graph could also set its endpoint, and the server's API key was then sent to that endpoint. A graph admin can now use another host only with their own API key; with the saved key, they can change the model but not its host or other connection settings, and only a superuser can change the chat model's prompt folder.
- **The knowledge graph build service checks who asks for rebuild status.** Anyone who could reach the service could read each graph's rebuild state, errors and model usage with any user name and password. The service now answers only users who can read the graph in TigerGraph. The provided Docker Compose files no longer publish port 8001: only GraphRAG reaches the service.
- **Only an admin of a graph can manage its documents.** Any user who could sign in to a graph could upload, download, list, delete and ingest its documents, and could ingest folders on the GraphRAG server outside the graph's own files. A superuser or globaldesigner can now manage the documents of all graphs, and a user with the admin role on a graph can manage that graph's documents. Extracting a schema from sample files also needs an admin of the graph. The UI ingests only the graph's own stored files. The ingest API reads server folders under `configs/graph_docs/` only: a superuser can name any folder there, and a graph admin only the graph's own stored files.

## [2.0.4]

### Changed
- **Agentic answers reuse what the conversation and the graph schema already hold.** The agentic engines searched again for questions the conversation had already answered, and answered questions about the knowledge base itself, such as "what data do we have", from a document search. They now answer from the conversation or the graph schema when it already holds the answer, search only for the parts it does not, and search again when an earlier answer found nothing, was incomplete, or the question asks for the current or latest state. Trace Logs show this review in the plan step.
- **A question without an answer tells the user how to ask again.** When the retrieved information does not answer a question, or part of it, the answer says so and suggests asking again with more specific details. The fixed no-answer messages use the same wording.
- **Failed answers show their error in Trace Logs.** When GraphRAG cannot answer, the trace ends with a step that states the error. The chat message stays generic and asks the user to rephrase the question.
- **Trace Logs show the structured query that ran.** Each structured query step shows the query, any failed attempts with their errors, and the number of rows returned, also when the query returned no rows.
- **Routine requests log less.** Loading conversations, opening traces and similar requests write one line to the service log instead of four, and the web server's access log is off. `LOGLEVEL=DEBUG` restores the detailed lines.

### Fixed
- **Regenerating embeddings no longer loses an embedding while reporting success.** With the OpenAI provider, a later Regenerate embeddings or Regenerate summaries run could fail to save an embedding and still count it as regenerated. The `openai` package is now held below version 3, and a vertex counts as regenerated only when its embedding is saved.
- **Agentic plans no longer come back without steps.** A model, often Gemini, could return a plan with no steps, so nothing was retrieved. Every plan now either retrieves or answers from what the conversation and schema already hold.
- **The agentic planner plans from the graph schema.** The planner did not know the graph's types, so it guessed from the question's wording whether a structured query would help. It now plans from the graph's schema and type descriptions, and picks up changes to them without a restart.
- **Structured queries no longer start with a step that cannot succeed.** Each structured query first ran a step that always failed before the query was generated. That step is now skipped, saving a model call per structured query.
- **The Trace Logs window keeps long content inside it.** A long line, such as a URL or a query, widened the window past the screen and hid the Close button. Long lines now wrap, and Download and Close stay visible.
- **Generated graph queries succeed more often.** Questions that filter by date or ask about missing values could fail on every attempt or return wrong rows, and some queries that TigerGraph rejects were retried until all attempts were used. Each generated query is now checked by TigerGraph before it runs (TigerGraph 4.0 and later), failed checks are corrected and tried again up to `cypher_max_attempts` times, dates and missing values follow TigerGraph's rules, and queries that would change data are rejected.
- **An empty structured query result no longer counts as data.** A query that returned no rows was treated as an answer, so the document search did not run. It now runs, in both the agentic and the classic engine.
- **External MCP servers load again.** New images installed MCP SDK 2, and the agent then skipped every server configured on the MCP Servers page. The SDK is now held below version 2.
- **The agentic planner and reactive agent see the most recent conversation turns.** They received the oldest turns, so a long earlier answer could hide the turns a follow-up refers to. They now receive the most recent turns.
- **Gemini 3 planning no longer loops at temperature 0.** Gemini 3 models could repeat text in the plan instead of finishing it. Agentic planning now uses temperature 1.0 for Gemini 3 when a lower value is configured, as Google recommends; answers, knowledge-graph building and other models keep the configured temperature.
- **Agentic planning no longer gets stuck writing its plan summary.** A model could repeat a phrase in the plan summary until it reached its output limit, which cost time and tokens and sometimes the plan. The summary is now kept short and the planner's output is capped.

### Removed
- **The `tg_run_query` and `tg_get_neighbors` agent tools.** Structured retrieval writes and runs graph queries for the agent. Custom planner or agent prompts that name these tools should drop them.

### Added
- **`cypher_max_attempts` setting.** How many times a structured graph query may be generated for one question (default `10`).
- **`planner_max_output_tokens` setting.** The most output tokens the planner may use for one plan (default `4000`; reasoning models use at least `16000`).

## [2.0.3]

### Added
- **Chat conversations can be deleted one at a time, in a selected group, or all at once.** Each conversation in the chat sidebar has a delete button, *Select* lets several conversations be picked (or all shown ones at once) and deleted together, and a new *Clear all* action removes the whole history. The only option before, *Clear older*, always kept the ten most recent conversations and appeared only once there were more than ten.

### Fixed
- **Gemini models no longer run tools on their own.** The Gemini SDK's automatic function calling was left on, so the SDK could execute tool calls itself instead of returning them to the agent. It is now disabled, so planning, tracing and step order apply to every tool call.
- **Agentic mode is used only with models that actually call tools.** The capability check counted any accepted request as support, so an OpenAI-compatible server that ignores tools ran in Agentic mode and then failed to plan. The check now requires the model to call the tool, asking a second time with the call required, and such models use Classic mode.
- **Contextual search returns each passage once, with its correct position.** When two matched chunks were close together in a document, the passages around them were returned under both matches with wrong, inconsistent positions (a match could appear several places away from itself), so the answer saw duplicated context. Each chunk is now listed once, under the nearest match, with its exact offset. Existing graphs pick this up by running Repair in the Migration Assistant.
- **Knowledge-graph rebuild works when signed in with a token.** A rebuild started from a token sign-in could fail at once, reported as the graph not existing or not being accessible. It now runs normally, and an invalid token is rejected as an authentication failure rather than a server error.
- **Contextual document search honours the search options it was given.** The option to use a hypothetical-answer embedding and the option to expand the question were swapped before reaching contextual (sibling-chunk) search, so asking for one applied the other — and each selects a different search strategy, not a variation of one. Requests that set neither option, including all chat traffic, were unaffected.
- **Document search now requires valid credentials.** The document-retrieval endpoint returned matching content without checking who was asking, and searched the configured default graph rather than the one named in the request. It now rejects callers who cannot access the requested graph, and searches that graph.
- **Tables in Word documents are no longer dropped on upload.** Only the paragraphs of a `.docx` were read, so every table vanished while the text around it was ingested normally — a document could state that limits are defined below and contain none of them. Tables are now extracted in place, so the figures they hold can be found and cited.
- **A document that fails to extract is no longer ingested as its own error message.** When a PDF or image could not be read, the extractor produced a document whose text was the failure notice — which was then chunked, embedded and returned by search like ordinary content. Nothing is ingested for such a file now, so the knowledge graph contains no placeholder text and answers can't be drawn from one.
- **Files that fail to extract are no longer counted as ingested.** An unreadable PDF or image was previously counted as a successfully ingested document, so the upload looked clean. It is now left out, the rest of the upload still processes, and the file and its reason are returned with the upload result. When none of the files can be read, the upload stops and gives the reasons.
- **Legacy `.doc` files are no longer accepted as if they could be read.** The format was listed as supported but could never be read, so such a file was ingested as a one-line note saying it was unsupported. The file picker now marks `.doc` as unsupported, and one sent through the API is reported as unreadable, with a pointer to `.docx`.
- **An empty spreadsheet is reported rather than ingested as a note about itself.**
- **Conversation context on the query-with-history endpoint no longer crosses callers.** `/{graphname}/query_with_history` kept a single conversation history for the whole service, so concurrent callers — on the same graph or different ones — had each other's previous questions and answers fed into their prompt. Context is now taken from the request instead of being retained on the server.
- **Deleting an MCP server takes effect, after a confirmation.** The delete button removed a server only from the page, without asking, and there was no way to save the change, so the server reappeared on reload. Deleting now asks first and is saved immediately.
- **Cancelling an MCP server edit no longer deletes the server.** Cancel removed an existing server from the list, so the next save of any server deleted it. Cancel now restores the saved settings.
- **Agentic answers no longer wait on a rejected planning request.** With an OpenAI chat model, each plan was first requested in a form OpenAI rejects and then retried, adding latency and token cost to every agentic answer. Plans are now requested in a form it accepts.
- **Answers no longer fail when retrieved context exceeds the model's input limit.** With no `token_limit` configured — the default in the sample configs — retrieved context was sent untrimmed, so a large retrieval could be rejected by the model and the user got a generic failure reply. When `token_limit` is unset, the chat model's own input limit now applies. Trimming also reserves room for the full prompt and counts tokens rather than characters, so Japanese and other CJK context is trimmed correctly.
- **Agentic answers no longer pay for the same passage twice.** When several search steps of a plan returned the same document passage, the answer model received every copy. Each passage is now included once, in the step that found it first.
- **Search steps in the trace report what they retrieved.** An agentic search step's summary showed a fixed "2 item(s)" regardless of results; it now gives the number and total size of the chunks retrieved (and of any other entries), and a search that finds nothing is reported as empty. Each search also logs the same line. A step output too large to keep in full in the trace is now shown as the tool's own data, shortened, with a note giving its full and shown size and each shortened text ending in how much of it was left out — previously it was replaced by a preview marker that read as if the tool's output itself had been cut.

### Changed
- **Requires pyTigerGraph 2.0.5 and tigergraph-mcp 1.0.4.** pyTigerGraph 2.0.5 reuses async connections safely across event loops and submits query installation asynchronously; tigergraph-mcp 1.0.4 is the agent's in-process TigerGraph tool server.
- **Agentic answers handle multi-part and follow-up questions better.** Each part of a multi-part question is searched on its own and answered from its matching source, references to earlier turns are resolved from the conversation, and when a reference is ambiguous the assistant asks one short clarifying question instead of guessing.
- **The Migration Assistant repairs only graphs it can repair in place.** Its check now verifies that the graph has the schema GraphRAG's queries are written against, which every graph created with GraphRAG 1.4 or later has. A graph created with an earlier version is reported as needing to be recreated and its documents ingested again, and Repair is not offered — previously Repair would replace its working queries with ones its schema cannot run. If the schema cannot be read, Repair is withheld until the check succeeds.
- **`token_limit: 0` no longer means unlimited.** A `token_limit` of `0` or left unset now uses the chat model's own input limit (less room for the answer), so retrieved context is trimmed to what the model accepts. Models whose limit is not known keep the previous untrimmed behavior. Set a positive `token_limit` to choose a lower cap.
- **Callers of `/{graphname}/query_with_history` supply their own conversation context.** The request body accepts an optional `history` list of `{"query", "response"}` turns, oldest first, and the most recent turns are used. A request that omits it is answered without prior context; the endpoint no longer remembers anything between calls. Callers that relied on the server accumulating history must now send the turns they want considered.

## [2.0.2]

### Added
- **The Migration Assistant reports graph data-integrity health.** Alongside the query check, it now shows how many vertices are missing embeddings (by type) and how many communities have a placeholder or empty summary.
- **Targeted regeneration from the Migration Assistant.** Missing embeddings can be re-embedded, and communities with placeholder/empty summaries can be re-summarized, for just the affected items — without running a full rebuild. Items whose source content is unusable are reported as needing a rebuild.

### Changed
- **Agentic tool-calling support is detected at runtime.** Whether the chat model can drive Agentic mode is now confirmed by a lightweight runtime probe (checked once and cached in memory, re-checked after a restart) instead of a fixed model list, so current and future tool-calling models — including new providers — enable Agentic mode automatically, and a model that can't tool-call falls back to the classic engine until its configuration changes.
- **The planned agent falls back to document search when a structured query returns nothing.** If the planned agent's structured query returns no rows, it now runs a hybrid document search before answering, so an empty structured result no longer produces a non-answer; it follows the same fallback setting as the classic engine.
- **Clearer message when an answer can't be generated.** When the assistant is unable to produce an answer, it now suggests rephrasing the question to be more specific and contacting an administrator if the problem continues, instead of a bare failure notice.
- **Token cost rates can be set per service.** LLM Config accepts optional input/output USD-per-1M-token rates for the completion, chatbot, and multimodal services; when set, Est. Cost uses them so cost is accurate for models the pricing library doesn't recognize (otherwise it keeps the library's pricing).

### Fixed
- **Knowledge-graph rebuild no longer fails on document names containing parentheses.** Document names with `(` or `)` are normalized without dropping the rest of the name, so rebuilds complete instead of erroring while creating chunks.
- **PDF chart labels and table numbers survive extraction.** Picture-text blocks are kept intact, stacked and comma-grouped chart values are no longer glued together, and pages with unreadable embedded fonts are recovered from a page image — so figures and tables reach the graph with their numbers intact.
- **Newer Gemini models are available in agentic chat.** Gemini 3.x and later families are recognized as tool-calling models, so agentic mode works with them instead of silently falling back to classic chat.
- **Chat Stop button behaves correctly.** Stopping a response just as it finishes no longer sends a stray empty message, and the Stop button is the right size in the light theme.

## [2.0.1]

### Changed
- **License changed from Apache 2.0 to AGPL-3.0.** GraphRAG is now distributed under the GNU Affero General Public License v3.0; releases through v2.0.0 remain under Apache 2.0.
- **Knowledge-graph rebuild shows per-stage progress and flags incomplete work.** The rebuild dialog now shows a progress bar for document processing and for community summarization, reports the community-detection level as it climbs, and ends with a warning — instead of a plain success — when some community summaries could not be generated.

### Fixed
- **Chat no longer errors with models that return structured content.** Replies from models that respond in typed content blocks — such as Gemini 3 and reasoning models — are read correctly instead of raising a validation error, so Classic mode works with these models again.
- **Knowledge-graph rebuild no longer hangs when the language model is unreachable.** Community summarization fails fast on a provider outage and stops calling the model after repeated connection failures, so a rebuild finishes instead of looping indefinitely. Communities left unsummarized are marked with a placeholder so they can be regenerated once connectivity is restored.

## [2.0.0]

### Added
- **The agentic agent's retrieval strategy is customizable, per style.** The Customize Prompts page has separate *Agentic Planner* and *React Agent* entries, each pre-filled with its default retrieval strategy — which methods to use, when, how many, and in what order — that you can edit. The role, act model (plan-up-front for the planner, reason-act-observe for React), and output format stay fixed.
- **Customizable prompts open with editable starting guidance.** The Customize Prompts page now pre-fills each prompt's preference-style guidance (answer formatting and language, summary length and voice, schema granularity hints and examples) as an editable default you can adjust or clear; the format, input, and structural rules that keep the feature working stay locked and out of view.
- **External MCP servers can be configured as agentic tools.** Superusers can register external MCP servers (including installing the Python libraries they need) so the chat agent can call their tools during a conversation.
- **Query responses can return just the answer.** The query endpoints return the answer alone by default and accept an option to include the supporting sources and trace when a caller needs them.
- **The agent answers greetings and questions about itself directly.** Hellos, thanks, and "who are you / what can you do" are answered immediately without searching the knowledge base, so trivial messages return faster and no longer surface unrelated data. How messages are routed — answered directly versus sent to retrieval — is editable on the *Customize Prompts* page.

### Changed
- **Structured documents chunk more faithfully.** Markdown and HTML are split with a structure-aware chunker that keeps each section's heading context inside the chunk, rolls small sections up into their parent up to the size budget, and keeps tables intact — including tables nested inside lists — so retrieval and answers hold together on heading- and table-heavy documents.
- **Prompt customization is additive instead of a full rewrite.** The *Customize Prompts* page now exposes only an editable instructions-and-examples section; the underlying rules are fixed and no longer user-editable, so a customization can extend behavior without accidentally dropping required rules. Pre-existing full-prompt overrides are ignored until re-saved in the new form.
- **Retrieval matches table-heavy and numeric content more reliably.** Each chunk is embedded together with a compact summary of its topic, section, and key entities, so dense vectors carry that context explicitly — improving answers on documents where the raw text alone embeds poorly.

- **Query installation is more reliable on large graphs.** Graph queries install through a non-blocking request with status polling instead of one long call, so initialization no longer fails on a gateway timeout while queries compile.
- **Hybrid and community search results are bounded by relevance.** Search returns at most a configurable number of chunks (`max_results`, default twice Top K), ranked by similarity to the question, instead of every chunk the graph expansion or community membership reaches — reducing the context sent to the model. Tunable on the GraphRAG Configuration page alongside Top K and Number of Hops.
- **Chat and admin UI refinements.** The chat engine/style picker is clearer, older conversations can be cleared in bulk, the graph *Compatibility Check* is renamed *Migration Assistant*, and a rendering glitch that clipped the bottoms of letters in text inputs is fixed.
- **The agentic agent grounds answers in document text more reliably.** It now always includes a vector search unless a question is confidently a pure structured-data request (an exact count, lookup, relationship, or aggregation), so it no longer answers passage questions from a graph query alone.
- **The React agent reports which sources it used.** Its answers now cite the chunks and queries the agent actually selected — visible in the admin trace alongside the planned and classic engines — and follow the same answer formatting and language guidance as the other engines.
- **Questions that don't need the graph skip graph lookups.** The agent loads the graph schema only when a question actually requires structured or document retrieval, so greetings and questions answered by a connected tool return without unnecessary database work.
- **A streaming answer can be stopped.** While the agent is responding, the chat's send button becomes a stop control that ends the current response and re-enables the input, so the next question can be asked without waiting.

### Fixed
- **A single oversized chunk no longer drops embeddings for the rest of a batch.** Embeddings that exceed the provider's input limit are retried at progressively shorter lengths, and a vertex that still doesn't fit is skipped individually instead of aborting the batch; similarity search ignores vertices without an embedding.
- **Large ingests no longer fail on oversized upsert batches.** Upserts are sized to the pending work so very large flushes are not rejected, and progress counts reflect distinct vertices and edges.
- **Schema lookups resolve correctly on asynchronous request paths.** The schema-version lookup is now awaited where it was previously used without awaiting.
- **Ingestion resumes after a transient database disconnect.** Files whose load hits a connection error are retried once the database is reachable again (bounded, so a persistent outage fails out rather than hanging), and any that still fail are named so re-running ingest reloads only those — already-loaded documents upsert idempotently.
- **Non-ASCII answers no longer break when context is large.** Retrieved context is measured against the model's input limit in the same form that is sent to it, so Japanese and other multi-byte content is no longer mis-sized and truncated incorrectly.
- **A malformed answer no longer surfaces raw context to the user.** When the model returns slightly broken JSON, the readable answer (and its citations, when intact) is recovered from the response instead of falling back to dumping the retrieved context as the "answer."
- **OpenAI reasoning models can be configured as the chat model.** The `temperature` setting is omitted for OpenAI o-series models (o1/o3/o4), which reject it; other OpenAI models are unaffected.

## [1.4.2]

### Added
- **Graph compatibility check and repair.** The *Knowledge Graph Admin* page can now scan an existing graph for installed GSQL queries whose body has drifted from the shipped version — or that are missing entirely — and repair them in place, without rebuilding the knowledge graph. This makes it safe to pick up query fixes from a GraphRAG upgrade on graphs that already hold data. Repair runs under the per-graph lock and is refused while a rebuild is in progress. New endpoints: `GET /ui/{graphname}/migration/status` and `POST /ui/{graphname}/migration/apply`.

### Changed
- **Documents whose filenames contain spaces or mixed case now ingest reliably.** Every ingest path normalizes vertex IDs the same way, so a document is stored under one consistent id instead of diverging between paths — it becomes retrievable and participates in entity extraction instead of being silently skipped or duplicated.
- **Interrupted knowledge-graph rebuilds recover cleanly on the next run.** Chunks left unfinished by a crashed or cancelled run are reconciled before new documents are processed, and each chunk is written together with its content in one step — so rebuilds no longer leave chunks without content or emit spurious "missing content" warnings.
- **Shipped query fixes apply automatically on existing graphs.** At initialization, any query whose installed body differs from the shipped version is re-created, so improvements in the bundled queries take effect after an upgrade without a manual reinstall.
- **The document ingestion dialog reports per-file upload failures.** When some uploads fail, the dialog names the affected files and the reason instead of failing the batch opaquely.

## [1.4.1]

### Added
- **Token login** — the sign-in page adds a "Use token login" option with a choice of API Token or Secret, alongside the default username / password. The signed-in username and roles are resolved from TigerGraph after login so the UI shows the real user.
- **Pre-flight upload conflict check** — a new endpoint reports which planned filenames already exist before the bytes are sent. The upload dialog uses it to prompt the user once with the conflicting names and offer Replace or Skip; large files no longer have to cross the wire twice when a collision is hit.

### Changed
- **Every request authenticates as the signed-in user**, end to end — graph operations, chat history, traces, and knowledge-graph rebuilds all run under the caller's identity (username / password, secret, or API token).
- **TigerGraph token handling is automatic** — an api token is obtained from the caller's credentials only when the database requires one, unless a static api token is configured. The `getToken` config option is no longer needed and is now ignored.
- **Sample documents are visible in the upload dialog after schema extraction.** Earlier, files used for schema extraction landed in a hidden per-request subdirectory and disappeared from the dialog. They now live alongside regular uploads, and overwriting one drops the cached extract so the next ingest sees the new bytes.
- **Schema extraction requires an explicit sample list.** The endpoint no longer treats a missing or empty `filenames` field as "use every JSONL in the temp folder," which silently mixed in stale samples from prior sessions. Callers must name each sample explicitly.
- **One schema extraction at a time per graph.** Concurrent attempts on the same graph are rejected with 409 instead of racing on the shared sample folder.
- **Document Ingestion dialog reflects server-side state on reopen.** Closing the dialog mid-conversion and reopening it no longer leaves the *Ingest* button incorrectly enabled. The dialog asks the server which operation, if any, currently holds the graph lock, and polls until that operation completes — so the button stays disabled, the uploaded files list re-populates, and the next upload doesn't collide with the prior conversion.
- **Conflict prompts use the app's styled dialog** instead of the browser default. Choosing *Cancel* now aborts the upload cleanly — the button and status message reset right away.
- **The vector store recovers without a container restart.** When the initial connection to TigerGraph fails (e.g. cold start, transient network blip), the service used to stay broken until the operator restarted the container — chat connections were rejected silently with WebSocket close 1013. The vector store now retries automatically in the background (10s → 30s → 60s → 120s → 300s backoff), and a new ``POST /ui/admin/retry_embedding_store`` lets superusers force a retry immediately after fixing the underlying issue.
- **Chat stays available when vector search is unavailable.** The chat WebSocket no longer closes hard with 1013 on vector-store failures. Instead it accepts the connection, surfaces a notice to the client, and lets graph-traversal questions answer normally — only questions that genuinely require a vector lookup fail, and they fail gracefully through the synthesizer.
- **PDF ingestion is faster on image-heavy documents.** Image-description workers now run with a larger parallel pool, and tiny decorative images skip the multimodal LLM entirely. On AWS Bedrock deployments the connection pool default is also raised so concurrent describe calls no longer queue behind a 20-connection cap.
- **Image description is tunable per graph or globally.** Two new `graphrag_config` keys — `extract_images` and `min_image_dim_px` — control whether the multimodal LLM is invoked on extracted images and the smallest image dimension that goes to the LLM (smaller images skip the call). Both are editable from the *GraphRAG Configuration* page in the UI, globally or per graph. Disabling does not alter the Image vertex type or loading job, so re-enabling later requires no schema change. The multimodal describe pass now reuses `default_concurrency` instead of a separate knob, so one setting tunes parallelism across the pipeline.
- **Community search falls back to hybrid search when it returns nothing or fails.** Auto-selected community queries that miss (no relevant community summaries) or hit a retriever error are now retried once with hybrid graph-hop search before returning a "couldn't find" answer. Manually-picked community search is unchanged.

### Removed
- **A configured static `apiToken` no longer overrides per-user credentials.** It is used only for the service's background operations; interactive requests always authenticate as the signed-in user.

## [1.4.0]

### Added
- **Schema-aware initialization** at *Initialize Knowledge Graph* time, with three modes: skip schema, generate a draft from sample documents, or paste a GSQL schema. Drafts are reviewed in a form-mode editor before being applied as a single atomic schema-change job that never drops existing types.
- **Schema-aware extraction**: when an extracted entity or relationship matches a declared domain type or pair, ECC populates the domain vertex / edge directly. A configurable strict mode drops non-schema extractions instead of falling back to the raw `Entity` layer.
- **Typed-relationship metadata layer** (`EntityType` / `RelationshipType` vertices linked by `IS_HEAD_OF` / `HAS_TAIL`) carrying type names and human-readable definitions; available to retrievers and to the chat agent. The layer auto-fills from extracted free-text types when no domain types are declared (with case / suffix / plural deduplication), and is restricted to declared types only when a domain schema exists.
- **Customizable schema-extraction prompt** in the `/prompts` API alongside the existing chatbot, entity-relationship, community-summarization, and query-generation prompts. Per-graph overrides supported.
- **Schema definitions threaded into LLM prompts** for query generation (Cypher / GSQL) and entity-relationship extraction, so the model sees per-type descriptions alongside the schema rep.
- **JSONL caching shared between schema extraction and ingest** — files uploaded for schema extraction are reused by the ingest flow without re-conversion.
- **Parallel image description** during PDF processing (default 8 workers, env-overridable).
- **Async embedding-store initialization** — service startup no longer blocks on the TigerGraph connection; status surfaces as `initializing` / `ok` / `error`.
- **Auto retrieval method selection** — new "Auto" option in the chat dropdown picks among Similarity / Contextual / Hybrid / Community per question
  - Two-stage selector: deterministic regex rules cover common cases; LLM fallback handles the rest with a subset-aware prompt
  - Selection visible via a chip below each bot reply (method icon + label; reason and source in hover tooltip)
  - Manual method selection still works as override during the transition
- **Method selection telemetry** — Prometheus counter `llm_method_selection_total` with `selected_method` and `selection_source` labels
- **Out-of-corpus short-circuit** — when the chosen retriever returns no results, the system returns an honest "couldn't find relevant info" message instead of letting the LLM hallucinate from empty context
- **In-lane retrieval fallback** — when a chunk-based search method (similarity / contextual / hybrid) returns fewer than `top_k` chunks, the system tries a second method via a subset-aware fallback table (similarity → hybrid, contextual → hybrid, hybrid → community). Single retry, skipped for manual mode and community search.
- **Cross-lane fallback to vector search** — when `generate_function` or `generate_cypher` retries are exhausted (3 rewrite cycles), the system falls back to auto-selected vector search instead of going straight to the apology message. Forces auto-selection regardless of configured method, so even manual users get the best vector option in this recovery path. Toggleable per-graph via `graphrag_config.enable_router_fallback` (default `true`); also editable from the GraphRAG config page in the admin UI.
- **Trace Logs UI** — new admin page that captures and displays the full agent execution trace for each chat turn (per-node inputs/outputs, durations in seconds, citations, token usage by node)
  - Citations tab (now shown first), Token Overview tab, and a per-node detail view
  - Role-gated "View Trace" entry from the chat reply; superuser-only access on the trace endpoint
  - Per-user ownership check on `/ui/trace/{message_id}` and 30-day automatic cleanup of stored traces
  - Routed through nginx at `/trace`
- **Excel and CSV ingestion** — `.xlsx` / `.xls` / `.csv` accepted in document ingestion; the upload UI shows a clear warning when an unsupported file type is selected
  - Headerless Excel sheets preserve all rows; CSV extraction handles non-UTF-8 encodings without dropping content

### Changed
- **All customizable prompts now ship as in-code defaults**, packaged inside the LLM service. Provider prompt directories are kept (empty) for backward compatibility; per-graph and global overrides still win when present.
- **`prompt_path` is a top-level `llm_config` field**, applied across LLM-prompted services automatically. Per-service `prompt_path` entries are still honored on disk but no longer needed.
- **Permissive schema parser** accepts both `DIRECTED` and `UNDIRECTED` edges and rejects names that collide with GraphRAG structural types or GSQL keywords.
- **Server-side prompt validation**: `/prompts` POST rejects edits missing required placeholders and auto-escapes stray `{token}` occurrences in user content.
- **`apply_proposal` reports a real failure** when the GSQL server returns a known error marker, instead of falsely reporting success.
- **TigerGraph embedding store skips redundant GDS install** when the `gds.vector` package is already installed, eliminating multi-minute catalog-lock stalls on container restart.
- **TigerGraph version mismatch** raises a clear `ValueError` at ECC startup instead of leaving the embedding store undefined.
- **`check_embedding_store_status()`** in the inquiryai / supportai routers raises HTTP 503 instead of swallowing the exception.
- **Bedrock `max_tokens` is auto-defaulted** per model family (Claude 3.x = 4096, Sonnet 3.5+ / 4.x = 8192, Titan / Cohere / Llama at their published caps), so schema extraction and other large-output prompts no longer truncate at the langchain-aws built-in 1024 default. Explicit `model_kwargs.max_tokens` and the existing `token_limit` config field both override the auto-default.
- **Hybrid / similarity retrievers surface domain vertex types** in the LLM context with a `<TypeName>: <id>` label, so type-aware questions (e.g. "which companies …") receive properly grounded answers.
- **Community / hybrid retrievers walk domain edges and domain VTs directly** when a schema exists. The `Entity` layer becomes scaffolding for Louvain; community memberships are mirrored from `Entity` onto matching domain-VT instances after community detection so retrievers reach community context without traversing the legacy layer. New `graphrag_config.retrieval_include_entity` flag controls whether `Entity` stays visible to the chat agent — when unset, defaults to `false` for graphs with a domain schema (typed-purist) and `true` otherwise (no-op fallback).
- **`apply_proposal` re-installs retriever queries** against the live domain schema, idempotently. Identical bodies are TG no-ops; new domain types or a changed `retrieval_include_entity` value re-render the affected queries on the next apply call.
- **Transitional-graph detection at schema apply**: when a domain schema is added to a graph that already has Entity-layer data (typical v1.3.x → v1.4.0 upgrade applying a schema for the first time), `apply_proposal` forces `retrieval_include_entity=True` for the rendered queries so existing Entity rows stay reachable. The result payload carries a `transitional` block (`entity_count`, `new_domain_vts`, `recommendation`) for the init-graph dialog to surface a "your existing entities won't be auto-typed — re-ingest for full schema awareness" prompt. Once the user clears derived data and re-ingests (planned v1.5 admin endpoint), the auto-default flips back to typed-purist on the next apply call.
- **Empty function-call results now trigger retry** — `generate_function` now treats an empty result as a generation failure (symmetric with `generate_cypher`). Rewrite-and-retry kicks in, and after 3 cycles the cross-lane vector fallback runs. Previously, empty function results passed through to answer generation and risked hallucinated narratives around the emptiness.
- **Default chat retrieval method is now `auto`** instead of `hybridsearch`. Existing graphs that did not configure a method explicitly will route through the new selector after upgrade. Manual mode (and any explicitly-selected method in the chat dropdown) overrides the default unchanged.
- **Schema parser drops attribute names that collide with GSQL reserved words** (e.g. `count`, `min`, `max`). LLM-extracted schemas previously failed schema-change with `Encountered "," at line N` when an attribute named after a keyword reached TG; the offending attribute is now silently skipped at parse time.
- **`apply_proposal` runs schema changes in two phases** — phase 1 issues every `ADD VERTEX` / `ADD EDGE`, phase 2 issues every `ALTER EDGE ADD PAIR`. TG validates an entire `SCHEMA_CHANGE JOB` upfront, so an `ALTER` referencing a vertex type created in the same job aborted with a parser error. Splitting the job means phase 2 runs against a graph where the new types already exist. The result payload now exposes both phase names via a new `job_names` list; the legacy `job_name` key remains the first phase that ran.
- **Schema-extraction sample budget now scales with the configured LLM**. Previously hardcoded at 200 KB (~50K tokens), causing later files in multi-file uploads to be silently truncated. The budget is now resolved from `llm_config.token_limit` if set, otherwise from a per-model context-window table (Claude family 200K / Opus 4.7 1M, GPT-4o 128K, Gemini 1.5 1M, etc.). Unknown models fall back to a similar family default with a warning. Within the resolved budget, characters are distributed across uploaded files using equal-share-with-rollover so every file contributes — the first file no longer crowds out the rest.
- **`/initialize_graph` is now an async-job endpoint**. POST returns 202-style `{"status": "submitted"}` immediately and the long-running work (structural schema, optional domain schema apply, retriever installs) runs in a `BackgroundTask`. Clients poll `GET /ui/{graphname}/initialize_status` for `state` (`queued` / `running` / `completed` / `error`) and the final result. Previously the endpoint was fully synchronous; long inits (TG schema-change + retriever installs ≥ 5 minutes) tripped the browser's idle-response cutoff with `net::ERR_TIMED_OUT` even when the backend completed successfully.
- **New `GET /ui/list_graphs`**. Returns the live list of graphs the authenticated user has access to. UI clients (`KGAdmin`, `IngestGraph`, `Setup`) now seed `availableGraphs` from `sessionStorage` for instant render and then refresh from the live list, so a graph created mid-session is visible without a re-login.
- **Init / extract dialogs pause the idle timer for the duration of the long-running call**. The dialog used to log the user out after 60 minutes of "no activity" even while a backend init or schema extraction was in flight; the existing `pauseIdleTimer()` / `resumeIdleTimer()` pattern is now wired into `handleExtractSchema` and `handleInitializeGraph`.
- **Removed two dead vertex-type references from the retriever queries**. `Content_Similarity_Search` and `Content_Similarity_Vector_Search` referenced `Relationship` (never a vertex type — it's the `RELATIONSHIP` edge) and `Concept` (removed in an earlier release); both queries now save as draft with TYP-152 errors against any v1.4.0 graph. The IF-branch is reduced to `s.type == "Entity"` and the existing `Community` branch.
- **Retriever-install error detection no longer false-positives on TG's normal output**. `install_retrievers` and `install_retrievers_async` were doing a substring `"error" in output.lower()` check, which trips on every successful install (TG output contains literals like `0 errors`, `no warnings`). Both now delegate to the existing `gsql_output_error()` helper that matches actual error markers (`SEMANTIC ERROR`, `Failed to create`, transport-level failures).
- **Suggested types in the Generate-from-samples dialog**. Two chip inputs ("Suggested Vertex Types", "Suggested Edge Types") let the user guide the schema extractor with structured hints. Vertex chips use `Name` or `Name: description`; edge chips additionally accept `Name (From -> To)` to pin direction. Hints render into a `## Suggested types` block injected before the prompt's `## Inputs` section, and the fully-rendered prompt is auto-saved as the graph's per-graph `schema_extraction.txt` override after a successful init — future re-extractions for the same graph reuse the same guidance.
- **Inline rejection of reserved names in suggested type chips**. New `GET /ui/schema_reserved_names` returns GSQL reserved words and GraphRAG structural type names; the dialog rejects suggestions that would collide with either, before the call is made. Previously such names were silently dropped by the downstream parser, leaving the user wondering why a suggested type didn't appear in the draft.
- **Schema Extraction prompt is now editable on the Customize Prompts page**, alongside the existing four prompts. Global and per-graph scope both work — the per-graph file is what the auto-save from the suggested-types flow writes.
- **Per-card collapse in the draft-schema review form**. Each vertex / edge card has a chevron toggle that hides everything except its name row; section headers expose "Collapse all vertex types" / "Collapse all edge types" buttons. Keeps a 30+ type proposal readable without losing edit access.
- **Multimodal image-description LLM calls are now distinguishable in the log**. `describe_image_with_llm` emits `multimodal_describe: image=<basename> model=<name>` before each call and a paired `done` line after, so the per-image vision calls can be filtered out of the chat-completions stream (a single PDF can produce hundreds of them).
- **Ingest no longer fails with `Data path not found: None`** when the "Ingest Documents into Knowledge Graph" button is clicked without first running the two-step ingest flow. The UI handler now calls `/create_ingest` first when the cached job state is empty, so the backend always receives a well-shaped configuration with the resolved JSONL temp folder.
- **Query Guidance** — a free-form, optional partial that the user edits on the Customize Prompts page. Empty by default; when configured, the rendered block is injected after the hard rules in `map_question_to_schema`, `generate_function`, `generate_cypher`, and `generate_gsql`. Length-capped at 8000 characters and brace-escaped server-side. The page is also reordered by graph lifecycle (setup → ingest → rebuild → query) and the now-redundant "Configured LLM Provider" field is removed.
- **Stop aborting graph rebuilds on TigerGraph's normal success line**. `ecc.app.graphrag.util.install_queries` and its supportai sibling were raising on the literal `"failed" in res.lower()` substring — TG's success line `succeeded: N, skipped: 0, failed: 0` tripped that check and rolled back the rebuild. Both now use the existing `gsql_output_error()` helper.
- **Image version stamped at build time**. Each image now carries the repo-root `VERSION` file plus a `/code/BUILD_DATE` written at build time; `GET /ui/version` aggregates the three components for support checks, and the Setup pages show a small "Version <x.y.z>" line at the bottom-center. Plain `docker compose build` works as-is; no env vars or helper scripts required.
- **Prompt-customization E2E test always reverts on failure**. The schema-extraction round-trip test could leak its `[E2E TEST EDIT — schema_extraction]` marker into `configs/prompts/schema_extraction.txt` whenever a mid-flight assertion failed; both the chatbot-response and schema-extraction tests now wrap their save-then-assert in `try/finally` (or `try/except`) so the revert always runs.
- **Knowledge Graph Setup cards centered**. The three setup cards (Initialize / Ingest / Refresh) drop from a 4-column grid at large breakpoints to a 3-column grid so they fill the row evenly instead of leaving an empty fourth column.
- **Per-stage progress for graph rebuild.** The refresh dialog now shows individual phases — chunking, entity extraction, community detection, domain-type update — with per-stage heartbeats so a long phase never looks stalled.
- **Reclassified data-bearing log lines from INFO to DEBUG.** Rebuild logs in steady state now carry only metadata and counts; lines that included entity names, chunk identifiers, or edge payloads drop to DEBUG. Typical INFO volume falls from a few thousand lines per rebuild to under 150.
- **Query-generation prompts see user-supplied type descriptions.** The descriptions / definitions a user attaches to vertex and edge types via Initialize Graph or Customize Prompts now reach every query-side LLM call, not just the cypher/gsql ones.
- **Graph picker stays in sync across dialogs.** Changing the selected graph in chat, refresh, ingest, or customize-prompts updates the others immediately — they no longer drift apart.
- **Chat WebSocket fails gracefully when the embedding store is unavailable.** Clients receive a structured error and a Try-Again-Later close code instead of an instant disconnect.
- **Rebuilds survive chunk-creation races.** A transient empty response when a freshly created chunk's content row hasn't flushed yet is now retried instead of aborting that chunk.
- **Images in chat render correctly.** Multi-line LLM image captions used to break the markdown image syntax so chat showed the raw markup; alt text is now sanitized on insert and the image-description prompt asks for a single content-focused paragraph (text, charts, tables, diagrams, logos — no layout or decorative styling).

> **Upgrading from a pre-release v1.4.0 build**: graphs that already
> have domain vertex types but were created before the multi-pair
> `IN_COMMUNITY` schema landed will see a "skipping community mirror
> for [...]: IN_COMMUNITY pair not on schema" warning during
> community detection. Re-run `/apply_proposal` with the existing
> schema once to backfill the missing pairs. v1.3.x graphs (no domain
> types) are unaffected — the mirror block is skipped entirely.

### Removed
- **`RELATIONSHIP_TYPE` edge** between `EntityType` vertices — superseded by `IS_HEAD_OF` + `HAS_TAIL` through `RelationshipType`.

### Configuration
- New `graphrag_config` keys: `schema_max_sample_files` (default 5), `schema_max_total_mb` (default 50), `strict_mode` (default false), `retrieval_include_entity` (auto: false when domain schema present, true otherwise), `enable_router_fallback` (default true).
- New env var: `PDF_IMAGE_CONCURRENCY` (default 8).
- `graphrag-ui` build now pins pnpm via `packageManager: "pnpm@9.15.0"` and ships an `.npmrc` allow-list for `@swc/core` / `esbuild` so the Docker image build does not trip pnpm 10's strict `[ERR_PNPM_IGNORED_BUILDS]` policy.

> Implementation-level details for v1.4.0 (parser internals, endpoint contracts, dialog state machine, prompt-resolution chain, schema-aware ECC worker logic, etc.) live in `dev/plans/graphrag/v1.4.0_implementation_notes.md`.

## [1.3.1]

### Changed
- Upgraded `pyTigerGraph` dependency to `>=2.0.3`
- Improved ingestion statistics: loading job results now parsed for accurate document counts and rejected line tracking
- Clarified file preparation log message to distinguish JSONL copies from converted files

### Fixed
- **WebSocket chat endpoint no longer crashes on early client disconnect**
  - `WebSocketDisconnect` caught separately during auth and conversation ID phases
  - Prevents `ASGI application` error when client closes before sending credentials
- **Loading jobs auto-recreated before ingestion** if missing (e.g., after schema drop or reinitialization)
  - Checks for required loading job before JSONL ingestion loop
  - Recreates from GSQL template if not found; fails with clear error if recreation fails

## [1.3.0]

### Added
- **Admin configuration UI** with role-based access for DB, LLM, and GraphRAG settings
  - Separate pages for DB config, LLM provider config, and GraphRAG config
  - Graph admin role restriction via `ConfigScopeToggle`
  - `apiToken` auth option added to GraphDB config with conditional UI
- **Per-graph chatbot LLM override** (`chat_service` in `llm_config`) with inheritance from `completion_service`
  - Missing keys fall back to `completion_service` automatically
  - Graph admins can configure per graph via the UI
- **Secret masking** in configuration API responses
  - GET responses return masked values; backend substitutes on save/test
  - Credentials never reach the frontend
- **Session idle timeout** (1 hour) that auto-clears the session on inactivity
  - Session data moved from `localStorage` to `sessionStorage`; theme stays in `localStorage`
  - Timer pauses during long-running operations (ingest, rebuild)
- **Auth guard** on all UI routes
  - `RequireAuth` wrapper redirects unauthenticated users to login
  - SPA routing with `serve -s` and catch-all route
- **GraphRAG config UI fields**
  - Search parameters: `top_k`, `num_hops`, `num_seen_min`, `community_level`, `doc_only`
  - Advanced ingestion settings: `load_batch_size`, `upsert_delay`, `default_concurrency`
  - All chunker settings (chunk_size, overlap_size, method, threshold, pattern) shown and saved regardless of selected chunker
- **Multimodal inherit checkbox** in LLM config UI
  - "Use same model as completion service" option in both single and multi-provider modes
  - Amber warning when inheriting: "Ensure your completion model supports vision input"
- **`get_embedding_config()`** getter in `common/config.py` for parity with other service getters
- **Greeting detection** in agent router
  - Regex-based pattern matching for common greetings, farewells, and thanks
  - Responds directly without invoking query generation or search
- **Centralized LLM token usage tracking**
  - All LLM call sites (15+) migrated to `invoke_with_parser` / `ainvoke_with_parser`
  - Supports both structured (JSON) and plain text LLM responses
- **JSON parsing fallback** for LLM responses
  - Handles responses wrapped in preamble text or markdown code fences
  - Entity extraction uses a 3-tier fallback: direct parse, code fence extraction, regex extraction
- **Cypher/GSQL output validation** before query execution
  - Checks for required query keywords before wrapping in `INTERPRET OPENCYPHER QUERY`
  - Invalid output raises an error and retries instead of executing garbage queries
- **Retriever scoring** for all retriever types when `combine=False`
  - Scoring logic lifted from `CommunityRetriever` into `BaseRetriever`
  - Similarity, Hybrid, and Sibling retrievers now score and rank context chunks
- **User-customized prompts** persisted under `configs/` across container restarts
- **Unit tests** for LLM invocation and JSON parsing (13 test cases)

### Changed
- **All config consumers use `get_xxx_config(graphname)` getters** instead of direct `llm_config` access
  - `root.py`, `report-service/root.py`, `ecc/main.py`, `ui.py` migrated
  - Test connection and save endpoints use `_build_test_config()` overlay pattern
  - `_unmask_auth` resolves credentials via getters for correct per-graph resolution
- **Multimodal service inherits completion model directly** when not explicitly configured
  - Removed hardcoded `DEFAULT_MULTIMODAL_MODELS` that silently substituted different models
- **LLM config UI improvements**
  - Red asterisk markers on mandatory model name fields
  - Shared `LLM_PROVIDERS` constant replaces duplicate provider lists
  - State synced when toggling between single/multi-provider modes
  - Reordered sections: Completion → Chatbot → Multimodal → Embedding
- Config file writes are now atomic with file locking to prevent race conditions
  - `_config_file_lock` prevents concurrent overwrites
  - In-memory config updates use atomic dict replacement instead of clear-and-update
- Chat history messages display instantly without typewriter animation
  - History messages tagged with `response_type: "history"` to skip CSS animation
- Chatbot model selection uses `chat_service` config with `completion_service` fallback
  - Community summarization prompt loaded at call time instead of import time
- README config documentation updated for clarity and consistency
  - Parameter descriptions focus on purpose, not implementation details
  - `token_limit`, `default_concurrency`, and other parameters reworded
  - `multimodal_service` defaults corrected to show inheritance from `completion_service`
- `default_concurrency` replaces `tg_concurrency` in `graphrag_config`
  - Configurable per graph
- Wired up `default_mem_threshold` and `default_thread_limit` in database connection proxy

### Fixed
- **Bedrock multimodal connection test** — 1x1 test PNG rejected by Bedrock image validation; replaced with 20x20 PNG
- **Provider-aware image format** in multimodal test and `image_data_extractor`
  - GenAI/VertexAI require `image_url` format; Bedrock/Anthropic use `type:"image"` with source block
- **report-service/root.py** — `llm_config` used but never imported (NameError on health endpoint)
- **Null service values** stripped before config reload (null = inherit, key should be absent)
- Login page shows proper error messages based on HTTP status
  - 401/403: "Invalid credentials"; other errors: "Server error (N)"; network failure: "Unable to connect"
- SPA routing fixed with catch-all route to login page
- Rebuild dialog button no longer flickers between status labels
  - Polling stops once rebuild completes; final status message preserved
- Idle timer pauses during long-running operations (ingest, rebuild)
  - Uses pause/resume instead of repeated signal activity calls
- Bedrock model names no longer trigger token calculator warnings
  - Provider prefix and version suffix stripped before tiktoken lookup
- Config reload no longer clears in-memory state during concurrent requests
- Startup validation restored for `llm_service` and `llm_model`
- `HTTPException` properly re-raised in config and DB test endpoints
