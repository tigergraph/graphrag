ARG PHASE5_BASE=python:3.11.9
FROM ${PHASE5_BASE}
COPY graphrag/app /code
COPY common /code/common
COPY VERSION /code/VERSION
RUN date -u +%Y-%m-%dT%H:%M:%SZ > /code/BUILD_DATE
