"""The GSQL write check refuses anything that is not a known read."""
import unittest

try:
    from tools.gsql_safety import MAX_BODY_CHARS, write_check
except ImportError as exc:  # needs the app environment
    raise unittest.SkipTest(f"app environment unavailable: {exc}")


READS = {
    "vertex set": 'S = SELECT s FROM Person:s WHERE s.name == "Ann";\nPRINT S;',
    "limit": "S = SELECT s FROM Person:s LIMIT 5;\nPRINT S[S.name AS name];",
    "two hops v2": ('S = SELECT c FROM Person:p -(Owns>:e)- Car:c WHERE p.name == "Ann";\n'
                    "PRINT S;"),
    "reverse hop": 'S = SELECT p FROM Car:c -(<Owns:e)- Person:p WHERE c.plate == "KA01";\nPRINT S;',
    "undirected hop no alias": "S = SELECT c FROM Person:p -(Knows)- Person:c;\nPRINT S;",
    "v1 hop": "S = SELECT c FROM Person:p -(Owns:e)-> Car:c;\nPRINT S;",
    "accumulators": ("SumAccum<INT> @cnt;\nMaxAccum<INT> @@top;\n"
                     "S = SELECT p FROM Person:p -(Owns:e)- Car:c ACCUM p.@cnt += 1\n"
                     "  POST-ACCUM @@top += p.@cnt;\n"
                     "T = SELECT p FROM S:p WHERE p.@cnt == @@top;\nPRINT T[T.name, T.@cnt];"),
    "path sum other vertex": ("SumAccum<DOUBLE> @total;\n"
                              "S = SELECT m FROM Payment:t -(Paid_To:e)- Merchant:m "
                              "ACCUM m.@total += t.amount;\nPRINT S;"),
    "table select": ("SELECT p.city AS city, count(*) AS n INTO T FROM Person:p "
                     "GROUP BY p.city ORDER BY n DESC LIMIT 10;\nPRINT T;"),
    "count distinct": "SELECT count(DISTINCT c) AS n INTO T FROM Person:p -(Owns)- Car:c;\nPRINT T;",
    "dates": ('S = SELECT i FROM Issue:i WHERE i.created >= to_datetime("2026-01-01") '
              "AND year(i.created) == 2026;\nPRINT S;"),
    "case in select": ("SELECT CASE WHEN t.amount < 500 THEN 1 ELSE 2 END AS band, count(*) AS n "
                       "INTO T FROM Payment:t GROUP BY CASE WHEN t.amount < 500 THEN 1 ELSE 2 END;\n"
                       "PRINT T;"),
    "keywords in strings and comments": ('// delete everything? no\n'
                                         'S = SELECT s FROM Issue:s WHERE s.summary == "INSERT INTO x; DROP";\n'
                                         "/* RUN QUERY q() */ PRINT S; # USE GRAPH g"),
    "attribute named like a keyword": "S = SELECT s FROM Issue:s WHERE s.update == 1;\nPRINT S[S.query];",
    "if else": ("SumAccum<INT> @@n;\nS = SELECT s FROM Person:s ACCUM @@n += 1;\n"
                'IF @@n > 0 THEN PRINT "some"; ELSE IF @@n == 0 THEN PRINT "none"; ELSE PRINT "x"; END;'),
    "foreach over collection": ("SetAccum<STRING> @@names;\nListAccum<STRING> @@out;\n"
                                "S = SELECT s FROM Person:s ACCUM @@names += s.name;\n"
                                "FOREACH n IN @@names DO @@out += upper(n); END;\nPRINT @@out;"),
    "bounded while": ("OrAccum @seen;\nStart (ANY) = {Person.*};\n"
                      "WHILE Start.size() > 0 LIMIT 3 DO\n"
                      "  Start = SELECT t FROM Start:s -(Knows)- :t WHERE t.@seen == false "
                      "ACCUM t.@seen += true;\nEND;\nPRINT Start;"),
    "methods": ("SetAccum<VERTEX> @@vs;\nS = SELECT s FROM Person:s ACCUM @@vs += s;\n"
                "PRINT @@vs.size(), S.size();"),
    "logarithm": "S = SELECT s FROM Person:s WHERE log(s.score) > 1;\nPRINT S;",
    "tuple and heap": ("TYPEDEF TUPLE<STRING name, INT n> Row;\nHeapAccum<Row>(5, n DESC) @@top;\n"
                       "S = SELECT s FROM Person:s ACCUM @@top += Row(s.name, s.age);\nPRINT @@top;"),
    "declared variable": "INT k = 3;\nS = SELECT s FROM Person:s LIMIT k;\nPRINT S;",
}

WRITES = {
    "insert": 'INSERT INTO Person VALUES ("x", "Ann");',
    "update": 'UPDATE s FROM Person:s SET s.name = "x";',
    "delete": "DELETE s FROM Person:s;",
    "delete in accum": "S = SELECT s FROM Person:s ACCUM DELETE (s);",
    "upsert": 'S = SELECT s FROM Person:s ACCUM UPSERT INTO Person VALUES ("x");',
    "attribute assign in post-accum": 'S = SELECT s FROM Person:s POST-ACCUM s.name = "x";',
    "attribute add in accum": "S = SELECT s FROM Person:s -(Owns:e)- Car:c ACCUM e.weight += 1;",
    "setattr": 'S = SELECT s FROM Person:s ACCUM s.setAttr("name", "x");',
    "create": "CREATE VERTEX X (PRIMARY_ID id STRING);",
    "drop": "DROP GRAPH G;",
    "alter": "ALTER VERTEX Person ADD ATTRIBUTE (x INT);",
    "install": "INSTALL QUERY q;",
    "run query": "RUN QUERY q();",
    "use graph": "USE GRAPH Other;\nS = SELECT s FROM Person:s;",
    "interpret": "INTERPRET QUERY () FOR GRAPH G { PRINT 1; }",
    "grant": "GRANT ROLE admin TO bob;",
    "file object": 'FILE f = "/tmp/out.csv";',
    "to_csv": 'S = SELECT s FROM Person:s;\nPRINT S TO_CSV "/tmp/out.csv";',
    "log to server": 'S = SELECT s FROM Person:s ACCUM LOG(true, s.name);',
    "log with two args": "S = SELECT s FROM Person:s ACCUM log(s.age, s.name);",
    "call installed query": "S = SELECT s FROM Person:s ACCUM my_writer_query(s);",
    "unknown method": "S = SELECT s FROM Person:s ACCUM s.erase();",
    "unbounded while": "Start = {Person.*};\nWHILE Start.size() > 0 DO Start = SELECT t FROM Start:s -(Knows)- :t; END;",
    "while too many rounds": ("Start = {Person.*};\nWHILE true LIMIT 1000 DO "
                              "Start = SELECT t FROM Start:s -(Knows)- :t; END;"),
    "foreach range": "SumAccum<INT> @@n;\nFOREACH i IN RANGE[1, 100000000] DO @@n += i; END;",
    "nested foreach": ("ListAccum<INT> @@a;\nSumAccum<INT> @@n;\n"
                       "FOREACH x IN @@a DO FOREACH y IN @@a DO @@n += 1; END; END;"),
    "while in foreach": ("ListAccum<INT> @@a;\nFOREACH x IN @@a DO WHILE true LIMIT 2 DO "
                         "PRINT x; END; END;"),
    "grows itself": "ListAccum<INT> @@a;\n@@a += @@a;",
    "changes walked list": "ListAccum<INT> @@a;\nFOREACH x IN @@a DO @@a += x; END;",
    "single quote": "S = SELECT s FROM Person:s WHERE s.name == 'Ann';",
    "backslash": 'S = SELECT s FROM Person:s WHERE s.name == "A\\"nn";',
    "backtick": "S = SELECT `s` FROM Person:s;",
    "unicode line separator": "// note DELETE s FROM Person:s;",
    "carriage return": "// note\rDELETE s FROM Person:s;",
    "unclosed string": 'S = SELECT s FROM Person:s WHERE s.name == "Ann;',
    "unclosed comment": "/* S = SELECT s FROM Person:s;",
    "close early": "PRINT 1; }\nCREATE QUERY evil() { PRINT 2;",
    "stray end": "PRINT 1;\nEND;",
    "unknown statement": "ABORT;",
    "unknown character": "S = SELECT s FROM Person:s WHERE s.x == 1 $ 2;",
}


class TestWriteCheck(unittest.TestCase):
    def test_reads_pass(self):
        for name, body in READS.items():
            with self.subTest(name):
                self.assertEqual(write_check(body), [], body)

    def test_writes_and_long_loops_are_refused(self):
        for name, body in WRITES.items():
            with self.subTest(name):
                reasons = write_check(body)
                self.assertTrue(reasons, body)
                for reason in reasons:
                    self.assertIsInstance(reason, str)
                    self.assertTrue(reason.strip())

    def test_a_reason_names_the_problem(self):
        self.assertIn("DELETE", write_check("DELETE s FROM Person:s;")[0])
        self.assertIn("s.name", write_check('S = SELECT s FROM Person:s POST-ACCUM s.name = "x";')[0])
        self.assertIn("LIMIT", write_check("WHILE true DO PRINT 1; END;")[0])
        self.assertIn("my_writer_query", write_check("PRINT my_writer_query(1);")[0])

    def test_too_long(self):
        self.assertTrue(write_check("PRINT 1;\n" * (MAX_BODY_CHARS // 8)))

    def test_empty_body_has_nothing_to_refuse(self):
        self.assertEqual(write_check(""), [])


if __name__ == "__main__":
    unittest.main()
