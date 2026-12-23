# ECC tests

Unit tests for the knowledge graph build service (graphrag-ecc).

- `test_chunkers.py`, `test_chunkers_simple.py`: the text chunkers and `get_chunker`. The semantic chunker is mocked, so no embedding service is called.
- `test_rebuild_status_auth.py`: who may read a graph's rebuild status.
- `test_replaced_versions.py`: removal of replaced document versions during a rebuild.

`app` and `common` are links to `ecc/app` and `common`, so the tests import the code they test.

## Run the tests

Run them in the graphrag-ecc container, which has the dependencies. From the repository root:

```sh
T=/tmp/ecc_tests
docker exec graphrag-ecc mkdir -p $T
tar -cf - common ecc | docker exec -i graphrag-ecc tar -C $T -xf -
docker exec -w $T -e PYTHONPATH=$T/ecc/app:$T/ecc:$T graphrag-ecc python -m pytest -q ecc/tests
```
