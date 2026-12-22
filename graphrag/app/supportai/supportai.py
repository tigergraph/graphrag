import os
import json
import uuid
import logging
import boto3
import shutil
import tempfile
import time
import re
import pyTigerGraph as tg
from pyTigerGraph import TigerGraphConnection

from common.config import embedding_dimension
from common.db.retriever_render import TEMPLATED_RETRIEVERS, render_retriever_body
from common.db.schema_utils import gsql_output_error
from common.utils.step_log import log_step
from common.utils.chunk_context import schema_change_gsql as chunk_context_schema_gsql
from common.py_schemas.schemas import (
    # GraphRAGResponse,
    CreateIngestConfig,
    LoadingInfo,
    # SupportAIInitConfig,
    # SupportAIMethod,
    # SupportAIQuestion,
)
from common.utils import graph_docs
from common.utils.text_extractors import (
    ExtractionError,
    TextExtractor,
    describe_failures,
    failed_extractions,
)
logger = logging.getLogger(__name__)

_VECTOR_QUERY_FILES = [
    "common/gsql/supportai/retrievers/Content_Similarity_Vector_Search.gsql",
    "common/gsql/supportai/retrievers/Chunk_Sibling_Vector_Search.gsql",
    "common/gsql/supportai/retrievers/GraphRAG_Community_Vector_Search.gsql",
    "common/gsql/supportai/retrievers/GraphRAG_Hybrid_Vector_Search.gsql",
]


def supportai_query_files(vector: bool) -> list[str]:
    """The GraphRAG query files a graph needs; ``vector`` adds the vector
    search retrievers."""
    from common.db.query_sets import SUPPORTAI_INIT_QUERIES, with_gsql
    files = with_gsql(SUPPORTAI_INIT_QUERIES + [
        "common/gsql/supportai/retrievers/GraphRAG_Hybrid_Search_Display",
        "common/gsql/supportai/retrievers/GraphRAG_Community_Search_Display",
    ])
    return files + (list(_VECTOR_QUERY_FILES) if vector else [])


def create_and_install_queries(conn, graphname: str, files: list[str], domain_vts=(),
                               domain_edges=(), include_entity: bool = True,
                               chunk_context: bool = False) -> dict:
    """Create each query, then install all of them in one batch.

    The templated retrievers are rendered for the given domain types. Each
    query is created separately, so the log names a query that does not
    compile; one install then compiles the set together, which is much
    faster than installing one query at a time. Returns ``{"created",
    "errors", "installed"}``.
    """
    from common.db.query_install import install_query_set

    created, errors = [], []
    with log_step(logger, graphname, f"query create ({len(files)} queries)"):
        for filename in files:
            q_name = os.path.splitext(os.path.basename(filename))[0]
            with open(filename, "r") as f:
                q_body = f.read()
            if q_name in TEMPLATED_RETRIEVERS:
                q_body = render_retriever_body(
                    q_body, domain_vts=list(domain_vts), domain_edges=list(domain_edges),
                    include_entity=include_entity, chunk_context=chunk_context,
                )
            try:
                out = conn.gsql(f"USE GRAPH {graphname}\nBEGIN\n{q_body}\nEND\n")
                err = gsql_output_error(out) if isinstance(out, str) else None
            except Exception as e:
                err = str(e)
            if err:
                logger.error(f"Query {q_name} did not compile on {graphname}: {err[:400]}")
                errors.append({"query": q_name, "phase": "create", "error": err[:400]})
            else:
                created.append(q_name)
    installed = []
    if created:
        with log_step(logger, graphname, f"query install ({len(created)} queries, one batch)"):
            try:
                install_query_set(conn, created)
                installed = created
            except Exception as e:
                logger.error(f"Query install failed on {graphname}: {e}")
                errors.append({"query": None, "phase": "install", "error": str(e)[:400]})
    return {"created": created, "errors": errors, "installed": installed}


def _install_vector_utility_queries(graphname: str) -> None:
    # Pre-install the per-graph utility vector queries (get_topk_similar,
    # get_topk_closest, etc.) so the first chat request doesn't pay the
    # install cost. ``TigerGraphEmbeddingStore.__init__`` runs the install
    # when bound to a graph whose schema has ``Dimension=``; it is a no-op
    # when the queries already exist.
    try:
        from common.config import get_embedding_store
        get_embedding_store(graphname)
        logger.info(f"Per-graph vector utility queries ready for {graphname}")
    except Exception as exc:
        # Non-fatal — the chat path installs them on first use.
        logger.warning(f"Could not pre-install vector utility queries for {graphname}: {exc}")


def install_graph_queries(conn, graphname: str, domain_vts=(), domain_edges=(),
                          include_entity: bool = True) -> dict:
    """Create and install every GraphRAG query for the graph's final schema,
    in one batch. Graph setup calls it after the GraphRAG schema, the
    domain types and the edge pairs exist."""
    schema_text = conn.gsql(f"USE GRAPH {graphname}\n ls")
    vector = "- embedding(Dimension=" in schema_text
    chunk_context = bool(re.search(r"- VERTEX DocumentChunk\([^)]*\bheading_path STRING", schema_text))
    files = supportai_query_files(vector)
    if domain_vts or domain_edges:
        # A graph with a domain schema also gets every templated retriever
        # rendered for it, including the non-vector ones.
        from common.db.retriever_render import TEMPLATED_RETRIEVERS, _RETRIEVER_DIR
        names = {os.path.splitext(os.path.basename(f))[0] for f in files}
        files += [os.path.join(str(_RETRIEVER_DIR), f"{q}.gsql")
                  for q in TEMPLATED_RETRIEVERS if q not in names]
    result = create_and_install_queries(
        conn, graphname, files, domain_vts, domain_edges, include_entity, chunk_context,
    )
    _install_vector_utility_queries(graphname)
    return result


def init_supportai(conn: TigerGraphConnection, graphname: str,
                   install_queries: bool = True) -> tuple[dict, dict]:
    """Create the GraphRAG schema, indexes and loading jobs on the graph.

    With ``install_queries`` (the default) it then creates and installs the
    GraphRAG queries. Setup with a domain schema passes False and calls
    :func:`install_graph_queries` after the domain schema exists, so the
    queries are installed once, against the final schema.
    """
    # need to open the file using the absolute path
    ver = conn.getVer().split(".")
    logger.info(f"TigerGraph version: {ver}")

    current_schema = conn.gsql("""USE GRAPH {}\n ls""".format(graphname))
    schema_started = time.time()
    logger.info(f"setup step start: GraphRAG schema (graph={graphname})")

    logger.info(f"Checking if schema needs to be created")
    if "- VERTEX EntityType" in current_schema:
        schema_res="Schema already exists, skipped."
    else:
        file_path = "common/gsql/supportai/SupportAI_Schema.gsql"
        with open(file_path, "r") as f:
            schema = f.read()
        schema_res = conn.gsql(
            """USE GRAPH {}\n{}\nRUN SCHEMA_CHANGE JOB add_supportai_schema""".format(
                graphname, schema
            )
        )
    
    # Add Image vertex schema (for storing images from documents)
    if "- VERTEX Image" in current_schema:
        schema_res += " Image schema already exists, skipped."
    else:
        file_path = "common/gsql/supportai/SupportAI_Schema_Images.gsql"
        with open(file_path, "r") as f:
            image_schema = f.read()
        schema_res += " "
        schema_res += conn.gsql(
            """USE GRAPH {}\n{}\nRUN SCHEMA_CHANGE JOB add_image_support_schema""".format(
                graphname, image_schema
            )
        )

    # The document checksum, outdated flag and SUPERSEDED_BY edge live in
    # their own job so graphs created before them stay compatible; the
    # Migration Assistant adds them.
    doc_attrs, has_superseded = document_schema_state(conn)
    versions_gsql = document_versions_schema_gsql(graphname, doc_attrs, has_superseded)
    if versions_gsql is None:
        schema_res += " Document version schema already exists, skipped."
    else:
        schema_res += " " + conn.gsql(versions_gsql)

    # The chunk heading path and summary live in their own job so graphs
    # created before them stay compatible; the Migration Assistant adds them.
    chunk_context = True
    if re.search(r"- VERTEX DocumentChunk\([^)]*\bheading_path STRING", current_schema):
        schema_res += " Chunk context schema already exists, skipped."
    else:
        out = conn.gsql(chunk_context_schema_gsql(graphname))
        schema_res += " " + out
        chunk_context = gsql_output_error(out) is None

    logger.info(f"Checking if embedding schema needs to be created")
    if "- embedding(Dimension=" in current_schema:
        schema_res+=" Embeddding schema already exists, skipped."
    else:
        if int(ver[0]) >= 4 and int(ver[1]) >= 2:
            file_path = "common/gsql/supportai/SupportAI_Schema_Native_Vector.gsql"
            with open(file_path, "r") as f:
                schema = f.read()
            if embedding_dimension != 1536:
                schema = schema.replace(
                    "dimension=1536",
                    f"dimension={embedding_dimension}",
                )
            schema_res += " "
            schema_res += conn.gsql(
                """USE GRAPH {}\n{}\nRUN SCHEMA_CHANGE JOB add_graphrag_vector""".format(
                    graphname, schema
                )
            )

            logger.info(f"Installing GDS library")
            q_res = conn.gsql(
                """USE GLOBAL\nimport package gds\ninstall function gds.**"""
            )
            logger.info(f"Done installing GDS library with status {q_res}")

        else:
            raise Exception(f"Vector feature is not supported by the current TigerGraph version: {ver}")

    logger.info(f"Checking if index needs to be created")
    if "- doc_chunk_epoch_processed_index" in current_schema:
        index_res="Index already exists, skipped."
    else:
        file_path = "common/gsql/supportai/SupportAI_IndexCreation.gsql"
        with open(file_path) as f:
            index = f.read()
        index_res = conn.gsql(
            """USE GRAPH {}\n{}\nRUN SCHEMA_CHANGE JOB add_supportai_indexes""".format(
                graphname, index
            )
        )

    logger.info(f"Checking if loading jobs need to be created")
    for load_job_id in _LOADING_JOB_GSQL_FILES:
        _ensure_loading_jobs(conn, graphname, load_job_id)

    logger.info(f"setup step done: GraphRAG schema (graph={graphname}) in {time.time() - schema_started:.1f}s")

    if not install_queries:
        return schema_res, index_res, "deferred"
    result = install_graph_queries(conn, graphname)
    query_res = (f"created {len(result['created'])}, installed {len(result['installed'])}"
                 + (f", errors: {result['errors']}" if result["errors"] else ""))
    return schema_res, index_res, query_res


def trigger_bedrock_bda(input_uri, output_uri, region, aws_access_key, aws_secret_key, data_source_config={}):
    logger.info(f"Triggering Bedrock Data Automation {region}")
    s3 = boto3.client('s3', region_name=region, aws_access_key_id=aws_access_key, aws_secret_access_key=aws_secret_key)
    bda_client = boto3.client('bedrock-data-automation', region_name=region, aws_access_key_id=aws_access_key, aws_secret_access_key=aws_secret_key)
    bda_runtime_client = boto3.client('bedrock-data-automation-runtime', region_name=region, aws_access_key_id=aws_access_key, aws_secret_access_key=aws_secret_key)

    # Get AWS account ID from STS
    sts_client = boto3.client('sts', region_name=region, aws_access_key_id=aws_access_key, aws_secret_access_key=aws_secret_key)
    account_id = sts_client.get_caller_identity()['Account']

    # Set default configuration values
    # Configure granularity options
    granularity_types = data_source_config.get('granularity', ["DOCUMENT", "PAGE", "ELEMENT", "WORD"])

    # Configure text format options
    text_format_types = data_source_config.get('text_format', ["MARKDOWN"])

    # If project ARN is provided, use it, otherwise create a new project
    project_arn = data_source_config.get('project_arn', None)

    try:
        # there is a bug in AWS bedrock, it does not delete projects properly, so here
        # we generate random project name each time below
        project_stage = "LIVE"
        if not project_arn:
            # Create BDA project
            logger.info(f"Creating BDA project")
            project_name = f"bda-preprocessing-{uuid.uuid4().hex[:6]}"
            project_response = bda_client.create_data_automation_project(
                projectName=project_name,
                projectDescription='Preprocessing multi data formats using bedrock data automation',
                projectStage='DEVELOPMENT',
                standardOutputConfiguration={
                    "document": {
                        "extraction": {
                            "granularity": {"types": granularity_types},
                            "boundingBox": {"state": "ENABLED"}
                        },
                        "generativeField": {"state": "ENABLED"},
                        "outputFormat": {
                            "textFormat": {"types": text_format_types},
                            "additionalFileFormat": {"state": "ENABLED"}
                        }
                    },
                    'image': {
                        'extraction': {
                            'category': {
                                'state': 'ENABLED',
                                'types': [
                                    'TEXT_DETECTION',
                                    'LOGOS',
                                ]
                            },
                            'boundingBox': {'state': 'ENABLED'}
                        },
                        'generativeField': {
                            'state': 'ENABLED',
                            'types': [
                                'IMAGE_SUMMARY'
                            ]
                        }
                    }
                }
            )

            project_arn = project_response['projectArn']
            project_stage = "DEVELOPMENT"
            logger.info(f"Created BDA project {project_name} with ARN {project_arn}")

        # Get file names from S3
        s3_pattern = re.compile(r'^s3://[a-z0-9\.-]{3,63}/.+$')
        if s3_pattern.match(input_uri):
            input_bucket = input_uri[5:].split("/")[0]
            input_prefix = "/".join(input_uri[5:].split("/")[1:])
        elif "//" in input_uri or input_uri.startswith("/") or input_uri.startswith("."):
            raise Exception("Input URI is not in the format of s3://<bucket_name>/<prefix>")
        else:
            input_bucket = input_uri.split("/")[0]
            input_prefix = "/".join(input_uri.split("/")[1:])
            input_uri = "s3://" + input_uri

        if input_prefix and not input_prefix.endswith("/"):
            input_prefix += "/"

        if not s3_pattern.match(output_uri):
            if "//" in output_uri or output_uri.startswith("/") or output_uri.startswith("."):
                raise Exception("Output URI is not in the format of s3://<bucket_name>/<prefix>")
            else:
                output_uri = "s3://" + output_uri


        response = s3.list_objects_v2(Bucket=input_bucket, Prefix=input_prefix)
        objects = response.get('Contents', [])
        logger.info(f"Found {len(objects)} objects in S3 bucket {input_uri} with prefix {input_prefix}")
        job_results = []

        # Launch all BDA jobs first and collect job_arns
        # TODO: Handle quota limit
        for obj in objects:
            time.sleep(2)
            file_key = obj['Key'].removeprefix(input_prefix)
            input_s3_uri = f'{input_uri}/{file_key}'
            output_s3_uri = f'{output_uri}/{file_key}'

            bda_response = bda_runtime_client.invoke_data_automation_async(
                inputConfiguration={
                    's3Uri': input_s3_uri
                },
                outputConfiguration={
                    's3Uri': output_s3_uri
                },
                dataAutomationConfiguration={
                    'dataAutomationProjectArn': project_arn,
                    'stage': project_stage
                },
                dataAutomationProfileArn=f'arn:aws:bedrock:{region}:{account_id}:data-automation-profile/us.data-automation-v1'
            )
            job_arn = bda_response.get('invocationArn')
            logger.info(f"Created BDA job for file {file_key} with job ID {job_arn}")
            job_results.append({
                'file': file_key,
                'jobId': job_arn,
                'status': None
            })

        # Poll all jobs' statuses
        logger.info(f"Waiting for {len(job_results)} BDA jobs to complete")
        max_timeout = 3600 # 1 hour max timeout
        while max_timeout > 0:
            for job in job_results:
                if job['status'] is not None:
                    continue
                job_arn = job['jobId']
                file_key = job['file']
                status_response = bda_runtime_client.get_data_automation_status(invocationArn=job_arn)
                status = status_response.get('status')
                if status in ['Success', 'FAILED', 'STOPPED']:
                    if status not in ['Success']:
                        logger.info(f"ERROR: job not success for {job_arn} on file {file_key} with end status {status}")
                    else:
                        logger.info(f"BDA job {job_arn} on file {file_key} completed successfully.")
                    job['status'] = status
                time.sleep(1)
                max_timeout -= 1
                if max_timeout % 60 == 0:
                    logger.info(f"Waiting for BDA job {job_arn} on file {file_key} to complete")
            if all(job['status'] for job in job_results):
                break
        if max_timeout <= 0:
            logger.error(f"Timeout: {len(job_results)} BDA jobs not completed within 1 hour")
            return {
                'statusCode': 300,
                'error': f"Timeout: {len(job_results)} BDA jobs not completed within 1 hour, need manual check"
            }
        logger.info(f"Accomplished {len(job_results)} BDA jobs")

        return {
            'statusCode': 200,
            'message': f'Processed {len(job_results)} BDA jobs',
            'jobs': job_results
        }
    except Exception as e:
        return {
            'statusCode': 500,
            'error': str(e)
        }

    finally:
        # Clean up: Delete the BDA project after all jobs are completed
        if not data_source_config.get('project_arn', None):
            try:
                logger.info(f"Cleaning up BDA project: {project_arn}")
                delete_response = bda_client.delete_data_automation_project(projectArn=project_arn)
                logger.info(f"Successfully deleted BDA project: {delete_response}")
            except Exception as cleanup_error:
                logger.warning(f"Failed to delete BDA project {project_arn}: {cleanup_error}")
                # Don't fail the entire operation if cleanup fails


def create_ingest(
    graphname: str,
    ingest_config: CreateIngestConfig,
    conn: TigerGraphConnection,
):
    # Check for invalid combination of multi format and non-s3 data source
    if ingest_config.data_source.lower() in ["bda", "server"] and getattr(ingest_config, "file_format", "").lower() != "multi":
        logger.warning(f"File format {getattr(ingest_config, 'file_format', '')} is not supported for data source {ingest_config.data_source.lower()}")
        ingest_config.file_format = "multi"

    res_ingest_config = {"data_source": ingest_config.data_source.lower()}
    res_ingest_config["file_format"] = ingest_config.file_format.lower()

    # Choose loading job template based on source/format
    if ingest_config.file_format.lower() == "multi" and ingest_config.data_source.lower() == "server":
        # Server multi can include images; use the WithImages loading job
        load_job_id = "load_documents_content_json_with_images"
    elif ingest_config.file_format.lower() == "json" or ingest_config.file_format.lower() == "multi":
        load_job_id = "load_documents_content_json"
    elif ingest_config.file_format.lower() == "csv":
        file_path = "common/gsql/supportai/SupportAI_InitialLoadCSV.gsql"

        with open(file_path) as f:
            ingest_template = f.read()
        ingest_template = ingest_template.replace("@uuid@", str(uuid.uuid4().hex))
        ingest_template = document_loading_job(ingest_template, document_schema_state(conn)[0])
        separator = ingest_config.get("separator", "|")
        header = ingest_config.get("header", "true")
        eol = ingest_config.get("eol", "\n")
        quote = ingest_config.get("quote", "double")
        ingest_template = ingest_template.replace('"|"', '"{}"'.format(separator))
        ingest_template = ingest_template.replace('"true"', '"{}"'.format(header))
        ingest_template = ingest_template.replace('"\\n"', '"{}"'.format(eol))
        ingest_template = ingest_template.replace('"double"', '"{}"'.format(quote))

        logger.debug(f"Ingest template: USE GRAPH {graphname}\nBEGIN\n{ingest_template}\nEND\n")
        load_job_created = conn.gsql(f"USE GRAPH {graphname}\nBEGIN\n{ingest_template}\nEND\n")
        load_job_id = load_job_created.split(":")[1].strip(" [").strip(" ").strip(".").strip("]")
    else:
        raise Exception("File format not implemented")

    res = {"load_job_id": load_job_id}
    logger.info(f"Set load job for ingestion: {load_job_id}")

    if ingest_config.data_source.lower() in ["s3", "azure", "gcs"]:
        # check the data source and create the appropriate connection
        file_path = "common/gsql/supportai/SupportAI_DataSourceCreation.gsql"
        with open(file_path) as f:
            data_stream_conn = f.read()

        # assign unique identifier to the data stream connection
        data_stream_conn = data_stream_conn.replace(
            "@source_name@", "GraphRAG_" + graphname + "_" + str(uuid.uuid4().hex)
        )

        if ingest_config.data_source.lower() == "s3":
            data_conf = ingest_config.data_source_config
            aws_access_key = data_conf.get("aws_access_key", None)
            aws_secret_key = data_conf.get("aws_secret_key", None)

            if aws_access_key is None or aws_secret_key is None:
                raise Exception("AWS credentials not provided")

            connector = {
                "type": "s3",
                "access.key": aws_access_key,
                "secret.key": aws_secret_key,
            }
        elif ingest_config.data_source.lower() == "azure":
            if ingest_config.data_source_config.get("account_key") is not None:
                connector = {
                    "type": "abs",
                    "account.key": ingest_config.data_source_config["account_key"],
                }
            elif ingest_config.data_source_config.get("client_id") is not None:
                # verify that the client secret is also provided
                if ingest_config.data_source_config.get("client_secret") is None:
                    raise Exception("Client secret not provided")
                # verify that the tenant id is also provided
                if ingest_config.data_source_config.get("tenant_id") is None:
                    raise Exception("Tenant id not provided")
                connector = {
                    "type": "abs",
                    "client.id": ingest_config.data_source_config["client_id"],
                    "client.secret": ingest_config.data_source_config["client_secret"],
                    "tenant.id": ingest_config.data_source_config["tenant_id"],
                }
            else:
                raise Exception("Azure credentials not provided")
        elif ingest_config.data_source.lower() == "gcs":
            # verify that the correct fields are provided
            if ingest_config.data_source_config.get("project_id") is None:
                raise Exception("Project id not provided")
            if ingest_config.data_source_config.get("private_key_id") is None:
                raise Exception("Private key id not provided")
            if ingest_config.data_source_config.get("private_key") is None:
                raise Exception("Private key not provided")
            if ingest_config.data_source_config.get("client_email") is None:
                raise Exception("Client email not provided")
            connector = {
                "type": "gcs",
                "project_id": ingest_config.data_source_config["project_id"],
                "private_key_id": ingest_config.data_source_config["private_key_id"],
                "private_key": ingest_config.data_source_config["private_key"],
                "client_email": ingest_config.data_source_config["client_email"],
            }
        data_stream_conn = data_stream_conn.replace(
            "@source_config@", json.dumps(connector)
        )
        data_source_created = conn.gsql(
            "USE GRAPH {}\n".format(graphname) + data_stream_conn
        )
        res_ingest_config["data_source_id"] = data_source_created.split(":")[1].strip(" [").strip(" ").strip(".").strip("]")
        res["data_source_id"] = res_ingest_config
    elif ingest_config.data_source.lower() == "bda":
        data_conf = ingest_config.data_source_config
        aws_access_key = data_conf.get("aws_access_key", None)
        aws_secret_key = data_conf.get("aws_secret_key", None)

        if aws_access_key is None or aws_secret_key is None:
            raise Exception("AWS credentials not provided")

        input_bucket = data_conf.get("input_bucket", None)
        output_bucket = data_conf.get("output_bucket", None)
        region_name = data_conf.get("region_name", None)

        if input_bucket is None or output_bucket is None or region_name is None:
            raise Exception("Input bucket, output bucket, or region name not provided")

        res_ingest_config["aws_access_key"] = aws_access_key
        res_ingest_config["aws_secret_key"] = aws_secret_key
        res_ingest_config["input_bucket"] = input_bucket
        res_ingest_config["output_bucket"] = output_bucket
        res_ingest_config["region_name"] = region_name

        try:
            amazon_bda_result = trigger_bedrock_bda(
                input_bucket, output_bucket, region_name, aws_access_key, aws_secret_key, data_conf)
            if amazon_bda_result.get("statusCode") != 200 and amazon_bda_result.get("statusCode") != 300:
                raise Exception(f"Amazon BDA failed: {amazon_bda_result}")
            else:
                logger.info(f"Amazon BDA completed successfully: {amazon_bda_result}")

            res_ingest_config["bda_jobs"] = amazon_bda_result.get("jobs")
            res_ingest_config["data_source_id"] = "DocumentContent"
            res["data_path"] = output_bucket
            # key name to be changed
            res["data_source_id"] = res_ingest_config
        except Exception as e:
            raise Exception(f"Error during Amazon BDA preprocessing: {e}")
    elif ingest_config.data_source.lower() == "server":
        source = ingest_config.data_source_config.get("source")
        filenames = ingest_config.data_source_config.get("filenames")
        if source:
            # A graph's own kept files (uploads, downloads or another source folder).
            data_path = graph_docs.source_dir(graphname, source)
            temp_folder = graph_docs.converted_dir(graphname, source)
        else:
            data_path = ingest_config.data_source_config.get("data_path", None)
            if data_path is None:
                raise Exception("Data path not provided for server processing")
            if not graph_docs.in_docs_root(data_path):
                raise ValueError(f"Server folders must be under {graph_docs.DOCS_ROOT}/.")
            temp_folder = os.path.join(os.path.dirname(data_path), "ingestion_temp", graphname)
        if filenames is not None:
            # Paths under the source folder, such as reports/2023/q1.pdf.
            filenames = [graph_docs.safe_rel_path(n) for n in filenames]
        try:
            os.makedirs(temp_folder, exist_ok=True)
            # Process files and save immediately to temp folder (memory efficient)
            extractor = TextExtractor()
            server_processing_result = extractor.process_folder(
                data_path,
                graphname=graphname,
                temp_folder=temp_folder,  # Extractor saves files as it processes
                filenames=filenames,
            )
            if server_processing_result.get("statusCode") != 200:
                raise Exception(f"Server folder processing failed: {server_processing_result}")
            
            doc_count = server_processing_result.get("num_documents", 0)
            failures = failed_extractions(server_processing_result)
            if failures and not doc_count:
                # Nothing converted, so ingest would find no documents; say why.
                raise ExtractionError(describe_failures(failures))
            logger.info(f"Server folder processing completed: {server_processing_result.get('message')}")

            res_ingest_config["data_path"] = temp_folder
            if filenames is not None:
                # Ingest loads only the converted files of these files.
                res_ingest_config["files"] = [graph_docs.converted_name(n) for n in filenames]
            res_ingest_config["file_count"] = doc_count
            res_ingest_config["data_source_id"] = "DocumentContent"
            # Use a placeholder path to indicate temp storage
            res["data_path"] = "in_temp_storage"
            res["data_source_id"] = res_ingest_config
            res["failed_files"] = [
                {"file": name, "error": reason}
                for name, reason in sorted(failures.items())
            ]
            # Ingest loads one JSONL per converted file across the whole folder,
            # so count distinct JSONLs rather than the latest upload or the source
            # files (two sources sharing a stem produce a single JSONL).
            res["ready_files"] = len({
                f.get("jsonl_file")
                for f in server_processing_result.get("files", [])
                if f.get("status") == "success" and f.get("jsonl_file")
                and f.get("num_documents", 0) > 0  # e.g. a decorative image yields none
            })
        except ExtractionError:
            raise
        except Exception as e:
            logger.error(f"Server folder processing failed for graph '{graphname}', path '{data_path}': {e}", exc_info=True)
            raise Exception(f"Error during server folder processing: {e}")
    elif ingest_config.data_source.lower() == "local":
        res["data_source_id"] = "DocumentContent"
    else:
        raise Exception("Data source not implemented")

    if "data_path" not in res and ingest_config.data_source_config:
        res["data_path"] = ingest_config.data_source_config.get("data_path", "")

    return res


_LOADING_JOB_GSQL_FILES = {
    "load_documents_content_json_with_images": "common/gsql/supportai/SupportAI_InitialLoadJSON_WithImages.gsql",
    "load_documents_content_json": "common/gsql/supportai/SupportAI_InitialLoadJSON.gsql",
}


DOCUMENT_VERSIONS_SCHEMA_JOB = "add_document_versions"
# Document attributes the version schema adds, in this order on new graphs.
_VERSION_ATTRS = ((graph_docs.CHECKSUM_ATTR, "STRING"), (graph_docs.OUTDATED_ATTR, "BOOL"))
_CHECKSUM_VALUE = f'$"{graph_docs.CHECKSUM_ATTR}"'


def document_schema_state(conn) -> tuple[list, bool]:
    """The Document attribute names in schema order, and whether the graph
    has the SUPERSEDED_BY edge type."""
    schema = conn.getSchema(force=True) or {}
    doc = next((v for v in schema.get("VertexTypes", []) if v.get("Name") == "Document"), None)
    attrs = [a.get("AttributeName") for a in (doc or {}).get("Attributes", []) or []]
    edges = {e.get("Name") for e in schema.get("EdgeTypes", []) or []}
    return attrs, graph_docs.SUPERSEDED_BY in edges


def graph_has_document_versions(conn) -> bool:
    """True if the graph has the Document checksum and outdated attributes
    and the SUPERSEDED_BY edge type."""
    attrs, has_edge = document_schema_state(conn)
    return all(name in attrs for name, _ in _VERSION_ATTRS) and has_edge


def graph_document_rows(conn, has_versions: bool) -> dict:
    """``{doc_id: {"source_checksum": str, "outdated": bool}}`` for all
    Documents of the graph, outdated ones included."""
    select = (
        f"{graph_docs.CHECKSUM_ATTR},{graph_docs.OUTDATED_ATTR}" if has_versions else "epoch_added"
    )
    rows = conn.getVertices("Document", select=select) or []
    out = {}
    for row in rows:
        attrs = row.get("attributes") or {}
        out[str(row.get("v_id", "")).lower()] = {
            graph_docs.CHECKSUM_ATTR: attrs.get(graph_docs.CHECKSUM_ATTR) or "",
            graph_docs.OUTDATED_ATTR: bool(attrs.get(graph_docs.OUTDATED_ATTR)),
        }
    return out


def _write_version_copy(src: str, dst: str, id_map: dict) -> None:
    """Copy the converted file ``src`` to ``dst`` with the document ids
    changed by ``id_map``."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src, encoding="utf-8") as f_in, open(dst, "w", encoding="utf-8") as f_out:
        for line in f_in:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                f_out.write(line if line.endswith("\n") else line + "\n")
                continue
            f_out.write(json.dumps(graph_docs.rewrite_record(rec, id_map), ensure_ascii=False) + "\n")


def record_versions(conn, plan: dict, rows: dict) -> list[dict]:
    """After ``plan`` (see graph_docs.plan_versions) loaded: mark each
    replaced version outdated with a SUPERSEDED_BY edge to its new version;
    a replaced version that was never processed is not processed. A new version that already existed as an outdated version becomes
    current again and is processed again. Returns the replacements."""
    from urllib.parse import quote

    now = int(time.time())
    replaced = []
    for did, (new_id, old_id) in plan.items():
        if rows.get(new_id, {}).get(graph_docs.OUTDATED_ATTR):
            conn.delEdges("Document", quote(new_id, safe=""), graph_docs.SUPERSEDED_BY)
            conn.upsertVertex("Document", new_id, {
                graph_docs.OUTDATED_ATTR: False, "epoch_processing": 0, "epoch_processed": 0,
            })
        if old_id and old_id != new_id:
            conn.upsertVertex("Document", old_id, graph_docs.replaced_attrs(now))
            conn.upsertEdge("Document", old_id, graph_docs.SUPERSEDED_BY, "Document", new_id,
                            {"epoch_added": now})
            replaced.append({"doc_id": did, "version": new_id, "replaces": old_id})
    return replaced


def document_versions_schema_gsql(graphname: str, doc_attrs=(), has_superseded: bool = False):
    """GSQL that adds what the graph lacks of the Document checksum and
    outdated attributes and the SUPERSEDED_BY edge type, or ``None`` when it
    has them all. The job is dropped after it runs. A graph set up before the
    checksum became ``source_checksum`` keeps its old attribute unused."""
    missing = [f"{name} {kind}" for name, kind in _VERSION_ATTRS if name not in doc_attrs]
    lines = []
    if missing:
        lines.append(f"ALTER VERTEX Document ADD ATTRIBUTE ({', '.join(missing)});")
    if not has_superseded:
        lines.append(
            f"ADD DIRECTED EDGE {graph_docs.SUPERSEDED_BY}(FROM Document, TO Document, "
            'epoch_added UINT) WITH REVERSE_EDGE="reverse_SUPERSEDED_BY";'
        )
    if not lines:
        return None
    body = "\n    ".join(lines)
    return (
        f"USE GRAPH {graphname}\n"
        f"CREATE SCHEMA_CHANGE JOB {DOCUMENT_VERSIONS_SCHEMA_JOB} {{\n    {body}\n}}\n"
        f"RUN SCHEMA_CHANGE JOB {DOCUMENT_VERSIONS_SCHEMA_JOB}\n"
        f"DROP JOB {DOCUMENT_VERSIONS_SCHEMA_JOB}"
    )


_DOCUMENT_VALUES = "TO VERTEX Document VALUES("


def _document_values_span(text: str):
    """``(start, end, args)`` of the Document VALUES list in a loading job:
    ``text[start:end]`` holds the arguments, split at top-level commas."""
    start = text.find(_DOCUMENT_VALUES)
    if start < 0:
        return None
    start += len(_DOCUMENT_VALUES)
    depth, quote, args, cur = 0, None, [], []
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                args.append("".join(cur).strip())
                return start, i, args
            depth -= 1
        elif ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    return None


def _document_value(attr: str, loads_checksum: bool) -> str:
    if attr == "epoch_added":
        return "gsql_current_time_epoch(0)"
    if attr == graph_docs.CHECKSUM_ATTR and loads_checksum:
        return _CHECKSUM_VALUE
    return "_"


def document_loading_job(text: str, doc_attrs) -> str:
    """Fit the Document values of a loading job to the graph's Document
    attributes, which differ by graph (positional VALUES must match them).
    The load time goes to ``epoch_added``; a job whose template loads the
    checksum (converted files) fills ``source_checksum``; every other
    attribute keeps its value."""
    span = _document_values_span(text)
    if span is None:
        return text
    start, end, args = span
    loads_checksum = any(graph_docs.CHECKSUM_ATTR in a for a in args[1:])
    values = [args[0]] + [_document_value(a, loads_checksum) for a in doc_attrs]
    return text[:start] + ", ".join(values) + text[end:]


def _loading_job_text(current_schema: str, load_job_id: str) -> str | None:
    """The body of a loading job in ``ls`` output, or None if absent."""
    marker = f"- CREATE LOADING JOB {load_job_id} {{"
    start = current_schema.find(marker)
    if start < 0:
        return None
    end = current_schema.find("}", start)
    return current_schema[start: end if end > 0 else None]


def _loading_job_fits(job_text: str, doc_attrs, wants_checksum: bool) -> bool:
    """True if an installed job's Document values match the graph's
    Document attributes (``ls`` prints ``gsql_current_time_epoch("0")``)."""
    span = _document_values_span(job_text)
    if span is None:
        return True
    args = span[2][1:]
    if len(args) != len(doc_attrs):
        return False
    for attr, arg in zip(doc_attrs, args):
        want = _document_value(attr, wants_checksum)
        if want == "_":
            if arg != "_":
                return False
        elif want == _CHECKSUM_VALUE:
            if graph_docs.CHECKSUM_ATTR not in arg:
                return False
        elif "gsql_current_time_epoch" not in arg:
            return False
    return True


def _ensure_loading_jobs(conn: TigerGraphConnection, graphname: str, load_job_id: str) -> None:
    """Check that the required loading job exists and fits the graph's
    Document schema; create it again if it is missing or does not fit."""
    current_schema = conn.gsql(f"USE GRAPH {graphname}\n ls")
    gsql_file = _LOADING_JOB_GSQL_FILES.get(load_job_id)
    if not gsql_file:
        if _loading_job_text(current_schema, load_job_id) is not None:
            return
        raise Exception(f"Loading job '{load_job_id}' not found and no GSQL template available to recreate it")

    with open(gsql_file, "r") as f:
        template = f.read()
    doc_attrs, _ = document_schema_state(conn)
    span = _document_values_span(template)
    wants_checksum = bool(span) and any(graph_docs.CHECKSUM_ATTR in a for a in span[2][1:])
    existing = _loading_job_text(current_schema, load_job_id)
    if existing is not None and _loading_job_fits(existing, doc_attrs, wants_checksum):
        return
    if existing is not None:
        logger.info(f"Loading job '{load_job_id}' does not fit the Document schema — creating it again")
        conn.gsql(f"USE GRAPH {graphname}\nDROP JOB {load_job_id}")
    else:
        logger.info(f"Loading job '{load_job_id}' missing — recreating from {gsql_file}")
    q_body = document_loading_job(template, doc_attrs)
    result = conn.gsql(f"USE GRAPH {graphname}\nBEGIN\n{q_body}\nEND\n")
    logger.info(f"Loading job creation result: {result}")
    if isinstance(result, str) and ("error" in result.lower() or "failed" in result.lower()):
        raise Exception(f"Failed to recreate loading job '{load_job_id}': {result}")


def ingest(
    graphname: str,
    loader_info: LoadingInfo,
    conn: TigerGraphConnection,
):
    """
    Execute the data ingestion process by running a loading job.

    Args:
        graphname: Name of the graph
        loader_info: Loading configuration containing job_id, data_source_id, and file_path
        conn: TigerGraph connection instance

    Returns:
        dict: Contains job_name, job_id, and log_location
    """
    if loader_info.file_path is None:
        raise Exception("File path not provided")
    if loader_info.load_job_id is None:
        raise Exception("Load job id not provided")
    if loader_info.data_source_id is None:
        raise Exception("Data source id not provided")

    if isinstance(loader_info.data_source_id, str):
        try:
            res = conn.gsql(
                'USE GRAPH {}\nRUN LOADING JOB -noprint {} USING {}="{}"'.format(
                    graphname,
                    loader_info.load_job_id,
                    "DocumentContent",
                    "$" + loader_info.data_source_id + ":" + loader_info.file_path,
                )
            )
        except Exception as e:
            if (
                "Running the following loading job in background with '-noprint' option:"
                in str(e)
            ):
                res = str(e)
            else:
                raise e

        log_section = res.split(
            "Running the following loading job in background with '-noprint' option:"
        )[1]
        # Try to extract 'Job name' or 'Log directory'
        if "Job name: " in log_section:
            log_location = log_section.split("Job name: ")[1].split("\n")[0]
        else:
            log_location = log_section.split("Log directory: ")[1].split("\n")[0]
        return {
            "job_name": loader_info.load_job_id,
            "job_id": log_section.split("Jobid: ")[1].split("\n")[0],
            "log_location": log_location,
        }
    elif isinstance(loader_info.data_source_id, dict):
        ingest_config = loader_info.data_source_id
        if ingest_config.get("data_source") == "bda":
            aws_access_key = ingest_config.get("aws_access_key", None)
            aws_secret_key = ingest_config.get("aws_secret_key", None)
            region_name = ingest_config.get("region_name", None)

            if aws_access_key is None or aws_secret_key is None or region_name is None:
                raise Exception("AWS credentials, secret key, or region name not provided")

            # data_path is in the format of s3://<bucket_name>/<prefix>
            s3_pattern = re.compile(r'^s3://[a-z0-9\.-]{3,63}/.+$')
            if s3_pattern.match(loader_info.file_path):
                s3_bucket = loader_info.file_path[5:].split("/")[0]
                s3_prefix = "/".join(loader_info.file_path[5:].split("/")[1:])
            elif "//" in loader_info.file_path or loader_info.file_path.startswith("/") or loader_info.file_path.startswith("."):
                raise Exception("File path is not in the format of s3://<bucket_name>/<prefix>")
            else:
                s3_bucket = loader_info.file_path.split("/")[0]
                s3_prefix = "/".join(loader_info.file_path.split("/")[1:])

            if s3_prefix and not s3_prefix.endswith("/"):
                s3_prefix += "/"

            # --- Begin: S3 markdown extraction and TigerGraph loading ---
            # Possiblely we can download the files locally and then process them with next conn.runDocumentIngest() after it supports folder
            logger.info(f"Starting S3 markdown extraction and TigerGraph loading...")

            try:
                data_source_id = ingest_config.get("data_source_id", "DocumentContent")
                if ingest_config.get("bda_jobs"):
                    job_uids = [job.get("jobId").split("/")[-1] for job in ingest_config.get("bda_jobs")]
                else:
                    job_uids = []

                s3 = boto3.client('s3', region_name=region_name, aws_access_key_id=aws_access_key, aws_secret_access_key=aws_secret_key)
                paginator = s3.get_paginator('list_objects_v2')
                pages = paginator.paginate(Bucket=s3_bucket, Prefix=s3_prefix)
                processed_files = []

                for page in pages:
                    if 'Contents' not in page:
                        continue
                    for obj in page['Contents']:
                        key = obj['Key']
                        if key.endswith('/0/standard_output/0/result.md'):
                            path_parts = key.split('/')
                            if len(path_parts) >= 7:
                                file_name = path_parts[-6]
                                file_uuid = path_parts[-5]
                                if job_uids and file_uuid not in job_uids:
                                    continue

                                response = s3.get_object(Bucket=s3_bucket, Key=key)
                                content = response['Body'].read().decode('utf-8')
                                base_path = "/".join(path_parts[:-1]) + "/assets"

                                # Find and log image matches before replacement
                                content = re.sub(r'!\[([^\]]*)\]\(\./([^)]+)\)', lambda m: f'![{m.group(1)}](s3://{s3_bucket}/{base_path}/{m.group(2)})', content)
                                doc_id = f"{file_name}"
                                # Prepare API payload
                                payload = json.dumps({"doc_id": doc_id, "doc_type": "markdown", "content": content})

                                #CALL API
                                conn.runLoadingJobWithData(payload, data_source_id, loader_info.load_job_id)
                                processed_files.append({
                                    'file_path': key,
                                    'doc_id': doc_id,
                                })
                                # Loading into TigerGraph is now handled elsewhere.
                                logger.info(f"Data uploading done for file: {key} with doc_id: {doc_id}")
                logger.info(f"Processed {len(processed_files)} markdown files from S3 and loaded into TigerGraph.")
                # --- End: S3 markdown extraction and TigerGraph loading ---
            except Exception as e:
                raise Exception(f"Error during S3 markdown extraction and TigerGraph loading: {e}")

            return {
                "job_name": loader_info.load_job_id,
                "summary": processed_files
            }
        elif ingest_config.get("data_source") == "server":
            version_dir = None
            try:
                data_source_id = ingest_config.get("data_source_id", "DocumentContent")

                # Read from temporary folder containing JSONL files (one per input file)
                data_path = ingest_config.get("data_path")
                if not graph_docs.in_docs_root(data_path):
                    raise ValueError(f"Server folders must be under {graph_docs.DOCS_ROOT}/.")
                if not os.path.exists(data_path):
                    raise Exception(f"Data path not found: {data_path}")
                # Get all JSONL files from temp folder, subfolders included, or
                # only the selected ones; each is named by its relative path.
                jsonl_files = sorted(
                    os.path.relpath(os.path.join(root, f), data_path).replace(os.sep, "/")
                    for root, _dirs, names in os.walk(data_path)
                    for f in names if f.endswith('.jsonl')
                )
                selected = ingest_config.get("files")
                if selected is not None:
                    wanted = set(selected)
                    jsonl_files = [f for f in jsonl_files if f in wanted]
                if not jsonl_files:
                    logger.error(f"No JSONL files found in: {data_path}")
                    raise Exception("No readable documents were found to ingest.")
                logger.info(f"Found {len(jsonl_files)} JSONL files to ingest from: {data_path}")

                # Ensure loading job exists — recreate if missing (e.g. after schema drop)
                _ensure_loading_jobs(conn, graphname, loader_info.load_job_id)

                # New content for a document already in the graph loads as a
                # new version, from a copy of the converted file with the
                # version's id. Graphs without document versions load each
                # document under its own id.
                version_rows: dict = {}
                plans: dict = {}
                load_paths: dict = {}
                if graph_has_document_versions(conn):
                    version_rows = graph_document_rows(conn, True)
                    for name in jsonl_files:
                        src = os.path.join(data_path, *name.split("/"))
                        plan = graph_docs.plan_versions(
                            graph_docs.converted_documents(src) or {}, version_rows)
                        plans[name] = plan
                        id_map = {d: new for d, (new, _old) in plan.items() if new != d}
                        if id_map:
                            if version_dir is None:
                                version_dir = tempfile.mkdtemp(prefix="graphrag_versions_")
                            dst = os.path.join(version_dir, *name.split("/"))
                            _write_version_copy(src, dst, id_map)
                            load_paths[name] = dst

                # A dropped/aborted connection during a load is transient — the
                # same file loads on retry — so we run a first pass over all
                # files, then retry the connection-failed ones after a short
                # wait, rather than silently dropping those documents.
                _CONN_ERR_MARKERS = (
                    "connection aborted", "remote end closed", "connection reset",
                    "connection refused", "remotedisconnected", "server disconnected",
                    "timed out", "timeout",
                )

                def _is_conn_error(err: Exception) -> bool:
                    s = str(err).lower()
                    return isinstance(err, ConnectionError) or any(m in s for m in _CONN_ERR_MARKERS)

                def _load_one(jsonl_filename: str) -> dict:
                    """Run the loading job for one file; return its result dict.
                    Raises on failure so the caller can classify and retry."""
                    jsonl_file = load_paths.get(jsonl_filename) or os.path.join(
                        data_path, *jsonl_filename.split("/"))
                    load_result = conn.runLoadingJobWithFile(jsonl_file, data_source_id, loader_info.load_job_id)
                    logger.info(f"Loading job raw result for {jsonl_filename}: {load_result}")
                    valid_lines = rejected_lines = doc_count = 0
                    if load_result:
                        for entry in load_result:
                            stats = entry.get("statistics", {})
                            parsing = stats.get("parsingStatistics", stats)
                            file_level = parsing.get("fileLevel", {})
                            valid_lines += file_level.get("validLine", stats.get("validLine", 0))
                            rejected_lines += file_level.get("invalidLine", stats.get("invalidLine", 0))
                            obj_level = parsing.get("objectLevel", stats)
                            for v in obj_level.get("vertex", []):
                                if v.get("typeName") == "Document":
                                    doc_count += v.get("validObject", 0)
                    if doc_count == 0:
                        with open(jsonl_file, 'r', encoding='utf-8') as f:
                            doc_count = sum(1 for line in f if line.strip())
                    return {
                        'jsonl_file': jsonl_filename, 'document_count': doc_count,
                        'valid_lines': valid_lines, 'rejected_lines': rejected_lines,
                        'status': 'success',
                    }

                def _tg_reachable() -> bool:
                    """Lightweight liveness probe — TG answers a ping."""
                    try:
                        conn.ping()
                        return True
                    except Exception:
                        return False

                results_by_file: dict = {}
                pending = list(jsonl_files)
                max_attempts = 3
                reach_poll_s = 5
                reach_max_wait_s = 120
                for attempt in range(1, max_attempts + 1):
                    retry_queue = []
                    for jsonl_filename in pending:
                        logger.info(f"Processing JSONL file: {jsonl_filename} (attempt {attempt}/{max_attempts})")
                        try:
                            r = _load_one(jsonl_filename)
                            results_by_file[jsonl_filename] = r
                            logger.info(
                                f"Successfully ingested {r['document_count']} documents from {jsonl_filename} "
                                f"(validLine={r['valid_lines']}, rejectedLine={r['rejected_lines']})"
                            )
                        except Exception as file_error:
                            if _is_conn_error(file_error) and attempt < max_attempts:
                                logger.warning(
                                    f"Connection error ingesting {jsonl_filename} "
                                    f"(attempt {attempt}/{max_attempts}); will retry: {file_error}"
                                )
                                retry_queue.append(jsonl_filename)
                            else:
                                logger.error(f"Failed to ingest {jsonl_filename}: {file_error}")
                                results_by_file[jsonl_filename] = {
                                    'jsonl_file': jsonl_filename, 'status': 'failed', 'error': str(file_error),
                                }
                    if not retry_queue:
                        break
                    pending = retry_queue
                    # Wait for TG to become reachable again before retrying,
                    # rather than sleeping a fixed interval. Bounded so a
                    # persistently-down instance fails out (and the caller can
                    # resume) instead of waiting forever.
                    logger.info(
                        f"Retrying {len(pending)} file(s) once TigerGraph is reachable "
                        f"(up to {reach_max_wait_s}s): {', '.join(pending)}"
                    )
                    waited = 0
                    while not _tg_reachable() and waited < reach_max_wait_s:
                        time.sleep(reach_poll_s)
                        waited += reach_poll_s

                ingested_files = [results_by_file[f] for f in jsonl_files]
                total_doc_count = sum(
                    r.get('document_count', 0) for r in ingested_files if r.get('status') == 'success'
                )
                new_versions: list = []
                for r in ingested_files:
                    plan = plans.get(r["jsonl_file"])
                    if r.get("status") == "success" and plan:
                        new_versions += record_versions(conn, plan, version_rows)
                if new_versions:
                    logger.info(f"Loaded {len(new_versions)} new document version(s): "
                                + ", ".join(v["version"] for v in new_versions))
                # Keep temp files for potential re-ingestion (faster, no need to re-process PDFs/images)
                # Files will be cleaned up when user deletes source files via delete endpoints
                logger.info(f"Ingestion complete. Temp files preserved at: {data_path}")
                    
            except Exception as e:
                raise Exception(f"Error during server markdown extraction and TigerGraph loading: {e}")
            finally:
                if version_dir:
                    shutil.rmtree(version_dir, ignore_errors=True)
            failed_files =[r["jsonl_file"] for r in ingested_files if r.get("status") != "success"]
            n_ok = len(jsonl_files) - len(failed_files)
            if failed_files:
                # Bounded retry exhausted — surface the shortfall so the caller
                # knows the graph is incomplete and can resume (re-running ingest
                # re-loads only these; already-loaded docs upsert idempotently).
                summary = (
                    f"Ingested {total_doc_count} document(s) from {n_ok} of {len(jsonl_files)} files; "
                    f"{len(failed_files)} failed — re-run ingest to resume: {', '.join(failed_files)}"
                )
                logger.error(summary)
            else:
                summary = f"Successfully ingested {total_doc_count} documents from {len(jsonl_files)} JSONL files"
            return {
                "job_name": loader_info.load_job_id,
                "summary": summary,
                "document_count": total_doc_count,
                "failed_files": failed_files,
                "ingested_files": ingested_files,
                "new_versions": new_versions,
            }
        else:
            raise Exception("Data source and file format combination not implemented")
    else:
        raise Exception("Data source id is not a string or dict")
