import unittest

from agent_compass.handoff import Finding, Source, prepare_handoff


class HandoffTests(unittest.TestCase):
    def test_exact_sources_deduplicate_and_report_missing_conflicting_and_unverified(self):
        def extract(report, details):
            self.assertEqual(details, {"selected": "extra"})
            return (
                Finding("version", "4", ("line-a", "unknown")),
                Finding("version", "4", ("line-a",)),
                Finding("path", "/first", ("duplicate",)),
                Finding("path", "/second"),
            )

        handoff = prepare_handoff("work", "complete", "report", extract, (
            Source("line-a", "  Exact excerpt\n"), Source("line-a", "  Exact excerpt\n"),
            Source("duplicate", "conflict one"), Source("duplicate", "conflict two"),
            Source("unused", "should not transfer"),
        ), required=("version", "patch", "patch"), details={"selected": "extra"})
        self.assertEqual(handoff.findings, (Finding("version", "4", ("line-a", "unknown")),))
        self.assertEqual(handoff.sources, (Source("line-a", "  Exact excerpt\n"),))
        self.assertEqual(handoff.missing_fields, ("patch",))
        self.assertEqual(handoff.missing_evidence, ("unknown",))
        self.assertEqual(handoff.conflicting_fields, ("path",))
        self.assertEqual(handoff.conflicting_evidence, ("duplicate",))
        self.assertEqual(handoff.needs_review, ("version", "path"))

    def test_failed_work_does_not_extract_findings(self):
        def extract(*_):
            self.fail("a failed response must not produce findings")

        handoff = prepare_handoff("work", "failed", "failure", extract, (), required=("cause",))
        self.assertEqual(handoff.findings, ())
        self.assertEqual(handoff.missing_fields, ("cause",))
