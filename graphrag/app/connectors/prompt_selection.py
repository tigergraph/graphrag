"""Select connector prompt guidance for one question and processing step.

Global instructions stay in the existing prompt templates. This module only
returns the connector text that should be added to ``{user_prompt}`` or
``{query_guidance}`` for the current call. The text is applied automatically,
so a graph's own prompt files do not need connector rules.

No connector is named here. Each installed connector's guidance comes from
the ``prompts`` section of its definition (framework/prompts.py renders it
against the connector's schema), and questions that relate two sources get
guidance generated from the REFERENCES pairs between them.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar

from connectors.framework import prompts as connector_prompts
from connectors.framework.prompts import SourcePrompts, for_graph  # noqa: F401  (for_graph is for callers)

# A record number on its own, such as "#12345" or "summarize 67890". Four-digit
# years are not record numbers.
_BARE_NUMBER = re.compile(r"(?<![\w-])#?(\d{4,})\b")
_YEAR = re.compile(r"(?:19|20)\d{2}")

# Words that ask about a relation between records.
_RELATION_WORDS = (
    "related|relationship|relate|link|links|linked|mention|mentions|"
    "mentioned|reference|references|referenced|connected|compare|"
    "comparison|versus|vs|both|across|exist|exists|say|says|said|about|"
    "document|documents|documented|design|rca|escalat\\w*"
)

_SHARED = {
    "planner": (
        "## Record question guidance\n"
        "- When the answer is made of stored attribute values of identified "
        "records, use structural steps only. Do not add a hybrid search.\n"
        "- When the answer also needs a record's own text (description, "
        "comments, or page body), use structural steps for its attributes "
        "plus a hybrid search that includes the record's identifier.\n"
        "- A count, existence, list, or filter question over records is "
        "answered by a structural step. An empty result is the answer (none, "
        "or 0); it is not a reason to search the documents instead.\n"
        "- When the answer needs several breakdowns of the same set of "
        "records, plan one structural step per breakdown, each a grouped "
        "count over the same filter.\n"
        "- A filter word that may not be a stored value of the field, such as "
        "a priority, status, or type word that one source stores and another "
        "does not, is checked first: plan a step "
        "that lists the field's stored values with a grouped count, then "
        "filter on every stored value that means the same thing, including "
        "variants of one value with a prefix or suffix. Do not report "
        "none only because the word itself is not stored.\n"
        "- A question about what one named person is working on now, or "
        "about their current workload, starts from the records assigned to "
        "that person in each source: plan a structural step per source for "
        "their assigned records that are not finished, as that source's "
        "guidance defines it, with a "
        "count. Use the records' text only to describe what the work is "
        "about.\n"
        "- A question that counts records per person, such as who has the "
        "most records or who works in several sources, counts every record "
        "assigned to them whatever its status, unless the question limits it "
        "to open, current, or not-done records.\n"
        "- When a step needs an identifier that another step finds, such as "
        "a record id, list that step in depends_on; the dependent step "
        "receives the earlier step's rows and queries by that identifier."
    ),
    "query": (
        "## Record query guidance\n"
        "- A count question returns only the count, for example RETURN "
        "count(t) AS total, so the result is one row and 0 when nothing "
        "matches. Do not add other columns or literals to a count. A count per "
        "group returns the group value and its count.\n"
        "- Match a topic, title, subject, or summary word by word: "
        "toLower(x.summary) CONTAINS each distinctive word, combined with AND. "
        "Stored text rarely contains the user's exact phrase.\n"
        "- Group and count in the query instead of returning every row. Match "
        "the identifier or filter first, then traverse typed edges in their "
        "schema direction (->); never use untyped patterns such as -[]-. "
        "Never return every vertex of a type.\n"
        "- Do not use OPTIONAL MATCH: TigerGraph often rejects these queries "
        "or returns no rows for them. Fetch each related record in its own "
        "query with MATCH instead.\n"
        "- A range comparison (>=, <) on a date string in the same MATCH as "
        "an edge returns no rows in TigerGraph. Filter by date first, then "
        "traverse: MATCH (x:Type) WHERE x.created >= \"<from>\" AND "
        "x.created < \"<to>\" WITH x MATCH (x)-[:edge]->(y) RETURN ....\n"
        "- Joining two records by a stored id (WITH ... MATCH ... WHERE "
        "a.id_field = b.other_field) works only when the first record is "
        "matched by equality, not CONTAINS. With a partial name, find the id "
        "in an earlier step and query by its value.\n"
        "- Do not use CASE, coalesce, or alternative edge types such as "
        "[:edge_a|edge_b]; TigerGraph does not run them here. To break "
        "counts down, group by the stored attribute itself. Records without "
        "the related record are counted in a separate query."
    ),
    "answer": (
        "## Record answer guidance\n"
        "- Text that explains the schema, a field's possible values, or how a "
        "connector works is documentation, not record data. Never answer a "
        "question about specific records from it.\n"
        "- graph_queries_with_no_rows lists graph queries that ran and found "
        "nothing. For a count or existence question that is the answer: 0, or "
        "no matching records. For a record lookup it means that source has no "
        "such record.\n"
        "- Write for the person who uses the source. Name fields the way they "
        "do (status, project, created date), not by attribute name such as "
        "status_category or project_key, and never show vertex or edge type "
        "names such as REFERENCES, filters, query text, or query column "
        "names such as i_created. Show stored values, such as "
        "a status, label, or version, exactly as stored, without explaining "
        "how they map to the words you use. This holds for every sentence, "
        "including the ones that say what was counted or why nothing was "
        "found: write \"tickets that have a status\" or \"a follow-up of "
        "12345\", not a condition such as status <> \"\" or "
        "source_ticket_id = 12345, and never quote a question that was put "
        "to the graph.\n"
        "- A number in the answer comes from a count the query returned, or "
        "is the number of rows it returned. Never count, group, or total "
        "listed rows yourself, and do not add a breakdown the question did "
        "not ask for.\n"
        "- An answer about what many records show, such as recurring "
        "problems, groups them into at most five themes, each one or two "
        "lines with its record ids, and stays under about 300 words.\n"
        "- An answer about what one named person is working on now first "
        "lists, per source, the open records assigned to them with their ids "
        "and the count, then summarizes what the work is about.\n"
        "- Keep any answer under about 300 words unless the question asks "
        "for a full list or step-by-step instructions; then give the list or "
        "the steps without extra commentary.\n"
        "- End with the answer, not with an offer of more lookups: never "
        "close with a line such as \"If you want, I can...\".\n"
        "- A yes-or-no, count, or existence question is answered with the "
        "answer and its number. List records only when the question asks for "
        "them or the answer is yes and names a few.\n"
        "- A request for a picture, view, or overview of records asks for a "
        "summary of the data, not an image; answer with the summary.\n"
        "- When the question's word for a value is not a stored value and you "
        "filtered on stored values that mean the same, name those values in "
        "one short sentence, for example: there is no urgent priority; these "
        "are the records with the two highest stored priorities.\n"
        "- Show an empty stored value as \"not set\", never as a blank cell or "
        "empty quotes.\n"
        "- Only a stored edge confirms a link between records of two sources. "
        "When the only evidence is text that names both records, such as a "
        "page, a description, or a comment, give the records, say which text "
        "names them together, and say that no link between them is stored. "
        "Do not call such a pair confirmed or verified."
    ),
}

_AGENT = (
    "## Connector guidance\n"
    "The rules below come from the data source connectors installed on this "
    "graph and apply to this question. They name the parts of the work this "
    "way:\n"
    "- A structural step is one structured lookup: query_graph, get_vertices, "
    "get_vertex_count, get_edges, or run_cypher_query. A hybrid search is "
    "hybrid_search. A step that lists another in depends_on runs after it "
    "and uses the values it found.\n"
    "- The query guidance applies to every filter and query you write, and to "
    "the question you pass to query_graph: name the stored attribute and value "
    "to filter on, as the guidance gives them.\n"
    "- Report the stored values you retrieved, never the value you filtered "
    "on or expected.\n"
    "- Put the ids of the records and passages you used in the citations of "
    "the structured answer, never in the answer text: no \"Citations\" or "
    "\"Sources\" list and no internal ids such as <source>:...:chunk:....\n"
    "- Answer only what the question asks. Leave out records you checked that "
    "do not match, and do not describe how you searched. A summary of a "
    "record gives what it is, its current state, the key findings, and the "
    "latest discussion, in a few short paragraphs or bullets."
)


_CROSS_DEFAULT = {
    "planner": (
        "## Cross-source guidance\n"
        "- The question relates records from more than one source. First "
        "identify the record in the source the user names, with that source's "
        "identifier. Then follow the cross-source edge from that record and "
        "retrieve the other source's records it reaches. Use one focused "
        "structural step per source; add a hybrid search only for record text "
        "the question asks about.\n"
        "- A relation exists only when the graph stores an edge for it. Do "
        "not join records by similar numbers, titles, customer names, or text."
    ),
    "query": (
        "## Cross-source query guidance\n"
        "- Match each record with its own identifier and attribute, then "
        "traverse the stored cross-source edge between them. Return named "
        "fields from both ends. Never compare one source's identifier with "
        "another source's identifier."
    ),
    "answer": (
        "## Cross-source answer guidance\n"
        "- Describe each record with its own source's facts, then state the "
        "link and which edge it came from. If the edge is absent, say no "
        "stored link was found between them; do not claim a relation from "
        "similar content alone."
    ),
}

# The user's question while an agent works on it. Tools that generate a query
# from a narrower question of their own, such as the Deep Agent's
# query_graph, choose the connector query guidance from both questions.
_USER_QUESTION: ContextVar[str] = ContextVar("connector_user_question", default="")


@contextmanager
def user_question(text: str):
    """Make ``text`` the user's question for guidance chosen inside the block."""
    token = _USER_QUESTION.set(text or "")
    try:
        yield
    finally:
        _USER_QUESTION.reset(token)


def selection_text(question: str) -> str:
    """The text connector guidance is chosen from: the user's question, when
    one is set, plus ``question``."""
    outer = _USER_QUESTION.get()
    if not outer or outer == question:
        return question or ""
    return f"{outer}\n{question or ''}"


def _sources() -> dict[str, SourcePrompts]:
    return connector_prompts.by_type()


def normalize_connector_question(text: str) -> str:
    """Apply each installed connector's question rewrites (such as joining
    an identifier typed with spaces)."""
    text = text or ""
    for source in _sources().values():
        text = source.rewrite(text)
    return text


def selected_connectors(question: str) -> set[str]:
    text = normalize_connector_question(question)
    sources = _sources()
    selected = {name for name, source in sources.items() if source.selects(text)}
    if selected:
        # A question that names one source can also be about another
        # connector's records, e.g. a page about a ticket.
        for name, source in sources.items():
            if name not in selected and source.also_selected(text):
                selected.add(name)
    return selected


def _record_question(question: str) -> bool:
    words = sorted({w for s in _sources().values() for w in s.spec.record_words})
    if not words:
        return False
    pattern = r"\b(" + "|".join(re.escape(w) for w in words) + r")s?\b"
    return bool(re.search(pattern, question or "", re.IGNORECASE))


def asks_relation(question: str) -> bool:
    names = "|".join(re.escape(f"in {s.name.lower()}") for s in _sources().values())
    pattern = rf"\b({_RELATION_WORDS}{'|' + names if names else ''})\b"
    return bool(re.search(pattern, question or "", re.IGNORECASE))


def bare_record_number(question: str) -> str | None:
    """The record number in a question that names no source, if any."""
    for match in _BARE_NUMBER.finditer(question or ""):
        number = match.group(1)
        if not (len(number) == 4 and _YEAR.fullmatch(number)):
            return number
    return None


def _number_roles(sources) -> str:
    roles = [s.spec.number_is for s in sources if s.spec.number_is]
    if len(roles) <= 1:
        return "".join(roles)
    return ", ".join(roles[:-1]) + ", or " + roles[-1]


def _identifier_guidance(number: str, step: str) -> str:
    sources = [s for s in _sources().values() if s.spec.identifier]
    lookups = "\n".join(f"  - {s.name}: {s.identifier(number)}" for s in sources)
    names = ", ".join(s.name for s in sources)
    roles = _number_roles(sources)
    if step == "planner":
        return (
            "## Record number guidance\n"
            f"The question gives the number {number} without naming a source. "
            "Do not ask first. Plan one structural step for each source "
            "below; each step looks the number up in that one source only, "
            "because each step runs one query:\n"
            f"{lookups}\n"
            "In the same plan, add for every source, not only the first, the "
            "steps for the related records the question asks for, with the "
            "number as that source's identifier and following that source's "
            "guidance below. When the answer is not a stored field of the "
            "record, that includes each source's comments step. Steps for a "
            "source that has no such record return no rows. A record whose own "
            f"identifier is the number ({roles}) is the record asked about; a "
            "record whose title only contains the number is about that record, "
            "not another candidate. Only when records in several sources have "
            "the number as their own identifier, list them and ask which one "
            "is meant."
        )
    if step == "query":
        return (
            "## Record number query guidance\n"
            f"The step looks {number} up in one of the sources below. Query "
            "only the source the step names, with that source's lookup, and "
            "return the record's identifier and title or summary:\n"
            f"{lookups}"
        )
    if step == "answer":
        return (
            "## Record number answer guidance\n"
            f"{number} was given without a source ({names}). Answer from the "
            f"record whose own identifier is that number ({roles}). Records "
            "whose title only contains the number are about that record: "
            "answer the question, then name them in one line. Only when records "
            "in several sources have the number as their own identifier, list "
            "them and ask which is meant. If none match, say the number was not "
            "found in any source."
        )
    return ""


def _unnamed(step: str) -> str:
    """Guidance for a question about records that names no source."""
    sources = list(_sources().values())
    if step == "planner":
        named = [f"{s.spec.named_by} means {s.name}" for s in sources if s.spec.named_by]
        # A word several sources use for their records is read as the
        # source whose first word it is.
        words: dict[str, list[SourcePrompts]] = {}
        for s in sources:
            for word in s.spec.called:
                words.setdefault(word, []).append(s)
        shared = []
        for word, users in words.items():
            if len(users) < 2:
                continue
            first = [s for s in users if s.spec.called and s.spec.called[0] == word]
            others = [s.spec.record for s in users if s not in first]
            if first:
                shared.append(
                    f"\"{word}\" can mean a {first[0].spec.record} or a {', '.join(others)}; "
                    f"use {first[0].name} when nothing decides it"
                )
        lines = [
            "## Source guidance",
            "The question names no source. Decide which source it is about from "
            "the question and the conversation before you query:",
        ]
        if named:
            lines.append("- What the question names decides it: " + "; ".join(named) + ".")
        lines.append("- A follow-up keeps the source of the questions before it, unless it names another one.")
        if shared:
            lines.append(
                "- Some words fit more than one source. When nothing in the question or "
                "the conversation decides between them, use the source the word most "
                "often means and say so in the answer: " + "; ".join(shared) + "."
            )
        lines += [
            "- When the question asks about people, topics, or links across "
            "sources, use every installed source below whose records fit, "
            "following that source's guidance.",
            "- Ask the user which source they mean only when the question is "
            "about one record that it does not identify.",
        ]
        return "\n".join(lines)
    if step == "answer":
        return (
            "## Source guidance\n"
            "The question names no source. Say which source each fact comes from. "
            "When you chose between sources yourself because the question fits "
            "more than one, begin the answer with one sentence that says which "
            "source you used and that the user can ask about the other, for "
            "example: I read \"tickets\" as one source's tickets; ask if you "
            "meant the other's. Ask the user which source they mean only when the "
            "question is about one record that it does not identify."
        )
    return ""


def cross_source_guidance(selected: set[str], question: str, step: str) -> str:
    """Relation guidance for a question about links between sources, or ''.

    With two or more selected connectors, the pairs between them apply. With
    one, a question about links also gets every pair that includes it, since
    another installed source may hold the linking record.
    """
    if not selected or not asks_relation(question):
        return ""
    sources = _sources()
    everyone = list(sources.values())
    chosen = [sources[name] for name in sorted(selected) if name in sources]
    if len(chosen) >= 2:
        pairs = [(a, b) for i, a in enumerate(chosen) for b in chosen[i + 1:]]
    elif chosen:
        only = chosen[0]
        pairs = [tuple(sorted((only, other), key=lambda s: s.type)) for other in everyone if other.type != only.type]
    else:
        pairs = []
    texts = [t for a, b in pairs if (t := connector_prompts.pair_guidance(a, b, step, everyone))]
    if len(chosen) < 2 and not texts:
        return ""
    return "\n".join(([_CROSS_DEFAULT[step]] if step in _CROSS_DEFAULT else []) + texts)


def agent_guidance(question: str) -> str:
    """Connector guidance for an agent that plans, queries, and answers in one
    loop (the Deep Agent): the planner, query, and answer guidance of this
    question under one heading, or '' when no connector rule applies."""
    parts = [guidance_for(question, step) for step in ("planner", "query", "answer")]
    if not parts[0]:
        # Not a question about connector records: only the query rules that
        # hold for every graph query apply, and query_graph adds those.
        return ""
    return "\n".join([_AGENT] + [part for part in parts if part])


def schema_notes(vertex_types) -> str:
    """Field notes of the installed connectors for the vertex types present,
    one line per type, or ''."""
    present = {str(v).split(" ", 1)[0] for v in vertex_types or ()}
    sources = list(_sources().values())
    lines = [line for s in sources for line in s.field_notes(present)]
    if not lines:
        return ""
    notes = "Field notes from the data source connectors:\n" + "\n".join(lines)
    records = [
        s.render(s.spec.records) for s in sources
        if s.spec.records and any(v in present for v in s.spec.field_notes)
    ]
    if not records:
        return notes
    return (
        notes
        + "\n\nWhere records live:\n"
        + "\n".join(f"- {text}" for text in records)
        + "\n- A record named by its title or by words of it, with no source "
        "named, is looked up by title in each source above before any text "
        "search, and its stored fields and links are then read with structural "
        "queries."
    )


def _every_source(step: str) -> list[str]:
    return [s.guidance(step) for s in _sources().values() if s.guidance(step)]


def guidance_for(question: str, step: str) -> str:
    """Return connector guidance for this step, or a clarification request."""
    selected = selected_connectors(question)
    if not selected:
        number = bare_record_number(question)
        if number:
            # The source is unknown, so every connector's rules apply until
            # the lookup shows which source has the record.
            parts = [_identifier_guidance(number, step)] + _every_source(step) + [_SHARED.get(step, "")]
            return "\n".join(part for part in parts if part)
        if not _record_question(question):
            # The query rules hold for any structural query on this graph,
            # whatever the question names.
            return _SHARED["query"] if step == "query" else ""
        # No source named: every connector's rules apply, and the shared
        # record rules always do.
        parts = [_unnamed(step)] + _every_source(step) + [_SHARED.get(step, "")]
        return "\n".join(part for part in parts if part)
    sources = _sources()
    parts = [sources[name].guidance(step) for name in sorted(selected) if sources[name].guidance(step)]
    if step in _SHARED:
        parts.append(_SHARED[step])
    cross = cross_source_guidance(selected, question, step)
    if cross:
        parts.append(cross)
    return "\n".join(parts)


def allows_type(type_name: str, selected: set[str]) -> bool:
    """Keep core types, the types every connector shares (people, files), the
    selected connectors' own types, and the types REFERENCES links them to."""
    name = type_name.split(" ", 1)[0]
    if name in {"Document", "DocumentChunk", "Content"}:
        return True
    sources = _sources()
    if any(name in s.shared_types for s in sources.values()):
        return True
    if not selected:
        return True
    chosen = [sources[c] for c in selected if c in sources]
    if any(name in s.own_types for s in chosen):
        return True
    return name in connector_prompts.linked_types(chosen, list(sources.values()))
