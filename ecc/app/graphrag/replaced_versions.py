"""Removal of replaced document versions during a rebuild.

A document loaded again with new content becomes a new Document version; the
version it replaces stays, marked ``outdated``, with a ``SUPERSEDED_BY`` edge
to the new one. When asked, a rebuild removes the chunks and images of the
versions that a current version with chunks replaces: after the documents
are processed, before communities are detected. The outdated Documents and
their full text stay. A rebuild with no new documents removes them too.

The rebuild also removes the entities that only those chunks mention:

* an Entity whose every chunk link comes from a removed chunk;
* an Entity with no chunk link (extraction writes relationship endpoints
  this way) whose related entities are all removed.

Domain vertices are never removed: they can be rows the user loaded.
"""

import logging

from common.utils import graph_docs

logger = logging.getLogger(__name__)

# An interpreted query, so the graph needs no installed query. Deletes take
# effect when the query ends, so every count reads the graph as it was.
# Edges are counted by walking them: outdegree() still counts deleted edges.
# The walk starts at the current versions that replace an older one, so a
# rebuild reads only overridden documents and the entities their old chunks
# mention.
_REMOVE = """INTERPRET QUERY () FOR GRAPH @graphname@ {
  OrAccum @ready; OrAccum @gone; SumAccum<INT> @removed; SumAccum<INT> @links;
  SumAccum<INT> @live; SetAccum<VERTEX<Document>> @@old;
  SetAccum<VERTEX<Document>> @@documents; SumAccum<INT> @@chunks;
  SumAccum<INT> @@entities; SumAccum<INT> @@images;
  ready = SELECT d FROM Document:p -(SUPERSEDED_BY>:e)- Document:d -(HAS_CHILD>:h)- DocumentChunk:c
          WHERE d.outdated == FALSE;
  WHILE ready.size() > 0 LIMIT 1000 DO
    ready = SELECT p FROM ready:n -(<SUPERSEDED_BY:e)- Document:p
            WHERE p.outdated == TRUE AND NOT p.@ready
            ACCUM p.@ready += TRUE, @@old += p;
  END;
  old = {@@old};
  chunks = SELECT c FROM old:d -(HAS_CHILD>:e)- DocumentChunk:c ACCUM @@documents += d;
  ents = SELECT t FROM chunks:c -(CONTAINS_ENTITY>:e)- Entity:t ACCUM t.@removed += 1;
  ents = SELECT t FROM ents:t -(<CONTAINS_ENTITY:e)- :s ACCUM t.@links += 1;
  gone = SELECT t FROM ents:t WHERE t.@removed >= t.@links
         POST-ACCUM t.@gone += TRUE;
  ends = SELECT n FROM gone:t -((RELATIONSHIP>|<RELATIONSHIP):r)- Entity:n
         WHERE NOT n.@gone AND n.@links == 0;
  linked = SELECT n FROM ends:n -(<CONTAINS_ENTITY:e)- :s ACCUM n.@links += 1;
  ends = SELECT n FROM ends:n WHERE n.@links == 0;
  ends = SELECT n FROM ends:n -((RELATIONSHIP>|<RELATIONSHIP):r)- Entity:m
         ACCUM IF NOT m.@gone THEN n.@live += 1 END;
  ends = SELECT n FROM ends:n WHERE n.@live == 0;
%(images)s
  texts = SELECT t FROM chunks:c -(HAS_CONTENT>:e)- Content:t POST-ACCUM DELETE(t);
  chunks = SELECT c FROM chunks:c POST-ACCUM @@chunks += 1, DELETE(c);
  gone = gone UNION ends;
  gone = SELECT t FROM gone:t POST-ACCUM @@entities += 1, DELETE(t);
  PRINT @@documents.size() AS documents, @@chunks AS chunks, @@entities AS entities,
        @@images AS images;
}"""
# Images of the replaced versions that no other Document has. Graphs set up
# without image support have no Image type.
_REMOVE_IMAGES = """
  imgs = SELECT i FROM old:d -(HAS_IMAGE>:e)- Image:i ACCUM i.@removed += 1;
  imgs = SELECT i FROM imgs:i -(<HAS_IMAGE:e)- :s ACCUM i.@links += 1;
  imgs = SELECT i FROM imgs:i WHERE i.@removed >= i.@links
         POST-ACCUM @@images += 1, DELETE(i);"""


def removal_query(with_images: bool) -> str:
    """The removal query, with the image step when the graph has images."""
    return _REMOVE % {"images": _REMOVE_IMAGES if with_images else ""}


async def _schema_state(conn) -> tuple[bool, bool]:
    """Whether the graph has document versions (the Document outdated
    attribute and the SUPERSEDED_BY edge type), and whether it has images."""
    schema = await conn.getSchema(force=True) or {}
    vertices = {v.get("Name"): v for v in schema.get("VertexTypes", []) or []}
    attrs = {a.get("AttributeName")
             for a in (vertices.get("Document") or {}).get("Attributes", []) or []}
    edges = {e.get("Name") for e in schema.get("EdgeTypes", []) or []}
    versions = graph_docs.OUTDATED_ATTR in attrs and graph_docs.SUPERSEDED_BY in edges
    return versions, "Image" in vertices and "HAS_IMAGE" in edges


async def remove_replaced_versions(conn) -> dict:
    """Remove the chunks and images of replaced document versions and the
    entities only they mention. Returns ``{"documents", "chunks",
    "entities", "images"}`` counts; all zero for a graph without document
    versions."""
    removed = {"documents": 0, "chunks": 0, "entities": 0, "images": 0}
    versions, images = await _schema_state(conn)
    if not versions:
        logger.info("Graph has no document versions; nothing to remove")
        return removed
    res = await conn.runInterpretedQuery(removal_query(images))
    row = (res or [{}])[0] or {}
    for key in removed:
        removed[key] = int(row.get(key) or 0)
    logger.info(
        f"Removed {removed['chunks']} chunk(s) and {removed['images']} image(s) of "
        f"{removed['documents']} replaced document version(s), and "
        f"{removed['entities']} entit(y/ies) only they mentioned"
    )
    return removed
