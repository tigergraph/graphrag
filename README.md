# TigerGraph GraphRAG

> ⚠️ **Disclaimer**  
> - **Supported Backend:** TigerGraph is the only Vector and Graph DB supported in this project. Hybrid Search is the officially supported retrieval method; other retrieval methods, and the agentic chat engine that orchestrates them, are provided as-is for self-service use.
> - **Limitations:** No official support is provided unless delivered through a Statement of Work (SOW) with the Solutions team. Customizations are customer-owned self-service to handle custom LLM service, prompt logic, UI integration, and pipeline orchestration. This project is provided "as is" without any warranties or guarantees.

## Table of Contents

- [Releases](#releases)
- [Overview](#overview)
  - [Nature Language Query](#nature-language-query)
  - [Knowledge Graph Query](#knowledge-graph-query)
- [Getting Started](#getting-started)
  - [Prerequisites](#prerequisites)
  - [Quick Start](#quick-start)
    - [Use TigerGraph Docker-Based Instance](#use-tigergraph-docker-based-instance)
    - [Use Pre-Installed TigerGraph Instance](#use-pre-installed-tigergraph-instance)
  - [Deploy GraphRAG Manually](#deploy-graphrag-manually)
    - [Manual Deploy of GraphRAG with Docker Compose](#manual-deploy-of-graphrag-with-docker-compose)
    - [Use Standalone TigerGraph instance (If preferred)](#use-standalone-tigergraph-instance-if-preferred)
    - [Manual Deploy of GraphRAG with Kubernetes](#manual-deploy-of-graphrag-with-kubernetes)
- [Use TigerGraph GraphRAG](#use-tigergraph-graphrag)
  - [Run Demo with Preloaded GraphRAG](#run-demo-with-preloaded-graphrag)
  - [Manually Build GraphRAG From Scratch](#manually-build-graphrag-from-scratch)
  - [Upgrade an Existing Graph](#upgrade-an-existing-graph)
- [Chat Engines and Agents](#chat-engines-and-agents)
  - [Agentic](#agentic)
  - [Agent memory](#agent-memory)
  - [Agent API](#agent-api)
  - [GSQL queries as agent tools](#gsql-queries-as-agent-tools)
  - [Classic](#classic)
- [Document Ingestion for Knowledge Graph](#document-ingestion-for-knowledge-graph)
  - [Ingest Documents from the UI](#ingest-documents-from-the-ui)
    - [Local File Upload](#local-file-upload)
    - [Download from Cloud](#download-from-cloud)
    - [Use Amazon BDA](#use-amazon-bda)
  - [Ingest Documents via API](#ingest-documents-via-api)
- [More Detailed Configurations](#more-detailed-configurations)
  - [DB configuration](#db-configuration)
  - [GraphRAG configuration](#graphrag-configuration)
  - [Chat History Configuration](#chat-history-configuration)
  - [MCP servers (agentic tools)](#mcp-servers-agentic-tools)
  - [LLM provider configuration](#llm-provider-configuration)
    - [Supported parameters](#supported-parameters)
    - [Provider examples](#provider-examples)
    - [OpenAI](#openai)
    - [Google GenAI](#google-genai)
    - [GCP VertexAI](#gcp-vertexai)
    - [Azure](#azure)
    - [AWS Bedrock](#aws-bedrock)
    - [Ollama](#ollama)
    - [Hugging Face](#hugging-face)
    - [Groq](#groq)
- [Tuning Guideline](#tuning-guideline)
  - [Tune in the right order](#1-tune-in-the-right-order)
  - [Chunking](#2-chunking--get-the-granularity-right)
  - [Extraction](#3-extraction--make-the-graph-clean-before-tuning-retrieval)
  - [Retrieval](#4-retrieval--match-context-size-to-the-question)
  - [Prompts](#5-prompts--last-resort-biggest-leverage-when-the-rest-is-right)
  - [Performance / cost knobs](#6-performance--cost-knobs)
  - [A working tuning loop](#7-a-working-tuning-loop)
- [Customization and Extensibility](#customization-and-extensibility)
  - [Test Your Code Changes](#test-your-code-changes)
    - [Testing with Pytest](#testing-with-pytest)
    - [Test Code Change in Docker Container](#test-code-change-in-docker-container)
  - [Test Script Options](#test-script-options)
    - [Configure LLM Service](#configure-llm-service)
    - [Configure Testing Graphs](#configure-testing-graphs)
    - [Configure Weights and Biases](#configure-weights-and-biases)

---

## Releases
* **12/22/2026**: GraphRAG v2.1.0 released. Agentic answers run on a Deep Agent that remembers conversations and user preferences, graph admins can register GSQL queries as agent tools, GSQL can be chosen as the query language, and added per-graph keyword search, the Docling document parser, a Stored Files tab that ingests selected documents, and encryption of agent memory and chat history. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v2.1.0) for details.
* **10/21/2026**: GraphRAG v2.0.4 released. Agentic answers reuse what the conversation and the graph schema already hold and plan from the graph's schema, Trace Logs show the structured queries that ran and the error of a failed answer, external MCP servers load again, and fixed planning and structured-query issues. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v2.0.4) for details.
* **10/12/2026**: GraphRAG v2.0.3 released. Improved agentic answers to multi-part and follow-up questions, kept answers within the chat model's input limit, added deleting chat conversations individually, in groups, or all at once, made the Migration Assistant check a graph's schema before repairing it, and fixed document retrieval, ingestion, and contextual search issues. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v2.0.3) for details.
* **8/28/2026**: GraphRAG v2.0.2 released. Added Migration Assistant data-integrity checks with targeted re-embedding of missing embeddings and re-summarization of incomplete community summaries, made agentic chat work with current and future tool-calling models automatically, and fixed rebuild, PDF extraction, and chat issues. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v2.0.2) for details.
* **7/22/2026**: GraphRAG v2.0.1 released. Fixed a chat error with models that return structured content (such as Gemini 3), and hardened knowledge-graph rebuild so it no longer hangs when the language model is unreachable. Relicensed from Apache 2.0 to AGPL-3.0. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v2.0.1) for details.
* **7/1/2026**: GraphRAG v2.0.0 released. Added an agentic chat engine that plans and runs its own retrieval (Planner and Reactive styles), external MCP tools, and structure-aware document chunking, along with additive prompt customization and many other improvements and bug fixes. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v2.0.0) for details.
* **6/23/2026**: GraphRAG v1.4.2 released. Added a knowledge graph compatibility check and repair tool to pick up shipped query fixes on existing graphs, along with more reliable ingestion for documents with spaces in their filenames and other improvements and bug fixes. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v1.4.2) for details.
* **5/30/2026**: GraphRAG v1.4.1 released. Added token-based login and a pre-flight upload conflict check, along with more resilient chat when vector search is unavailable and other improvements and bug fixes. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v1.4.1) for details.
* **5/16/2026**: GraphRAG v1.4.0 released. Added schema-aware knowledge graphs, auto retrieval method selection, and a Trace Logs UI, along with many other improvements and bug fixes. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v1.4.0) for details.
* **4/10/2026**: GraphRAG v1.3.0 released. Added an admin configuration UI with role-based access and per-graph chatbot LLM override, along with many other improvements and bug fixes. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v1.3.0) for details.
* **2/28/2026**: GraphRAG v1.2.0 released. Added Admin UI for graph initialization, document ingestion, and knowledge graph rebuild, along with many other improvements and bug fixes. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v1.2.0) for details.
* **9/22/2025**: GraphRAG is available now officially v1.1 (v1.1.0). AWS Bedrock support is completed with BDA integration for multimodal document ingestion. See [Release Notes](https://github.com/tigergraph/graphrag/releases/tag/v1.1.0) for details.
* **6/18/2025**: GraphRAG is available now officially v1.0 (v1.0.0). TigerGraph database is the only graph and vector storagge supported.
Please see [Release Notes](https://docs.tigergraph.com/tg-graphrag/current/release-notes/) for details.

---

## Overview

![GraphRAG Overview](./docs/img/TG-GraphRAG-Overview.png)

TigerGraph GraphRAG is an AI assistant that is meticulously designed to combine the powers of vector store, graph databases and generative AI to draw the most value from data and to enhance productivity across various business functions, including analytics, development, and administration tasks. It is one AI assistant with two core component services:
* A natural language assistant for Q&A with graph-powered solutions
* A knowledge graph builder for managing documents and graphs

You can interact with GraphRAG through the built-in chat interface and APIs. For now, your own LLM services (from OpenAI, Azure, GCP, AWS Bedrock, Ollama, Hugging Face and Groq.) are required to use GraphRAG, but in future releases you can use TigerGraph’s LLMs.

### Nature Language Query
![Nature Language Query](./docs/img/NatureLanguageQuery-Architecture.png)

When a question is posed in natural language, GraphRAG employs a novel three-phase interaction with both the TigerGraph database and a LLM of the user's choice, to obtain accurate and relevant responses.

The first phase aligns the question with the particular data available in the database. GraphRAG uses the LLM to compare the question with the graph’s schema and replace entities in the question by graph elements. For example, if there is a vertex type of `BareMetalNode` and the user asks `How many servers are there?`, the question will be translated to `How many BareMetalNode vertices are there?`. In the second phase, GraphRAG uses the LLM to compare the transformed question with a set of curated database queries and functions in order to select the best match. In the third phase, GraphRAG executes the identified query and returns the result in natural language along with the reasoning behind the actions.

Using pre-approved queries provides multiple benefits. First and foremost, it reduces the likelihood of hallucinations, because the meaning and behavior of each query has been validated.  Second, the system has the potential of predicting the execution resources needed to answer the question.

### Knowledge Graph Query
![Knowledge Graph Query](./docs/img/GraphRAG-Architecture.png)

For inquiries cannot be answered with structured graph data, GraphRAG employs an AI chatbots with graph-augmented Knowledge Graph based on a user's own documents or text data. It builds a knowledge graph from source material and applies its unique variant of knowledge graph-based RAG (Retrieval Augmented Generation) to improve the contextual relevance and accuracy of answers to natural-language questions.

GraphRAG will also identify concepts and build an ontology, to add semantics and reasoning to the knowledge graph, or users can provide their own concept ontology. Then, with this comprehensive knowledge graph, GraphRAG performs hybrid retrievals, combining traditional vector search and graph traversals, to collect more relevant information and richer context to answer users’ knowledge questions.

Organizing the data as a knowledge graph allows a chatbot to access accurate, fact-based information quickly and efficiently, thereby reducing the reliance on generating responses from patterns learned during training, which can sometimes be incorrect or out of date.

[Go back to top](#top)

---

## Getting Started

### Prerequisites
* Docker + Docker Compose Plugin, or Kubernetes
* TigerGraph DB 4.2+.
* API key of your LLM provider. (An LLM provider refers to a company or organization that offers Large Language Models (LLMs) as a service. The API key verifies the identity of the requester, ensuring that the request is coming from a registered and authorized user or application.) Currently, GraphRAG supports the following LLM providers: OpenAI, Azure OpenAI, GCP, AWS Bedrock.


### Quick Start

#### Use TigerGraph Docker-Based Instance
Set your LLM Provider (supported `openai` or `gemini`) api key as environment variable LLM_API_KEY and use the following command for a one-step quick deployment with TigerGraph Community Edition and default configurations:
```
curl -k https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/setup_graphrag.sh | bash
```

The GraphRAG instances will be deployed at `./graphrag` folder and TigerGraph instance will be available at `http://localhost:14240`.
To change installation folder, use `bash -s -- <graphrag_folder> <llm_provider>` instead of `bash` at the end of the above command.

> Note: for other LLM providers, manually update `configs/server_config.json` accordingly and re-run `docker compose up -d`

#### Use Pre-Installed TigerGraph Instance
Similar to the above setup, and use the following command for a one-step quick deployment connecting to a pre-installed TigerGraph with default configurations:
```
curl -k https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/setup_graphrag_tg.sh | bash
```

The GraphRAG instances will be deployed at `./graphrag` folder and connect to TigerGraph instance at `http://localhost:14240` by default.
To change installation folder, TigerGraph instance location or username/password, use `bash -s -- <graphrag_folder> <llm_provider> <tg_host> <tg_port> <tg_username> <tg_password>` instead of `bash` at the end of the above command.

[Go back to top](#top)


### Deploy GraphRAG Manually
The GraphRAG services can be deployed manually using Docker Compose or Kubernetes with updated configurations for different use cases.

#### Manual Deploy of GraphRAG with Docker Compose

##### Step 1: Get docker-compose file
Download the [docker-compose.yml](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/docker-compose.yml) file directly

The Docker Compose file contains all dependencies for GraphRAG including a TigerGraph database. If you want to use a separate TigerGraph instance, you can comment out the `tigergraph` section from the docker compose file and restart all services. However, please follow the instructions below to make sure your standalone TigerGraph server is accessible from other GraphRAG containers.

##### Step 2: Set up configurations

Next, download the following configuration files and put them in a `configs` subdirectory of the directory contains the Docker Compose file:
* [configs/server_config.json](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/configs/server_config.json)
* [configs/nginx.conf](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/configs/nginx.conf)

Here’s what the folder structure looks like:
```
    graphrag
    ├── configs
    │   ├── nginx.conf
    │   └── server_config.json
    └── docker-compose.yml
```

##### Step 3: Adjust configurations

Edit `llm_config` section of `configs/server_config.json` and replace `<YOUR_LLM_API_KEY>` to your own LLM_API_KEY for the LLM provider. 
 
> If desired, you can also change the model to be used for the embedding service and completion service to your preferred models to adjust the output from the LLM service.

##### Step 4: Configure Logging Level in Dockerfile (Optional)

To configure the logging level of the service, edit the Docker Compose file.

**By default, the logging level is set to "INFO".**

```console
ENV LOGLEVEL="INFO"
```

This line can be changed to support different logging levels.

**The levels are described below:**

| Level | Description |
| --- | --- |
| `CRITICAL` | A serious error. |
| `ERROR` | Failing to perform functions. |
| `WARNING` | Indication of unexpected problems, e.g. failure to map a user’s question to the graph schema. |
| `INFO` | Confirming that the service is performing as expected. Each request is recorded once, by its audit entry. |
| `DEBUG` | Detailed information, e.g. the functions retrieved during the `GenerateFunction` step, each request's entry line, and the HTTP calls GraphRAG makes to other services. |
| `DEBUG_PII` | Finer-grained information that could potentially include `PII`, such as a user’s question, the complete function call (with parameters), and the LLM’s natural language response. |
| NOTSET | All messages are processed. |

##### Step 5: Start all services

Now, simply run `docker compose up -d` and wait for all the services to start.

> Note: `graphrag` container will be down if TigerGraph service is not ready. Log into the `tigergraph` container, bring up tigergraph services and rerun `docker compose up -d` should resolve the issue.

##### Step 6: Stop all services (when needed)

Run command `docker compose down` and wait for all the service containers to stopped and removed.

[Go back to top](#top)

#### Use Standalone TigerGraph instance (If preferred)

> **_Note:_** Vector feature is available in both TigerGraph Community Edition 4.2.0+ and Enterprise Edition 4.2.0+.

If you prefer to start a TigerGraph Community Edition instance without a license key, please make sure the container can be accessed from the GraphRAG containers by add `--network graphrag_default`:
```
docker run -d -p 14240:14240 --name tigergraph --ulimit nofile=1000000:1000000 --init --network graphrag_default -t tigergraph/community:4.2.2
```

> Use **tigergraph/tigergraph:4.2.2** if Enterprise Edition is preferred.
> Setting up **DNS** or `/etc/hosts` properly is an alternative solution to ensure contains can connect to each other.
> Or modify`hostname` in `db_config` section of `configs/server_config.json` and replace `http://tigergraph` to your tigergraph container IP address, e.g., `http://172.19.0.2`. 

Check the service status with the following commands:
```
docker exec -it tigergraph /bin/bash
gadmin status
gadmin start all
```

After using the database, and you want to shutdown it, use the following shell commmand
```
gadmin stop all
```

[Go back to top](#top)


#### Manual Deploy of GraphRAG with Kubernetes

##### Step 1: Get kubernetes deployment file
  Download the [graphrag-k8s.yml](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/graphrag-k8s.yml) file directly

##### Step 2: Modify `graphrag-k8s.yml` (Optional)
  Remove the sections for tigergraph instance if you're using a standalone TigerGraph instance instead

##### Step 3: Set up server configurations
  Next, in the same directory as the Kubernetes deployment file is in, create a `configs` directory and download the following configuration files:
  * [configs/server_config.json](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/configs/server_config.json)

  Update the TigerGraph database information, LLM API keys and other configs accordingly.

##### Step 4: Install Nginx Ingress (Optional)
  If Nginx Ingress is not installed yet, it can be installed using `kubectl apply -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/controller-v1.2.1/deploy/static/provider/cloud/deploy.yaml`

##### Step 5: Start all services
  Replace `/path/to/graphrag/configs` with the absolute path of the `configs` folder inside `graphrag-k8s.yml`, and update the TigerGraph database information and other configs accordingly.

  Now, simply run `kubectl apply -f graphrag-k8s.yml` and wait for all the services to start.

##### Step 6: Stop all services (Optional)
  Run kubectl delete -f graphrag-k8s.yml and wait for all the services in the deployment to be deleted.

> Note: Nginx Ingress should be deleted using kubectl delete -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/controller-v1.2.1/deploy/static/provider/cloud/deploy.yaml if port 80 needs to be released

[Go back to top](#top)

---

## Use TigerGraph GraphRAG

GraphRAG is friendly to both technical and non-technical users. There is a graphical chat interface as well as API access to GraphRAG. Function-wise, GraphRAG can answer your questions by calling existing queries in the database, build a knowledge graph from your documents, and answer knowledge questions based on your documents.

### Run Demo with Preloaded GraphRAG

The pre-loaded knowledge graph `TigerGraphRAG` is provided for an express access to the GraphRAG features.

#### Step 1: Get data package

Download the following data file and put it under `/home/tigergraph/graphrag/` inside your TigerGraph container:
* [ExportedGraph.zip](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/data/ExportedGraph.zip)

Use the following commands if the file cannot be downloaded inside the TigerGraph container directly:
```
docker exec -it tigergraph mkdir -p /home/tigergraph/graphrag
docker exec -it tigergraph curl -kL https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/data/ExportedGraph.zip -o /home/tigergraph/graphrag/ExportedGraph.zip
```

> Note: command should be changed to equivalent formats if standalone TigerGraph instance is used

#### Step 2: Import data package
Next, log onto the TigerGraph instance and make use of the Database Import feature to recreate the GraphRAG:
```
docker exec -it tigergraph /bin/bash
gsql "import graph all from \"/home/tigergraph/graphrag\""
gsql "install query all"
```

Wait until the following output is given:
```
[======================================================================================================] 100% (26/26)
Query installation finished.
```

#### Step 3: Access Chatbot UI
Open your browser to access `http://localhost:<nginx_port>` to access GraphRAG Chat. For example: http://localhost:80

Enter the username and password of the TigerGraph database to login.

![Chat Login](./docs/img/ChatLogin.jpg)

On the top of the page, select `Classic` -> `Community Search` as RAG pattern and `TigerGraphRAG` as Graph.
![RAG Config](./docs/img/RAGConfig.jpg)

In the chat box, input the question `how to load data to tigergraph vector store, give an example in Python` and click the `send` button.
![Demo Question](./docs/img/DemoQuestion.jpg)

You can also ask other questions on statistics and data inside the TigerGraph database.
![Data          ](./docs/img/Inquiry.jpg)

[Go back to top](#top)


### Manually Build GraphRAG From Scratch

If you want to experience the whole process of GraphRAG, you can build the GraphRAG from scratch. However, please review the LLM model and service setting carefully because it will cost some money to re-generate embedding and data structure for the raw data.

#### Step 1: Get demo script

The following scripts are needed to run the demo. Please download and put them in the same directory `./graphrag` as the Docker Compose file:
* Demo driver: [graphrag_demo.sh](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/graphrag_demo.sh)
* GraphRAG initializer: [init_graphrag.py](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/init_graphrag.py)
* Example: [answer_question.py](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/tutorials/answer_question.py)

#### Step 2: Download the demo data

Next, download the following data file and put it in a `data` subdirectory of the directory contains the Docker Compose file:
* [data/tg_tutorials.jsonl](https://raw.githubusercontent.com/tigergraph/graphrag/refs/heads/main/docs/data/tg_tutorials.jsonl)

#### Step 3: Run the demo driver script

> Note: Python 3.11+ is needed to run the demo

It is recommended to use a virtual env to isolate the runtime environment for the demo
```
python3.11 -m venv demo
source demo/bin/activate
```

Now, simply run the demo script to try GraphRAG.
```
  ./graphrag_demo.sh
```

The script will:
1. Check the environment
1. Init TigerGraph schema and related queries needed
1. Load the sample data
1. Init the GraphRAG based on the graph and install required queries
1. Ask a question via Python to get answer from GraphRAG

### Upgrade an Existing Graph

Upgrading GraphRAG does not change graphs that already exist: their installed queries stay as they were until they are repaired. After upgrading, open **Knowledge Graph Admin → Migration Assistant** and check each graph. The check reports:

- **Schema compatibility** — whether the graph's schema supports the current release. Graphs created with GraphRAG 1.4 or later are compatible.
- **Queries** — installed queries that are outdated or missing. **Repair** reinstalls them in place, without rebuilding the knowledge graph.
- **Edge connections** — connections the schema lacks between documents, entities, domain vertex types and communities. **Repair** adds them before it repairs the queries, and installs again the queries that the schema change removes. Search on the graph is unavailable until this finishes.
- **Prompt overrides** — saved custom prompts in a format the current release no longer uses.
- **Data health** — vertices missing embeddings and communities missing summaries, each with its own regenerate action.
- **Document versions** — whether the graph records a checksum of each document's source file and which documents a newer one replaces. **Set up** adds this to the graph; [Stored Files](#stored-files) needs it to compare files with the graph and to replace documents.
- **Chunk section paths and summaries** — whether chunks store their section path and summary in their own fields. **Store separately** updates a graph created before 2.1.0: it changes the graph schema, installs the graph's queries again (search on the graph is unavailable until this finishes) and moves each chunk's section path out of its text. **Generate summaries** creates summaries for chunks without one, with one model request per chunk.

A graph created with a version earlier than 1.4 can't be repaired in place; the Migration Assistant reports this and does not offer **Repair**. Create a new graph and ingest its documents again.

Repair can't run while the graph is being rebuilt or ingested.

[Go back to top](#top)

---

## Chat Engines and Agents

GraphRAG offers two chat engines, chosen from the chat menu (or set as a per-graph default via `agent_style`). The **Agentic** engine is the default and recommended engine; the **Classic** engine remains available for straightforward, predictable question-answering.

### Agentic

The Agentic engine runs one of two agents, chosen with **Agent** in *General Settings* on the *GraphRAG Configuration* page, or with `agent_engine` in the [GraphRAG configuration](#graphrag-configuration):

| `agent_engine` | Agent |
|---|---|
| `"default"` (or not set) | The default agent: the Deep Agent |
| `"deepagent"` | The Deep Agent |
| `"legacy"` | The Planned / Reactive agent |

#### Deep Agent (default)

The Deep Agent decides everything itself: whether the question needs tools (greetings are answered directly), which tools to use and in what order, and when it has enough to answer. For questions with several parts it keeps a to-do list, and it can hand focused research to two helper agents, one for structured graph data and one for the ingested documents. Each answer cites the passages and queries it used, and the admin **Trace** shows every tool call, the to-do list and the token usage.

The agent works with these tools, always as the signed-in TigerGraph user:

- **GraphRAG search** — the graph schema, questions answered by a generated graph query, hybrid, similarity, contextual and community search, and keyword search when it is on for the graph.
- **TigerGraph lookups (read-only)** — vertex and edge counts, vertex and edge lookups, the installed queries of the graph, and read-only openCypher or GSQL, depending on `use_cypher`.
- **MCP tools** — the [MCP servers](#mcp-servers-agentic-tools) configured for the graph.

The agent cannot change data, ingest documents or install queries. TigerGraph permissions of the signed-in user still apply to every tool. With the Deep Agent, the Planned / Reactive style picker has no effect.

#### Legacy engine (Planned / Reactive)

With `agent_engine: "legacy"`, the Agentic engine runs the Planned / Reactive agent. The agent decides its **own** retrieval instead of following a fixed pipeline: it picks which methods to use (structural graph queries, vector search, keyword search, community search), can call external [MCP tools](#mcp-servers-agentic-tools), answers greetings and questions about itself directly, reuses what the conversation already answers and retrieves only what is missing, and cites the chunks and queries it used. It comes in two styles:

- **Planned** *(default)* — analyzes the question against the graph's schema up front, answers directly when the conversation or the schema already holds the answer (for example "what data do we have?"), and otherwise lays out the whole retrieval plan (which methods, how many, in what order) as a small DAG, executes it, then synthesizes one grounded answer. Predictable and efficient; a strong fit for most questions, including multi-part ones.
- **Reactive** — reasons and acts one step at a time, deciding each next retrieval from what the previous step returned, and keeps going until it can answer completely and accurately. More adaptive to what it finds, at the cost of more steps (and tokens) on complex questions.

Both styles send trivial/conversational messages straight to a direct answer, and record their retrieval in the admin **Trace** — the plan/steps and reasoning, the structured queries that ran, which chunks were retrieved, which the agent selected for the answer, and the error when an answer fails.

**Selecting a style.** In the chat UI, use the engine/style picker (Classic, or Agentic → Planned / Reactive). To set a per-graph default, configure `agent_style` (`auto` follows the configured default; `planned` or `reactive` force a style) — see [GraphRAG configuration](#graphrag-configuration). Depth is bounded by `agent_max_iterations` (Reactive) and `agent_max_replans` / `agent_max_total_steps` (Planned).

**Customizing agent behavior.** Each agentic style's retrieval strategy — and how messages are routed to a direct answer versus retrieval — is editable on the *Customize Prompts* page; see [§5 Prompts](#5-prompts--last-resort-biggest-leverage-when-the-rest-is-right).

### Agent memory

The Deep Agent keeps two kinds of memory, both stored on your own server:

- **Conversation memory** — each chat conversation continues where it left off, including after a restart. Long conversations are condensed automatically.
- **Long-term memory** — lasting preferences a user states (for example "answer in Japanese") are kept per user and graph and apply to all of that user's later conversations.

Memory is private to each TigerGraph user and needs a username and password login. API calls with a token keep no memory. `POST /{graph}/query` and `/{graph}/query_with_history` stay stateless: they use only the history sent with the request.

Memory is kept per graph. Each graph has its own SQLite file, `configs/graph_data/<graph>/agent_memory.sqlite`. The `configs` folder is already mounted, so memory survives container recreation, and a backup of `configs` includes users' conversations. Use one GraphRAG replica per `configs` folder.

### Memory encryption

The agent memory (conversations and long-term memories) and the chat history that GraphRAG stores on disk are always encrypted. Existing memory is encrypted in the background after an upgrade. Documents, their chunks and the keyword search index are not covered: they are stored in TigerGraph and in `configs/graph_docs/` and `configs/graph_data/`, so protect them with TigerGraph's encryption at rest and disk encryption.

There are three kinds of key:

- **Data key** — encrypts the stored memory. Each graph and the chat history has its own data key.
- **Global key** — protects the data keys of the chat history and of every graph that has no graph key.
- **Graph key** — protects the data key of one graph instead of the global key. Optional.

All keys are kept in `configs/graph_configs/`, apart from the data in `configs/graph_data/`:

- `master.key` — the global key. GraphRAG creates it on first start.
- `<graph>/master.key` — the graph key of a graph that has one.
- `<graph>/data_key.json`, `chat_history.data_key.json` — the data keys, encrypted with the global key or the graph key.

Back up `configs/graph_configs/` and keep the backup apart from the data. Without the keys, the stored memory cannot be read. The graphrag-ecc and chat-history containers mount the same `configs/` folder, and anyone who can read it, or a copy of it, can read the global key. To keep the global key out of that folder, use a mounted global key.

**Mounted global key.** To keep the global key in a secret manager instead, mount it as a file and set `GRAPHRAG_ENCRYPTION_KEY_FILE` to its path. The file holds one 256-bit key in base64, or several, one per line with the current key first, or a key file downloaded from GraphRAG. GraphRAG only reads a mounted global key. In Kubernetes, mount the secret as a folder, not with `subPath`, so a changed secret reaches the container.

**Managing the keys.** The **Memory Encryption** page under Setup → Server Configuration (superuser or globaldesigner; downloading a key and using your own key need a superuser), for all graphs or for one graph:

- **Rotate global key** / **Rotate graph key** — a GraphRAG-managed global key or graph key gets a new version, generated or your own. For a mounted global key, put the new key into the secret first, then click **Rotate global key**. If GraphRAG restarted after the secret changed, it asks for the previous global key once, and does not store it.
- **Rotate data keys** — encrypts the stored memory again with new data keys, in the background: for all graphs and the chat history, or for one of them with the rotate icon on its row.
- **Protected by: Global key / Graph key** (graph scope) — selects which key protects the data key of the graph. A new graph key is generated or your own; going back to the global key deletes the graph key.
- **Upload global key** / **Upload graph key** — shown when data is locked. If a global key or graph key is missing or does not match, for example after an upgrade without `configs/graph_configs/`, the data it protects is locked: Agent mode reports that the memory is locked, and nothing is read or written until the right key is uploaded. A wrong key is rejected.
- **Delete** (on a graph) — deletes the stored conversations and memories of the graph for all users, after the admin types the graph name. The graph and its documents do not change. Graphs that no longer exist in TigerGraph are listed apart under **Removed graphs**, where **Delete all** deletes their memory and keys together.
- **Reset** — deletes chat messages whose keys are lost, and starts the chat history again with a new data key.

The chat history is encrypted with every chat engine. Agent memory exists only on graphs that run Agent mode on the Deep Agent, so the graph key, the data key rotation and the Upload key of a graph are available only for those graphs. Memory left from an earlier use of the Deep Agent stays encrypted and can be deleted.

Every key action, also a refused one, is written to the audit log (`log.AUDIT-GRAPHRAG`) with the user, without the key.

Encryption of the chat history needs the chat-history service of this release.

### Agent API

The Deep Agent has its own REST API. All routes authenticate like the other graph routes and act on the caller's own conversations and memories. They are served on port 8000 and, through the bundled nginx, on port 80.

| Method | Path | Purpose |
|---|---|---|
| POST | `/{graph}/agent/chat` | Ask a question. Body: `query`, optional `conversation_id` (omit to start a conversation), optional `include_fields` (`["query_sources"]` adds the trace). Returns the answer and the `conversation_id`. |
| GET | `/{graph}/agent/tools` | The tools available on the graph |
| GET | `/{graph}/agent/threads` | The caller's conversations |
| GET / DELETE | `/{graph}/agent/threads/{conversation_id}` | Read or delete one conversation |
| GET | `/{graph}/agent/memories` | The caller's long-term memory files |
| GET / PUT / DELETE | `/{graph}/agent/memories/{path}` | Read, write (`{"content": ...}`) or delete one memory file, for example `AGENTS.md` |

The chat and query endpoints also use the Deep Agent when the Agentic engine is selected.

```bash
curl -s -u USER:PASS -X POST http://<host>/MyGraph/agent/chat \
  -H 'Content-Type: application/json' \
  -d '{"query": "How many publications are in the graph?"}'

# follow-up in the same conversation
curl -s -u USER:PASS -X POST http://<host>/MyGraph/agent/chat \
  -H 'Content-Type: application/json' \
  -d '{"query": "Which of them were issued by the FSA?", "conversation_id": "<id from the first answer>"}'
```

#### Calling the agent from another agent

Another agent can use GraphRAG as a tool. Give it a tool definition and the instructions below.

```json
{
  "name": "ask_graphrag",
  "description": "Ask the TigerGraph GraphRAG agent a question about the knowledge graph and its documents. Returns a cited answer. Pass conversation_id from a previous answer to ask a follow-up.",
  "input_schema": {
    "type": "object",
    "properties": {
      "query": {"type": "string", "description": "Self-contained question in natural language."},
      "conversation_id": {"type": "string", "description": "Id from a previous answer, to continue that conversation."}
    },
    "required": ["query"]
  }
}
```

### GSQL queries as agent tools

A GSQL query on the graph can become a tool that the agents call by name, for questions a fixed query answers better than a generated one. This takes two steps: a query gets a tool description, and a graph admin registers it as a tool. A query is never a tool only because of its description.

**Step 1: the tool description.** Write it in TigerGraph, or on the **Describe** tab of **Query Tools** on the Knowledge Graph Setup page. The query description holds a block in this format; text outside the block is kept:

```text
[GRAPHRAG_TOOL]
Returns: the number of orders placed in each month
Use for: questions about order volume over time
Do not use for: revenue or refund amounts
Output: month (YYYY-MM), orders (count)
[/GRAPHRAG_TOOL]
```

| Line | Required | What to write |
|---|---|---|
| `Returns:` | yes | The fact the query answers, not how it is written. |
| `Use for:` | yes | The questions the agent should use it for. |
| `Do not use for:` | no | Questions it must not be used for. |
| `Output:` | no | The output fields and their units or formats. |

A value can continue on the next lines. Describe each parameter in TigerGraph's parameter description: its meaning, its format and an example value, such as `First day of the period, YYYY-MM-DD, such as 2024-01-31`. A parameter without a default needs a description. In GSQL:

```gsql
UPDATE DESCRIPTION OF QUERY orders_per_month "[GRAPHRAG_TOOL]\nReturns: ...\nUse for: ...\n[/GRAPHRAG_TOOL]"
UPDATE DESCRIPTION OF QUERY_PARAM orders_per_month.since "First day of the period, YYYY-MM-DD, such as 2024-01-31"
```

The Describe tab writes the same description, and **Remove tool description** removes only the block. The Describe tab can also create a new query from its GSQL, with its description. With **Install the query** selected, the query is also installed in the background, which could take a few minutes; a query that is not installed can be installed later with **Install**. An installed query runs faster. A query that is not installed runs in interpreted mode. A query name can have at most 48 characters. The queries that GraphRAG installs itself are not listed and cannot become tools.

**Step 2: registration.** On the **Register** tab, a graph admin clicks **Discover queries**. GraphRAG reads the graph's queries, installed or not, once and lists those with a valid block, marks the ones that are not installed, and the others with the reason they were skipped. Only a query that TigerGraph reports as read-only can be registered. The admin selects queries and clicks **Register selected**. GraphRAG saves each tool, with its description and its parameters (types, descriptions and defaults), in `configs/graph_configs/<graph>/query_tools.json`. The agents build their tools from this file when they answer, so they make no TigerGraph call to find the tools.

A tool's result is cut to its first 30,000 characters of JSON, and the agent is told so. A registered tool stays as it was saved until an admin registers it again. Discover marks a registered tool whose description or parameters changed in TigerGraph, and one whose query no longer exists. A tool whose query was dropped returns an error that says so when it runs. A tool runs its query installed when the query is installed, and in interpreted mode otherwise. Before each run, GraphRAG checks that TigerGraph still reports the query as read-only; a tool whose query can now change data returns an error and is not run.

**Roles.** Discover, Register, Unregister and the Describe tab need a superuser, a globaldesigner, or a user with the admin role on the graph. Any user can list the registered tools. A tool runs with the signed-in user's connection, so TigerGraph permissions apply to every call.

**Settings.** Registered tools are their own opt-in: they are available to the Deep Agent, the Planned and Reactive agents and `/{graph}/agent/tools` whenever an admin registered them. `allow_installed_queries` controls only the Deep Agent's generic installed-query tool.

| Method | Path | Purpose |
|---|---|---|
| GET | `/ui/{graph}/query_descriptions` | The names of the graph's queries, installed or not. Admin. |
| GET | `/ui/{graph}/query_descriptions/{query}` | A query's install state, tool block, other description text and parameters. Admin. |
| POST | `/ui/{graph}/query_descriptions` | Write the tool block and parameter descriptions; with `gsql`, create a new query first (refused for a query that already exists), and with `install` also install it in the background. Admin. |
| GET | `/ui/{graph}/query_descriptions/{query}/install` | A query's install state: `done` (installed), `installing`, `failed`, `not_installed` or `missing`. Admin. |
| POST | `/ui/{graph}/query_descriptions/{query}/install` | Install a query that is not installed, in the background. Admin. |
| POST | `/ui/{graph}/query_descriptions/remove` | Remove only the tool block. Admin. |
| POST | `/ui/{graph}/query_tools/discover` | List the graph's queries with a valid block, with their install state, and the skipped ones. Admin. |
| GET | `/ui/{graph}/query_tools` | The registered tools. |
| POST | `/ui/{graph}/query_tools/register` | Register the queries in `names`. Admin. |
| POST | `/ui/{graph}/query_tools/unregister` | Unregister the queries in `names`. Admin. |

The older `register_docs`, `list_registered_queries`, `upsert_docs`, `delete_docs`, `upsert_from_gsql`, `delete_from_gsql` and `retrieve_docs` endpoints are deprecated and will be removed in a later release.

```markdown
## TigerGraph GraphRAG agent

You can ask a GraphRAG agent questions about the TigerGraph knowledge graph "<GRAPH>".
It searches the graph and the documents ingested into it, and answers with citations.
Use it for any question about that data. Don't answer such questions from your own knowledge.

Endpoint: POST http://<host>/<GRAPH>/agent/chat
Auth: HTTP Basic with a TigerGraph user. Answers respect that user's TigerGraph permissions.
Body (JSON):
  query            (string, required)   the question, in natural language, any language
  conversation_id  (string, optional)   omit for a new conversation; send the id from the previous
                                        response to ask a follow-up ("what about them?")
  include_fields   (list, optional)     ["query_sources"] to also get the trace (tool calls,
                                        cited passage ids, token usage)
Response (JSON):
  conversation_id            reuse it for follow-ups on the same topic
  natural_language_response  the answer (Markdown)
  answered_question          false = the knowledge graph did not have the information
  response_type              "deep_agent"
  query_sources              only when requested

Rules:
- Ask one self-contained question per call. For follow-ups, pass the same conversation_id;
  start a new conversation (omit the id) when the topic changes.
- If answered_question is false, don't invent an answer: report that the knowledge graph doesn't
  contain it, or rephrase the question more specifically and ask once more.
- A call can take 10-120 seconds; use a timeout of at least 180 s.
- Errors: 401 = bad credentials, 503 = database or vector store unavailable (retry later),
  422 = malformed body. Agent failures return 200 with answered_question=false and a generic message.
- The GraphRAG agent remembers stated preferences (e.g. "answer in Japanese") for this user across
  conversations. Don't send such instructions unless you mean them to persist.
```

Keep in mind:

- With a token login, `conversation_id` comes back `null` and every call stands alone. Use a username and password for follow-ups.
- Long-term memory belongs to the TigerGraph user. Agents that share one user also share its stored preferences; give each calling agent its own user if that matters.
- The API uses plain HTTP. Put TLS in front of it before exposing it outside a trusted network, because requests carry the user's credentials.


### Classic

A fixed pipeline: it routes the question to a retrieval method (auto-selected or configured), retrieves supporting passages and graph context, and synthesizes the answer. Fast and predictable, and it always grounds answers in retrieved passages — a solid choice for straightforward question-answering.

[Go back to top](#top)

---

## Document Ingestion for Knowledge Graph

Documents can be ingested into the knowledge graph either through the UI Admin page or manually via backend APIs.

> **Import Note**: Knowledge Graph needs to be initialized before document ingestion and should be refreshed after document ingestion to update graph content

![Document Processing Workflow](./docs/img/IngestionWorkflow.png)

### Ingest Documents from the UI

Open **Knowledge Graph Admin → Ingest Document**. Only an admin can manage the documents of a graph: a superuser or globaldesigner for all graphs, and a user with the admin role on a graph for that graph. The graph list shows only the graphs you can manage.

Files are added to a graph in three ways, and are then ingested from **Stored Files**:

- **Upload** — upload local files, or a folder with its subfolders.
- **Download from Cloud** — download files from S3, GCS or Azure with the provider's credentials. Each file keeps its path below the prefix, so `eval/2023/q1.pdf` with the prefix `eval/` is stored as `2023/q1.pdf`.
- **Amazon BDA** — use **Amazon Bedrock Data Automation** as the document pre-processor. BDA reads documents from one S3 bucket and writes the converted output to another, and that output is ingested in one step.

Uploaded and downloaded files are pre-processed when they are added: multimodal files such as PDFs are converted to text with extracted images, and each image gets a generated description and a reference in the text. The Upload and Download from Cloud tabs list their files, which can be deleted there. Each file becomes a document named after its file name, including the extension, so `notes.md` and `notes.pdf` are two documents. An upload is refused when another stored file has the same name apart from letter case, such as `Report.pdf` next to `report.pdf`, or a downloaded file with the same name; rename it or delete the other file first.

![Upload Files](./docs/img/LocalFileUpload.png)

![Download from Cloud](./docs/img/DownloadFromCloud.png)

![Use Amazon BDA](./docs/img/UseAmazonBDA.png)

#### Stored Files

On the **Upload** tab, **Add Files or Folders** adds files or a whole folder to the selection, and each choice adds to the files already selected. Files and folders can also be dropped together onto the tab. A folder keeps its subfolders in the stored file names. Hidden files and folders (such as `.DS_Store`) and Office lock files (`~$…`) are skipped.

**Stored Files** lists the uploaded and downloaded files of the graph, with their size, the time they were added, and their state:

| State | Meaning |
|---|---|
| Not ingested | The graph has no document for the file. |
| Ingested | The graph has the document from this exact file. |
| Changed | The file differs from the one the graph's document came from, for example because it was edited on disk. |
| Not verified | The graph has the document, but without a checksum to compare, for example because it was ingested with an earlier release. |
| Older version | The graph has the document under the name an earlier release gave it, without the extension. |
| Conflict | Another stored file has the same path, apart from letter case, for example the same file in two sources. |

Select files one by one or by state, then:

- **Ingest selected** loads the files that are not ingested. With **Override documents already in the graph**, it also loads Changed and Not verified files as a new version of their document, and Older version files under their current name. The earlier version stays in the graph and in search results until a rebuild removes it. If no rebuild has processed the earlier version yet, rebuilds skip it. Override needs document versions, which the Migration Assistant sets up (see [Upgrade an Existing Graph](#upgrade-an-existing-graph)). Ingested and Conflict files are not loaded.
- **Delete selected** deletes the stored files. The documents in the graph do not change.

To resolve a conflict, click **Rename** under a file in conflict and enter a new name; the extension stays the same. The file then gets its own state. Deleting one of the files also resolves the conflict.

Ingest loads the document content only. Rebuild the knowledge graph to process the new and changed documents.

In the **Rebuild Knowledge Graph** dialog, **Remove replaced document versions** also removes the chunks and images of earlier document versions whose new version is processed, and the entities found only in them. The earlier documents stay in the graph. The option is off by default. A later rebuild with the option removes them, also when there are no new documents to process.

Stored files are kept on the server in `configs/graph_docs/uploads/<graph>/` and `configs/graph_docs/downloads/<graph>/`, so they stay when the containers are recreated. To add files without the UI, put them in another folder under `configs/graph_docs/` with one subfolder per graph, such as `configs/graph_docs/server/<graph>/`. Stored Files lists them with the folder name as their source, together with the files in its subfolders. A file's document id is its path below the graph's folder, with the folders joined by `__`: `corpus/2023/q1.pdf` gets the id `corpus__2023__q1.pdf`, and a file at the top of the folder has its file name as id.

#### Time and model use of ingest and rebuild

Adding files, an ingest from Stored Files, a rebuild and the Migration Assistant's **Generate summaries** each report how long they took, how many model calls they made, the tokens they used and the cost. The result message shows them, and the log has one summary line per run, which starts with the kind of run (`Ingest Usage:`, `Conversion Usage:`, `Rebuild Usage:`, `Chunk Summaries Usage:`) and gives the totals by kind of call (entity extraction, image descriptions, chunk and community summaries, embeddings). `grep 'Usage:'` finds all of them. The cost uses `input_cost_per_1m` and `output_cost_per_1m` of the service when they are set. The last run of each kind is kept in `configs/graph_data/<graph>/run_usage.json`, and `GET /ui/{graph}/run_usage` returns it to an admin of the graph.

### Ingest Documents via API

For examples of how to ingest documents through the backend API, refer to the **[GraphRAG Demo Notebook](./docs/notebooks/GraphRAGDemo.ipynb)**.

`POST /{graph}/graphrag/create_ingest` and `POST /{graph}/graphrag/ingest` need an admin of the graph, as in the UI. With `"data_source": "server"`, `data_source_config.data_path` is a folder on the GraphRAG server that is visible to the graphrag container; its files are converted and then loaded by `ingest`. The folder must be under `configs/graph_docs/`, for example `configs/graph_docs/server/<graph>/`. A superuser can name any folder there; a graph admin can name only the graph's own stored files. A document that is already in the graph with other content loads as a new version, as with **Override** in Stored Files. Ingest does not process the documents; call `GET /{graph}/graphrag/forceupdate` or rebuild the knowledge graph to process them. Add `?remove_replaced=true` to also remove replaced document versions.


[Go back to top](#top)

---

## More Detailed Configurations

### DB configuration
Copy the below into `configs/server_config.json` and edit the `hostname` to match your database's configuration. Token authentication is handled automatically — an api token is obtained from the username/password when the database requires one, unless a static api token is configured. Set the timeout, memory threshold, and thread limit parameters as desired to control how much of the database's resources are consumed when answering a question.

```json
{
    "db_config": {
        "hostname": "http://tigergraph",
        "restppPort": "9000",
        "gsPort": "14240",
        "username": "tigergraph",
        "password": "tigergraph",
        "default_timeout": 300,
        "default_mem_threshold": 5000,
        "default_thread_limit": 8
    }
}
```

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `hostname` | string | `"http://tigergraph"` | TigerGraph server URL. |
| `restppPort` | string | `"9000"` | RESTPP port for TigerGraph API requests. |
| `gsPort` | string | `"14240"` | GSQL port for TigerGraph admin operations. |
| `username` | string | `"tigergraph"` | TigerGraph database username. |
| `password` | string | `"tigergraph"` | TigerGraph database password. |
| `graphname` | string | `""` | Default graph name. Usually left empty (selected at runtime). |
| `apiToken` | string | `""` | Optional pre-generated token for the service's background operations. Interactive requests always authenticate as the signed-in user. |
| `default_timeout` | int | `300` | Default query timeout in seconds. |
| `default_mem_threshold` | int | `5000` | Memory threshold (MB) for query execution. |
| `default_thread_limit` | int | `8` | Max threads for query execution. |

### GraphRAG configuration
Copy the below code into `configs/server_config.json`. You shouldn’t need to change anything unless you change the port of the chat history service in the Docker Compose file.

```json
{
    "graphrag_config": {
        "reuse_embedding": false,
        "ecc": "http://graphrag-ecc:8001",
        "chat_history_api": "http://chat-history:8002",
        "chunker": "semantic",
        "extractor": "llm",
        "top_k": 5,
        "num_hops": 2,
        "max_results": 10
    }
}
```

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `reuse_embedding` | bool | `true` | Reuse existing embeddings instead of regenerating them. |
| `ecc` | string | `"http://graphrag-ecc:8001"` | URL of the knowledge graph build service. No change needed when using the provided Docker Compose file. Only a superuser can change it. |
| `chat_history_api` | string | `"http://chat-history:8002"` | URL of the chat history service. No change needed when using the provided Docker Compose file. Only a superuser can change it. |
| `chunker` | string | `"semantic"` | Default document chunker. Options: `semantic`, `character`, `regex`, `markdown`, `html`, `recursive`. |
| `extractor` | string | `"llm"` | Entity extraction method. Use `llm` (schema-aware, recommended). `graphrag` is **deprecated** and will be removed in a future release. |
| `strict_mode` | bool | `false` | Dynamic-schema enforcement during extraction. When `true`, entities and relationships that don't match the domain schema are dropped. When `false` (default), unmatched nodes fall back to generic `Entity` vertices. |
| `retrieval_include_entity` | bool \| null | `null` (auto) | Whether retriever queries include the generic `Entity` vertex alongside domain types. When unset, the server uses `false` if a domain schema exists and `true` otherwise. Set explicitly to override. |
| `schema_max_sample_files` | int | `5` | Maximum number of sample documents accepted by the *Generate from sample documents* path on the *Initialize Knowledge Graph* dialog. |
| `schema_max_total_mb` | int | `50` | Combined upload cap (MB) across all sample files for schema extraction. Bounds the content sent to the LLM. A single file may use the full budget; no separate per-file cap. |
| `enable_router_fallback` | bool | `true` | When a structured query returns no result, fall back to vector search instead of failing the query. Applies to the classic engine (after the function-call or Cypher path fails its retries) and to the planned agent (when a structural query returns no rows). |
| `chunker_config` | object | `{}` | Chunker-specific settings (see sub-parameters below). All settings are saved regardless of which chunker is selected as default. |
| ↳ `chunk_size` | int | `2048` | Maximum number of characters per chunk. Used by `character`, `markdown`, `html`, and `recursive` chunkers. Larger values produce fewer, bigger chunks; smaller values produce more, finer-grained chunks. |
| ↳ `overlap_size` | int | 1/8 of `chunk_size` | Number of overlapping characters between consecutive chunks. Used by `character`, `markdown`, `html`, and `recursive` chunkers. More overlap preserves cross-chunk context but increases total chunk count. Set to `0` for no overlap. |
| ↳ `method` | string | `"percentile"` | Breakpoint detection method for the `semantic` chunker. Options: `percentile`, `standard_deviation`, `interquartile`, `gradient`. Controls how the chunker decides where to split based on embedding similarity. |
| ↳ `threshold` | float | `0.95` | Similarity threshold for the `semantic` chunker. Higher values produce more splits (smaller chunks); lower values produce fewer splits (larger chunks). |
| ↳ `pattern` | string | `""` | Regular expression pattern for the `regex` chunker. The document is split at each match of this pattern. |
| `top_k` | int | `5` | Number of initial seed results to retrieve per search. Also caps the final scored results. Increasing `top_k` increases the overall context size sent to the LLM. |
| `num_hops` | int | `2` | Number of graph hops to traverse from seed nodes during hybrid search. More hops expand the result set with related context. |
| `num_seen_min` | int | `2` | Minimum occurrence count for a node to be included during hybrid search traversal. Higher values filter out loosely connected nodes, reducing context size. |
| `max_results` | int | `2 × top_k` | Caps the number of result chunks hybrid and community search return, ranked by relevance to the question, instead of every chunk the expansion (or community membership) reaches. When unset it is twice `top_k`, which is also the minimum; set higher to return more context. Lowering it reduces the context sent to the LLM. |
| `keyword_search` | bool | `false` | If true, hybrid search also returns the chunks whose section path and text hold most of the question's distinctive words (BM25 keyword search), such as names, codes, numbers and table labels that vector search can miss, and the agentic engines can run a keyword search. Turn it on per graph with the **Keyword Search** card on the Knowledge Graph Setup page, which also builds the graph's keyword index. The index is saved in `configs/graph_data/<graph>/` and reused after a restart. Documents ingested later are added to the index within a minute. Keyword search works in any language, matches other forms of a word, searches a misspelled word as the closest word in the documents, finds the long form of an abbreviation that a document defines, such as "Return on Equity (ROE)", and finds a name by its initials written in capitals, such as "MLK" for "Martin Luther King". |
| `keyword_language` | string | (detected) | The language whose word forms keyword search matches in Latin-script text, for example "plans" and "plan". By default it is the language most of the graph's Latin-script text is written in, found when the index is built (English when there is too little Latin-script text). Text in other scripts uses the language of its script (Russian for Cyrillic, Arabic, Greek, Hindi and others). Set it per graph only to use another Snowball language name, such as `french`, or `none` to match exact word forms only. |
| `rerank` | bool | same as `keyword_search` | If true, hybrid search gathers about three times as many candidate passages, including keyword matches when keyword search is on, and the chat model orders them by how directly each answers the question. The usual number of results is kept. Adds one model call per hybrid search. |
| `community_level` | int | `2` | Community hierarchy level for community search. Higher levels retrieve broader, higher-order community summaries. |
| `use_cypher` | bool | `true` | Language of the graph queries that GraphRAG writes to answer questions: openCypher when `true`, read-only GSQL when `false`. Set it with **Query Language** in *General Settings* on the GraphRAG Configuration page, for all graphs or for one graph. When it is not set, the deprecated `USE_CYPHER` environment variable of the graphrag service is used. GSQL will be the default in a future release. |
| `agent_engine` | string | `"default"` | Agent that the Agentic engine runs: `"default"` (the default agent, the Deep Agent), `"deepagent"` (the Deep Agent) or `"legacy"` (the Planned / Reactive agent). See [Agentic](#agentic). |
| `deep_agent` | object | `{}` | Deep Agent settings (see sub-parameters below). |
| ↳ `memory_backend` | string | `"sqlite"` | Where agent memory is stored: `sqlite` (the graph's config folder) or `memory` (kept until restart). See [Agent memory](#agent-memory). |
| ↳ `long_term_memory` | bool | `true` | Keep each user's lasting preferences across conversations. |
| ↳ `subagents` | bool | `true` | Let the agent hand focused research to its helper agents. |
| ↳ `recursion_limit` | int | `80` | Most steps the agent may take for one question. |
| ↳ `allow_installed_queries` | bool | `true` | Let the agent list and run the graph's read-only installed queries with its generic installed-query tool. Queries that change data are not available to it. Queries an admin registered as tools (see [GSQL queries as agent tools](#gsql-queries-as-agent-tools)) are a separate opt-in and stay available when this is `false`. |
| ↳ `installed_query_allowlist` | list | `["*"]` | Name patterns of the installed queries the agent may run. |
| ↳ `max_tool_output_chars` | int | `60000` | Most characters of one tool result the agent reads. |
| `agent_style` | string | `"planned"` | Planned / Reactive agent only. Default agentic engine style: `"planned"` (plan the whole retrieval up front) or `"reactive"` (decide each step from the last result). The chat menu can override per request. See [Chat Engines and Agents](#chat-engines-and-agents). |
| `agent_max_iterations` | int | `30` | Reactive agent only: maximum reason-act-observe steps before it must answer. |
| `agent_max_replans` | int | `3` | Planned agent only: how many times the planner may extend its plan when the gathered context is insufficient. |
| `cypher_max_attempts` | int | `5` | How many times generated graph queries (openCypher, or GSQL when `use_cypher` is `false`) may run for one question. Twice as many may be generated and checked: a query that fails the check does not run. A query that times out runs once more with three times the time limit. |
| `planner_max_output_tokens` | int | `4000` | Planned agent only: the most output tokens the planner may use for one plan. Reasoning models use at least `16000`. |
| `agent_max_total_steps` | int | `20` | Planned agent only: hard cap on executed retrieval steps across all replans. |
| `chunk_only` | bool | `true` | If true, hybrid search only retrieves document chunks, excluding entity data. |
| `doc_only` | bool | `false` | If true, hybrid search retrieves whole documents instead of chunks. Significantly increases context size. |
| `with_chunk` | bool | `true` | If true, community search also includes document chunks alongside community summaries. Increases context size. |
| `doc_process_switch` | bool | `true` | Enable/disable document processing during knowledge graph build. |
| `entity_extraction_switch` | bool | same as `doc_process_switch` | Enable/disable entity extraction during knowledge graph build. |
| `community_detection_switch` | bool | same as `entity_extraction_switch` | Enable/disable community detection during knowledge graph build. |
| `extract_images` | bool | `true` | Run the multimodal LLM on images extracted from documents to generate alt-text. Set to `false` to skip the image-description pass entirely — much faster, at the cost of losing image content from retrieval. Configurable per graph. |
| `document_parser` | string | `"default"` | The parser for PDF, Word, Excel (`.xlsx`), HTML, CSV and XML files: `"default"` or `"docling"`. See *Document parser* in the ingestion tuning tips. Also in *Ingestion Settings* on the *GraphRAG Configuration* page. Configurable per graph. |
| `min_image_dim_px` | int | `100` | Smallest side (in px) an image must have to be sent to the multimodal LLM. Smaller images are tagged "decorative image" without an LLM call. Configurable per graph. |
| `load_batch_size` | int | `500` | Batch size for document loading. |
| `upsert_delay` | int | `0` | Delay in seconds between loading batches. |
| `default_concurrency` | int | `10` | Base concurrency level for parallel processing. Configurable per graph. |
| `process_interval_seconds` | int | `300` | Interval (seconds) for background consistency processing. |
| `cleanup_interval_seconds` | int | `300` | Interval (seconds) for background cleanup. |
| `checker_batch_size` | int | `100` | Batch size for background consistency checking. |
| `enable_consistency_checker` | bool | `false` | Enable the background consistency checker. |
| `graph_names` | list | `[]` | Graphs to monitor when consistency checker is enabled. |

### Chat History Configuration
Copy the below code into `configs/server_config.json`. You shouldn’t need to change anything unless you change the port of the chat history service in the Docker Compose file.

```json
{
    "chat_config": {
        "apiPort":"8002",
        "dbPath": "chats.db",
        "dbLogPath": "db.log",
        "logPath": "requestLogs.jsonl",
        "conversationAccessRoles": ["superuser", "globaldesigner"],
        "authCacheSeconds": 60
    }
}
```

| Parameter | Type | Default | Description |
|---|---|---|---|
| `apiPort` | string | `"8002"` | Port of the chat history service. |
| `conversationAccessRoles` | list | `["superuser", "globaldesigner"]` | TigerGraph roles that can read all users' feedback and conversations. |
| `authCacheSeconds` | int | `60` | How long, in seconds, the chat history service remembers a signed-in user that TigerGraph has verified. `0` verifies every request. |

The chat history service checks every request with TigerGraph, as the user who sent it. The provided Docker Compose files do not publish its port: only GraphRAG reaches it.

[Go back to top](#top)


### MCP servers (agentic tools)
The agentic chat engine can call external [Model Context Protocol](https://modelcontextprotocol.io) (MCP) servers as extra tools. Configure them on the **Setup → Server Configuration → MCP Servers** page (**superuser only**). Each server has a **Test** button that connects exactly as the engine will and lists its tools; a server can only be **Saved** after its test passes.

#### Fields

| Field | Applies to | What it is | Example |
|---|---|---|---|
| **Name** | both | Unique label; also the planner's tool prefix (`<name>.<tool>`). No dots. | `weather` |
| **Transport** | both | `http` (recommended) or `stdio`. | `http` |
| **URL** | http | The server's streamable HTTP endpoint. | `https://mcp.example.com/mcp` |
| **Headers** | http | Static headers sent on every request (e.g. auth). Stored masked. | `Authorization` = `Bearer abc123` |
| **Library tarball** | stdio | Filename of a `.tar.gz` in `configs/mcp_servers/` that GraphRAG installs. | `weather_mcp-1.0.tar.gz` |
| **Command** | stdio | The console script the installed package provides, or `python`. | `weather-mcp` |
| **Args** | stdio | Arguments passed to the command. | `-vv` |
| **Env** | stdio | Environment variables for the subprocess. Stored masked. | `WEATHER_API_KEY` = `…` |
| **Allowed tools** | both | Globs of tool names to expose (default `*`). | `get_*, list_*` |
| **Enabled** | both | Off hides the server (and, per-graph, suppresses a same-named global one). | `true` |
| **Forward user** | both | Send the signed-in username to the server (via MCP `_meta`). | `false` |

#### HTTP (recommended)
The MCP server is an **external resource you run and manage yourself** — GraphRAG only needs its URL.

Example — a hosted server that needs an API key:
- **Transport**: `http`
- **URL**: `https://mcp.example.com/mcp`  *(for a server on the same host as GraphRAG, use `http://host.docker.internal:9000/mcp`)*
- **Headers**: `Authorization` = `Bearer abc123`

Click **Test**, then **Save**. Nothing runs inside the GraphRAG container.

#### stdio (Python server run by GraphRAG)
Provide the server as a **source tarball** (`.tar.gz`); GraphRAG installs it (with its dependencies) and launches it by the **console script** the package ships.

1. Get the server's `.tar.gz` — build it with `python -m build` (produces `dist/<name>-<ver>.tar.gz`) or download the sdist from PyPI.
2. In **MCP Servers → Add server**, set **Transport** = `stdio`, then either:
   - click **Upload** next to *Library tarball* to upload the `.tar.gz` (the field auto-fills with its filename), **or**
   - copy the `.tar.gz` into `configs/mcp_servers/` on the host and type the filename in the field.
3. Fill the remaining fields, then **Test** (GraphRAG installs the tarball, launches the command, lists its tools) and **Save**.

Example — a packaged `weather-mcp` server:
- **Transport**: `stdio`
- **Library tarball**: `weather_mcp-1.0.tar.gz`
- **Command**: `weather-mcp`  *(the console script the package registers; if it has none, use **Command** `python` + **Args** `-m, weather_mcp`)*
- **Args**: `-vv`
- **Env**: `WEATHER_API_KEY` = `…`

GraphRAG re-installs the configured tarballs on startup (only those referenced by the MCP config), so they persist across restarts. Uploading is **superuser-only**, since the package runs inside the GraphRAG server.

> Only **Python** servers run under stdio (GraphRAG bundles Python + the MCP SDK). For a server needing another runtime — e.g. a Node `npx` server — run it yourself and connect over **HTTP**.

Servers added under a specific graph override global ones with the same name; setting a per-graph entry to *disabled* suppresses a same-named global server.

[Go back to top](#top)


### LLM provider configuration
In the `llm_config` section of `configs/server_config.json` file, copy JSON config template from below for your LLM provider, and fill out the appropriate fields. Only one provider is needed.

#### Structure overview

```json
{
  "llm_config": {
    "authentication_configuration": {
      "OPENAI_API_KEY": "sk-..."
    },
    "completion_service": {
      "llm_service": "openai",
      "llm_model": "gpt-4.1-mini",
      "model_kwargs": { "temperature": 0 },
      "prompt_path": "./common/prompts/openai_gpt4/"
    },
    "embedding_service": {
      "embedding_model_service": "openai",
      "model_name": "text-embedding-3-small"
    },
    "chat_service": {
      "llm_model": "gpt-4.1"
    },
    "multimodal_service": {
      "llm_service": "openai",
      "llm_model": "gpt-4o"
    }
  }
}
```

- `authentication_configuration`: Shared credentials for all services. Service-level keys take precedence over top-level keys.
- `completion_service` **(required)**: LLM for knowledge graph building and query generation.
- `embedding_service` **(required)**: Text embedding model for document indexing.
- `chat_service` *(optional)*: Chatbot LLM override. Missing keys are inherited from `completion_service`. Configurable per graph.
- `multimodal_service` *(optional)*: Vision/image model for document ingestion.

#### Supported parameters

**Top-level `llm_config` parameters:**

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `authentication_configuration` | object | — | Shared authentication credentials for all services. Service-level values take precedence. |
| `token_limit` | int | — | Hard cap on token count for a prompt carrying retrieved context, prompt included. Context beyond it is truncated. Inherited by all services if not set at service level. `0` or omitted uses the chat model's own input limit when known, otherwise no cap. |

**`completion_service` parameters:**

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `llm_service` | string | **Yes** | — | LLM provider. Options: `openai`, `azure`, `vertexai`, `genai`, `bedrock`, `sagemaker`, `groq`, `ollama`, `huggingface`, `watsonx`. |
| `llm_model` | string | **Yes** | — | Model name for knowledge graph building and query generation (e.g., `gpt-4.1-mini`). |
| `authentication_configuration` | object | No | inherited from top-level | Service-specific auth credentials. Overrides top-level values. |
| `model_kwargs` | object | No | `{}` | Additional model parameters (e.g., `{"temperature": 0}`). |
| `prompt_path` | string | No | `"./common/prompts/openai_gpt4/"` | Path to prompt template files. |
| `base_url` | string | No | — | Custom API endpoint URL. |
| `token_limit` | int | No | inherited from top-level | Hard cap on token count for a prompt carrying retrieved context, prompt included. Context beyond it is truncated. `0` or omitted uses the model's own input limit when known, otherwise no cap. |

> **Gemini models:** Gemini 3.5 Flash-Lite, Gemini 3.6 and later, and Gemini 4 models ignore `temperature`, so GraphRAG does not send it to them. Other Gemini 3 models use temperature `1.0` when `model_kwargs` sets a lower one, as Google recommends for these models.

**`embedding_service` parameters:**

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `embedding_model_service` | string | **Yes** | — | Embedding provider. Options: `openai`, `azure`, `vertexai`, `genai`, `bedrock`, `ollama`. |
| `model_name` | string | **Yes** | — | Embedding model name (e.g., `text-embedding-3-small`). |
| `dimensions` | int | No | `1536` | Embedding vector dimensions. |
| `authentication_configuration` | object | No | inherited from top-level | Service-specific auth credentials. Overrides top-level values. |

**`chat_service` parameters (optional):**

Chatbot LLM override. If not configured, inherits from `completion_service`. Configurable per graph via the UI.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `llm_service` | string | No | same as completion | LLM provider for the chatbot. |
| `llm_model` | string | No | same as completion | Model name for the chatbot. |
| `authentication_configuration` | object | No | inherited from completion | Auth credentials. Service-level values take precedence. |
| `model_kwargs` | object | No | inherited from completion | Additional model parameters (e.g., `{"temperature": 0}`). |
| `prompt_path` | string | No | inherited from completion | Path to prompt template files. |
| `base_url` | string | No | inherited from completion | Custom API endpoint URL. |
| `token_limit` | int | No | inherited from completion | Hard cap on token count for a prompt carrying retrieved context to the chatbot LLM, prompt included. Context beyond it is truncated. `0` or omitted uses the model's own input limit when known, otherwise no cap. |

**`multimodal_service` parameters (optional):**

Vision model for image processing during document ingestion. If not configured, inherits from `completion_service` — ensure the completion model supports vision input.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `llm_service` | string | No | inherited from completion | Multimodal LLM provider. |
| `llm_model` | string | No | inherited from completion | Vision model name (e.g., `gpt-4o`). |
| `authentication_configuration` | object | No | inherited from completion | Service-specific auth credentials. Overrides top-level values. |
| `model_kwargs` | object | No | inherited from completion | Additional model parameters. |
| `prompt_path` | string | No | inherited from completion | Path to prompt template files. |

#### Provider examples

#### OpenAI
In addition to the `OPENAI_API_KEY`, `llm_model` and `model_name` can be edited to match your specific configuration details.

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "openai",
            "model_name": "text-embedding-3-small",
            "authentication_configuration": {
                "OPENAI_API_KEY": "YOUR_OPENAI_API_KEY_HERE"
            }
        },
        "completion_service": {
            "llm_service": "openai",
            "llm_model": "gpt-4.1-mini",
            "authentication_configuration": {
                "OPENAI_API_KEY": "YOUR_OPENAI_API_KEY_HERE"
            },
            "model_kwargs": {
                "temperature": 0
            },
            "prompt_path": "./common/prompts/openai_gpt4/"
        }
    }
}
```

#### Google GenAI

Get your Gemini API key via https://aistudio.google.com/app/apikey.

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "genai",
            "model_name": "models/gemini-embedding-exp-03-07",
            "dimensions": 1536,
            "authentication_configuration": {
                "GOOGLE_API_KEY": "YOUR_GOOGLE_API_KEY_HERE"
            }
        },
        "completion_service": {
            "llm_service": "genai",
            "llm_model": "gemini-2.5-flash",
            "authentication_configuration": {
                "GOOGLE_API_KEY": "YOUR_GOOGLE_API_KEY_HERE"
            },
            "model_kwargs": {
                "temperature": 0
            },
            "prompt_path": "./common/prompts/google_gemini/"
        }
    }
}
```

#### GCP VertexAI

Follow the GCP authentication information found here: https://cloud.google.com/docs/authentication/application-default-credentials#GAC and create a Service Account with VertexAI credentials. Then add the following to the docker run command:

```sh
-v $(pwd)/configs/SERVICE_ACCOUNT_CREDS.json:/SERVICE_ACCOUNT_CREDS.json -e GOOGLE_APPLICATION_CREDENTIALS=/SERVICE_ACCOUNT_CREDS.json
```

And your JSON config should follow as:

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "vertexai",
            "model_name": "GCP-text-bison",
            "authentication_configuration": {}
        },
        "completion_service": {
            "llm_service": "vertexai",
            "llm_model": "text-bison",
            "model_kwargs": {
                "temperature": 0
            },
            "prompt_path": "./common/prompts/gcp_vertexai_palm/"
        }
    }
}
```

#### Azure

In addition to the `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, and `azure_deployment`, `llm_model` and `model_name` can be edited to match your specific configuration details.

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "azure",
            "model_name": "GPT35Turbo",
            "azure_deployment":"YOUR_EMBEDDING_DEPLOYMENT_HERE",
            "authentication_configuration": {
                "OPENAI_API_TYPE": "azure",
                "OPENAI_API_VERSION": "2022-12-01",
                "AZURE_OPENAI_ENDPOINT": "YOUR_AZURE_ENDPOINT_HERE",
                "AZURE_OPENAI_API_KEY": "YOUR_AZURE_API_KEY_HERE"
            }
        },
        "completion_service": {
            "llm_service": "azure",
            "azure_deployment": "YOUR_COMPLETION_DEPLOYMENT_HERE",
            "openai_api_version": "2023-07-01-preview",
            "llm_model": "gpt-35-turbo-instruct",
            "authentication_configuration": {
                "OPENAI_API_TYPE": "azure",
                "AZURE_OPENAI_ENDPOINT": "YOUR_AZURE_ENDPOINT_HERE",
                "AZURE_OPENAI_API_KEY": "YOUR_AZURE_API_KEY_HERE"
            },
            "model_kwargs": {
                "temperature": 0
            },
            "prompt_path": "./common/prompts/azure_open_ai_gpt35_turbo_instruct/"
        }
    }
}
```

#### AWS Bedrock

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "bedrock",
            "model_name":"amazon.titan-embed-text-v2",
            "region_name":"us-west-2",
            "authentication_configuration": {
                "AWS_ACCESS_KEY_ID": "ACCESS_KEY",
                "AWS_SECRET_ACCESS_KEY": "SECRET"
            }
        },
        "completion_service": {
            "llm_service": "bedrock",
            "llm_model": "us.anthropic.claude-3-7-sonnet-20250219-v1:0",
            "region_name":"us-west-2",
            "authentication_configuration": {
                "AWS_ACCESS_KEY_ID": "ACCESS_KEY",
                "AWS_SECRET_ACCESS_KEY": "SECRET"
            },
            "model_kwargs": {
                "temperature": 0,
            },
            "boto3_config": {
                "max_pool_connections": 50,
                "read_timeout": 300,
                "retries": 5
            },
            "prompt_path": "./common/prompts/aws_bedrock_claude3haiku/"
        }
    }
}
```

`boto3_config` is optional (the defaults shown above are also the built-in defaults). The same block can be set on `embedding_service` when using Bedrock embeddings.

#### Ollama

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "ollama",
            "base_url": "http://ollama:11434",
            "model_name": "nomic-embed-text",
            "dimensions": 768,
            "authentication_configuration": {
            }
        },
        "completion_service": {
            "llm_service": "ollama",
            "base_url": "http://ollama:11434",
            "llm_model": "calebfahlgren/natural-functions",
            "model_kwargs": {
                "temperature": 0.0000001
            },
            "prompt_path": "./common/prompts/openai_gpt4/"
        }
    }
}
```

#### Hugging Face

Example configuration for a model on Hugging Face with a dedicated endpoint is shown below. Please specify your configuration details:

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "openai",
            "model_name": "llama3-8b",
            "authentication_configuration": {
                "OPENAI_API_KEY": ""
            }
        },
        "completion_service": {
            "llm_service": "huggingface",
            "llm_model": "hermes-2-pro-llama-3-8b-lpt",
            "endpoint_url": "https:endpoints.huggingface.cloud",
            "authentication_configuration": {
                "HUGGINGFACEHUB_API_TOKEN": ""
            },
            "model_kwargs": {
                "temperature": 0.1
            },
            "prompt_path": "./common/prompts/openai_gpt4/"
        }
    }
}
```

Example configuration for a model on Hugging Face with a serverless endpoint is shown below. Please specify your configuration details:

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "openai",
            "model_name": "Llama3-70b",
            "authentication_configuration": {
                "OPENAI_API_KEY": ""
            }
        },
        "completion_service": {
            "llm_service": "huggingface",
            "llm_model": "meta-llama/Meta-Llama-3-70B-Instruct",
            "authentication_configuration": {
                "HUGGINGFACEHUB_API_TOKEN": ""
            },
            "model_kwargs": {
                "temperature": 0.1
            },
            "prompt_path": "./common/prompts/llama_70b/"
        }
    }
}
```

#### Groq

```json
{
    "llm_config": {
        "embedding_service": {
            "embedding_model_service": "openai",
            "model_name": "mixtral-8x7b-32768",
            "authentication_configuration": {
                "OPENAI_API_KEY": ""
            }
        },
        "completion_service": {
            "llm_service": "groq",
            "llm_model": "mixtral-8x7b-32768",
            "authentication_configuration": {
                "GROQ_API_KEY": ""
            },
            "model_kwargs": {
                "temperature": 0.1
            },
            "prompt_path": "./common/prompts/openai_gpt4/"
        }
    }
}
```

[Go back to top](#top)

---

## Tuning Guideline

GraphRAG answer quality, latency, and LLM cost are sensitive to a small set of parameters and prompts. This section is a high-level strategy — adjust *one knob at a time*, run the same set of evaluation questions before and after each change, and keep what helps. Detailed parameter descriptions live in [GraphRAG configuration](#graphrag-configuration).

### 1. Tune in the right order

A common mistake is tuning retrieval and prompts before the underlying graph is good. Work bottom-up:

1. **Chunking** — fix how the source documents are split.
2. **Extraction** — fix what entities / relationships are pulled from each chunk.
3. **Retrieval** — pick the right context for each question.
4. **Response prompts** — shape the final answer.

A bad answer at step 4 is rarely fixed by editing the response prompt; usually it's caused by step 1, 2, or 3.

### 2. Chunking — get the granularity right

| Symptom | Likely cause | Tweak |
| --- | --- | --- |
| Answers cite irrelevant facts from elsewhere in the same chunk | chunks too large | drop `chunk_size` (`character` / `markdown` / `html` / `recursive` chunkers); raise `threshold` (`semantic`) so it splits more aggressively |
| Answers miss context that's clearly in the source | chunks too small or no overlap | raise `chunk_size`; bump `overlap_size` (default 1/8 of `chunk_size`); lower `threshold` (`semantic`) |
| Tables / figures get fragmented | wrong chunker for the source | use `markdown` for markdown / docs converted to markdown; use `html` for HTML pages with structure; use `regex` with a custom `pattern` for structured logs |
| Cross-section reasoning fails | no overlap | increase `overlap_size` to ~25% of `chunk_size` |
| Long tables get split mid-row and the answer loses column headers | `chunk_size` (default `2048`) is smaller than the table's serialized length | raise `chunker_config.chunk_size` to fit the largest table whole — for table-heavy regulator / industry reports, **`4096`–`8192` is often the right range** |

Default starting point for prose: `chunker: "semantic"`, `threshold: 0.95`, `chunker_config.method: "percentile"`. Move to `markdown` chunker with `chunk_size: 2048` and `overlap_size: 256` if your source is markdown-heavy and table integrity matters. For corpora dominated by large statistical tables (regulatory reports, fiscal yearbooks, multi-year financial summaries), start with `markdown`/`html` chunker and `chunk_size: 8192` so each table stays in one chunk.

### 3. Extraction — make the graph clean before tuning retrieval

The extraction prompt drives what becomes a vertex / edge. Two failure modes show up:

- **Document-structure noise** — the graph fills up with layout artifacts (page numbers, section headers, table captions, chart labels) instead of domain entities. This crushes downstream retrieval because the LLM has to wade through structural junk.
- **Generic abstractions** — over-merged or under-specified buckets (e.g. an "entity" or "record" type that swallows everything) instead of the concrete domain types you actually care about. For example, in a financial corpus you want `Company`, `Fund`, `Account`, `Person`, `Filing`, `Risk` — not a single `record` bin.

Today's primary lever is the **entity-extraction prompt**:

- **Customize the prompt for your domain** via Settings → *Customize Prompts* → entity extraction. Tell the LLM explicitly what counts and what doesn't. For a financial domain: *"Extract concrete real-world entities (companies, people, funds, accounts, filings, transactions, risks). Ignore document layout (page numbers, headers/footers, tables, captions, figures, navigation menus)."*
- **Add 1–2 short domain examples** in the prompt. Even one well-chosen exemplar (an extracted entity with type and definition) dramatically improves consistency across chunks.
- **List the canonical edge verbs you want.** Encourage `PUBLISHES`, `OWNS`, `ISSUES`, `MANAGES`, `REPORTS_ON` in the relationship-extraction prompt rather than letting the LLM emit ad-hoc nominal phrases.

If extraction quality is still poor after iterating on the prompt, declare a domain schema up front via the *Initialize Knowledge Graph* dialog (paste GSQL, or generate a draft from sample documents) so extraction populates the types you actually want instead of growing them organically from what the LLM happens to emit. See the Configuration table above for `strict_mode` and `retrieval_include_entity` for the schema-aware behavior knobs.

**Note on LLM faithfulness.** Entity, relationship, and attribute extraction is best-effort and may include occasional errors, especially for well-known entities. For high-stakes applications, validate critical extracted values against your source documents before relying on them.

### 4. Retrieval — match context size to the question

> In the **Agentic** engine the agent chooses the retrieval method itself, so the *method-selection* guidance in this section (e.g. "use Community Search for aggregation") applies to the **Classic** engine. The size knobs below (`top_k`, `num_hops`, `max_results`, `community_level`, …) still bound and default the retrievers in **both** engines, so they're worth tuning regardless of which engine you run.

Three knobs interact: `top_k`, `num_hops`, `num_seen_min`. Also `chunk_only` / `doc_only` and (for community search) `community_level` / `with_chunk`.

| Question style | Recommended start | Reasoning |
| --- | --- | --- |
| *"What is X?"* (specific lookup) | `top_k=3`, `num_hops=1`, `num_seen_min=1` | Tight neighborhood, few seeds. |
| *"How are X and Y related?"* (relational) | `top_k=5`, `num_hops=2`, `num_seen_min=1` | Need to traverse between concepts. |
| *"Summarize the report"* (broad) | `top_k=8`, `num_hops=2`, `num_seen_min=2` | More seeds, filter loose connections. |
| *"Compare A across multiple sections"* (multi-hop reasoning) | `top_k=8`, `num_hops=3`, `num_seen_min=2` | Wide traversal, but tighten the filter. |
| *"List all X"* (aggregation) | use *Community Search* with `community_level: 1–2` | Broader summaries, not chunk-level retrieval. |

Heuristics:

- If the answer is **vague or hallucinated**, you don't have enough context: raise `top_k` first, then `num_hops`.
- If the answer is **drowning in irrelevant detail**, you have too much: drop `top_k`, raise `num_seen_min`, or set `chunk_only: true`.
- If the answer **misses things across sections**, raise `num_hops` (1 → 2 → 3). Each extra hop multiplies result size, so don't go past 3 without strong evidence.
- If the answer **cites whole documents but loses chunk-level detail**, set `doc_only: false` and `chunk_only: true`.
- For broad-survey questions, prefer `community_search` over hybrid; tune `community_level` (lower = more granular communities, higher = broader summaries).

Each tweak should be made **alone** — moving `top_k` and `num_hops` together makes it impossible to tell which one helped.

### 5. Prompts — last resort, biggest leverage when the rest is right

Customize prompts via the UI: *Settings → Customize Prompts*. Customization is **additive** — you edit an instructions-and-examples layer that is appended to fixed, non-editable rules, so a customization extends behavior without dropping the rules that keep the prompt working.

The page groups the prompts by where they are used, and shows only the prompts that the current **Answer Engine** and **Agent** settings use. **Show all prompts** shows the others too, marked *Not used with the current settings*; a conversation can still use them when the chat menu selects another engine.

*Ingestion*

- **Schema Extraction** (`schema_extraction`) — how a domain schema is proposed from sample documents in the *Initialize Knowledge Graph* dialog.
- **Entity Relationships** (`entity_relationship`) — combined entity- and relationship-extraction prompt; controls what becomes a vertex / edge. Tune for noise suppression, domain specificity, and verb-form edge names.
- **Community Summarization** (`community_summarization`) — how community summaries are produced during knowledge-graph build. Tune for length / tone and to bias summaries toward domain-specific framing.

*Answers*

- **Query Guidance** (`query_guidance`) — domain hints and example mappings for the graph queries GraphRAG writes. Tune if your domain has type names that don't match user phrasing.
- **Chatbot Responses** (`chatbot_response`) — how the final answer is composed, for every engine. Keep it short; the LLM responds best to clear constraints (*"answer in ≤3 sentences, cite the doc id"*).
- **Question Routing** (`route_response`) — Classic engine only: whether a question goes to structured functions, documents or the conversation history.

*Agents*

- **Deep Agent** (`deep_agent`) — additional instructions for the Deep Agent, appended to its fixed rules. Empty by default; use it to describe what the graph contains and how to search and answer for it.
- **Agent Routing** (`agentic_triage`), **Agentic Planner** (`agentic_planner`) and **React Agent** (`agentic_agent`) — legacy agents only: whether a message is answered directly or sent to the agent, and the retrieval strategy of the Planned and Reactive styles. The role and act model stay fixed.

When customizing:

- **Always start from the system default** (don't write from scratch).
- **Keep examples short and domain-relevant.**
- **Test with the same evaluation set** before and after — a prompt change that fixes one question often regresses another.
- **Know where overrides live.** The runtime resolves prompt files in this order:
  1. Graph-scoped: `configs/graph_configs/<graphname>/prompts/<filename>.txt` — created when you edit prompts with a specific graph selected. Highest priority.
  2. Global override: `configs/prompts/<filename>.txt` — created when you edit prompts globally and the bundled provider default path is read-only.
  3. Provider default (bundled): `./common/prompts/<provider>/<filename>.txt` — selected by the `prompt_path` field in the LLM config. Shipped with the deployment.
- **Version-control the override directories** so they survive container rebuilds and travel with the deployment.
- **Delete custom prompt overrides** if you suspect they're stale; the system falls back to the next layer cleanly.

### 6. Performance / cost knobs

- **`default_concurrency`** drives all internal semaphores. ECC uses 2× this value for ingest workers; the chatbot uses 1×. Raise it to speed up ingestion of large corpora; lower it if you're hitting LLM rate limits or seeing socket exhaustion.
- **`reuse_embedding: true`** skips re-embedding identical text — major saving on re-ingest of unchanged documents.
- **Choose `llm_model` thoughtfully** — entity / relationship extraction tolerates cheaper / faster models (Haiku, Nova-lite, Flash); response synthesis benefits from stronger ones (Sonnet, GPT-4-class). The `multimodal_service` is independent — set it to a vision-capable model only when you actually ingest images.
- **`load_batch_size`** and **`upsert_delay`** control ingestion pressure on TigerGraph. Defaults are fine for most loads; lower the batch size if you see write timeouts.
- **Image-description speed.** On image-heavy documents, every image is sent to the multimodal LLM, which dominates ingest time. Tune via `graphrag_config` (global or per graph) — both knobs are also editable from the *GraphRAG Configuration* page in the UI:
    - `extract_images` (default `true`) — set to `false` to skip image description entirely.
    - `min_image_dim_px` (default `100`) — smaller images are tagged "decorative image" without an LLM call.
    - Multimodal calls share the same `default_concurrency` semaphore as the rest of the pipeline — raise it to parallelize more describe calls; lower it if the multimodal provider's rate limit is hit.
    - AWS Bedrock users can further tune connection pool sizing via `boto3_config` in `llm_config`.

- **Document parser.** The `document_parser` setting selects how PDF, Word, Excel (`.xlsx`), HTML, CSV and XML files are converted to text. It is also in *Ingestion Settings* on the *GraphRAG Configuration* page. A change applies to files that are ingested after the change.
    - `"default"` is fast and light. Use it for documents that are mostly text, with simple tables.
    - `"docling"` keeps more of the document structure, such as complex tables, charts, formulas and scanned pages. It is several times slower and uses more CPU and memory. Use it when the files have complex tables, charts or formulas.
    - PowerPoint (`.pptx`) files always use Docling.

### 7. A working tuning loop

1. Define **5–10 representative evaluation questions** with expected answers (or at least the docs that should ground them).
2. Establish a **baseline** — run all questions, save answers + retrieved chunks.
3. **Change one parameter** (or one prompt). Re-run.
4. Diff the answers. Keep the change only if it improves more questions than it regresses.
5. **Iterate in order** — chunking → extraction → retrieval → prompts. Don't skip ahead.
6. **Save the winning config** to `configs/server_config.json` and document the rationale in your team's runbook.

The chatbot UI's *Explain* panel (which lists the chunks fed into the answer) is the fastest debugging tool — most quality issues become obvious by reading the chunks the system actually retrieved.

[Go back to top](#top)

---

## Customization and Extensibility
TigerGraph GraphRAG is designed to be easily extensible. The service can be configured to use different LLM providers, different graph schemas, and different LangChain tools. The service can also be extended to use different embedding services, different LLM generation services, and different LangChain tools. For more information on how to extend the service, see the [Developer Guide](./docs/DeveloperGuide.md).

### Test Your Code Changes

Unit and integration tests live under `graphrag/tests`. Run them with pytest from the service directory, in an environment that has the service dependencies installed — the simplest is inside the built `graphrag` image, which already bundles them:

```sh
cd graphrag
python -m pytest
```

Run a single suite while iterating, e.g.:

```sh
python -m pytest graphrag/tests/test_schema_utils.py -q
```

To exercise a change against a live stack, bring the services up with the compose file and run the tests against them:

```sh
docker compose up -d --build
```

> **Windows developers:** the repo's top-level `configs/nginx.conf` and `configs/server_config.json` are symlinks intended for POSIX shells and don't resolve on Windows. Before running `docker compose up -d` from the repo root, overwrite them with the tutorial copies:
> ```sh
> cp docs/tutorials/configs/nginx.conf configs/nginx.conf
> cp docs/tutorials/configs/server_config.json configs/server_config.json
> ```

For adding a new test suite and the broader developer workflow — extending the service with different LLM providers, embedding services, or tools — see the [Developer Guide](./docs/DeveloperGuide.md).


## License

GraphRAG is licensed under the [GNU Affero General Public License v3.0](./LICENSE) (AGPL-3.0). Prior releases through v2.0.0 were distributed under the Apache License 2.0.
